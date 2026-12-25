"""Reads Aave V3 account health for many owners at one recent block. Read-only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from services.common.keccak import event_topic, keccak256
from services.common.rpc import RpcClient, RpcUnavailable

CHAIN_ID = 1
POOL = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"  # Aave V3 Pool, Ethereum mainnet
PROTOCOL = "Aave V3 Ethereum"
SELECTOR = "0x" + keccak256(b"getUserAccountData(address)")[:4].hex()
TOPIC_LIQUIDATION = event_topic("LiquidationCall(address,address,address,uint256,uint256,address,bool)")
BATCH = 50


@dataclass(frozen=True)
class Reading:
    health_factor: Optional[int]    # 1e18 scale; None when this account could not be read
    has_debt: bool
    observed_at: int                # block time, unix seconds


@dataclass(frozen=True)
class Snapshot:
    block: int
    observed_at: int
    accounts: Dict[str, Reading]


@dataclass(frozen=True)
class Liquidation:
    owner: str
    tx_hash: str


def read_accounts(rpc: RpcClient, owners: Sequence[str]) -> Snapshot:
    """Raises RpcUnavailable when the chain cannot be read at all."""
    head = rpc.call("eth_getBlockByNumber", ["latest", False])
    try:
        block, number, observed_at = head["number"], int(head["number"], 16), int(head["timestamp"], 16)
    except (TypeError, KeyError, ValueError):
        raise RpcUnavailable("malformed block") from None
    out: Dict[str, Reading] = {}
    for i in range(0, len(owners), BATCH):
        part = owners[i:i + BATCH]
        replies = rpc.batch([("eth_call", [{"to": POOL, "data": SELECTOR + "0" * 24 + o[2:]}, block]) for o in part])
        for owner, raw in zip(part, replies):
            if isinstance(raw, str) and len(raw) == 2 + 6 * 64:
                words = [int(raw[2 + k * 64:66 + k * 64], 16) for k in range(6)]
                out[owner] = Reading(words[5], words[1] > 0, observed_at)
            else:
                out[owner] = Reading(None, True, observed_at)
    return Snapshot(number, observed_at, out)


def read_liquidations(rpc: RpcClient, first_block: int, last_block: int) -> List[Liquidation]:
    """Every liquidation in the pool between two blocks, oldest first: one request for all users."""
    logs = rpc.call("eth_getLogs", [{"address": POOL, "topics": [TOPIC_LIQUIDATION],
                                     "fromBlock": hex(first_block), "toBlock": hex(last_block)}])
    try:
        ordered = sorted(logs, key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
        return [Liquidation("0x" + l["topics"][3][-40:].lower(), l["transactionHash"]) for l in ordered]
    except (TypeError, KeyError, IndexError, ValueError):
        raise RpcUnavailable("malformed logs") from None
