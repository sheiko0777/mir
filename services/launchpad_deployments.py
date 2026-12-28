"""Watches many chains for new Uniswap Launchpad deployments. Read-only.

Most of the income on Arc and Robinhood came on the first day, and the official
address list named the contracts only after the first claims. So this reads the
chains themselves:

  1. code at the LiquidityLauncher address, which is the same on every chain;
  2. TokenDistributed from that launcher -> strategy.feeSplitter() ->
     getSplits() -> the contracts that receive the fees;
  3. AmountsReceived from any address: fees arriving at a claim contract, also
     one that no strategy points to (a vesting contract, followed by recipient()).

A receiving contract is reported when it pays whoever calls it: it burns
(minCurrency1BurnAmount) or compounds (minLiquidityIncrease). The official list
is read too, to add known contracts and to show chains not watched here.

The first run on a chain is a baseline and raises no alert.

    python -m services.launchpad_deployments                # one pass
    python -m services.launchpad_deployments --every 120    # keep watching
    python -m services.launchpad_deployments --replay ARC --from-block 20700000 --to-block 21170000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from services.common.keccak import event_topic, keccak256
from services.common.networks import LAUNCHERS, LAUNCHPAD, NETWORKS
from services.common.report import Provenance, build_report, write_report
from services.common.rpc import ARCHIVE_ETHEREUM_RPC, ENV_VAR, RpcClient, RpcError, RpcUnavailable, _NoRedirect
from services.guardian.telegram import TelegramClient, TelegramError
from services.launchpad_watch import TOPIC_AMOUNTS_RECEIVED, TOPIC_CLAIMED

SERVICE = "launchpad-deployments"
TITLE = "Uniswap Launchpad: new deployments"
FEED_URL = "https://developers.uniswap.org/deployments.json"
FEED_EVERY = 3_600                 # the site caches the list for an hour
TOPIC_DISTRIBUTED = event_topic("TokenDistributed(address,address,uint256)")
CONFIRMATIONS = 5
OVERLAP = 200                      # read again: nodes behind one address can differ by some blocks
BASELINE_SECONDS = 86_400
MAX_BASELINE_CALLS = 60
# Endpoint and widest range for a log search without an address, where the
# network's usual endpoint refuses that search or allows less. Checked 2026-12-28.
SEARCH = {"ETHEREUM": (ARCHIVE_ETHEREUM_RPC, 10_000), "BASE": ("https://base.drpc.org", 100),
          "ROBINHOOD": (None, 30_000)}
ADDRESS_REQUIRED = -32701          # the node searches logs only for given addresses
MAX_SPLITS = 20
KEEP_ALERTS = 100
TOKEN_VARIABLE, CHAT_VARIABLE = "MIR_TELEGRAM_BOT_TOKEN", "MIR_TELEGRAM_CHAT_ID"
PAID = ("BURN", "COMPOUND")        # kinds that pay the caller


def selector(signature: str) -> str:
    return "0x" + keccak256(signature.encode())[:4].hex()


def search_client(key: str) -> RpcClient:
    net = NETWORKS[key]
    return RpcClient(SEARCH.get(key, (None, 0))[0] or net.rpc_url, timeout=15, retries=2,
                     env=ENV_VAR if net.chain_id == 1 else net.rpc_variable)


def _address(word: int) -> str:
    return f"0x{word:040x}"


class Chain:
    """Reads one chain and keeps what it learned in `state` (plain JSON)."""

    def __init__(self, key: str, state: Dict[str, Any], rpc: Optional[RpcClient] = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.key, self.net, self.state = key, NETWORKS[key], state
        self.rpc = rpc or search_client(key)
        self.span = SEARCH.get(key, (None, self.net.log_span))[1]
        self.clock, self.sleep = clock, sleep
        self.pause = max(self.net.pause, 0.3) if key in SEARCH else self.net.pause
        state.setdefault("launchers", [])
        state.setdefault("strategies", {})
        state.setdefault("receivers", {})
        self.alerts: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ reading

    def read_words(self, address: str, signature: str) -> Optional[List[int]]:
        """None when the contract does not have this function."""
        try:
            raw = self.rpc.call("eth_call", [{"to": address, "data": selector(signature)}, "latest"])
        except RpcError as e:
            if e.reverted:
                return None
            raise RpcUnavailable("call refused") from None
        finally:
            self.sleep(self.pause)
        if not isinstance(raw, str) or not raw.startswith("0x"):
            raise RpcUnavailable("malformed response")
        body = raw[2:]
        if not body or len(body) % 64:
            return None
        return [int(body[i:i + 64], 16) for i in range(0, len(body), 64)]

    def read_one(self, address: str, signature: str) -> Optional[int]:
        words = self.read_words(address, signature)
        return words[0] if words and len(words) == 1 else None

    def read_address(self, address: str, signature: str) -> Optional[str]:
        word = self.read_one(address, signature)
        return _address(word) if word and word < 1 << 160 else None

    def logs(self, first: int, last: int, topic: str, address: Any = None) -> List[Dict[str, Any]]:
        query = {"fromBlock": hex(first), "toBlock": hex(last), "topics": [topic]}
        if address:
            query["address"] = address
        try:
            found = self.rpc.call("eth_getLogs", [query])
        except RpcError as e:
            if e.code == ADDRESS_REQUIRED and not address:
                raise
            if last - first < 10:
                raise RpcUnavailable("logs refused") from e
            middle = (first + last) // 2       # too many results for one answer
            return self.logs(first, middle, topic, address) + self.logs(middle + 1, last, topic, address)
        finally:
            self.sleep(self.pause)
        if not isinstance(found, list):
            raise RpcUnavailable("malformed response")
        return found

    def timestamp(self, block: int) -> int:
        header = self.rpc.call("eth_getBlockByNumber", [hex(block), False])
        if not isinstance(header, dict):
            raise RpcUnavailable("block not available")
        return int(header["timestamp"], 16)

    def head(self) -> int:
        return int(self.rpc.call("eth_blockNumber", []), 16) - CONFIRMATIONS

    # ----------------------------------------------------------------- learning

    def splits(self, strategy: str) -> Tuple[Optional[str], List[str]]:
        splitter = self.read_address(strategy, "feeSplitter()")
        words = self.read_words(splitter, "getSplits()") if splitter else None
        if not words or len(words) < 2 or words[0] != 32 or words[1] > MAX_SPLITS or len(words) != 2 + 4 * words[1]:
            return splitter, []
        return splitter, [_address(words[2 + 4 * i]) for i in range(words[1]) if words[2 + 4 * i] < 1 << 160]

    def learn(self, address: str, block: Optional[int], via: str, manager: Optional[str], depth: int = 0) -> None:
        """Works out what a fee receiver is, and follows a vesting contract to its target."""
        address = address.lower()
        if address in self.state["receivers"]:
            return
        kind, amount, target = "OTHER", None, None
        for name, signature in (("BURN", "minCurrency1BurnAmount()"), ("COMPOUND", "minLiquidityIncrease()")):
            amount = self.read_one(address, signature)
            if amount is not None:
                kind = name
                break
        else:
            if self.read_one(address, "maxCurrency0PerBlock()") is not None:
                target = self.read_address(address, "recipient()")
                kind = "VESTING" if target else "OTHER"
        entry: Dict[str, Any] = {"kind": kind, "firstSeenBlock": block, "via": via, "firstFeeBlock": None,
                                 "official": via == "official-list"}
        if kind in PAID:
            entry["minimum"] = str(amount)
            own = self.read_address(address, "positionManager()")
            entry["usesOfficialPositionManager"] = own == manager.lower() if manager else None
        if target:
            entry["target"] = target
            if depth < 3:
                self.learn(target, block, f"vesting {address}", manager, depth + 1)
        self.state["receivers"][address] = entry
        if kind in PAID:
            self.alert("REWARD_CONTRACT", block, address=address, kind=kind, minimum=entry["minimum"],
                       usesOfficialPositionManager=entry["usesOfficialPositionManager"])

    def alert(self, event: str, block: Optional[int], **facts: Any) -> None:
        if block is not None and block > self.state["baselineTo"]:
            self.alerts.append({"event": event, "network": self.key, "block": block, **facts})

    def scan(self, first: int, last: int, manager: Optional[str]) -> None:
        receivers, strategies = self.state["receivers"], self.state["strategies"]
        for log in self.logs(first, last, TOPIC_DISTRIBUTED, list(self.state["launchers"])):
            strategy = "0x" + log["topics"][2][-40:].lower()
            if strategy in strategies:
                continue
            block = int(log["blockNumber"], 16)
            splitter, targets = self.splits(strategy)
            for target in targets:
                self.learn(target, block, f"strategy {strategy}", manager)
            strategies[strategy] = {"firstSeenBlock": block, "feeSplitter": splitter, "receivers": targets}
        for log in self.fees(first, last):
            address, block = log["address"].lower(), int(log["blockNumber"], 16)
            if len(log["topics"]) != 2:
                continue
            self.learn(address, block, "fees arriving", manager)
            entry = receivers[address]
            if entry["firstFeeBlock"] is None:
                entry["firstFeeBlock"] = block
                if entry["kind"] in PAID:
                    self.alert("FIRST_FEES", block, address=address, kind=entry["kind"])

    def fees(self, first: int, last: int) -> List[Dict[str, Any]]:
        """Fees arriving at any contract, or only at known ones where the node requires addresses."""
        if self.state.get("feeSearch") != "known-contracts":
            try:
                found = self.logs(first, last, TOPIC_AMOUNTS_RECEIVED)
                self.state["feeSearch"] = "any-contract"
                return found
            except RpcError:
                self.state["feeSearch"] = "known-contracts"
        known = list(self.state["receivers"])
        return self.logs(first, last, TOPIC_AMOUNTS_RECEIVED, known) if known else []

    def baseline_start(self, head: int) -> int:
        sample = min(1_000, head)
        per_block = max((self.timestamp(head) - self.timestamp(head - sample)) / max(sample, 1), 0.01)
        return max(0, head - min(int(BASELINE_SECONDS / per_block), MAX_BASELINE_CALLS * self.span))

    def update(self, official: Iterable[str], manager: Optional[str], deadline: float) -> bool:
        """One pass. True when the chain was read up to its head. A failure
        leaves `scanned` where it was, so nothing is skipped."""
        self.rpc.require_chain(self.net.chain_id)
        head = self.head()
        self.state["head"], self.state["headTime"] = head, self.timestamp(head)
        first_run = "scanned" not in self.state
        for launcher in LAUNCHERS:
            if launcher not in self.state["launchers"]:
                code = self.rpc.call("eth_getCode", [launcher, "latest"])
                if not isinstance(code, str):
                    raise RpcUnavailable("malformed response")
                if len(code) > 2:
                    self.state["launchers"].append(launcher)
                    if not first_run:
                        self.alert("LAUNCHER", head, address=launcher)
        if not self.state["launchers"]:
            self.state["scanned"] = self.state["baselineTo"] = head
            return True
        if first_run:
            self.state["baselineTo"] = head
            self.state["scanned"] = self.baseline_start(head)
        for address in official:
            self.learn(address, None if first_run else head, "official-list", manager)
            self.state["receivers"][address.lower()]["official"] = True
        while self.state["scanned"] < head:
            if self.clock() > deadline:
                return False
            first = max(0, self.state["scanned"] + 1 - (0 if first_run else OVERLAP))
            first_run = True                    # overlap only once per pass
            last = min(first + self.span - 1, head)
            self.scan(first, last, manager)
            self.state["scanned"] = last
        return True


# ------------------------------------------------------------------ official list

def fetch_feed(opener: Any = None) -> List[Dict[str, Any]]:
    """The records of the official list; raises RpcUnavailable for anything unexpected."""
    request = urllib.request.Request(FEED_URL, headers={"User-Agent": "mir-services/0.1"})
    try:
        with (opener or urllib.request.build_opener(_NoRedirect).open)(request, timeout=20) as response:
            records = json.loads(response.read(16 * 1024 * 1024))["records"]
        return [{"protocol": str(r["protocol"]), "contract": str(r["contract"]), "chain": str(r["chain"])[:60],
                 "chainId": int(r["chainId"]), "address": str(r["address"]).lower(), "env": r.get("env")} for r in records]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise RpcUnavailable(type(e).__name__) from None


def read_feed(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Only what the watcher uses: claim contracts, position managers, launchpad chains."""
    claims: Dict[str, List[str]] = {}
    managers: Dict[str, str] = {}
    chains: Dict[str, str] = {}
    for r in records:
        if r["env"] != "mainnet":
            continue
        chain = str(r["chainId"])
        if r["protocol"] == "liquidity-launchpad":
            chains[chain] = r["chain"]
            if "ClaimRecipient" in r["contract"]:
                claims.setdefault(chain, []).append(r["address"])
        elif r["protocol"] == "v4" and r["contract"] == "PositionManager":
            managers[chain] = r["address"]
    if not chains:
        raise RpcUnavailable("the list has no launchpad records")
    return {"claims": claims, "managers": managers, "chains": chains}


def update_feed(state: Dict[str, Any], now: float, fetch: Callable[[], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Refreshes the saved list when it is old. A failure keeps the last good copy."""
    old = state.get("feed")
    if old and now - state.get("feedAt", 0) < FEED_EVERY:
        return []
    try:
        new = read_feed(fetch())
    except RpcUnavailable:
        state["feedFailed"] = True
        return []
    state.update(feed=new, feedAt=int(now), feedFailed=False)
    return [{"event": "OFFICIAL_CHAIN", "network": name, "chainId": int(chain)}
            for chain, name in sorted(new["chains"].items()) if old and chain not in old["chains"]]


# ------------------------------------------------------------------------- output

EVENT_TEXT = {
    "LAUNCHER": "عقد الإطلاق ظهر على شبكة جديدة",
    "REWARD_CONTRACT": "عقد جديد يدفع لمن يستدعيه",
    "FIRST_FEES": "أول رسوم وصلت لعقد المكافأة",
    "OFFICIAL_CHAIN": "شبكة جديدة في القائمة الرسمية",
}
KIND_TEXT = {"BURN": "شراء وحرق", "COMPOUND": "إعادة استثمار"}


def message(alert: Dict[str, Any]) -> str:
    network = NETWORKS[alert["network"]].name if alert["network"] in NETWORKS else alert["network"]
    lines = [f"🛰 Launchpad — {network}", EVENT_TEXT[alert["event"]]]
    if alert.get("kind"):
        lines.append(f"النوع: {KIND_TEXT[alert['kind']]}")
    if alert.get("address"):
        lines.append(alert["address"])
    if alert.get("block"):
        lines.append(f"بلوك {alert['block']}")
    if alert["event"] == "REWARD_CONTRACT" and not alert.get("usesOfficialPositionManager"):
        lines.append("⚠️ لم نتأكد أنه مرتبط بعقود Uniswap الرسمية.")
    lines.append("تنبيه للمراجعة فقط، وليس دعوة للتنفيذ.")
    return "\n".join(lines)


def deliver(state: Dict[str, Any], send: Callable[[str], None]) -> int:
    """Sends waiting alerts in order; what fails stays for the next pass."""
    sent = 0
    while state["outbox"]:
        try:
            send(message(state["outbox"][0]))
        except TelegramError:
            break
        state["outbox"].pop(0)
        sent += 1
    return sent


def envelope(state: Dict[str, Any], results: Dict[str, str]) -> Dict[str, Any]:
    chains, paid = [], 0
    for key, result in results.items():
        s = state["chains"].get(key, {})
        contracts = [{"address": a, **r} for a, r in s.get("receivers", {}).items() if r["kind"] in PAID]
        paid += len(contracts)
        chains.append({"network": key, "chainId": NETWORKS[key].chain_id, "result": result,
                       "launcherDeployed": bool(s["launchers"]) if "scanned" in s else None,
                       "scannedTo": s.get("scanned"), "head": s.get("head"), "headTime": s.get("headTime"),
                       "feeSearch": s.get("feeSearch"), "strategies": len(s.get("strategies", {})), "rewardContracts": contracts})
    read = sum(r == "ok" for r in results.values())
    feed = state.get("feed")
    watched = {str(NETWORKS[k].chain_id) for k in results}
    missing = sorted(n for c, n in feed["chains"].items() if c not in watched) if feed else None
    complete = read == len(results) and feed is not None and not state.get("feedFailed")
    return build_report(SERVICE, TITLE, Provenance.CHAIN_OBSERVED, 3_600, {
        "chains": chains, "alerts": state["alerts"], "officialChainsNotWatched": missing,
        "officialListReadAt": state.get("feedAt"),
    }, summary={"chainsWatched": len(results), "chainsRead": read,
                "chainsWithLauncher": sum(bool(c["launcherDeployed"]) for c in chains),
                "rewardContracts": paid, "deploymentAlerts": len(state["alerts"])}, caveats=[
        "A chain that is not in the watched list is seen only when the official list names it, which was "
        "after the first claims on Arc and Robinhood.",
        "Anyone can launch through the launcher with a contract of their own. A contract that does not use the "
        "official PositionManager, or was not checked, must not be trusted; a match alone is not proof of safety.",
        "The first run on a chain reads about one day back at most. An older contract that wakes up later is "
        "reported as new.",
        "A new contract is a reason to look, not a profit estimate.",
    ], status="ok" if complete else "incomplete" if read else "source-unavailable")


def load(path: str) -> Dict[str, Any]:
    state: Dict[str, Any] = {"version": 1, "chains": {}, "alerts": [], "outbox": []}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("version") != 1:
            raise ValueError(f"{path} has an unknown version")
        state.update(saved)
    return state


def save(state: Dict[str, Any], path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(path + ".tmp", path)


def one_pass(state: Dict[str, Any], keys: List[str], max_seconds: float, rpcs: Optional[Dict[str, RpcClient]] = None,
             fetch: Callable[[], List[Dict[str, Any]]] = fetch_feed, now: Callable[[], float] = time.time,
             sleep: Callable[[float], None] = time.sleep) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    alerts = update_feed(state, now(), fetch)
    feed = state.get("feed") or {"claims": {}, "managers": {}}
    deadline = time.monotonic() + max_seconds

    def read(key: str) -> Tuple[List[Dict[str, Any]], str]:
        # What was learned before a failure stays, with its alerts; the unread blocks are read again.
        chain_id = str(NETWORKS[key].chain_id)
        chain = Chain(key, state["chains"].setdefault(key, {}), (rpcs or {}).get(key), sleep=sleep)
        known = list(feed["claims"].get(chain_id, []))
        if key in LAUNCHPAD:
            known.append(LAUNCHPAD[key]["recipient"])
        try:
            result = "ok" if chain.update(known, feed["managers"].get(chain_id), deadline) else "behind"
        except (RpcUnavailable, RpcError, KeyError, IndexError, TypeError, ValueError):
            result = "unavailable"
        return chain.alerts, result

    for key in keys:
        state["chains"].setdefault(key, {})
    with ThreadPoolExecutor(6) as pool:
        done = list(pool.map(read, keys))
    for found, _ in done:
        alerts += found
    stamp = int(now())
    for alert in alerts:
        alert["seenAt"] = stamp
    state["alerts"] = (state["alerts"] + alerts)[-KEEP_ALERTS:]
    return alerts, {key: result for key, (_, result) in zip(keys, done)}


# ------------------------------------------------------------------------- replay

def replay(key: str, first: int, last: int, rpc: Optional[RpcClient] = None,
           sleep: Callable[[float], None] = time.sleep) -> List[Dict[str, Any]]:
    """What the watcher would have seen in old blocks, and how long before the
    first claim. The contracts' settings are immutable, so reading them now is
    the same as reading them then."""
    state: Dict[str, Any] = {"launchers": list(LAUNCHERS), "baselineTo": first - 1, "scanned": first - 1}
    chain = Chain(key, state, rpc, sleep=sleep)
    chain.rpc.require_chain(chain.net.chain_id)
    step = chain.span
    for start in range(first, last + 1, step):
        chain.scan(start, min(start + step - 1, last), None)
    rows = []
    for address, r in state["receivers"].items():
        if r["kind"] not in PAID:
            continue
        claim = None
        for start in range(r["firstSeenBlock"], last + 1, step):
            found = chain.logs(start, min(start + step - 1, last), TOPIC_CLAIMED, address)
            if found:
                claim = min(int(x["blockNumber"], 16) for x in found)
                break
        rows.append({"address": address, "kind": r["kind"], "via": r["via"], "seenBlock": r["firstSeenBlock"],
                     "firstClaimBlock": claim,
                     "leadSeconds": None if claim is None else chain.timestamp(claim) - chain.timestamp(r["firstSeenBlock"])})
    return rows


def sender_from_environment() -> Optional[Callable[[str], None]]:
    token, chat = os.environ.get(TOKEN_VARIABLE, "").strip(), os.environ.get(CHAT_VARIABLE, "").strip()
    if not chat:
        return None
    client, chat_id = TelegramClient(token), int(chat)
    return lambda text: client.send(chat_id, text)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Read-only watcher for new Launchpad deployments")
    p.add_argument("--networks", nargs="+", choices=sorted(NETWORKS), default=list(NETWORKS), metavar="NETWORK")
    p.add_argument("--every", type=int, help="Keep running, one pass every this many seconds (at least 60)")
    p.add_argument("--max-seconds", type=float, default=240, help="Stop reading after this long and continue next pass")
    p.add_argument("--replay", choices=sorted(NETWORKS), help="Only print what would have been seen in old blocks")
    p.add_argument("--from-block", type=int)
    p.add_argument("--to-block", type=int)
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    if a.replay:
        if a.from_block is None or a.to_block is None or not 0 < a.from_block <= a.to_block:
            p.error("--replay needs --from-block and --to-block")
        try:
            print(json.dumps(replay(a.replay, a.from_block, a.to_block), indent=2))
        except (RpcUnavailable, RpcError) as e:
            print(f"SOURCE_UNAVAILABLE: {type(e).__name__}")
            return 2
        return 0
    if a.every is not None and a.every < 60:
        p.error("--every must be at least 60")
    try:
        send = sender_from_environment()
    except ValueError:
        print(f"{CHAT_VARIABLE} needs a valid {TOKEN_VARIABLE} and a numeric chat id.", file=sys.stderr)
        return 1

    path = os.path.join(a.out_dir, SERVICE, "state.json")
    state = load(path)
    while True:
        started = time.monotonic()
        alerts, results = one_pass(state, a.networks, a.max_seconds)
        if send:
            state["outbox"] += alerts
            save(state, path)                   # before sending: a crash may repeat an alert, never lose it
            deliver(state, send)
        save(state, path)
        report = envelope(state, results)
        failed = report["status"] == "source-unavailable"
        write_report(report, a.out_dir, "last-attempt.json" if failed else "latest.json")
        for alert in alerts:
            print(json.dumps(alert, ensure_ascii=False))
        bad = [f"{k}: {r}" for k, r in results.items() if r != "ok"]
        print(f"{report['summary']['chainsRead']}/{len(results)} chains read, {len(alerts)} new alerts"
              + (f" ({', '.join(bad)})" if bad else ""), flush=True)
        if a.every is None:
            return 2 if failed else 0
        time.sleep(max(0.0, a.every - (time.monotonic() - started)))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
