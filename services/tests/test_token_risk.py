"""Tests for the token scanner. A fake node answers; no network."""

import unittest
from dataclasses import replace

from services.common.rpc import RpcError
from services.token_risk import checks as c
from services.token_risk import collect as col
from services.token_risk.validate import label

CLEAN = c.Evidence(buy_ok=True, sell_ok=True, buy_tax_bps=30, sell_tax_bps=30, holders_tested=20, holders_blocked=0, weth_reserve=50 * c.WEI,
                   burned_lp_bps=10_000, owner_active=False, owner_powers=[], upgradeable=False,
                   existed_30_days_ago=True, top_holder_bps=500)


def level(**kw):
    return c.assess(replace(CLEAN, **kw))["level"]


class TestLevels(unittest.TestCase):
    def test_only_a_fully_known_clean_token_has_no_flags(self):
        self.assertEqual(level(), c.NO_FLAGS_FOUND)
        for name in CLEAN.__dataclass_fields__:
            if name == "buy_ok":
                continue
            with self.subTest(unknown=name):
                self.assertNotEqual(level(**{name: None}), c.NO_FLAGS_FOUND)

    def test_empty_evidence_is_elevated(self):
        result = c.assess(c.Evidence())
        self.assertEqual(result["level"], c.ELEVATED)
        self.assertEqual({x["status"] for x in result["checks"]}, {c.UNKNOWN})

    def test_critical_failures(self):
        self.assertEqual(level(sell_ok=False), c.HIGH_RISK)
        self.assertEqual(level(sell_tax_bps=5_000), c.HIGH_RISK)
        self.assertEqual(level(buy_tax_bps=c.BPS, sell_ok=None, sell_tax_bps=None), c.HIGH_RISK)

    def test_blocked_real_buyers_are_critical_even_if_a_fresh_wallet_can_sell(self):
        self.assertEqual(level(holders_tested=8, holders_blocked=2), c.HIGH_RISK)
        self.assertEqual(level(holders_tested=9, holders_blocked=2), c.NO_FLAGS_FOUND)
        self.assertEqual(level(holders_tested=3, holders_blocked=3), c.INCOMPLETE)

    def test_other_failures_are_elevated(self):
        for kw in (dict(sell_tax_bps=1_001), dict(weth_reserve=c.WEI), dict(burned_lp_bps=9_000),
                   dict(owner_active=True, owner_powers=["mint"]), dict(upgradeable=True),
                   dict(existed_30_days_ago=False), dict(top_holder_bps=5_000), dict(sell_ok=None)):
            with self.subTest(**kw):
                self.assertEqual(level(**kw), c.ELEVATED)

    def test_active_owner_without_known_powers_is_unknown_not_pass(self):
        self.assertEqual(level(owner_active=True), c.INCOMPLETE)


class TestValidationScore(unittest.TestCase):
    def test_unsimulated_bad_token_is_a_miss(self):
        rows = [dict(label="bad", level=c.HIGH_RISK, sell="FAIL")] * 3 + [
            dict(label="bad", level=c.ELEVATED, sell="UNKNOWN")] + [dict(label="good", level=c.ELEVATED, sell="PASS")]
        s = c.score_validation(rows)
        self.assertEqual((s["detectionRate"], s["falseAlarmRate"], s["passed"]), ("0.750", "0.000", False))

    def test_missing_class_cannot_pass(self):
        self.assertFalse(c.score_validation([])["passed"])
        self.assertFalse(c.score_validation([dict(label="good", level=c.ELEVATED, sell="PASS")])["passed"])

    def test_labels(self):
        self.assertEqual(label(True, False), "bad")
        self.assertEqual(label(None, True), "bad")
        self.assertEqual(label(False, None), "good")
        self.assertIsNone(label(None, False))


class TestBytecode(unittest.TestCase):
    def test_powers_and_delegatecall(self):
        mint = "63" + col._sel("mint(address,uint256)")
        self.assertEqual(col.recognised_powers("0x6000" + mint), ["mint"])
        self.assertEqual(col.recognised_powers("0x6000"), [])
        self.assertTrue(col.has_delegatecall("0x6000f4"))
        self.assertFalse(col.has_delegatecall("0x60f461f4f400"))  # 0xf4 only inside PUSH data


def word(v):
    return f"{v:064x}"


class FakeRpc:
    """Simulates a round trip with configurable taxes and a revert switch."""
    QUOTE = 1_000_000

    def __init__(self, received=990_000, sell_status="0x1", got=None, buy_status="0x1"):
        self.received, self.sell_status, self.buy_status = received, sell_status, buy_status
        self.got = 500 if got is None else got

    def call(self, method, params):
        assert method == "eth_simulateV1"
        ok = lambda *w: {"status": "0x1", "returnData": "0x" + "".join(word(x) for x in w)}
        blocks = [{"calls": [ok(32, 2, 1, self.QUOTE), {"status": self.buy_status, "returnData": "0x"}, ok(self.received)]}]
        if len(params[0]["blockStateCalls"]) == 2:
            blocks += [{"calls": []}, {"calls": [ok(1), ok(32, 2, 1, 500), {"status": self.sell_status, "returnData": "0x"},
                                                  ok(self.got)]}]
        return blocks


class TestRoundTrip(unittest.TestCase):
    def run_it(self, **kw):
        return col.simulate_round_trip(FakeRpc(**kw), "0x" + "11" * 20, "0x100", 100 * c.WEI)

    def test_normal_token(self):
        self.assertEqual(self.run_it(), dict(buy_ok=True, sell_ok=True, buy_tax_bps=100, sell_tax_bps=0))

    def test_sell_reverts(self):
        r = self.run_it(sell_status="0x0")
        self.assertIs(r["sell_ok"], False)
        self.assertIsNone(r["sell_tax_bps"])

    def test_heavy_sell_tax(self):
        self.assertEqual(self.run_it(got=50)["sell_tax_bps"], 9_000)

    def test_buy_reverts_leaves_sell_unknown(self):
        r = self.run_it(buy_status="0x0")
        self.assertEqual((r["buy_ok"], r["sell_ok"]), (False, None))

    def test_received_nothing(self):
        self.assertEqual(self.run_it(received=0)["buy_tax_bps"], c.BPS)


class HolderRpc:
    """Four buyers: two wallets, one contract, one EIP-7702 wallet. One is blocked."""

    def call(self, method, params):
        if method == "eth_getLogs":
            return [{"topics": ["0x", "0x", "0x" + word(n)]} for n in (0xA1, 0xA2, 0xA3, 0xA4, 0xA1)]
        blocks = [b["calls"] for b in params[0]["blockStateCalls"]]
        self.sent, self.sales_per_block = [x for b in blocks for x in b], [len(b) // 2 for b in blocks]
        return [{"calls": [{"status": "0x0" if x["from"].endswith("a2") and x["to"] == col.ROUTER else "0x1",
                            "returnData": "0x" + word(1)} for x in b]} for b in blocks]

    def batch(self, calls):
        codes = {"a3": "0x6000", "a4": "0xef0100" + "22" * 20}
        return [codes.get(p[0][-2:], "0x") if m == "eth_getCode" else "0x" + word(10_000) for m, p in calls]


class TestHolderSales(unittest.TestCase):
    def test_real_buyers(self):
        rpc = HolderRpc()
        r = col.simulate_holder_sales(rpc, TOKEN, "0x" + "22" * 20, "0x100000")
        self.assertEqual(r, {"holders_tested": 3, "holders_blocked": 1})
        self.assertEqual(rpc.sales_per_block, [1, 1, 1])  # per-block sell limits must not look like a trap
        sales = rpc.sent[1::2]
        self.assertTrue(all(x["to"] == col.ROUTER and x["data"][10:74] == word(50) for x in sales))  # 0.5% of the pool


    def test_dust_balances_are_not_tested(self):
        rpc = HolderRpc()
        rpc.batch = lambda calls: ["0x" if m == "eth_getCode" else "0x" + word(10 ** 9 if p[0]["data"].endswith("22") else 5)
                                   for m, p in calls]
        r = col.simulate_holder_sales(rpc, TOKEN, "0x" + "22" * 20, "0x100000")
        self.assertEqual(r["holders_tested"], 0)


class CollectRpc(FakeRpc):
    """Answers the reads made by collect(). Selectors decide the reply."""

    def __init__(self, slot=0, code="0x6000", owner=0, simulate=True):
        super().__init__()
        self.slot, self.code, self.owner, self.simulate = slot, code, owner, simulate

    def call(self, method, params):
        if method == "eth_simulateV1":
            if not self.simulate:
                raise RpcError(-32601, "method not found")
            return super().call(method, params)
        if method == "eth_getCode":
            return self.code if params[0] == TOKEN else "0x63" + col._sel("pause()")
        if method == "eth_getLogs":
            return []
        if method == "eth_getStorageAt":
            return "0x" + word(self.slot if params[1] == col.IMPLEMENTATION_SLOTS[2] else 0)
        selector = params[0]["data"][2:10]
        if selector == col._sel("owner()"):
            return RpcError(3, "execution reverted") if self.owner is None else "0x" + word(self.owner)
        if selector == col._sel("getPair(address,address)"):
            return "0x" + word(0x1234)
        if selector == col._sel("totalSupply()"):
            return "0x" + word(1000)
        return "0x" + word(20 * c.WEI if params[0]["to"] == col.WETH else 480)

    def batch(self, calls):
        return [self.call(m, p) for m, p in calls]


TOKEN = "0x" + "11" * 20


class TestCollect(unittest.TestCase):
    def test_plain_token(self):
        e = col.collect(CollectRpc(), TOKEN, "0x100000", CollectRpc())
        self.assertIs(e.existed_30_days_ago, True)
        self.assertIsNone(col.collect(CollectRpc(), TOKEN, "0x100000").existed_30_days_ago)
        self.assertEqual((e.sell_ok, e.burned_lp_bps, e.owner_active, e.upgradeable), (True, 9_600, False, False))
        self.assertIsNone(e.top_holder_bps)

    def test_older_proxy_slot_is_recognised_and_logic_is_read(self):
        e = col.collect(CollectRpc(slot=0xABC, owner=5), TOKEN, "0x100000")
        self.assertTrue(e.upgradeable)
        self.assertEqual(e.owner_powers, ["pause"])

    def test_delegatecall_without_slot_is_unknown(self):
        self.assertIsNone(col.collect(CollectRpc(code="0x6000f4"), TOKEN, "0x100000").upgradeable)

    def test_missing_owner_with_role_based_access_is_unknown(self):
        code = "0x63" + col._sel("grantRole(bytes32,address)")
        self.assertIsNone(col.collect(CollectRpc(code=code, owner=None), TOKEN, "0x100000").owner_active)
        self.assertIs(col.collect(CollectRpc(owner=None), TOKEN, "0x100000").owner_active, False)

    def test_node_without_simulation_leaves_sell_unknown(self):
        e = col.collect(CollectRpc(simulate=False), TOKEN, "0x100000")
        self.assertIsNone(e.sell_ok)
        self.assertEqual(c.assess(e)["level"], c.ELEVATED)

    def test_bad_input(self):
        for token in ("0x123", col.WETH, TOKEN + "/x"):
            with self.assertRaises(ValueError):
                col.collect(CollectRpc(), token, "0x100000")
        with self.assertRaises(ValueError):
            col.collect(CollectRpc(code="0x"), TOKEN, "0x100000")


if __name__ == "__main__":
    unittest.main()
