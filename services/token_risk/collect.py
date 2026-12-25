"""Reads token evidence from an Ethereum node and writes the scanner report.

The sell test uses eth_simulateV1: the node buys and sells the token in its own
memory with a made-up balance on an unused address. Nothing is signed or sent.
"""

from __future__ import annotations

import argparse
import os
import re
from typing import Any, Dict, List, Optional

from services.common.keccak import event_topic, keccak256
from services.common.report import Provenance, build_report, write_report
from services.common.rpc import ARCHIVE_ETHEREUM_RPC, RpcClient, RpcError, RpcUnavailable
from services.token_risk.checks import BPS, HIGH_RISK, WEI, Evidence, assess

SERVICE = "token-risk-ethereum"
ROUTER = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"   # Uniswap V2 Router02
FACTORY = "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
DEAD = "0x000000000000000000000000000000000000dead"
ZERO = "0x" + "0" * 40
TRADER = "0x7b1f0c5e2a94d83c6e01b7f5a2d98c4e3f60a1d7"   # arbitrary; must hold no code
IMPLEMENTATION_SLOTS = (
    "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc",  # EIP-1967 implementation
    "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50",  # EIP-1967 beacon
    "0x7050c9e0f4ca769c69bd3a8ef740bc37934f8e2c036e5a723fd8ee048ed3f8c3",  # older ZeppelinOS proxies (USDC)
)
BLOCKS_30_DAYS = 216_000
TOPIC_TRANSFER = event_topic("Transfer(address,address,uint256)")
RECENT_BLOCKS = 9_000        # about 30 hours; public nodes refuse older logs
MAX_HOLDERS = 20
ADDRESS = re.compile(r"^0x[0-9a-f]{40}$")

# Function names commonly used for privileged actions. Finding one is a hint
# about what an active owner can do; absence proves nothing.
POWER_SIGNATURES = {
    "mint": ["mint(address,uint256)", "mint(uint256)", "issue(uint256)"],
    "pause": ["pause()", "setPaused(bool)"],
    "block addresses": ["blacklist(address)", "addBlackList(address)", "setBlacklist(address,bool)",
                        "blacklistAddress(address,bool)", "addBots(address[])", "setBots(address[])",
                        "setBot(address,bool)", "blockBots(address[])"],
    "change fees": ["setFee(uint256)", "setFees(uint256,uint256)", "setTaxFeePercent(uint256)",
                    "updateBuyFees(uint256,uint256,uint256)", "updateSellFees(uint256,uint256,uint256)",
                    "setTax(uint256)", "setTaxes(uint256,uint256)", "updateFees(uint256,uint256)"],
    "limit trading": ["setMaxTxAmount(uint256)", "setMaxTxPercent(uint256)", "setMaxWalletSize(uint256)",
                      "setTradingEnabled(bool)", "setTrading(bool)", "updateMaxTxnAmount(uint256)"],
}


def _sel(signature: str) -> str:
    return keccak256(signature.encode())[:4].hex()


POWER_SELECTORS = {_sel(sig): power for power, sigs in POWER_SIGNATURES.items() for sig in sigs}


def _w(value: Any) -> str:
    return f"{int(value, 16) if isinstance(value, str) else value:064x}"


def _data(signature: str, *words: Any) -> str:
    return "0x" + _sel(signature) + "".join(_w(w) for w in words)


def _uint(raw: Any, index: int = 0) -> Optional[int]:
    if not isinstance(raw, str) or len(raw) < 2 + 64 * (index + 1):
        return None
    return int(raw[2 + index * 64:66 + index * 64], 16)


def _address(raw: Any) -> Optional[str]:
    value = _uint(raw)
    return None if value is None or value >= 2 ** 160 else f"0x{value:040x}"


def recognised_powers(code: str) -> List[str]:
    """Privileged functions whose selector appears as a PUSH4 in the bytecode."""
    body = code[2:]
    return sorted({power for selector, power in POWER_SELECTORS.items() if "63" + selector in body})


def has_delegatecall(code: str) -> bool:
    """Walks the opcodes, so 0xf4 inside PUSH data is not counted."""
    body, i = bytes.fromhex(code[2:]), 0
    while i < len(body):
        if body[i] == 0xF4:
            return True
        i += body[i] - 0x5E if 0x60 <= body[i] <= 0x7F else 1
    return False


def _amounts_out(amount: int, path: List[str]) -> str:
    return _data("getAmountsOut(uint256,address[])", amount, 0x40, 2, *path)


def _sell_data(token: str, seller: str, amount: int) -> str:
    return _data("swapExactTokensForTokensSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)",
                 amount, 0, 0xA0, seller, 2 ** 40, 2, token, WETH)


def simulate_round_trip(rpc: RpcClient, token: str, block: str, weth_reserve: int) -> Dict[str, Any]:
    """Buys a small amount, then sells all of it in a later simulated block.
    Returns buy_ok, sell_ok and taxes; values stay None when unknown."""
    result: Dict[str, Any] = dict(buy_ok=None, sell_ok=None, buy_tax_bps=None, sell_tax_bps=None)
    spend = min(WEI // 20, weth_reserve // 200)
    if spend == 0:
        return result
    far = 2 ** 40
    buy = [
        {"from": TRADER, "to": ROUTER, "data": _amounts_out(spend, [WETH, token])},
        {"from": TRADER, "to": ROUTER, "value": hex(spend), "data": _data(
            "swapExactETHForTokensSupportingFeeOnTransferTokens(uint256,address[],address,uint256)",
            0, 0x80, TRADER, far, 2, WETH, token)},
        {"from": TRADER, "to": token, "data": _data("balanceOf(address)", TRADER)},
    ]
    funded = {"stateOverrides": {TRADER: {"balance": hex(100 * WEI)}}, "calls": buy}

    def run(blocks: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        reply = rpc.call("eth_simulateV1", [{"blockStateCalls": blocks}, block])
        if not isinstance(reply, list) or len(reply) < len(blocks):
            raise RpcUnavailable("incomplete simulation")
        # Skipped block numbers are returned as empty blocks; keep ours.
        return [b["calls"] for b in reply if b.get("calls")]

    first = run([funded])[0]
    if first[1]["status"] != "0x1":
        result["buy_ok"] = False
        return result
    result["buy_ok"] = True
    expected, received = _uint(first[0]["returnData"], 3), _uint(first[2]["returnData"])
    if not expected or not received:
        # Bought but holds nothing: the whole purchase was taken.
        if expected and received == 0:
            result["buy_tax_bps"] = BPS
        return result
    result["buy_tax_bps"] = max(0, (expected - received) * BPS // expected)

    sell = {"calls": [
        {"from": TRADER, "to": token, "data": _data("approve(address,uint256)", ROUTER, 2 ** 256 - 1)},
        {"from": TRADER, "to": ROUTER, "data": _amounts_out(received, [token, WETH])},
        {"from": TRADER, "to": ROUTER, "data": _sell_data(token, TRADER, received)},
        {"from": TRADER, "to": WETH, "data": _data("balanceOf(address)", TRADER)},
    ]}
    height = int(block, 16)
    # A few blocks later, so a same-block or next-block cooldown is not mistaken for a trap.
    sell["blockOverrides"] = {"number": hex(height + 10)}
    second = run([funded, sell])[-1]
    if second[2]["status"] != "0x1":
        result["sell_ok"] = False
        return result
    result["sell_ok"] = True
    quoted, got = _uint(second[1]["returnData"], 3), _uint(second[3]["returnData"])
    if quoted and got is not None:
        result["sell_tax_bps"] = max(0, (quoted - got) * BPS // quoted)
    return result


def simulate_holder_sales(rpc: RpcClient, token: str, pair: str, block: str) -> Dict[str, int]:
    """Simulates recent real buyers selling a small amount through the router.
    A plain transfer to the pair is not enough: some tokens only block transferFrom."""
    height = int(block, 16)
    logs = rpc.call("eth_getLogs", [{
        "address": token, "fromBlock": hex(height - RECENT_BLOCKS), "toBlock": block,
        "topics": [TOPIC_TRANSFER, "0x" + _w(pair)]}])
    skip = {ROUTER, pair, token, ZERO, DEAD}
    buyers: List[str] = []
    for log in reversed(logs):
        if len(log["topics"]) != 3:
            continue
        buyer = "0x" + log["topics"][2][-40:].lower()
        if buyer not in skip and buyer not in buyers:
            buyers.append(buyer)
    buyers = buyers[:3 * MAX_HOLDERS]
    if not buyers:
        return {"holders_tested": 0, "holders_blocked": 0}
    replies = rpc.batch([("eth_call", [{"to": token, "data": _data("balanceOf(address)", x)}, block]) for x in [pair] + buyers]
                        + [("eth_getCode", [x, block]) for x in buyers])
    balances, codes = [_uint(r) for r in replies[:len(buyers) + 1]], replies[len(buyers) + 1:]
    cap = (balances[0] or 0) // 200   # small, so normal per-trade limits do not trigger
    dust = max(1, (balances[0] or 0) // 100_000)   # tiny sales fail for ordinary rounding reasons
    # Contracts (bots, vaults) have their own rules; EIP-7702 wallets are still wallets.
    wallets = [(x, min(b, cap)) for x, b, code in zip(buyers, balances[1:], codes)
               if cap and b >= dust and isinstance(code, str) and (code == "0x" or code.startswith("0xef0100"))][:MAX_HOLDERS]
    if not wallets:
        return {"holders_tested": 0, "holders_blocked": 0}
    # One seller per block: some tokens allow only a few sells in a block, and
    # putting every sale in one block made such tokens look like traps.
    blocks = [{"calls": [
        {"from": x, "to": token, "data": _data("approve(address,uint256)", ROUTER, 2 ** 256 - 1)},
        {"from": x, "to": ROUTER, "data": _sell_data(token, x, amount)}]} for x, amount in wallets]
    results = rpc.call("eth_simulateV1", [{"blockStateCalls": blocks}, block])
    if not isinstance(results, list) or len(results) != len(blocks):
        raise RpcUnavailable("incomplete simulation")
    return {"holders_tested": len(wallets), "holders_blocked": sum(r["calls"][1]["status"] != "0x1" for r in results)}


def existed_at(archive: Optional[RpcClient], token: str, block: str) -> Optional[bool]:
    """None when there is no archive node or it does not answer."""
    if archive is None:
        return None
    try:
        code = archive.call("eth_getCode", [token, block])
    except (RpcError, RpcUnavailable):
        return None
    return code != "0x" if isinstance(code, str) else None


def collect(rpc: RpcClient, token: str, block: Optional[str] = None,
            archive: Optional[RpcClient] = None) -> Evidence:
    token = token.lower()
    if not ADDRESS.match(token) or token == WETH:
        raise ValueError("token must be a contract address other than WETH")
    block = block or hex(int(rpc.call("eth_blockNumber", []), 16) - 2)
    old = hex(int(block, 16) - BLOCKS_30_DAYS)

    def call(to: str, data: str):
        return "eth_call", [{"to": to, "data": data}, block]

    code, *slots_raw, owner_raw, pair_raw = rpc.batch([
        ("eth_getCode", [token, block]),
        *[("eth_getStorageAt", [token, slot, block]) for slot in IMPLEMENTATION_SLOTS],
        call(token, _data("owner()")), call(FACTORY, _data("getPair(address,address)", token, WETH)),
    ])
    if not isinstance(code, str) or code == "0x":
        raise ValueError("no contract at this address")

    facts: Dict[str, Any] = {}
    facts["existed_30_days_ago"] = existed_at(archive, token, old)
    slots = [_uint(s) for s in slots_raw]
    if any(slots):
        facts["upgradeable"] = True
    elif None not in slots and not has_delegatecall(code):
        facts["upgradeable"] = False
    # Otherwise unknown: the code can run logic from another contract, but it
    # does not use a proxy slot this scanner recognises.

    logic = code
    target = slots[0] or slots[2]
    if target:
        implementation = rpc.call("eth_getCode", [f"0x{target:040x}", block])
        logic = implementation if isinstance(implementation, str) else code
    owner = _address(owner_raw)
    if owner is not None:
        facts["owner_active"] = owner not in (ZERO, DEAD)
    elif "63" + _sel("owner()") not in logic[2:] and "63" + _sel("grantRole(bytes32,address)") not in logic[2:]:
        facts["owner_active"] = False
    facts["owner_powers"] = recognised_powers(logic)

    pair = _address(pair_raw)
    if pair and pair != ZERO:
        reserve_raw, supply_raw, zero_raw, dead_raw = rpc.batch([
            call(WETH, _data("balanceOf(address)", pair)), call(pair, _data("totalSupply()")),
            call(pair, _data("balanceOf(address)", ZERO)), call(pair, _data("balanceOf(address)", DEAD))])
        facts["weth_reserve"] = _uint(reserve_raw)
        supply, zero, dead = _uint(supply_raw), _uint(zero_raw), _uint(dead_raw)
        if supply and zero is not None and dead is not None:
            facts["burned_lp_bps"] = (zero + dead) * BPS // supply
        if facts["weth_reserve"]:
            try:
                facts.update(simulate_round_trip(rpc, token, block, facts["weth_reserve"]))
            except (RpcError, RpcUnavailable):
                pass  # stays unknown, which raises the level
            try:
                facts.update(simulate_holder_sales(rpc, token, pair, block))
            except (RpcError, RpcUnavailable):
                pass
    return Evidence(**facts)


CAVEATS = [
    "NO_FLAGS_FOUND means these checks found nothing. It does not mean the token is safe.",
    "Only the Uniswap V2 WETH pair is read. A token that trades elsewhere shows unknown or low liquidity here.",
    "Sell tests are small simulated trades at one moment: a fresh address, and up to 20 wallets that bought in "
    "about the last 30 hours. An owner can change the rules later, and larger sales are not tested.",
    "Locked LP is not recognised and shows as not burned.",
    "Owner powers are matched by common function names, so custom names are missed.",
    "Holder concentration has no data source yet, so it is always unknown.",
]


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Token risk scanner for Ethereum (read-only)")
    p.add_argument("tokens", nargs="+", help="Token contract addresses (at most 20)")
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    if len(a.tokens) > 20:
        p.error("at most 20 tokens per run")
    rpc, archive, rows = RpcClient(), RpcClient(ARCHIVE_ETHEREUM_RPC, retries=1), []
    try:
        rpc.require_chain(1)
        block = hex(int(rpc.call("eth_blockNumber", []), 16) - 2)
        for token in a.tokens:
            try:
                rows.append({"token": token.lower(), **assess(collect(rpc, token, block, archive))})
            except ValueError as e:
                rows.append({"token": token.lower(), "level": None, "error": str(e), "checks": []})
    except (RpcUnavailable, RpcError) as e:
        print(f"SOURCE_UNAVAILABLE: {type(e).__name__}")
        return 2
    summary = {"tokens": len(rows), "highRisk": sum(r["level"] == HIGH_RISK for r in rows)}
    payload = {"chainId": 1, "blockNumber": int(block, 16), "source": rpc.host, "tokens": rows}
    path = write_report(build_report(SERVICE, "Token risk scanner: Ethereum", Provenance.CHAIN_OBSERVED, 3600,
                                     payload, summary=summary, caveats=CAVEATS), a.out_dir)
    for r in rows:
        print(r["token"], r["level"] or r["error"])
        for c in r["checks"]:
            print(f"   {c['id']:<13}{c['status']:<8}{c['reason']}")
    print(f"-> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
