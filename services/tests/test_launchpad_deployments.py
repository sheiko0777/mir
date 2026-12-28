"""Tests for the deployment watcher. The chain here is SYNTHETIC."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from services import launchpad_deployments as ld
from services.common.networks import LAUNCHERS
from services.common.report import validate_report
from services.common.rpc import RpcError, RpcUnavailable
from services.guardian.telegram import TelegramError

STRATEGY, SPLITTER, BURN = "0x" + "a1" * 20, "0x" + "b2" * 20, "0x" + "c3" * 20
COMPOUND, VESTING, OTHER, MANAGER = "0x" + "d4" * 20, "0x" + "e5" * 20, "0x" + "f6" * 20, "0x" + "17" * 20
FEED = [{"protocol": "liquidity-launchpad", "contract": "LiquidityLauncher", "chain": "Zora", "chainId": 7777777,
         "address": LAUNCHERS[0].lower(), "env": "mainnet"},
        {"protocol": "v4", "contract": "PositionManager", "chain": "Zora", "chainId": 7777777,
         "address": MANAGER, "env": "mainnet"}]


def word(value):
    return f"{int(value, 16) if isinstance(value, str) else value:064x}"


def words(*values):
    return "0x" + "".join(word(v) for v in values)


def splits(*receivers):
    return words(32, len(receivers), *[x for r in receivers for x in (r, 5000, 5000, 1)])


class FakeRpc:
    def __init__(self, chain_id=7777777, head=50_000):
        self.chain_id, self.block = chain_id, head
        self.code = {}
        self.events = []
        self.calls = {}
        self.fail = None
        self.address_required = False
        self.log_queries = []

    def distributed(self, block, strategy, launcher=LAUNCHERS[0]):
        self.events.append((block, launcher.lower(), [ld.TOPIC_DISTRIBUTED, "0x" + word(OTHER), "0x" + word(strategy)]))

    def fees(self, block, receiver):
        self.events.append((block, receiver, [ld.TOPIC_AMOUNTS_RECEIVED, "0x" + word(1)]))

    def claimed(self, block, receiver):
        self.events.append((block, receiver, [ld.TOPIC_CLAIMED, "0x" + word(1)]))

    def answers(self, address, **functions):
        for name, value in functions.items():
            self.calls[address, ld.selector(name + "()")] = value

    def require_chain(self, chain_id):
        if chain_id != self.chain_id:
            raise RpcUnavailable("unexpected chain id")

    def call(self, method, params):
        if self.fail and self.fail(method, params):
            raise RpcUnavailable("down")
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_800_000_000 + 2 * int(params[0], 16))}
        if method == "eth_getCode":
            return self.code.get(params[0], "0x")
        if method == "eth_call":
            key = params[0]["to"].lower(), params[0]["data"]
            if key not in self.calls:
                raise RpcError(3, "execution reverted")
            return self.calls[key]
        query = params[0]
        first, last = int(query["fromBlock"], 16), int(query["toBlock"], 16)
        self.log_queries.append((first, last, query["topics"][0]))
        address = query.get("address")
        if not address and self.address_required:
            raise RpcError(ld.ADDRESS_REQUIRED, "Please specify an address")
        allowed = None if not address else {a.lower() for a in ([address] if isinstance(address, str) else address)}
        return [{"address": a, "topics": t, "data": "0x", "blockNumber": hex(b)} for b, a, t in self.events
                if first <= b <= last and t[0] == query["topics"][0] and (allowed is None or a in allowed)]


def new_state():
    return {"version": 1, "chains": {}, "alerts": [], "outbox": []}


class Watching(unittest.TestCase):
    def setUp(self):
        self.rpc, self.state, self.feed = FakeRpc(), new_state(), list(FEED)
        self.time = 1_800_000_000

    def run_pass(self, max_seconds=60):
        return ld.one_pass(self.state, ["ZORA"], max_seconds, {"ZORA": self.rpc}, lambda: self.feed,
                           lambda: self.time, lambda s: None)

    def deploy(self):
        self.rpc.code[LAUNCHERS[0]] = "0x60"

    def burn(self, address=BURN, manager=MANAGER):
        self.rpc.answers(address, minCurrency1BurnAmount=words(500), positionManager=words(manager))

    def test_new_chain_is_followed_from_launcher_to_first_fees(self):
        self.assertEqual(self.run_pass(), ([], {"ZORA": "ok"}))
        self.deploy(); self.burn()
        self.rpc.answers(STRATEGY, feeSplitter=words(SPLITTER))
        self.rpc.answers(SPLITTER, getSplits=splits(OTHER, BURN))
        self.rpc.distributed(50_100, STRATEGY)
        self.rpc.block = 50_200
        alerts, _ = self.run_pass()
        self.assertEqual([a["event"] for a in alerts], ["LAUNCHER", "REWARD_CONTRACT"])
        self.assertEqual((alerts[1]["address"], alerts[1]["kind"], alerts[1]["minimum"], alerts[1]["block"],
                          alerts[1]["usesOfficialPositionManager"]), (BURN, "BURN", "500", 50_100, True))
        self.rpc.fees(50_300, BURN)
        self.rpc.block = 50_400
        self.assertEqual([a["event"] for a in self.run_pass()[0]], ["FIRST_FEES"])
        self.rpc.fees(50_500, BURN)
        self.rpc.block = 50_600
        self.assertEqual(self.run_pass()[0], [])

    def test_first_run_is_a_baseline_without_alerts(self):
        self.deploy(); self.burn()
        self.rpc.fees(40_000, BURN)
        self.assertEqual(self.run_pass()[0], [])
        self.assertIn(BURN, self.state["chains"]["ZORA"]["receivers"])
        self.rpc.block += 100
        self.assertEqual(self.run_pass()[0], [])        # the overlap does not raise it later either

    def test_contract_behind_a_vesting_contract_is_found(self):
        self.deploy(); self.run_pass(); self.burn()
        self.rpc.answers(VESTING, maxCurrency0PerBlock=words(1), recipient=words(BURN))
        self.rpc.fees(50_050, VESTING)
        self.rpc.block = 50_100
        alerts, _ = self.run_pass()
        self.assertEqual([(a["event"], a["address"]) for a in alerts], [("REWARD_CONTRACT", BURN)])
        self.assertEqual(self.state["chains"]["ZORA"]["receivers"][VESTING]["target"], BURN)

    def test_compounding_and_foreign_manager(self):
        self.deploy(); self.run_pass()
        self.rpc.answers(COMPOUND, minLiquidityIncrease=words(100), positionManager=words(OTHER))
        self.rpc.fees(50_050, COMPOUND)
        self.rpc.block = 50_100
        alert = self.run_pass()[0][0]
        self.assertEqual((alert["kind"], alert["usesOfficialPositionManager"]), ("COMPOUND", False))
        self.assertIn("لم نتأكد", ld.message(alert))

    def test_receivers_that_pay_nobody_raise_nothing(self):
        self.deploy(); self.run_pass()
        self.rpc.fees(50_050, OTHER)
        self.rpc.block = 50_100
        self.assertEqual(self.run_pass()[0], [])
        self.assertEqual(self.state["chains"]["ZORA"]["receivers"][OTHER]["kind"], "OTHER")

    def test_failure_does_not_skip_blocks_or_call_a_contract_harmless(self):
        self.deploy(); self.run_pass(); self.burn()
        position = self.state["chains"]["ZORA"]["scanned"]
        self.rpc.fees(50_050, BURN)
        self.rpc.block = 50_100
        self.rpc.fail = lambda method, params: method == "eth_call"
        self.assertEqual(self.run_pass(), ([], {"ZORA": "unavailable"}))
        self.assertEqual(self.state["chains"]["ZORA"]["scanned"], position)
        self.assertNotIn(BURN, self.state["chains"]["ZORA"]["receivers"])
        self.rpc.fail = None
        self.assertEqual([a["event"] for a in self.run_pass()[0]], ["REWARD_CONTRACT", "FIRST_FEES"])

    def test_wrong_chain_is_unavailable(self):
        self.rpc.chain_id = 1
        self.assertEqual(self.run_pass(), ([], {"ZORA": "unavailable"}))

    def test_out_of_time_is_behind_and_continues(self):
        self.deploy()
        self.assertEqual(self.run_pass(max_seconds=-1)[1], {"ZORA": "behind"})
        self.assertEqual(self.run_pass()[1], {"ZORA": "ok"})
        reads = sorted(q[:2] for q in self.rpc.log_queries if q[2] == ld.TOPIC_DISTRIBUTED)
        self.assertEqual(reads[-1][1], 50_000 - ld.CONFIRMATIONS)

    def test_nodes_that_require_an_address_still_watch_known_contracts(self):
        self.rpc.address_required = True
        self.deploy(); self.burn()
        self.feed.append({**FEED[0], "contract": "BuybackAndBurnClaimRecipient", "address": BURN})
        self.assertEqual(self.run_pass(), ([], {"ZORA": "ok"}))
        self.rpc.fees(50_050, BURN)
        self.rpc.block = 50_100
        self.assertEqual([a["event"] for a in self.run_pass()[0]], ["FIRST_FEES"])
        self.assertEqual(self.state["chains"]["ZORA"]["feeSearch"], "known-contracts")

    def test_contract_first_named_by_the_official_list_is_reported(self):
        self.deploy(); self.burn(); self.run_pass()
        self.feed.append({**FEED[0], "contract": "BuybackAndBurnClaimRecipient", "address": BURN})
        self.time += ld.FEED_EVERY
        self.rpc.block += 100
        self.assertEqual([a["event"] for a in self.run_pass()[0]], ["REWARD_CONTRACT"])

    def test_malformed_splits_are_ignored(self):
        self.deploy(); self.run_pass()
        self.rpc.answers(STRATEGY, feeSplitter=words(SPLITTER))
        self.rpc.answers(SPLITTER, getSplits=words(32, 10 ** 9, BURN))
        self.rpc.distributed(50_050, STRATEGY)
        self.rpc.block = 50_100
        self.assertEqual(self.run_pass(), ([], {"ZORA": "ok"}))


class OfficialList(unittest.TestCase):
    def test_new_chain_and_failure(self):
        state = {}
        self.assertEqual(ld.update_feed(state, 0, lambda: FEED), [])
        def down():
            raise RpcUnavailable("down")
        self.assertEqual(ld.update_feed(state, ld.FEED_EVERY, down), [])
        self.assertTrue(state["feedFailed"])
        self.assertIn("7777777", state["feed"]["chains"])
        more = FEED + [{**FEED[0], "chain": "Newchain", "chainId": 99}]
        alerts = ld.update_feed(state, ld.FEED_EVERY, lambda: more)
        self.assertEqual([(a["event"], a["network"]) for a in alerts], [("OFFICIAL_CHAIN", "Newchain")])
        self.assertIn("Newchain", ld.message(alerts[0]))
        report = ld.envelope({**state, "chains": {}, "alerts": []}, {"ZORA": "ok"})
        self.assertEqual(report["data"]["officialChainsNotWatched"], ["Newchain"])

    def test_testnets_are_left_out_and_an_empty_list_is_a_failure(self):
        with self.assertRaises(RpcUnavailable):
            ld.read_feed([{**FEED[0], "env": "testnet"}])

    def test_bad_answers(self):
        for body in (b"<html>", b"{}", b'{"records":[{}]}', b"[]"):
            with self.assertRaises(RpcUnavailable):
                ld.fetch_feed(lambda request, timeout: io.BytesIO(body))


class Output(unittest.TestCase):
    def test_statuses(self):
        state = {**new_state(), "feed": ld.read_feed(FEED), "feedAt": 1}
        for results, status in (({"ZORA": "ok"}, "ok"), ({"ZORA": "ok", "BASE": "behind"}, "incomplete"),
                                ({"ZORA": "unavailable"}, "source-unavailable")):
            report = ld.envelope(state, results)
            self.assertEqual((report["status"], validate_report(report)), (status, []))
        self.assertIsNone(report["data"]["chains"][0]["launcherDeployed"])
        self.assertEqual(ld.envelope({**state, "feedFailed": True}, {"ZORA": "ok"})["status"], "incomplete")

    def test_unsent_alerts_wait(self):
        alert = {"event": "LAUNCHER", "network": "ZORA", "block": 5, "address": LAUNCHERS[0]}
        state = {"outbox": [alert, alert]}
        def refuse(text):
            raise TelegramError("down")
        self.assertEqual((ld.deliver(state, refuse), len(state["outbox"])), (0, 2))
        sent = []
        self.assertEqual((ld.deliver(state, sent.append), state["outbox"]), (2, []))
        self.assertIn("Zora", sent[0])

    def test_main_keeps_the_last_good_report_when_everything_fails(self):
        with tempfile.TemporaryDirectory() as out, redirect_stdout(io.StringIO()):
            rpc, folder = FakeRpc(), os.path.join(out, ld.SERVICE)
            with mock.patch.object(ld, "search_client", lambda key: rpc), \
                    mock.patch.object(ld, "fetch_feed", lambda: FEED), mock.patch.dict(os.environ, {ld.CHAT_VARIABLE: ""}), \
                    mock.patch.object(ld.Chain.__init__, "__defaults__", (None, ld.time.monotonic, lambda s: None)):
                arguments = ["--networks", "ZORA", "--out-dir", out]
                self.assertEqual(ld.main(arguments), 0)
                with open(os.path.join(folder, "latest.json"), encoding="utf-8") as f:
                    before = f.read()
                rpc.fail = lambda method, params: True
                self.assertEqual(ld.main(arguments), 2)
                with open(os.path.join(folder, "latest.json"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), before)
                with open(os.path.join(folder, "last-attempt.json"), encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["status"], "source-unavailable")


class Replay(unittest.TestCase):
    def test_lead_before_the_first_claim(self):
        rpc = FakeRpc()
        rpc.answers(STRATEGY, feeSplitter=words(SPLITTER))
        rpc.answers(SPLITTER, getSplits=splits(BURN))
        rpc.answers(BURN, minCurrency1BurnAmount=words(500))
        rpc.distributed(1_000, STRATEGY)
        rpc.claimed(15_000, BURN)
        rows = ld.replay("ZORA", 500, 20_000, rpc, lambda s: None)
        self.assertEqual([(r["address"], r["seenBlock"], r["firstClaimBlock"], r["leadSeconds"]) for r in rows],
                         [(BURN, 1_000, 15_000, 28_000)])


if __name__ == "__main__":
    unittest.main()
