"""Reads Aave V3 account health for many owners at one recent block. Read-only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from services.common.keccak import event_topic, keccak256
from services.common.rpc import RpcClient, RpcUnavailable

SELECTOR = "0x" + keccak256(b"getUserAccountData(address)")[:4].hex()
TOPIC_LIQUIDATION = event_topic("LiquidationCall(address,address,address,uint256,uint256,address,bool)")
BATCH = 50


@dataclass(frozen=True)
class Market:
    key: str             # stored in the database: do not rename
    network: str         # key of services.common.networks.NETWORKS
    chain: str           # name shown to users
    pool: str
    explorer: str
    settled_blocks: int  # nodes behind one address can differ by a few blocks
    log_blocks: int      # about 23 hours; public nodes refuse much older logs
    log_span: int

    @property
    def protocol(self) -> str:
        return f"Aave V3 {self.chain}"


# Pools match aave-dao/aave-address-book (checked 2026-12-25).
MARKETS = {m.key: m for m in (
    Market("ethereum", "ETHEREUM", "Ethereum", "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2",
           "https://etherscan.io/tx/", 5, 7_000, 500),
    Market("arbitrum", "ARBITRUM", "Arbitrum", "0x794a61358d6845594f94dc1db02a252b5b4814ad",
           "https://arbiscan.io/tx/", 60, 330_000, 9_000),
    Market("base", "BASE", "Base", "0xa238dd80c259a72e81d7e4664a9801593f98d1c5",
           "https://basescan.org/tx/", 10, 41_000, 9_000),
)}
POOL = MARKETS["ethereum"].pool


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


def read_accounts(rpc: RpcClient, owners: Sequence[str], pool: str = POOL) -> Snapshot:
    """Raises RpcUnavailable when the chain cannot be read at all."""
    head = rpc.call("eth_getBlockByNumber", ["latest", False])
    try:
        block, number, observed_at = head["number"], int(head["number"], 16), int(head["timestamp"], 16)
    except (TypeError, KeyError, ValueError):
        raise RpcUnavailable("malformed block") from None
    out: Dict[str, Reading] = {}
    for i in range(0, len(owners), BATCH):
        part = owners[i:i + BATCH]
        replies = rpc.batch([("eth_call", [{"to": pool, "data": SELECTOR + "0" * 24 + o[2:]}, block]) for o in part])
        for owner, raw in zip(part, replies):
            if isinstance(raw, str) and len(raw) == 2 + 6 * 64:
                words = [int(raw[2 + k * 64:66 + k * 64], 16) for k in range(6)]
                out[owner] = Reading(words[5], words[1] > 0, observed_at)
            else:
                out[owner] = Reading(None, True, observed_at)
    return Snapshot(number, observed_at, out)


def read_liquidations(rpc: RpcClient, first_block: int, last_block: int, pool: str = POOL) -> List[Liquidation]:
    """Every liquidation in the pool between two blocks, oldest first: one request for all users."""
    logs = rpc.call("eth_getLogs", [{"address": pool, "topics": [TOPIC_LIQUIDATION],
                                     "fromBlock": hex(first_block), "toBlock": hex(last_block)}])
    try:
        ordered = sorted(logs, key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
        return [Liquidation("0x" + l["topics"][3][-40:].lower(), l["transactionHash"]) for l in ordered]
    except (TypeError, KeyError, IndexError, ValueError):
        raise RpcUnavailable("malformed logs") from None
