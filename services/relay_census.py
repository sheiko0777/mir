"""Competition census for Across relayers, read from fills on one destination chain.

A relayer pays outputAmount to the user on this chain and is later repaid about
inputAmount on another. The difference is the most a fill can earn. From it the
relayer still pays gas (measured here from receipts), the pool's LP fee, the cost
of moving inventory back, and the risk of the origin chain reorganising. Those
last three are NOT measured, so gross minus gas is an upper bound on profit.

Read-only: it measures who earns today and never fills anything.

    python -m services.relay_census --network BASE --hours 24
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from services.common.keccak import event_topic, keccak256
from services.common.networks import NETWORKS
from services.common.report import Provenance, build_report, write_report
from services.common.rpc import RpcClient, RpcError, RpcUnavailable, client_for

# SpokePool contracts (Across), checked against live fills 2026-12-25.
SPOKE_POOLS = {
    "ARBITRUM": "0xe35e9842fceaca96570b734083f4a58e8f7c5f2a",
    "BASE": "0x09aea4b2242abc8bb4bb78d537a67a245a7bec64",
}
TOPIC_FILLED = event_topic(
    "FilledRelay(bytes32,bytes32,uint256,uint256,uint256,uint256,uint256,uint32,uint32,bytes32,bytes32,bytes32,"
    "bytes32,bytes32,(bytes32,bytes32,uint256,uint8))")
ETH_USD_FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419"  # Chainlink, Ethereum mainnet, 8 decimals
SELECTOR_ANSWER = "0x" + keccak256(b"latestAnswer()")[:4].hex()

# Only pairs of the same asset are priced. Anything else is counted as "other".
USDC = {"a0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "af88d065e77c8cc2239327c5edb3a432268e5831",
        "833589fcd6edb6e08f4c7c32d4f71b54bda02913", "0b2c639c533813f4aa9d7837caf62653d097ff85",
        "3c499c542cef5e3811e1192ce70d8cc03d5c3359", "078d782b760474a361dda0af3839290b0ef57ad6"}
WETH = {"c02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", "82af49447d8a07e3bd95bd0d56f35241523fbab1",
        "4200000000000000000000000000000000000006"}
SIZES = ((100, "under $100"), (1_000, "$100 to $1k"), (10_000, "$1k to $10k"), (float("inf"), "over $10k"))
RECEIPTS_PER_SIZE = 40
SERVICE = "relay-census"
STALE_AFTER_SECONDS = 7 * 86_400


@dataclass(frozen=True)
class Fill:
    tx_hash: str
    relayer: str
    origin: int
    asset: Optional[str]        # "USDC", "WETH" or None when it is not priced
    input_amount: int
    output_amount: int
    exclusive: bool             # filled by the relayer that held the exclusivity right


def decode(log: Dict[str, Any]) -> Fill:
    data = log["data"][2:]
    word = lambda i: data[i * 64:(i + 1) * 64]
    token_in, token_out = word(0)[-40:].lower(), word(1)[-40:].lower()
    asset = "USDC" if {token_in, token_out} <= USDC else "WETH" if {token_in, token_out} <= WETH else None
    relayer = "0x" + log["topics"][3][-40:].lower()
    # The last word is the fill type; the one before it is the amount really paid.
    return Fill(log["transactionHash"], relayer, int(log["topics"][1], 16), asset,
                int(word(2), 16), int(word(13), 16), "0x" + word(7)[-40:].lower() == relayer)


def usd(fill: Fill, amount: int, eth_usd: float) -> Optional[float]:
    if fill.asset == "USDC":
        return amount / 1e6
    return amount / 1e18 * eth_usd if fill.asset == "WETH" else None


def median(values: Sequence[float]) -> Optional[float]:
    v = sorted(values)
    return None if not v else (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2


def concentration(fills: Sequence[Fill]) -> Dict[str, Any]:
    by = Counter(f.relayer for f in fills)
    n = len(fills)
    return {"fills": n, "relayers": len(by),
            "topSharePct": round(100 * by.most_common(1)[0][1] / n, 1) if n else None,
            "topThreeSharePct": round(100 * sum(c for _, c in by.most_common(3)) / n, 1) if n else None,
            "exclusiveSharePct": round(100 * sum(f.exclusive for f in fills) / n, 1) if n else None}


def analyze(fills: Sequence[Fill], eth_usd: float, gas_usd: Dict[str, float]) -> Dict[str, Any]:
    """`gas_usd` maps a transaction hash to its measured gas cost."""
    fills_per_tx = Counter(f.tx_hash for f in fills)
    rows, low = [], 0.0
    for high, label in SIZES:
        group = [f for f in fills if f.asset and low <= usd(f, f.input_amount, eth_usd) < high]
        gross = [usd(f, f.input_amount - f.output_amount, eth_usd) for f in group]
        bps = [10_000 * (f.input_amount - f.output_amount) / f.input_amount for f in group if f.input_amount]
        # Transactions that fill several orders share one gas cost: split it.
        sampled = [(usd(f, f.input_amount - f.output_amount, eth_usd), gas_usd[f.tx_hash] / fills_per_tx[f.tx_hash])
                   for f in group if f.tx_hash in gas_usd]
        r = lambda x, d: None if x is None else round(x, d)
        rows.append({"size": label, **concentration(group), "medianGrossBps": r(median(bps), 2),
                     "medianGrossUsd": r(median(gross), 4), "gasSamples": len(sampled),
                     "medianGasUsd": r(median([gas for _, gas in sampled]), 4),
                     "fillsLosingAfterGasPct":
                         round(100 * sum(gas > earned for earned, gas in sampled) / len(sampled), 1) if sampled else None,
                     "totalGrossUsd": r(sum(gross), 2)})
        low = high
    return {"overall": concentration(fills), "unpricedFills": sum(f.asset is None for f in fills), "bySize": rows,
            "relayers": [{"relayer": a, "fills": n} for a, n in Counter(f.relayer for f in fills).most_common(15)]}


def read_fills(rpc: RpcClient, network: str, first: int, last: int, sleep=time.sleep) -> List[Fill]:
    span, out, start = NETWORKS[network].log_span, [], first
    while start <= last:
        end = min(last, start + span - 1)
        out += [decode(log) for log in rpc.call("eth_getLogs", [{
            "address": SPOKE_POOLS[network], "topics": [TOPIC_FILLED], "fromBlock": hex(start), "toBlock": hex(end)}])]
        start = end + 1
        sleep(0.1)
    return out


def gas_cost_eth(receipt: Dict[str, Any]) -> float:
    # OP-stack chains add an L1 data fee outside gasUsed; Arbitrum includes it.
    return (int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16) + int(receipt.get("l1Fee") or "0x0", 16)) / 1e18


def sample(fills: Sequence[Fill], eth_usd: float) -> List[str]:
    """Evenly spaced transactions of each size, so the sample spans the window."""
    out, low = [], 0.0
    for high, _ in SIZES:
        group = [f.tx_hash for f in fills if f.asset and low <= usd(f, f.input_amount, eth_usd) < high]
        step = max(1, len(group) // RECEIPTS_PER_SIZE)
        out += group[::step][:RECEIPTS_PER_SIZE]
        low = high
    return list(dict.fromkeys(out))


def collect(network: str, hours: float, rpc: Optional[RpcClient] = None, ethereum: Optional[RpcClient] = None,
            sleep=time.sleep) -> Dict[str, Any]:
    rpc, ethereum = rpc or client_for(network, timeout=20), ethereum or client_for("ETHEREUM")
    rpc.require_chain(NETWORKS[network].chain_id)
    ethereum.require_chain(1)
    eth_usd = int(ethereum.call("eth_call", [{"to": ETH_USD_FEED, "data": SELECTOR_ANSWER}, "latest"]), 16) / 1e8
    if not 10 < eth_usd < 1_000_000:
        raise RpcUnavailable("implausible ETH price")
    stamp = lambda n: int(rpc.call("eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)
    last = int(rpc.call("eth_blockNumber", []), 16) - 100
    pace = (stamp(last) - stamp(last - 10_000)) / 10_000
    first = last - int(hours * 3600 / pace)
    fills = read_fills(rpc, network, first, last, sleep)
    gas = {}
    for tx in sample(fills, eth_usd):
        gas[tx] = gas_cost_eth(rpc.call("eth_getTransactionReceipt", [tx])) * eth_usd
        sleep(0.05)
    return {"network": network, "blocks": [first, last], "fromTs": stamp(first), "toTs": stamp(last),
            "ethUsd": round(eth_usd, 2), **analyze(fills, eth_usd, gas)}


CAVEATS = [
    "Gross minus gas is an upper bound on profit: LP fees, moving inventory back, capital cost, failed fills and reorg risk are not included.",
    "Only USDC to USDC and WETH to WETH fills are priced. Others are counted, not valued.",
    "A short window describes that window only.",
]


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Read-only competition census of Across relayers")
    p.add_argument("--network", choices=sorted(SPOKE_POOLS), default="BASE")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    service = f"{SERVICE}-{a.network.lower()}"
    title = f"Across relayer competition ({a.network})"
    try:
        data = collect(a.network, a.hours)
    except (RpcUnavailable, RpcError) as e:
        write_report(build_report(service, title, Provenance.CHAIN_OBSERVED, STALE_AFTER_SECONDS,
                                  {"reason": "source refused or unreachable"}, status="source-unavailable"),
                     a.out_dir, "last-attempt.json")
        print(f"SOURCE_UNAVAILABLE: {type(e).__name__}", file=sys.stderr)
        return 2
    o = data["overall"]
    path = write_report(build_report(service, title, Provenance.CHAIN_OBSERVED, STALE_AFTER_SECONDS, data, caveats=CAVEATS,
                                     summary={"fills": o["fills"], "relayers": o["relayers"], "topSharePct": o["topSharePct"],
                                              "topThreeSharePct": o["topThreeSharePct"]}), a.out_dir)
    print(f"{o} -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
