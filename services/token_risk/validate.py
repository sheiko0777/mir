"""Measures the scanner against independent labels (plan task 3.4).

Tokens: from the 20,000 newest Uniswap V2 pairs, the WETH pairs that still hold
at least 0.5 WETH (at most 300, in hash order), plus a fixed list of long-established tokens.
Labels: honeypot.is and GoPlus, two services this project does not control.
  bad  = either service reports that the token cannot be sold;
  good = honeypot.is reports it can be sold and GoPlus does not object, or the
         token is on the established list;
  anything else is left out and counted.
These labels are other automated tools, not a court finding of fraud. They also
test selling only, so rug pulls through liquidity removal are not measured.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from services.common.report import Provenance, build_report, write_report
from services.common.rpc import RpcClient, RpcError, RpcUnavailable
from services.token_risk.checks import WEI, assess, score_validation
from services.token_risk.collect import FACTORY, WETH, _address, _data, _uint, collect

SERVICE = "token-risk-validation"
SERVICE_HOLDOUT = "token-risk-validation-holdout"
NEWEST_PAIRS = 20_000
HOLDOUT_SKIP = 20_000   # --holdout reads the 20,000 pairs before the newest 20,000
MAX_TOKENS = 300
MIN_WETH = WEI // 2
ESTABLISHED = {
    "UNI": "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984", "LINK": "0x514910771af9ca656af840dff83e8264ecf986ca",
    "DAI": "0x6b175474e89094c44da98b954eedeac495271d0f", "USDC": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "USDT": "0xdac17f958d2ee523a2206206994597c13d831ec7", "WBTC": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",
    "SHIB": "0x95ad61b0a150d79219dcf64e1e6cc01f0b64c4ce", "PEPE": "0x6982508145454ce325ddbe47a25d4ec3d2311933",
}


def _get(url: str) -> Optional[Any]:
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "mir-services/0.1"})
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read(2_000_000))
        except (OSError, ValueError):
            time.sleep(1 + attempt)
    return None


def honeypot_is(token: str) -> Optional[bool]:
    """True: cannot be sold. False: can be sold. None: no answer."""
    body = _get(f"https://api.honeypot.is/v2/IsHoneypot?address={token}&chainID=1") or {}
    if not body.get("simulationSuccess"):
        return None
    value = (body.get("honeypotResult") or {}).get("isHoneypot")
    return value if isinstance(value, bool) else None


def goplus(token: str) -> Optional[bool]:
    body = _get(f"https://api.gopluslabs.io/api/v1/token_security/1?contract_addresses={token}") or {}
    row = (body.get("result") or {}).get(token) or {}
    values = [row.get("is_honeypot"), row.get("cannot_sell_all")]
    if "1" in values:
        return True
    return False if values[0] == "0" else None


def label(honeypot: Optional[bool], plus: Optional[bool]) -> Optional[str]:
    if honeypot or plus:
        return "bad"
    return "good" if honeypot is False else None


def _batched(rpc: RpcClient, calls: List[Tuple[str, str]], block: str) -> List[Any]:
    parts = [[("eth_call", [{"to": to, "data": data}, block]) for to, data in calls[i:i + 100]]
             for i in range(0, len(calls), 100)]
    with ThreadPoolExecutor(3) as pool:
        return [r for part in pool.map(lambda c: rpc.batch(c, fallback=False), parts) for r in part]


def new_tokens(rpc: RpcClient, skip: int = 0) -> Tuple[List[str], int, int]:
    """Tokens of the newest pairs that still hold enough WETH, in hash order."""
    block = "latest"
    total = _uint(rpc.call("eth_call", [{"to": FACTORY, "data": _data("allPairsLength()")}, block])) or 0
    indexes = range(max(0, total - skip - NEWEST_PAIRS), total - skip)
    pairs = [_address(r) for r in _batched(rpc, [(FACTORY, _data("allPairs(uint256)", i)) for i in indexes], block)]
    pairs = [x for x in pairs if x]
    held = _batched(rpc, [(WETH, _data("balanceOf(address)", x)) for x in pairs], block)
    funded = [x for x, r in zip(pairs, held) if (_uint(r) or 0) >= MIN_WETH]
    sides = _batched(rpc, [(x, _data(f)) for x in funded for f in ("token0()", "token1()")], block)
    tokens = {b if a == WETH else a for a, b in zip(map(_address, sides[::2]), map(_address, sides[1::2]))
              if a and b and WETH in (a, b)}
    ranked = sorted(tokens, key=lambda t: hashlib.sha256(t.encode()).hexdigest())
    return ranked[:MAX_TOKENS], len(funded), total


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Validate the token scanner against independent labels (read-only)")
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    p.add_argument("--holdout", action="store_true", help="Use the separate, older sample")
    a = p.parse_args(argv)
    rpc = RpcClient()
    try:
        rpc.require_chain(1)
        end = int(rpc.call("eth_blockNumber", []), 16)
        fresh, funded, total = new_tokens(rpc, HOLDOUT_SKIP if a.holdout else 0)
    except (RpcUnavailable, RpcError) as e:
        print(f"SOURCE_UNAVAILABLE: {type(e).__name__}")
        return 2

    print(f"{funded} funded pairs, testing {len(fresh)} tokens", file=sys.stderr, flush=True)

    def check(token: str) -> Dict[str, Any]:
        known = token in ESTABLISHED.values()
        h, g = (None, None) if known else (honeypot_is(token), goplus(token))
        row = {"token": token, "established": known, "honeypotIs": h, "goPlus": g, "label": "good" if known else label(h, g)}
        try:
            result = assess(collect(rpc, token))
        except (RpcUnavailable, RpcError, ValueError):
            return {**row, "level": None, "sell": "UNKNOWN", "reason": "READ_FAILED"}
        sell, holders = ({c["id"]: c for c in result["checks"]}[k] for k in ("SELL", "HOLDER_SELL"))
        return {**row, "level": result["level"], "sell": sell["status"], "reason": sell["reason"],
                "holderSell": holders["reason"]}

    with ThreadPoolExecutor(5) as pool:
        rows = list(pool.map(check, fresh + list(ESTABLISHED.values())))
    labelled = [r for r in rows if r["label"]]
    result = {
        "all": score_validation(labelled),
        "newTokensOnly": score_validation([r for r in labelled if not r["established"]]),
        "unlabelled": sum(r["label"] is None for r in rows),
        "labelSourcesDisagree": sum(None not in (r["honeypotIs"], r["goPlus"]) and r["honeypotIs"] != r["goPlus"] for r in rows),
        "levels": {k: dict(Counter(str(r["level"]) for r in rows if r["label"] == k)) for k in ("bad", "good")},
        "readFailures": sum(r["reason"] == "READ_FAILED" for r in rows),
    }
    payload = {"blockNumber": end, "pairsInFactory": total, "pairsRead": NEWEST_PAIRS, "holdout": a.holdout, "fundedPairs": funded,
               "newTokensTested": len(fresh), "result": result, "tokens": rows}
    s = result["newTokensOnly"]
    summary = {"tokens": len(labelled), "bad": s["bad"], "detectionRate": s["detectionRate"],
               "falseAlarmRate": s["falseAlarmRate"], "gatePassed": s["passed"]}
    caveats = ["Labels come from two other automated tools, not from confirmed fraud cases.",
               "Only the ability to sell is validated. Liquidity-removal rug pulls are not measured.",
               "One sample of the newest Ethereum Uniswap V2 pairs."]
    path = write_report(build_report(
        SERVICE_HOLDOUT if a.holdout else SERVICE,
        "Token scanner validation: " + ("holdout sample" if a.holdout else "new Ethereum tokens"), Provenance.CHAIN_OBSERVED,
                                     30 * 86_400, payload, summary=summary, caveats=caveats), a.out_dir)
    print(json.dumps({k: v for k, v in payload.items() if k != "tokens"}, indent=1))
    for r in rows:
        if r["label"] == "bad" and r["level"] != "HIGH_RISK" or r["label"] == "good" and r["level"] == "HIGH_RISK":
            print("MISMATCH", r)
    print(f"-> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
