"""Position Guardian Telegram bot. Watches Aave V3 on Ethereum, read-only.

One process, one thread: wait for commands, and check every watched address on
a fixed interval. State is saved only after Telegram accepts a message, so a
failed send is retried at the next check. A crash between the two can repeat a
message but cannot lose one.

Logs and the service report contain counts only, never chat IDs or addresses.

    MIR_TELEGRAM_BOT_TOKEN=... python -m services.guardian.bot
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections import defaultdict, deque
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from services.common.report import Provenance, build_report, write_report
from services.common.rpc import RpcClient, RpcError, RpcUnavailable
from services.guardian import aave, messages
from services.guardian.risk import (
    LEVEL_CRITICAL, LEVEL_DANGER, LEVEL_WATCH, AlertPolicy, Assessment, assess_health_factor,
    decide_alert,
)
from services.guardian.store import Chat, Store
from services.guardian.telegram import TelegramClient, TelegramError

SERVICE = "guardian-bot"
TOKEN_VARIABLE = "MIR_TELEGRAM_BOT_TOKEN"
CHECK_SECONDS = 300
POLL_SECONDS = 25
MAX_PER_CHAT = 3
MAX_WATCHES = 500
COMMANDS_PER_MINUTE = 10
ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
PRIVATE_KEY = re.compile(r"(?<![0-9a-fA-Fx])(?:0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])")
LEVELS = {"watch": LEVEL_WATCH, "danger": LEVEL_DANGER, "critical": LEVEL_CRITICAL}
MENU = {
    "ar": {"watch": "مراقبة عنوان", "list": "الحالة الآن", "unwatch": "إيقاف مراقبة عنوان", "level": "بداية التنبيه",
           "lang": "اللغة", "delete": "حذف كل بياناتي", "help": "المساعدة"},
    "en": {"watch": "Watch an address", "list": "State now", "unwatch": "Stop watching", "level": "Where alerts start",
           "lang": "Language", "delete": "Delete all my data", "help": "Help"},
}


def looks_like_secret(text: str) -> bool:
    words = re.findall(r"[a-z]+", text.lower())
    return bool(PRIVATE_KEY.search(text)) or (len(words) in (12, 15, 18, 21, 24) and len(text.split()) == len(words))


class Bot:
    def __init__(self, store: Store, telegram: TelegramClient, rpc: RpcClient, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.store, self.telegram, self.rpc, self.clock, self.sleep = store, telegram, rpc, clock, sleep
        self.chain_checked = False
        self.recent: Dict[int, deque] = defaultdict(deque)
        self.stats = {"sent": 0, "sendFailures": 0, "readFailures": 0}

    # reading ---------------------------------------------------------------
    def read(self, owners: List[str]) -> Dict[str, aave.Reading]:
        """An unreachable chain gives an empty result, which callers treat as unknown."""
        if not owners:
            return {}
        try:
            if not self.chain_checked:  # the same address on another chain is another position
                self.rpc.require_chain(aave.CHAIN_ID)
                self.chain_checked = True
            return aave.read_accounts(self.rpc, owners)
        except (RpcUnavailable, RpcError):
            self.stats["readFailures"] += 1
            return {}

    def assess(self, reading: Optional[aave.Reading], previous: Optional[str]) -> Assessment:
        if reading is None:
            return assess_health_factor(None)
        return assess_health_factor(reading.health_factor, previous_level=previous, has_debt=reading.has_debt,
                                    observed_at=reading.observed_at, now=int(self.clock()))

    # sending ---------------------------------------------------------------
    def send(self, chat_id: int, text: str) -> bool:
        try:
            self.telegram.send(chat_id, text)
        except TelegramError as e:
            if e.chat_gone:
                self.store.delete_chat(chat_id)  # the user blocked the bot: keep nothing
            else:
                self.stats["sendFailures"] += 1
                if e.code == 429:
                    self.sleep(min(30, max(1, e.retry_after)))
            return False
        self.stats["sent"] += 1
        return True

    # periodic check ----------------------------------------------------------
    def check(self) -> None:
        watches = self.store.watches()
        readings = self.read(sorted({w.owner for w in watches}))
        gone = set()
        for w in watches:
            if w.chat.chat_id in gone:
                continue
            reading = readings.get(w.owner)
            assessment = self.assess(reading, w.previous_level)
            decision = decide_alert(w.state, assessment, int(self.clock()), AlertPolicy(minimum_level=w.chat.minimum_level))
            level = assessment.level if assessment.known else w.previous_level
            if decision.alert:
                observed = reading.observed_at if reading else None
                text = "\n\n".join(messages.render(decision.alert, assessment, aave.PROTOCOL, w.owner, observed, lang)
                                   for lang in messages.languages_for(w.chat.language))
                if not self.send(w.chat.chat_id, text):
                    if not self.store.watches(w.chat.chat_id):
                        gone.add(w.chat.chat_id)
                    continue
            if (level, decision.state) != (w.previous_level, w.state):
                self.store.save_state(w, level, decision.state)

    # commands ----------------------------------------------------------------
    def handle(self, update: Dict[str, Any]) -> None:
        message = update.get("message") or {}
        chat_info, text = message.get("chat") or {}, message.get("text")
        chat_id = chat_info.get("id")
        # Private chats only, so addresses are not shown to a group.
        if chat_info.get("type") != "private" or not isinstance(chat_id, int) or not isinstance(text, str):
            return
        chat = self.store.chat(chat_id)
        now, times = self.clock(), self.recent[chat_id]
        while times and now - times[0] > 60:
            times.popleft()
        times.append(now)
        if len(times) > COMMANDS_PER_MINUTE:
            if len(times) == COMMANDS_PER_MINUTE + 1:
                self.send(chat_id, messages.reply("slow", chat.language))
            return
        answer = self.command(chat, text.strip()[:500])
        if answer:
            self.send(chat_id, answer)

    def command(self, chat: Chat, text: str) -> str:
        if looks_like_secret(text):
            return messages.reply("secret", chat.language)
        name, _, argument = text.partition(" ")
        name, argument = name.split("@")[0].lower(), argument.strip()
        if ADDRESS.match(text):
            name, argument = "/watch", text
        if name in ("/start", "/help"):
            return messages.reply("help", chat.language)
        if name == "/watch":
            return self.watch(chat, argument)
        if name == "/unwatch":
            if not ADDRESS.match(argument):
                return messages.reply("bad_address", chat.language)
            removed = self.store.remove_watch(chat.chat_id, argument.lower())
            return messages.reply("stopped" if removed else "not_watched", chat.language)
        if name in ("/list", "/status"):
            return self.status(chat)
        if name == "/level":
            level = LEVELS.get(argument.lower())
            if not level:
                return messages.reply("level_usage", chat.language)
            self.store.save_chat(replace(chat, minimum_level=level))
            return messages.level_reply(level, chat.language)
        if name == "/lang":
            if argument.lower() not in ("ar", "en", "both"):
                return messages.reply("lang_usage", chat.language)
            self.store.save_chat(replace(chat, language=argument.lower()))
            return messages.reply("lang_set", argument.lower())
        if name == "/delete":
            self.store.delete_chat(chat.chat_id)
            return messages.reply("deleted", chat.language)
        return messages.reply("unknown", chat.language)

    def watch(self, chat: Chat, argument: str) -> str:
        if not ADDRESS.match(argument):
            return messages.reply("bad_address", chat.language)
        owner = argument.lower()
        current = self.store.watches(chat.chat_id)
        if owner not in {w.owner for w in current}:
            if len(current) >= MAX_PER_CHAT:
                return messages.reply("limit", chat.language, n=MAX_PER_CHAT)
            if self.store.counts()["watches"] >= MAX_WATCHES:
                return messages.reply("full", chat.language)
            self.store.add_watch(chat, owner)
        return messages.reply("watching", chat.language) + "\n\n" + self.status(chat, owner)

    def status(self, chat: Chat, only: Optional[str] = None) -> str:
        """Shows the state now. The stored alert state is not touched: the next
        check still sends its alert, so a status reply never replaces one."""
        watches = [w for w in self.store.watches(chat.chat_id) if only in (None, w.owner)]
        if not watches:
            return messages.reply("empty", chat.language)
        readings = self.read([w.owner for w in watches])
        return "\n\n".join(messages.render_status(
            self.assess(readings.get(w.owner), w.previous_level), aave.PROTOCOL, w.owner,
            readings[w.owner].observed_at if w.owner in readings else None, chat.language) for w in watches)

    # loop ----------------------------------------------------------------------
    def poll(self, wait: int) -> None:
        offset = int(self.store.get("offset", "0"))
        for update in self.telegram.updates(offset, wait):
            number = update.get("update_id")
            if not isinstance(number, int):
                continue
            try:
                self.handle(update)
            except Exception as e:  # one bad message must not stop alerts for everyone
                print(f"command failed: {type(e).__name__}", file=sys.stderr, flush=True)
            self.store.set("offset", str(number + 1))
        if len(self.recent) > 10_000:
            self.recent.clear()

    def write_status(self, out_dir: str) -> None:
        summary = {**self.store.counts(), **self.stats}
        write_report(build_report(SERVICE, "Position Guardian Telegram bot", Provenance.CHAIN_OBSERVED,
                                  3 * CHECK_SECONDS, {"checkSeconds": CHECK_SECONDS, "protocol": aave.PROTOCOL},
                                  summary=summary, status="ok",
                                  caveats=["Counts only. Chat IDs and addresses are never written to this report.",
                                           "A stale report means the bot has stopped and nobody is being alerted."]), out_dir)

    def run(self, out_dir: str, rounds: Optional[int] = None) -> None:
        next_check, failures = 0.0, 0
        while rounds is None or rounds > 0:
            rounds = None if rounds is None else rounds - 1
            if self.clock() >= next_check:
                next_check = self.clock() + CHECK_SECONDS
                try:
                    self.check()
                    self.write_status(out_dir)
                except Exception as e:
                    print(f"check failed: {type(e).__name__}", file=sys.stderr, flush=True)
            try:
                self.poll(max(1, min(POLL_SECONDS, int(next_check - self.clock()))))
                failures = 0
            except TelegramError as e:
                if e.code == 401:
                    raise SystemExit("Telegram rejected the bot token")
                failures += 1
                print(f"polling failed: {e}", file=sys.stderr, flush=True)
                self.sleep(min(60, e.retry_after or 2 ** min(failures, 6)))


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Position Guardian Telegram bot (read-only)")
    p.add_argument("--db", default=os.path.join("data", "guardian-bot.sqlite3"))
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    try:
        telegram = TelegramClient(os.environ.get(TOKEN_VARIABLE, ""))
    except ValueError:
        print(f"Set {TOKEN_VARIABLE} to the token from @BotFather.", file=sys.stderr)
        return 2
    bot = Bot(Store(a.db), telegram, RpcClient(retries=2))
    try:
        for language, menu in (("", MENU["en"]), ("ar", MENU["ar"])):
            telegram.set_commands(menu, language)
    except TelegramError as e:
        print(f"could not set the command menu: {e}", file=sys.stderr)
    print("Guardian bot is running. Press Ctrl+C to stop.", flush=True)
    try:
        bot.run(a.out_dir)
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
