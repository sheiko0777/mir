"""Backtest of the Guardian alert policy on real Aave V3 liquidations (plan task 1.4).

Question: polling hourly, would a user have been alerted at least one hour
before the liquidation? A control group of borrowers who were NOT liquidated
measures the other side: how often the same policy alerts people for nothing.

The sampling policy below was fixed before the first run. Do not tune the alert
policy on the window it is evaluated on; use a new window (--end-block).

Read-only: event logs plus historical getUserAccountData calls. User addresses
are public chain data, but reports carry aggregates only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.common.keccak import event_topic, keccak256
from services.common.report import Provenance, build_report, write_report
from services.common.rpc import ARCHIVE_ETHEREUM_RPC, RpcClient, RpcError, RpcUnavailable
from services.guardian.risk import (
    ALERT_RECOVERED, ALERT_ESCALATED, ALERT_REMINDER, ALERT_WORSENED, LEVEL_CRITICAL, LEVEL_DANGER, LEVEL_WATCH,
    SCALE, SEVERITY, AlertPolicy, AlertState, Thresholds, assess_health_factor, decide_alert,
)

SERVICE = "guardian-backtest-aave-v3"
AAVE_V3_POOL = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"  # Ethereum mainnet
TOPIC_LIQUIDATION = event_topic("LiquidationCall(address,address,address,uint256,uint256,address,bool)")
TOPIC_BORROW = event_topic("Borrow(address,address,address,uint256,uint8,uint256,uint16)")
SELECTOR_ACCOUNT = "0x" + keccak256(b"getUserAccountData(address)")[:4].hex()
BLOCKS_PER_HOUR = 300
BASE_UNIT = 10 ** 8  # Aave base currency: USD with 8 decimals


@dataclass(frozen=True)
class Policy:
    window_blocks: int = 100_800       # about 14 days
    max_liquidations: int = 60
    max_controls: int = 60
    lookback_hours: int = 24           # hourly polls, so lead time is capped at 24h
    required_lead_hours: int = 1
    required_share: float = 0.90       # stop gate written in the plan
    small_debt_usd: int = 100          # reported separately, never dropped


@dataclass(frozen=True)
class Observation:
    hours_before: int                  # 0 means the block just before the liquidation
    health_factor: Optional[int]       # None when the read failed
    debt_base: int
    collateral_base: int = 0


def lead_hours(observations: Sequence[Observation], minimum_level: str,
               thresholds: Thresholds = Thresholds()) -> Optional[int]:
    """Hours before the liquidation at which the final unbroken stretch at
    `minimum_level` or worse began. None if the user was not at that level
    at the last hourly poll or earlier. An alert that cleared does not count."""
    ordered = sorted(observations, key=lambda o: -o.hours_before)
    previous, start = None, None
    for o in ordered:
        if o.hours_before == 0:
            continue
        a = assess_health_factor(o.health_factor, thresholds, previous, has_debt=o.debt_base > 0)
        if not a.known:
            continue
        previous = a.level
        if SEVERITY[a.level] >= SEVERITY[minimum_level]:
            start = o.hours_before if start is None else start
        else:
            start = None
    return start


def pushes(observations: Sequence[Observation], thresholds: Thresholds = Thresholds(),
           policy: AlertPolicy = AlertPolicy()) -> List[Tuple[int, str]]:
    """Runs the real alert policy over the series: [(hours before, message kind)]."""
    state, previous, sent = AlertState(), None, []
    for o in sorted(observations, key=lambda o: -o.hours_before):
        a = assess_health_factor(o.health_factor, thresholds, previous, has_debt=o.debt_base > 0)
        if a.known:
            previous = a.level
        decision = decide_alert(state, a, -o.hours_before * 3600, policy)
        state = decision.state
        if decision.alert:
            sent.append((o.hours_before, decision.alert))
    return sent


def alerts_sent(observations: Sequence[Observation], thresholds: Thresholds = Thresholds()) -> Counter:
    return Counter(kind for _, kind in pushes(observations, thresholds))


def push_lead_hours(observations: Sequence[Observation]) -> Optional[int]:
    """Hours between the first warning still standing and the liquidation.
    A warning followed by a recovery message no longer counts."""
    first = None
    for hours, kind in pushes(observations):
        if hours == 0:
            continue
        if kind == ALERT_RECOVERED:
            first = None
        elif first is None and kind in (ALERT_ESCALATED, ALERT_WORSENED, ALERT_REMINDER):
            first = hours
    return first


def _share(part: int, whole: int) -> Optional[str]:
    return f"{part / whole:.3f}" if whole else None


def summarize(liquidated: List[List[Observation]], controls: List[List[Observation]],
              policy: Policy) -> Dict[str, Any]:
    levels = (LEVEL_WATCH, LEVEL_DANGER, LEVEL_CRITICAL)
    result: Dict[str, Any] = {"liquidations": len(liquidated), "controls": len(controls)}

    def lead_table(rows: List[List[Observation]]) -> Dict[str, Any]:
        table = {}
        for level in levels:
            leads = [lead_hours(r, level) for r in rows]
            ok = [v for v in leads if v is not None and v >= policy.required_lead_hours]
            table[level] = {
                "alertedInTime": len(ok), "share": _share(len(ok), len(rows)),
                "medianLeadHours": sorted(ok)[len(ok) // 2] if ok else None,
                "leadAtLookbackCap": sum(v == policy.lookback_hours for v in ok),
            }
        return table

    def debt_at_end(row: List[Observation]) -> int:
        return min(row, key=lambda o: o.hours_before).debt_base

    result["lead"] = lead_table(liquidated)
    large = [r for r in liquidated if debt_at_end(r) >= policy.small_debt_usd * BASE_UNIT]
    result["leadLargeDebt"] = {"liquidations": len(large), "levels": lead_table(large)}
    result["noDebtOneHourBefore"] = sum(
        any(o.hours_before == 1 and o.debt_base == 0 for o in r) for r in liquidated)

    # Sanity check on the reads: just before a liquidation the health factor
    # should be below 1, unless the price moved inside the same block.
    final = [o for r in liquidated for o in r if o.hours_before == 0 and o.health_factor is not None]
    result["healthFactorBelowOneJustBefore"] = {
        "count": sum(o.health_factor < SCALE for o in final), "of": len(final)}

    with_debt = [r for r in controls if any(o.debt_base > 0 for o in r)]
    result["controlsWithDebt"] = len(with_debt)
    ever = {}
    for level in levels:
        hit = sum(any(o.health_factor is not None and o.debt_base > 0 and
                      SEVERITY[assess_health_factor(o.health_factor).level] >= SEVERITY[level]
                      for o in r) for r in with_debt)
        ever[level] = {"alerted": hit, "share": _share(hit, len(with_debt))}
    result["controlAlerts"] = ever
    kinds = [alerts_sent(r) for r in with_debt]
    messages = [sum(k.values()) for k in kinds]
    result["controlUsersMessaged"] = {"count": sum(m > 0 for m in messages),
                                      "share": _share(sum(m > 0 for m in messages), len(messages))}
    result["controlMessageKinds"] = dict(sum(kinds, Counter()))
    result["controlMessagesPerUserPerDay"] = (
        f"{sum(messages) / len(messages) * 24 / policy.lookback_hours:.2f}" if messages else None)

    # The gate counts messages that would really have been sent, not levels.
    leads = [push_lead_hours(r) for r in liquidated]
    warned = sorted(v for v in leads if v is not None and v >= policy.required_lead_hours)
    result["pushed"] = {"inTime": len(warned), "share": _share(len(warned), len(leads)),
                        "medianLeadHours": warned[len(warned) // 2] if warned else None,
                        "messagesPerLiquidatedUser": (
                            f"{sum(sum(alerts_sent(r).values()) for r in liquidated) / len(liquidated):.2f}"
                            if liquidated else None)}
    share = float(result["pushed"]["share"] or 0)
    result["gate"] = {"requiredShare": policy.required_share, "observedShare": result["pushed"]["share"],
                      "passed": bool(liquidated) and share >= policy.required_share}
    return result


# ------------------------------------------------------------------- collection

def _ranked(items: Sequence[Any], key) -> List[Any]:
    """Deterministic sample order that does not depend on time or size."""
    return sorted(items, key=lambda i: hashlib.sha256(key(i).encode()).hexdigest())


def fetch_logs(rpc: RpcClient, topic: str, start: int, end: int, chunk: int = 800) -> List[Dict[str, Any]]:
    ranges = [(b, min(end, b + chunk - 1)) for b in range(start, end + 1, chunk)]
    with ThreadPoolExecutor(4) as pool:
        parts = pool.map(lambda r: rpc.call("eth_getLogs", [{
            "address": AAVE_V3_POOL, "topics": [topic], "fromBlock": hex(r[0]), "toBlock": hex(r[1])}]), ranges)
        return [log for part in parts for log in part]


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def first_liquidations(logs: List[Dict[str, Any]]) -> List[Tuple[str, int]]:
    """First liquidation of each user in the window; later ones are not independent."""
    first: Dict[str, int] = {}
    for log in logs:
        user, block = _topic_address(log["topics"][3]), int(log["blockNumber"], 16)
        first[user] = min(block, first.get(user, block))
    return sorted(first.items())


def observe(rpc: RpcClient, user: str, end_block: int, policy: Policy) -> List[Observation]:
    hours = list(range(policy.lookback_hours, -1, -1))
    data = SELECTOR_ACCOUNT + "0" * 24 + user[2:]
    replies = rpc.batch([("eth_call", [{"to": AAVE_V3_POOL, "data": data}, hex(end_block - 1 - h * BLOCKS_PER_HOUR)])
                         for h in hours], fallback=False)
    rows = []
    for h, reply in zip(hours, replies):
        if isinstance(reply, RpcError) or not isinstance(reply, str) or len(reply) != 2 + 6 * 64:
            raise RpcUnavailable("historical account read failed")
        w = [int(reply[2 + i * 64:66 + i * 64], 16) for i in range(6)]
        rows.append(Observation(h, w[5], w[1], w[0]))
    return rows


def collect(rpc: RpcClient, policy: Policy, end_block: Optional[int] = None) -> Dict[str, Any]:
    rpc.require_chain(1)
    end = end_block or int(rpc.call("eth_blockNumber", []), 16) - 100
    start = end - policy.window_blocks + 1
    all_first = first_liquidations(fetch_logs(rpc, TOPIC_LIQUIDATION, start, end))
    liquidated_users = {u for u, _ in all_first}
    sample = _ranked(all_first, lambda i: i[0])[:policy.max_liquidations]
    # Controls borrowed during the first day of the window and were never
    # liquidated in it. They are observed over the last 24h of the window.
    borrows = fetch_logs(rpc, TOPIC_BORROW, start, start + 24 * BLOCKS_PER_HOUR)
    borrowers = {_topic_address(log["topics"][2]) for log in borrows} - liquidated_users
    controls = _ranked(sorted(borrowers), lambda u: u)[:policy.max_controls]

    jobs = [(u, b) for u, b in sample] + [(u, end) for u in controls]
    print(f"{len(all_first)} liquidated users; reading {len(jobs)} histories", file=sys.stderr, flush=True)
    with ThreadPoolExecutor(3) as pool:
        def run(job):
            try:
                return observe(rpc, job[0], job[1], policy)
            except RpcUnavailable:
                return None
        rows = list(pool.map(run, jobs))
    liq, ctl = rows[:len(sample)], rows[len(sample):]
    return {
        "startBlock": start, "endBlock": end, "liquidatedUsersInWindow": len(all_first),
        "borrowersEligibleAsControls": len(borrowers),
        "failedReads": sum(r is None for r in rows),
        "liquidated": [r for r in liq if r is not None], "controls": [r for r in ctl if r is not None],
    }


CAVEATS = [
    "Aave V3 on Ethereum only, one window. Other protocols, chains and market conditions may differ.",
    "Hourly polling and a 24h lookback: lead times are capped at 24h and are not finer than one hour.",
    "Sent is not received: Telegram delivery and the user's reaction time are not measured.",
    "The Aave distance is a uniform fall in collateral value; correlated pairs (for example a staked-ETH "
    "loop) can sit at a small distance for months without real price risk.",
    "Controls borrowed on the first day of the window, so they are not a random sample of all borrowers.",
]


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Backtest Guardian alerts on Aave V3 liquidations (read-only)")
    p.add_argument("--end-block", type=int, help="Last block of the window; default is near the head")
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    policy = Policy()
    rpc = RpcClient(ARCHIVE_ETHEREUM_RPC)
    try:
        c = collect(rpc, policy, a.end_block)
    except (RpcUnavailable, RpcError) as e:
        print(f"SOURCE_UNAVAILABLE: {type(e).__name__}")
        return 2
    result = summarize(c["liquidated"], c["controls"], policy)
    meta = {k: v for k, v in c.items() if k not in ("liquidated", "controls")}
    payload = {"policy": asdict(policy), "window": meta, "result": result, "source": rpc.host}
    summary = {"liquidations": result["liquidations"], "alertedInTimeShare": result["gate"]["observedShare"],
               "gatePassed": result["gate"]["passed"], "controls": result["controlsWithDebt"],
               "controlDangerShare": result["controlAlerts"][LEVEL_DANGER]["share"],
               "controlMessagesPerDay": result["controlMessagesPerUserPerDay"]}
    status = "ok" if c["failedReads"] == 0 and result["liquidations"] else "incomplete"
    report = build_report(SERVICE, "Position Guardian backtest: Aave V3 Ethereum", Provenance.CHAIN_OBSERVED,
                          30 * 86_400, payload, summary=summary, caveats=CAVEATS, status=status)
    path = write_report(report, a.out_dir)
    print(json.dumps(payload, indent=1))
    print(f"-> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
