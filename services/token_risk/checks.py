"""Token risk checks and scoring. Pure functions, no network.

Every check returns PASS, FAIL or UNKNOWN with a reason. UNKNOWN raises the
overall level; it never hides behind a pass. The best possible level is
NO_FLAGS_FOUND, which means these checks found nothing. It does not mean safe.

HOLDER_SELL was added after the first validation run missed a token that blocks
only chosen buyers; it is therefore judged on a separate holdout sample.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"
CRITICAL, MEDIUM, LOW = "critical", "medium", "low"

HIGH_RISK = "HIGH_RISK"            # a critical check failed: selling is blocked or mostly taxed
ELEVATED = "ELEVATED"              # another check failed, or the sell test could not run
INCOMPLETE = "INCOMPLETE"          # nothing failed, but at least one check is unknown
NO_FLAGS_FOUND = "NO_FLAGS_FOUND"

BPS = 10_000
WEI = 10 ** 18
CRITICAL_TAX_BPS = 5_000
HIGH_TAX_BPS = 1_000
MIN_LIQUIDITY_WEI = 5 * WEI
MIN_BURNED_LP_BPS = 9_500
MIN_HOLDERS_TESTED = 4
BLOCKED_HOLDERS_BPS = 2_500


@dataclass(frozen=True)
class Evidence:
    """What was read from the chain. None always means 'not known'."""
    buy_ok: Optional[bool] = None
    sell_ok: Optional[bool] = None
    buy_tax_bps: Optional[int] = None
    sell_tax_bps: Optional[int] = None
    holders_tested: Optional[int] = None      # recent real buyers whose sale was simulated
    holders_blocked: Optional[int] = None
    weth_reserve: Optional[int] = None
    burned_lp_bps: Optional[int] = None
    owner_active: Optional[bool] = None       # False: renounced or no owner function
    owner_powers: Optional[List[str]] = None  # recognised privileged functions in the bytecode
    upgradeable: Optional[bool] = None
    existed_30_days_ago: Optional[bool] = None
    top_holder_bps: Optional[int] = None      # no source connected yet


@dataclass(frozen=True)
class Check:
    id: str
    status: str
    severity: str
    reason: str


def run_checks(e: Evidence) -> List[Check]:
    out: List[Check] = []

    def add(id_: str, severity: str, status: str, reason: str) -> None:
        out.append(Check(id_, status, severity, reason))

    if e.sell_ok is False:
        add("SELL", CRITICAL, FAIL, "SELL_REVERTED")
    elif e.sell_ok is None:
        add("SELL", CRITICAL, UNKNOWN, "BUY_REVERTED" if e.buy_ok is False else "NOT_SIMULATED")
    else:
        add("SELL", CRITICAL, PASS, "SELL_SIMULATED")

    # A fresh address can often sell while chosen real buyers are blocked.
    tested, blocked = e.holders_tested, e.holders_blocked
    if tested is None or blocked is None or tested < MIN_HOLDERS_TESTED:
        add("HOLDER_SELL", CRITICAL, UNKNOWN, "FEWER_THAN_4_RECENT_BUYERS_TESTED")
    elif blocked * BPS >= tested * BLOCKED_HOLDERS_BPS:
        add("HOLDER_SELL", CRITICAL, FAIL, f"{blocked}_OF_{tested}_RECENT_BUYERS_BLOCKED")
    else:
        add("HOLDER_SELL", CRITICAL, PASS, f"{blocked}_OF_{tested}_RECENT_BUYERS_BLOCKED")

    taxes = [t for t in (e.buy_tax_bps, e.sell_tax_bps) if t is not None]
    if taxes and max(taxes) >= CRITICAL_TAX_BPS:
        add("TAX", CRITICAL, FAIL, "TAX_50_PERCENT_OR_MORE")
    elif taxes and max(taxes) > HIGH_TAX_BPS:
        add("TAX", MEDIUM, FAIL, "TAX_OVER_10_PERCENT")
    elif len(taxes) < 2:
        add("TAX", MEDIUM, UNKNOWN, "NOT_SIMULATED")
    else:
        add("TAX", MEDIUM, PASS, "TAX_10_PERCENT_OR_LESS")

    if e.weth_reserve is None:
        add("LIQUIDITY", MEDIUM, UNKNOWN, "NO_WETH_PAIR_READ")
    else:
        ok = e.weth_reserve >= MIN_LIQUIDITY_WEI
        add("LIQUIDITY", MEDIUM, PASS if ok else FAIL, "AT_LEAST_5_WETH" if ok else "UNDER_5_WETH")

    if e.burned_lp_bps is None:
        add("LP_BURNED", MEDIUM, UNKNOWN, "LP_SUPPLY_NOT_READ")
    else:
        ok = e.burned_lp_bps >= MIN_BURNED_LP_BPS
        # Lockers are not recognised, so locked LP is reported here as not burned.
        add("LP_BURNED", MEDIUM, PASS if ok else FAIL, "LP_BURNED" if ok else "LP_NOT_BURNED")

    if e.owner_active is None or e.owner_powers is None:
        add("OWNER_POWERS", MEDIUM, UNKNOWN, "OWNER_OR_CODE_NOT_READ")
    elif not e.owner_active:
        add("OWNER_POWERS", MEDIUM, PASS, "NO_ACTIVE_OWNER")
    elif e.owner_powers:
        add("OWNER_POWERS", MEDIUM, FAIL, "ACTIVE_OWNER_CAN: " + ", ".join(sorted(e.owner_powers)))
    else:
        # Not finding a known function name is not proof that none exists.
        add("OWNER_POWERS", MEDIUM, UNKNOWN, "ACTIVE_OWNER_NO_KNOWN_POWER_RECOGNISED")

    if e.upgradeable is None:
        add("UPGRADEABLE", MEDIUM, UNKNOWN, "DELEGATECALL_WITHOUT_KNOWN_PROXY_SLOT")
    else:
        add("UPGRADEABLE", MEDIUM, FAIL if e.upgradeable else PASS,
            "PROXY_CODE_CAN_CHANGE" if e.upgradeable else "NO_PROXY_FOUND")

    if e.existed_30_days_ago is None:
        add("AGE", LOW, UNKNOWN, "HISTORY_NOT_READ")
    else:
        add("AGE", LOW, PASS if e.existed_30_days_ago else FAIL,
            "OLDER_THAN_30_DAYS" if e.existed_30_days_ago else "YOUNGER_THAN_30_DAYS")

    if e.top_holder_bps is None:
        add("HOLDERS", MEDIUM, UNKNOWN, "NO_HOLDER_SOURCE")
    else:
        ok = e.top_holder_bps <= 2_000
        add("HOLDERS", MEDIUM, PASS if ok else FAIL, "TOP_HOLDER_20_PERCENT_OR_LESS" if ok else "TOP_HOLDER_OVER_20_PERCENT")
    return out


def risk_level(checks: List[Check]) -> str:
    if any(c.status == FAIL and c.severity == CRITICAL for c in checks):
        return HIGH_RISK
    if any(c.status == FAIL for c in checks) or any(c.id == "SELL" and c.status == UNKNOWN for c in checks):
        return ELEVATED
    if any(c.status == UNKNOWN for c in checks) or not checks:
        return INCOMPLETE
    return NO_FLAGS_FOUND


def assess(evidence: Evidence) -> Dict[str, Any]:
    checks = run_checks(evidence)
    return {"level": risk_level(checks), "checks": [asdict(c) for c in checks]}


def score_validation(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """rows: {'label': 'bad'|'good', 'level': ..., 'sell': check status}.
    Detection counts HIGH_RISK only. A bad token we could not simulate is a miss."""
    bad = [r for r in rows if r["label"] == "bad"]
    good = [r for r in rows if r["label"] == "good"]
    caught = sum(r["level"] == HIGH_RISK for r in bad)
    false_alarms = sum(r["level"] == HIGH_RISK for r in good)
    detection = caught / len(bad) if bad else None
    false_rate = false_alarms / len(good) if good else None
    return {
        "bad": len(bad), "detected": caught, "good": len(good), "falseAlarms": false_alarms,
        "badNotSimulated": sum(r["sell"] == UNKNOWN for r in bad),
        "goodNotSimulated": sum(r["sell"] == UNKNOWN for r in good),
        "detectionRate": None if detection is None else f"{detection:.3f}",
        "falseAlarmRate": None if false_rate is None else f"{false_rate:.3f}",
        # Stop gate written in the plan: detection >= 80%, false alarms <= 20%.
        "passed": detection is not None and false_rate is not None and detection >= 0.8 and false_rate <= 0.2,
    }
