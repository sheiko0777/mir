"""Tests for the read-only RPC client. No network."""

import io
import json
import time
import unittest
import unittest.mock
import urllib.error

from services.common.rpc import BATCH_PAUSE_SECONDS, RpcClient, RpcError, RpcUnavailable, client_for


class FakeNode:
    def __init__(self, handler):
        self.handler, self.payloads = handler, []

    def __call__(self, request, timeout=None):
        payload = json.loads(request.data)
        self.payloads.append(payload)
        return io.BytesIO(json.dumps(self.handler(payload)).encode())


def client(handler, **kw):
    node = FakeNode(handler)
    return RpcClient("https://node.example/v2/SECRETKEY", opener=node, sleep=lambda _s: None, **kw), node


def answer(entry):
    return {"jsonrpc": "2.0", "id": entry["id"], "result": entry["method"]}


class TestRpcClient(unittest.TestCase):
    def test_only_read_methods_are_sent(self):
        rpc, node = client(answer)
        for method in ("eth_sendRawTransaction", "eth_sendTransaction", "personal_sign", "eth_sign"):
            with self.assertRaises(ValueError):
                rpc.call(method, [])
            with self.assertRaises(ValueError):
                rpc.batch([("eth_call", []), (method, [])])
        self.assertEqual(node.payloads, [])

    def test_https_is_required(self):
        with self.assertRaises(ValueError):
            RpcClient("http://node.example")

    def test_batch_keeps_order_and_separates_errors(self):
        def handler(payload):
            rows = [answer(e) for e in payload]
            rows[1] = {"id": 1, "error": {"code": 3, "message": "execution reverted"}}
            return rows[::-1]
        rpc, _ = client(handler)
        a, b, c = rpc.batch([("eth_call", []), ("eth_call", []), ("eth_getCode", [])])
        self.assertEqual((a, c), ("eth_call", "eth_getCode"))
        self.assertIsInstance(b, RpcError)
        self.assertTrue(b.reverted)

    def test_refused_or_partial_batch_falls_back_to_single_requests(self):
        def handler(payload):
            return [answer(payload[0])] if isinstance(payload, list) else answer(payload)
        rpc, node = client(handler)
        calls = [("eth_call", []), ("eth_getCode", [])]
        self.assertEqual(rpc.batch(calls), ["eth_call", "eth_getCode"])
        rpc.batch(calls)
        self.assertEqual(sum(isinstance(p, list) for p in node.payloads), 1)  # not tried again

    def test_batches_are_tried_again_after_a_pause(self):
        busy = [True]

        def handler(payload):
            if isinstance(payload, list):
                return {"error": "busy"} if busy[0] else [answer(e) for e in payload]
            return answer(payload)
        rpc, node = client(handler)
        calls = [("eth_call", [])] * 5
        self.assertEqual(len(rpc.batch(calls)), 5)
        busy[0] = False
        node.payloads.clear()
        with unittest.mock.patch("services.common.rpc.time.monotonic", return_value=time.monotonic() + BATCH_PAUSE_SECONDS + 1):
            self.assertEqual(len(rpc.batch(calls)), 5)
        self.assertEqual(len(node.payloads), 1)

    def test_rate_limit_inside_a_reply_is_retried(self):
        replies = [{"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "rate limit exceeded"}}]
        rpc, node = client(lambda p: replies.pop() if replies else answer(p))
        rpc.call("eth_call", [])
        self.assertEqual(len(node.payloads), 2)

    def test_each_network_has_its_own_override(self):
        with unittest.mock.patch.dict("os.environ", {"MIR_SERVICES_RPC_URL": "https://eth.example",
                                                     "MIR_SERVICES_RPC_URL_8453": "https://base.example"}):
            hosts = {n: client_for(n).host for n in ("ETHEREUM", "BASE", "ARBITRUM")}
        self.assertEqual(hosts, {"ETHEREUM": "eth.example", "BASE": "base.example", "ARBITRUM": "arb1.arbitrum.io"})

    def test_refusals_carry_the_http_status(self):
        def refuse(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)
        with self.assertRaises(RpcUnavailable) as caught:
            RpcClient("https://node.example", opener=refuse).call("eth_getLogs", [])
        self.assertEqual(caught.exception.code, 400)

    def test_scan_batches_fail_instead_of_becoming_single_requests(self):
        rpc, node = client(lambda p: {"error": "no"})
        with self.assertRaises(RpcUnavailable):
            rpc.batch([("eth_call", [])] * 3, fallback=False)
        self.assertTrue(all(isinstance(p, list) for p in node.payloads))

    def test_transport_errors_never_reveal_the_endpoint(self):
        def boom(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
        rpc = RpcClient("https://node.example/v2/SECRETKEY", opener=boom, sleep=lambda _s: None)
        with self.assertRaises(RpcUnavailable) as caught:
            rpc.call("eth_chainId", [])
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertEqual(rpc.requests, 1)  # a refusal is not retried

    def test_wrong_chain(self):
        rpc, _ = client(lambda p: {"id": 1, "result": "0x2105"})
        with self.assertRaises(RpcUnavailable):
            rpc.require_chain(1)
        rpc.require_chain(8453)


if __name__ == "__main__":
    unittest.main()
