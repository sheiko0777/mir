"""Tests for the Guardian bot with a fake Telegram and a fake chain."""

import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error

from services.common.report import validate_report
from services.common.rpc import RpcError, RpcUnavailable
from services.guardian import aave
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
    def __init__(self, now=1_000_000):
        self.now, self.accounts, self.down, self.chain_id = now, {}, False, 1

    def require_chain(self, chain_id):
        if self.down or self.chain_id != chain_id:
            raise RpcUnavailable("unexpected chain id")

    def call(self, method, params):
        if self.down:
            raise RpcUnavailable("HTTP 503")
        return {"number": "0x10", "timestamp": hex(self.now)}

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
        self.bot = Bot(self.store, self.telegram, self.chain, clock=lambda: self.chain.now, sleep=self.slept.append)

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


class TestLoopAndStorage(BotCase):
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
        def refuse(*_a):
            raise TelegramError("Unauthorized", 401)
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
