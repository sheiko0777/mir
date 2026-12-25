"""Small read-only JSON-RPC client shared by services. Standard library only.

Only the methods in READ_METHODS can be sent, so no caller can sign, broadcast
or mutate anything. eth_simulateV1 runs in the node's memory and changes no state.
Errors never include the endpoint, because an RPC URL may embed a key.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from services.common.networks import NETWORKS

# Both are free public endpoints with rate limits; set MIR_SERVICES_RPC_URL to
# use your own for everything.
DEFAULT_ETHEREUM_RPC = "https://ethereum-rpc.publicnode.com"   # recent state and logs
ARCHIVE_ETHEREUM_RPC = "https://rpc.mevblocker.io"             # historical state
ENV_VAR = "MIR_SERVICES_RPC_URL"
READ_METHODS = frozenset({
    "eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs",
    "eth_getCode", "eth_getStorageAt", "eth_simulateV1", "eth_getTransactionReceipt",
})
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
BATCH_PAUSE_SECONDS = 600
RATE_LIMITED = -32005  # some nodes report a rate limit as a JSON-RPC error with HTTP 200


class RpcUnavailable(Exception):
    """Transport failure, refusal, rate limit or malformed response.
    `code` is the HTTP status when there was one."""

    def __init__(self, reason: str = "unavailable", code: Optional[int] = None):
        super().__init__(reason)
        self.code = code


class RpcError(Exception):
    """The node answered with a JSON-RPC error (for example, a revert)."""

    def __init__(self, code: Any, message: str):
        super().__init__(f"{code}: {message[:200]}")
        self.code = code
        self.reverted = code == 3 or "revert" in message.lower()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class RpcClient:
    def __init__(self, url: Optional[str] = None, timeout: int = 12, retries: int = 3,
                 opener=None, sleep=time.sleep, env: str = ENV_VAR):
        url = os.environ.get(env) or url or DEFAULT_ETHEREUM_RPC
        if urlsplit(url).scheme != "https":
            raise ValueError("RPC URL must use https")
        self._url = url
        self.host = urlsplit(url).hostname
        self._timeout = timeout
        self._retries = retries
        self._open = opener or urllib.request.build_opener(_NoRedirect).open
        self._sleep = sleep
        self.requests = 0
        self._no_batch_until = 0.0  # monotonic; set after the endpoint refuses or stalls on a batch

    def _post(self, payload: Any, retries: Optional[int] = None) -> Any:
        body = json.dumps(payload).encode()
        reason, code = "unknown", None
        for attempt in range((self._retries if retries is None else retries) + 1):
            if attempt:
                self._sleep(0.5 * 2 ** attempt)
            request = urllib.request.Request(self._url, data=body, headers={
                "Content-Type": "application/json", "User-Agent": "mir-services/0.1"})
            self.requests += 1
            try:
                with self._open(request, timeout=self._timeout) as response:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise RpcUnavailable("response too large")
                reply = json.loads(raw)
                if not self._rate_limited(reply):
                    return reply
                reason, code = "rate limited", 429
            except urllib.error.HTTPError as e:
                reason, code = f"HTTP {e.code}", e.code
                if e.code != 429 and e.code < 500:
                    break
            except ValueError:
                reason, code = "non-JSON response", None
                break
            except OSError as e:
                reason, code = type(e).__name__, None
        raise RpcUnavailable(reason, code)  # the endpoint is deliberately not included

    @staticmethod
    def _rate_limited(reply: Any) -> bool:
        error = reply.get("error") if isinstance(reply, dict) else None
        return isinstance(error, dict) and error.get("code") == RATE_LIMITED

    @staticmethod
    def _result(entry: Any) -> Any:
        if not isinstance(entry, dict):
            raise RpcUnavailable("malformed response")
        if entry.get("error"):
            error = entry["error"] if isinstance(entry["error"], dict) else {}
            raise RpcError(error.get("code"), str(error.get("message", "")))
        if "result" not in entry:
            raise RpcUnavailable("malformed response")
        return entry["result"]

    def call(self, method: str, params: Sequence[Any]) -> Any:
        if method not in READ_METHODS:
            raise ValueError(f"{method} is not a permitted read method")
        return self._result(self._post({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}))

    def batch(self, calls: Sequence[Tuple[str, Sequence[Any]]], fallback: bool = True) -> List[Any]:
        """Each item of the result is a value or an RpcError. Public endpoints
        often stall on batches, so one failure switches to single requests
        for a while; a long-running service then tries batches again.
        Large scans pass fallback=False: the batch is retried, then fails."""
        for method, _ in calls:
            if method not in READ_METHODS:
                raise ValueError(f"{method} is not a permitted read method")
        if not calls:
            return []
        if not fallback:
            return self._send_batch(calls, self._retries)
        if time.monotonic() < self._no_batch_until:
            return [self._value_or_error(m, p) for m, p in calls]
        try:
            return self._send_batch(calls, 0)
        except RpcUnavailable:
            self._no_batch_until = time.monotonic() + BATCH_PAUSE_SECONDS
            return [self._value_or_error(m, p) for m, p in calls]

    def _value_or_error(self, method: str, params: Sequence[Any]) -> Any:
        try:
            return self.call(method, params)
        except RpcError as e:
            return e

    def _send_batch(self, calls: Sequence[Tuple[str, Sequence[Any]]], retries: int) -> List[Any]:
        reply = self._post([{"jsonrpc": "2.0", "id": i, "method": m, "params": list(p)}
                            for i, (m, p) in enumerate(calls)], retries=retries)
        if not isinstance(reply, list):
            raise RpcUnavailable("batch refused")
        by_id = {e.get("id"): e for e in reply if isinstance(e, dict)}
        if set(by_id) != set(range(len(calls))):
            raise RpcUnavailable("incomplete batch response")
        out: List[Any] = []
        for i in range(len(calls)):
            try:
                out.append(self._result(by_id[i]))
            except RpcError as e:
                out.append(e)
        return out

    def require_chain(self, chain_id: int) -> None:
        if int(self.call("eth_chainId", []), 16) != chain_id:
            raise RpcUnavailable("unexpected chain id")


def client_for(network: str, **options: Any) -> RpcClient:
    """A client for one of NETWORKS. MIR_SERVICES_RPC_URL replaces the Ethereum
    endpoint only; other networks use MIR_SERVICES_RPC_URL_<chain id>. Callers
    must still use require_chain before trusting an answer."""
    net = NETWORKS[network]
    if not net.rpc_url:
        raise ValueError(f"no endpoint for {network}")
    return RpcClient(net.rpc_url, env=ENV_VAR if net.chain_id == 1 else net.rpc_variable, **options)
