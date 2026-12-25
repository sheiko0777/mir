"""Network and deployment constants for read-only services. No credentials.

Chain IDs and addresses here are inputs to verify, not facts to trust: every
service must check the chain ID against the RPC it talks to before use.
"""

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class Network:
    name: str
    chain_id: int
    native_asset: str
    explorer_api_url: Optional[str] = None
    rpc_url: Optional[str] = None       # free public endpoint, checked 2026-12-25
    log_span: int = 10_000              # widest eth_getLogs range that endpoint accepts
    pause: float = 0.0                  # seconds between requests in long scans

    @property
    def rpc_variable(self) -> str:
        """Environment variable that replaces rpc_url for this network only."""
        return f"MIR_SERVICES_RPC_URL_{self.chain_id}"


NETWORKS: Dict[str, Network] = {
    "ETHEREUM": Network("Ethereum", 1, "ETH", rpc_url="https://ethereum-rpc.publicnode.com", log_span=500),
    "ARBITRUM": Network("Arbitrum One", 42161, "ETH", rpc_url="https://arb1.arbitrum.io/rpc"),
    "BASE": Network("Base", 8453, "ETH", rpc_url="https://base-rpc.publicnode.com", log_span=2_000),
    "ARC": Network("Arc Mainnet", 5042, "USDC", "https://explorer.arc.io/api/v2",
                   rpc_url="https://rpc.mainnet.arc.io", pause=0.25),
    "ROBINHOOD": Network("Robinhood Chain", 4663, "ETH", "https://robinhoodchain.blockscout.com/api/v2",
                         rpc_url="https://rpc.mainnet.chain.robinhood.com", log_span=5_000_000, pause=0.25),
}

# Uniswap Liquidity Launchpad buyback-and-burn deployments (from the mir-bot
# research handoff, 2026-11-11). `first_block` is a block at or before deployment:
# found by bisecting eth_getCode on Arc; Robinhood's node has no old state, so 0.
LAUNCHPAD: Dict[str, Dict[str, Any]] = {
    "ARC": {
        "recipient": "0x5cEe9852d136833aE26c9E36a96fC02Cdfc9C40C",
        "fee_splitter": "0xE8113a9a9CddD6d13fe8A3E32eAA687e108C4616",
        "first_block": 21_006_933,
    },
    "ROBINHOOD": {
        "recipient": "0xa1ba4CC12654D2b188e3ba77dc86c75cA47f1A4e",
        "fee_splitter": "0xeFF166AAf189323c58dc27eD1206EB2C37FaACDf",
        "first_block": 0,
    },
}
