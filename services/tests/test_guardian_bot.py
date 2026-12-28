"""Tests for the Guardian bot with a fake Telegram and a fake chain."""

import contextlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
import urllib.error

from services.common.report import validate_report
from services.common.rpc import RpcError, RpcUnavailable
from services.guardian import aave, messages
from services.guardian.bot import COMMANDS_PER_MINUTE, MAX_PER_CHAT, Bot, looks_like_secret
from services.guardian.risk import SCALE
from services.guardian.store import Store
from services.guardian.telegram import TelegramClient, TelegramError

A, B = "0x" + "aa" * 20, "0x" + "bb" * 20
NO_DEBT_HF = 2 ** 256 - 1
TOKEN = "123456789:" + "A" * 35


class FakeTelegram:
    def __init__(self):
        self.sent, self.error, self.queue, self.offsets = [], None, [], []

    def send(self, chat_id, text):
        if self.error:
            raise self.error
        self.sent.append((chat_id, text))

    def updates(self, offset, wait):
        self.offsets.append(offset)
        return [u for u in self.queue if u["update_id"] >= offset]


class FakeChain:
    """One block every 12 seconds of `now`."""

    def __init__(self, now=1_200_000):
        self.now, self.accounts, self.down, self.chain_id = now, {}, False, 1
        self.events, self.log_limit, self.log_error, self.ranges = [], 10_000, None, []

    def liquidate(self, owner, health_factor=NO_DEBT_HF, tx="0x" + "7e" * 32):
        self.events.append((self.now // 12, owner, tx))
        self.accounts[owner] = health_factor

    def logs(self, query):
        first, last = int(query["fromBlock"], 16), int(query["toBlock"], 16)
        self.ranges.append((first, last))
        if self.log_error:
            raise self.log_error
        if last - first + 1 > self.log_limit:
            raise RpcUnavailable("HTTP 400", 400)
        return [{"blockNumber": hex(b), "logIndex": hex(i), "transactionHash": tx,
                 "topics": [aave.TOPIC_LIQUIDATION, "0x" + "0" * 64, "0x" + "0" * 64, "0x" + "0" * 24 + owner[2:].upper()]}
                for i, (b, owner, tx) in enumerate(self.events) if first <= b <= last]

    def require_chain(self, chain_id):
        if self.down or self.chain_id != chain_id:
            raise RpcUnavailable("unexpected chain id")

    def call(self, method, params):
        if self.down:
            raise RpcUnavailable("HTTP 503")
        if method == "eth_getLogs":
            return self.logs(params[0])
        return {"number": hex(self.now // 12), "timestamp": hex(self.now)}

    def batch(self, calls):
        out = []
        for _, params in calls:
            hf = self.accounts.get("0x" + params[0]["data"][-40:], NO_DEBT_HF)
            if hf is None:
                out.append(RpcError(-32000, "error"))
                continue
            words = [10, 0 if hf == NO_DEBT_HF else 5, 0, 0, 0, hf]
            out.append("0x" + "".join(f"{w:064x}" for w in words))
        return out


class BotCase(unittest.TestCase):
    def setUp(self):
        self.store, self.telegram, self.chain = Store(":memory:"), FakeTelegram(), FakeChain()
        self.addCleanup(self.store.close)
        self.slept = []
        self.bot = Bot(self.store, self.telegram, {"ethereum": self.chain}, clock=lambda: self.chain.now, sleep=self.slept.append)

    def say(self, text, chat=7, kind="private"):
        before = len(self.telegram.sent)
        self.bot.handle({"message": {"chat": {"id": chat, "type": kind}, "text": text}})
        return "\n".join(t for _, t in self.telegram.sent[before:])

    def hf(self, owner, value):
        self.chain.accounts[owner] = None if value is None else int(value * 1000) * SCALE // 1000

    def tick(self, seconds=300):
        before = len(self.telegram.sent)
        self.chain.now += seconds
        self.bot.check()
        return self.telegram.sent[before:]


class TestCommands(BotCase):
    def test_help_and_unknown_are_bilingual_by_default(self):
        for text in ("/start", "/help@MirBot", "/nope"):
            body = self.say(text)
            self.assertRegex(body, "[a-z]")
            self.assertRegex(body, "[\u0600-\u06ff]")
        self.assertEqual(self.store.counts()["users"], 0)  # nothing is stored until something is watched

    def test_watch_list_unwatch(self):
        self.hf(A, 1.05)
        body = self.say(f"/watch {A.upper().replace('0X', '0x')}")
        self.assertIn("Watching started", body)
        self.assertIn("Level: danger", body)
        self.assertIn("0xaaaa…aaaa", self.say("/list"))
        self.assertEqual(self.store.counts(), {"users": 1, "watches": 1})
        self.say(A)  # a bare address works and is not added twice
        self.assertEqual(self.store.counts()["watches"], 1)
        self.assertIn("not on your list", self.say(f"/unwatch {B}"))
        self.assertIn("Watching stopped", self.say(f"/unwatch {A}"))
        self.assertIn("No addresses", self.say("/list"))

    def test_bad_input_and_limits(self):
        for text in ("/watch", "/watch 0x12", "/watch vitalik.eth", "/unwatch x"):
            self.assertIn("valid wallet address", self.say(text))
            self.chain.now += 61
        for i in range(MAX_PER_CHAT):
            self.say(f"/watch 0x{i:040x}")
        self.assertIn(f"limit of {MAX_PER_CHAT}", self.say(f"/watch {A}"))

    def test_status_never_says_safe(self):
        for value in (None, 3, 1.2, 1.05, 1.01, 0.9):
            self.hf(A, value)
            body = self.say(f"/watch {A}").lower()
            self.assertNotIn("safe", body)
            self.assertNotIn("آمن", body)
            self.chain.now += 61
        self.chain.down = True
        self.assertIn("state is unknown", self.say("/list"))

    def test_settings(self):
        self.assertNotRegex(self.say("/lang en"), "[\u0600-\u06ff]")
        self.assertNotRegex(self.say("/help"), "[\u0600-\u06ff]")
        self.assertIn("critical", self.say("/level critical"))
        self.assertIn("Send: /level", self.say("/level safe"))
        self.say(f"/watch {A}")
        self.hf(A, 1.05)
        self.assertEqual(self.tick(), [])
        self.hf(A, 1.01)
        self.assertEqual(len(self.tick()), 1)

    def test_delete_removes_everything(self):
        self.say(f"/watch {A}")
        self.say("/lang en")
        self.assertIn("removed", self.say("/delete"))
        self.assertEqual(self.store.counts(), {"users": 0, "watches": 0})
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 0)

    def test_groups_and_non_text_are_ignored(self):
        self.assertEqual(self.say(f"/watch {A}", kind="group"), "")
        self.bot.handle({"message": {"chat": {"id": 7, "type": "private"}, "photo": []}})
        self.bot.handle({})
        self.assertEqual(self.telegram.sent, [])

    def test_secrets_are_refused(self):
        phrase = "abandon ability able about above absent absorb abstract absurd abuse access accident"
        for text in ("0x" + "1f" * 32, "/watch " + "1f" * 32, phrase):
            self.assertIn("Never send a private key", self.say(text))
        self.assertEqual(self.store.counts()["watches"], 0)
        self.assertFalse(looks_like_secret(f"/watch {A}"))

    def test_rate_limit(self):
        for _ in range(COMMANDS_PER_MINUTE):
            self.assertTrue(self.say("/help"))
        self.assertIn("Too many", self.say("/help"))
        self.assertEqual(self.say("/help"), "")
        self.assertTrue(self.say("/help", chat=8))
        self.chain.now += 61
        self.assertTrue(self.say("/help"))


class TestAlerts(BotCase):
    def test_alert_reaches_every_watcher_once(self):
        self.hf(A, 2)
        self.say(f"/watch {A}", chat=1)
        self.say(f"/watch {A}", chat=2)
        self.assertEqual(self.tick(), [])
        self.hf(A, 1.05)
        self.assertEqual([c for c, _ in self.tick()], [1, 2])
        self.assertEqual(self.tick(), [])

    def test_failed_send_is_retried(self):
        self.say(f"/watch {A}")
        self.hf(A, 1.05)
        self.telegram.error = TelegramError("Too Many Requests", 429, 5)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.slept, [5])
        self.telegram.error = None
        self.assertEqual(len(self.tick()), 1)

    def test_a_slow_down_request_is_obeyed_within_the_same_check(self):
        self.say(f"/watch {A}")
        self.hf(A, 1.05)
        real, tries = self.telegram.send, []

        def busy_once(*args):
            tries.append(1)
            if len(tries) == 1:
                raise TelegramError("Too Many Requests", 429, 2)
            real(*args)
        self.telegram.send = busy_once
        self.assertEqual(len(self.tick()), 1)
        self.assertEqual(self.slept, [2])

    def test_unreachable_telegram_ends_the_round_early_and_nothing_is_lost(self):
        for chat in range(1, 21):
            self.say(f"/watch {A}", chat=chat)
        self.hf(A, 1.05)
        real, tries = self.telegram.send, []

        def down(*_):
            tries.append(1)
            raise TelegramError("TimeoutError")
        self.telegram.send = down
        self.tick()
        self.assertEqual(len(tries), 3)
        self.telegram.send = real
        self.assertEqual(len(self.tick()), 20)

    def test_messages_refused_for_their_content_do_not_silence_the_others(self):
        for chat in range(1, 11):
            self.say(f"/watch {A}", chat=chat)
        self.hf(A, 1.05)
        real = self.telegram.send

        def picky(chat_id, text):
            if chat_id <= 5:
                raise TelegramError("Bad Request: something", 400)
            real(chat_id, text)
        self.telegram.send = picky
        self.assertEqual([c for c, _ in self.tick()], [6, 7, 8, 9, 10])

    def test_one_failing_watch_does_not_silence_the_others(self):
        self.say(f"/watch {A}", chat=1)
        self.say(f"/watch {B}", chat=2)
        self.hf(A, 1.05)
        self.hf(B, 1.05)
        real = messages.render
        messages.render = lambda alert, a, protocol, owner, *rest: 1 / 0 if owner == A else real(alert, a, protocol, owner, *rest)
        self.addCleanup(setattr, messages, "render", real)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual([c for c, _ in self.tick()], [2])
        self.assertEqual(err.getvalue(), "one watch failed: ZeroDivisionError\n")

    def test_blocked_bot_deletes_the_chat(self):
        self.say(f"/watch {A}")
        self.say(f"/watch {B}")
        self.hf(A, 1.05)
        self.hf(B, 1.05)
        self.telegram.error = TelegramError("Forbidden: bot was blocked by the user", 403)
        self.tick()
        self.assertEqual(self.store.counts()["watches"], 0)

    def test_outage_is_told_after_an_hour_and_is_never_a_recovery(self):
        self.hf(A, 1.05)
        self.say(f"/watch {A}")
        self.assertEqual(len(self.tick()), 1)
        self.chain.down = True
        sent = [m for _ in range(20) for m in self.tick()]
        self.assertEqual(len(sent), 1)
        self.assertIn("cannot read your position", sent[0][1])
        self.assertNotIn("interrupted", sent[0][1])  # the bot was running; only the chain was unreachable
        self.chain.down = False
        self.assertIn("can read your position again", self.tick()[0][1])

    def test_old_block_is_unknown(self):
        self.hf(A, 1.05)
        self.say(f"/watch {A}")
        self.bot.clock = lambda: self.chain.now + 3600
        self.assertEqual(self.tick(), [])
        self.assertIn("state is unknown", self.say("/list"))

    def test_wrong_chain_is_never_read(self):
        self.hf(A, 1.05)
        self.chain.chain_id = 8453
        self.assertIn("state is unknown", self.say(f"/watch {A}"))

    def test_one_unreadable_account_does_not_affect_others(self):
        self.say(f"/watch {A}")
        self.say(f"/watch {B}")
        self.hf(A, None)
        self.hf(B, 1.05)
        sent = self.tick()
        self.assertEqual(len(sent), 1)
        self.assertIn("0xbbbb…bbbb", sent[0][1])


class TestLiquidations(BotCase):
    def watch(self, owner=A, chat=7, health_factor=1.02):
        self.hf(owner, health_factor)
        self.say(f"/watch {owner}", chat=chat)
        self.tick()

    def test_a_full_liquidation_is_reported_and_not_as_good_news(self):
        self.watch()
        self.tick()
        self.chain.now += 60
        self.chain.liquidate(A)
        sent = self.tick()
        self.assertEqual(len(sent), 1)
        self.assertIn("was liquidated", sent[0][1])
        self.assertIn("تمت تصفية", sent[0][1])
        self.assertIn("https://etherscan.io/tx/0x7e7e", sent[0][1])
        self.assertNotIn("out of the alert range", sent[0][1])
        self.assertEqual(self.tick(), [])

    def test_a_partial_liquidation_is_followed_by_the_current_danger(self):
        self.watch()
        self.tick()
        self.chain.now += 60
        self.chain.liquidate(A, health_factor=1.05 * SCALE // 1)
        self.chain.accounts[A] = 1050 * SCALE // 1000
        first, second = self.tick()
        self.assertIn("was liquidated", first[1])
        self.assertIn("Level: danger", second[1])

    def test_several_liquidations_make_one_message_per_user(self):
        self.watch(chat=1)
        self.watch(chat=2)
        self.watch(B, chat=3)
        self.tick()
        self.chain.now += 60
        for n in range(3):
            self.chain.liquidate(A, tx="0x" + f"{n}" * 64)
        sent = self.tick()
        self.assertEqual([c for c, _ in sent], [1, 2])
        self.assertIn("Number of liquidations: 3", sent[0][1])
        self.assertIn("0x" + "2" * 64, sent[0][1])

    def test_liquidations_before_watching_are_not_reported(self):
        self.chain.liquidate(A)
        self.chain.now += 3600
        self.watch(health_factor=3)
        self.assertEqual([m for _ in range(3) for m in self.tick()], [])

    def test_nobody_watching_for_a_while_does_not_bring_back_old_events(self):
        self.watch(health_factor=3)
        self.say(f"/unwatch {A}")
        self.tick()
        self.chain.liquidate(A)
        for _ in range(6):
            self.tick(1200)
        self.watch(health_factor=3)
        self.assertEqual([m for _ in range(3) for m in self.tick()], [])

    def test_the_notice_waits_for_telegram_and_for_the_node(self):
        self.watch()
        self.tick()
        self.chain.now += 60
        self.chain.liquidate(A)
        self.chain.log_error = RpcUnavailable("HTTP 503", 503)
        body = "\n".join(t for _, t in self.tick())
        self.assertIn("If you did not repay it yourself", body)  # the state changed and the reason is not known yet
        self.chain.log_error = None
        self.telegram.error = TelegramError("TimeoutError")
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.store.queued()), 1)
        self.telegram.error = None
        self.assertIn("was liquidated", self.tick()[0][1])
        self.assertEqual(self.store.queued(), [])

    def test_providers_that_allow_only_short_ranges(self):
        self.watch()
        self.chain.log_limit = 10
        self.tick()
        self.chain.now += 60
        self.chain.liquidate(A)
        self.assertIn("was liquidated", self.tick()[0][1])
        done = [r for r in self.chain.ranges if r[1] - r[0] < 10]
        self.assertTrue(all(b[0] == a[1] + 1 for a, b in zip(done, done[1:])))  # no block skipped or read twice

    def test_every_block_is_covered_once_across_checks(self):
        self.watch()
        for _ in range(5):
            self.tick()
        self.assertTrue(self.chain.ranges)
        self.assertTrue(all(b[0] == a[1] + 1 for a, b in zip(self.chain.ranges, self.chain.ranges[1:])))

    def test_deleting_data_also_deletes_waiting_notices(self):
        self.watch()
        self.tick()
        self.chain.now += 60
        self.chain.liquidate(A)
        self.telegram.error = TelegramError("TimeoutError")
        self.tick()
        self.telegram.error = None
        self.say("/delete")
        self.assertEqual(self.store.queued(), [])


class TestSeveralMarkets(BotCase):
    def setUp(self):
        super().setUp()
        self.base = FakeChain()
        self.base.chain_id = 8453
        self.bot = Bot(self.store, self.telegram, {"ethereum": self.chain, "base": self.base},
                       clock=lambda: self.chain.now, sleep=self.slept.append)

    def tick(self, seconds=300):
        self.base.now += seconds
        return super().tick(seconds)

    def test_each_market_has_its_own_alert(self):
        self.hf(A, 1.05)
        self.say(f"/watch {A}")
        self.assertEqual(["Aave V3 Ethereum" in t for _, t in self.tick()], [True])
        self.base.accounts[A] = 1010 * SCALE // 1000
        sent = self.tick()
        self.assertEqual(["Aave V3 Base" in t for _, t in sent], [True])
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.store.counts(), {"users": 1, "watches": 1})

    def test_status_shows_debt_and_groups_the_rest(self):
        self.base.accounts[A] = 1050 * SCALE // 1000
        body = self.say(f"/watch {A}")
        self.assertIn("Aave V3 Base 0xaaaa", body)
        self.assertIn("Aave V3 (Ethereum) 0xaaaa", body)
        del self.base.accounts[A]
        body = self.say("/list")
        self.assertIn("Aave V3 (Ethereum, Base) 0xaaaa", body)
        self.assertEqual(body.count("The position has no debt."), 1)

    def test_an_unreachable_market_is_shown_as_unknown_not_as_no_debt(self):
        self.base.down = True
        body = self.say(f"/watch {A}")
        self.assertIn("Aave V3 (Ethereum) 0xaaaa", body)
        self.assertIn("Aave V3 Base 0xaaaa", body)
        self.assertIn("state is unknown", body)

    def test_outage_is_reported_only_where_something_was_at_risk(self):
        self.base.accounts[A] = 2 * SCALE
        self.say(f"/watch {A}")
        self.tick()
        self.chain.down = self.base.down = True  # no debt on Ethereum, a debt on Base
        sent = [t for _ in range(20) for _, t in self.tick()]
        self.assertEqual(len(sent), 1)
        self.assertIn("Aave V3 Base", sent[0])

    def test_never_read_market_is_reported(self):
        self.base.down = True
        self.say(f"/watch {A}")
        sent = [t for _ in range(20) for _, t in self.tick()]
        self.assertEqual(["cannot read your position" in t and "Base" in t for t in sent], [True])

    def test_liquidation_link_and_reset_belong_to_the_market(self):
        self.hf(A, 1.05)
        self.base.accounts[A] = 1010 * SCALE // 1000
        self.say(f"/watch {A}")
        self.tick()
        self.tick()
        self.base.now += 60
        self.chain.now += 60
        self.base.liquidate(A)
        sent = self.tick()
        self.assertEqual(len(sent), 1)  # the Ethereum alert is not repeated
        self.assertIn("https://basescan.org/tx/0x7e", sent[0][1])
        self.assertIn("Aave V3 Base", sent[0][1])

    def test_wrong_chain_is_never_read(self):
        self.base.chain_id = 1
        self.base.accounts[A] = 900 * SCALE // 1000
        self.assertNotIn("liquidatable", self.say(f"/watch {A}").lower().split("base")[-1])


class TestMigration(unittest.TestCase):
    OLD = """
    CREATE TABLE chats (chat_id INTEGER PRIMARY KEY, language TEXT NOT NULL DEFAULT 'both', minimum_level TEXT NOT NULL DEFAULT 'DANGER');
    CREATE TABLE watches (chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, owner TEXT NOT NULL,
      previous_level TEXT, told_level TEXT, told_distance INTEGER, last_alert_at INTEGER, blind_since INTEGER,
      blind_told INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (chat_id, owner));
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    INSERT INTO chats VALUES (7, 'en', 'CRITICAL');
    INSERT INTO watches VALUES (7, '0xb', 'DANGER', 'DANGER', 450, 99, NULL, 0), (7, '0xa', NULL, NULL, NULL, NULL, 5, 1);
    INSERT INTO meta VALUES ('offset', '12');
    """

    def test_first_version_keeps_users_and_what_they_were_told(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bot.sqlite3")
            old = sqlite3.connect(path)
            old.executescript(self.OLD)
            old.close()
            for _ in range(2):  # opening again changes nothing
                store = Store(path)
                first, second = store.watches(7)
                self.assertEqual([first.owner, second.owner], ["0xb", "0xa"])
                self.assertEqual((first.chat.language, first.previous_level, first.state.distance_bps), ("en", "DANGER", 450))
                self.assertEqual((second.state.blind_since, second.state.blind_told), (5, True))
                self.assertIsNone(store.watches(7, "base")[0].previous_level)
                self.assertEqual(store.get("offset"), "12")
                store.close()
            store = Store(path)
            store.delete_chat(7)
            for table in ("chats", "watches", "states"):
                self.assertEqual(store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            store.close()

    def test_newer_database_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bot.sqlite3")
            db = sqlite3.connect(path)
            db.execute("PRAGMA user_version = 99")
            db.close()
            with self.assertRaises(ValueError):
                Store(path)


class TestInterruptions(BotCase):
    def test_everyone_is_told_once_after_the_bot_was_off(self):
        self.say(f"/watch {A}", chat=1)
        self.say(f"/watch {B}", chat=1)
        self.say(f"/watch {A}", chat=2)
        self.tick()
        sent = self.tick(8 * 3600)
        self.assertEqual([c for c, _ in sent], [1, 2])
        self.assertRegex(sent[0][1], r"interrupted from 1970-01-14 \d\d:\d\d UTC to 1970-01-15")
        self.assertIn("كانت المراقبة متوقفة", sent[0][1])
        self.assertEqual(self.tick(), [])

    def test_it_waits_until_the_network_is_back(self):
        self.say(f"/watch {A}")
        self.tick()
        self.telegram.error = TelegramError("gaierror")  # a computer that has just woken up
        self.assertEqual(self.tick(8 * 3600), [])
        self.telegram.error = None
        self.assertIn("interrupted", self.tick()[0][1])

    def test_a_liquidation_while_off_is_reported_afterwards(self):
        self.hf(A, 1.02)
        self.say(f"/watch {A}")
        self.tick()
        self.chain.now += 3600
        self.chain.liquidate(A)
        self.assertEqual(["interrupted" in t or "was liquidated" in t for _, t in self.tick(7 * 3600)], [True, True])

    def test_short_pauses_and_first_run_are_silent(self):
        self.say(f"/watch {A}")
        self.assertEqual(self.tick(30 * 86_400), [])
        self.assertEqual(self.tick(3000), [])


class TestLoopAndStorage(BotCase):
    def test_a_clock_set_back_does_not_stop_the_checks(self):
        checks, times = [], iter([10_000, 10_000] + [2_800] * 10)
        self.bot.check = lambda: checks.append(1)
        self.bot.write_status = lambda *_: None
        self.bot.clock = lambda: next(times)
        self.bot.run("unused", rounds=2)
        self.assertEqual(len(checks), 2)

    def test_wrong_computer_clock_is_explained_on_the_console(self):
        self.hf(A, 1.05)
        self.say(f"/watch {A}")
        for offset, word in ((3600, "behind"), (-3600, "ahead of")):
            self.bot.clock = lambda: self.chain.now + offset
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(self.tick(), [])
            self.assertIn(f"60 minutes {word} this computer's clock", err.getvalue())
            self.assertNotIn(A, err.getvalue())
        self.bot.clock = lambda: self.chain.now - 120  # a little behind is fine
        self.assertIn("Level: danger", self.tick()[-1][1])

    def test_offset_moves_past_a_message_that_fails(self):
        self.telegram.queue = [{"update_id": 5, "message": {"chat": [], "text": "x"}},
                               {"update_id": 6, "message": {"chat": {"id": 7, "type": "private"}, "text": "/help"}}]
        self.bot.poll(1)
        self.assertEqual(len(self.telegram.sent), 1)
        self.bot.poll(1)
        self.assertEqual(self.telegram.offsets, [0, 7])
        self.assertEqual(len(self.telegram.sent), 1)

    def test_state_survives_restart_and_file_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x", "bot.sqlite3")
            self.bot.store = Store(path)
            self.hf(A, 1.05)
            self.say(f"/watch {A}")
            self.assertEqual(len(self.tick()), 1)
            self.bot.store.close()
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.bot.store = Store(path)
            self.assertEqual(self.tick(), [])
            self.bot.store.close()

    def test_run_writes_a_report_without_personal_data(self):
        self.say(f"/watch {A}", chat=987654321)
        with tempfile.TemporaryDirectory() as d:
            self.bot.run(d, rounds=1)
            with open(os.path.join(d, "guardian-bot", "latest.json"), encoding="utf-8") as f:
                raw = f.read()
        self.assertEqual(validate_report(json.loads(raw)), [])
        self.assertEqual(json.loads(raw)["summary"]["watches"], 1)
        self.assertNotIn("987654321", raw)
        self.assertNotIn(A, raw)

    def test_rejected_token_stops_the_bot(self):
        for code in (401, 404):
            def refuse(*_a):
                raise TelegramError("Unauthorized", code)
            self.telegram.updates = refuse
            with tempfile.TemporaryDirectory() as d, self.assertRaises(SystemExit):
                self.bot.run(d, rounds=1)


class TestTelegramClient(unittest.TestCase):
    def test_errors_never_contain_the_token(self):
        def http(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 429, "x", {}, io.BytesIO(
                b'{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":9}}'))

        def broken(request, timeout=None):
            raise OSError(f"cannot open {request.full_url}")
        for opener, code, retry in ((http, 429, 9), (broken, None, 0)):
            with self.assertRaises(TelegramError) as caught:
                TelegramClient(TOKEN, opener=opener).send(1, "x")
            e = caught.exception
            self.assertEqual((e.code, e.retry_after), (code, retry))
            self.assertNotIn("AAAA", str(e))
            self.assertIsNone(e.__cause__)
            self.assertTrue(e.__suppress_context__)

    def test_malformed_token(self):
        for token in ("", None, "abc", "123:short"):
            with self.assertRaises(ValueError):
                TelegramClient(token)

    def test_gone_chats(self):
        self.assertTrue(TelegramError("Forbidden", 403).chat_gone)
        self.assertTrue(TelegramError("Bad Request: chat not found", 400).chat_gone)
        self.assertFalse(TelegramError("Bad Request: message is too long", 400).chat_gone)


class TestAaveReader(unittest.TestCase):
    def test_malformed_block(self):
        chain = FakeChain()
        chain.call = lambda *_: None
        with self.assertRaises(RpcUnavailable):
            aave.read_accounts(chain, [A])


if __name__ == "__main__":
    unittest.main()
