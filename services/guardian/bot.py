"""Position Guardian Telegram bot. Watches Aave V3 on Ethereum, Arbitrum and
Base, read-only. Each address is watched on every market.

One process, one thread: wait for commands, and check every watched address on
a fixed interval. State is saved only after Telegram accepts a message, so a
failed send is retried at the next check. A crash between the two can repeat a
message but cannot lose one. Liquidations and interruptions are queued in the
database and stay there until Telegram accepts them.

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
from typing import Any, Callable, Dict, List, Optional, Set

from services.common.networks import NETWORKS
from services.common.report import Provenance, build_report, write_report
from services.common.rpc import RpcClient, RpcError, RpcUnavailable, client_for
from services.guardian import aave, messages
from services.guardian.risk import (
    CLOCK_TOLERANCE_SECONDS, LEVEL_CRITICAL, LEVEL_DANGER, LEVEL_NO_DEBT, LEVEL_WATCH, AlertPolicy, Assessment, Thresholds,
    assess_health_factor, decide_alert,
)
from services.guardian.store import Chat, Store, Watch
from services.guardian.telegram import TelegramClient, TelegramError

SERVICE = "guardian-bot"
TOKEN_VARIABLE = "MIR_TELEGRAM_BOT_TOKEN"
CHECK_SECONDS = 300
POLL_SECONDS = 25
MAX_PER_CHAT = 3
MAX_WATCHES = 500
COMMANDS_PER_MINUTE = 10
MAX_MISSES = 3                # Telegram failures in a row before a round is abandoned
INTERRUPTION_SECONDS = 3600   # a longer pause between checks is reported to users
LIQUIDATIONS_MARKER = "liquidations_block"
MIN_LOG_SPAN = 10
MAX_LOG_REQUESTS = 40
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


class MarketReader:
    """One market with its connection and what was learned about that connection."""

    def __init__(self, market: aave.Market, rpc: RpcClient):
        self.market, self.rpc = market, rpc
        self.chain_checked = False
        self.log_span = market.log_span
        # Ethereum keeps the name used before there were several markets.
        self.marker = LIQUIDATIONS_MARKER if market.key == "ethereum" else f"{LIQUIDATIONS_MARKER}:{market.key}"


class Bot:
    def __init__(self, store: Store, telegram: TelegramClient, rpcs: Dict[str, RpcClient], clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.store, self.telegram, self.clock, self.sleep = store, telegram, clock, sleep
        self.markets = [MarketReader(aave.MARKETS[key], rpc) for key, rpc in rpcs.items()]
        self.gone: Set[int] = set()       # chats that blocked the bot during this check
        self.misses = 0                   # Telegram failures in a row during this check
        self.recent: Dict[int, deque] = defaultdict(deque)
        self.stats = {"sent": 0, "sendFailures": 0, "readFailures": 0}

    # reading ---------------------------------------------------------------
    def read(self, reader: MarketReader, owners: List[str]) -> Optional[aave.Snapshot]:
        """None when the chain cannot be read, which callers treat as unknown."""
        if not owners:
            return None
        try:
            if not reader.chain_checked:  # the same address on another chain is another position
                reader.rpc.require_chain(NETWORKS[reader.market.network].chain_id)
                reader.chain_checked = True
            return aave.read_accounts(reader.rpc, owners, reader.market.pool)
        except (RpcUnavailable, RpcError):
            self.stats["readFailures"] += 1
            return None

    def assess(self, reading: Optional[aave.Reading], previous: Optional[str]) -> Assessment:
        if reading is None:
            return assess_health_factor(None)
        return assess_health_factor(reading.health_factor, previous_level=previous, has_debt=reading.has_debt,
                                    observed_at=reading.observed_at, now=int(self.clock()))

    # sending ---------------------------------------------------------------
    def send(self, chat_id: int, text: str) -> bool:
        for attempt in range(2):
            try:
                self.telegram.send(chat_id, text)
            except TelegramError as e:
                if e.chat_gone:
                    self.store.delete_chat(chat_id)  # the user blocked the bot: keep nothing
                    self.gone.add(chat_id)
                    return False
                if e.code == 429 and attempt == 0:
                    self.sleep(min(30, max(1, e.retry_after)))
                    continue
                self.stats["sendFailures"] += 1
                # Only failures of Telegram itself count towards giving up on a
                # round. A message refused for its content must not stop others.
                if e.code is None or e.code == 429 or e.code >= 500:
                    self.misses += 1
                return False
            self.stats["sent"] += 1
            self.misses = 0
            return True
        return False

    # periodic check ----------------------------------------------------------
    def check(self) -> None:
        now = int(self.clock())
        self.gone, self.misses = set(), 0
        watches = self.store.watches()
        self.note_interruption(watches, now)
        snapshots: Dict[str, Optional[aave.Snapshot]] = {}
        for reader in self.markets:
            snapshot = snapshots[reader.market.key] = self.read(reader, sorted({w.owner for w in watches}))
            if snapshot:
                self.warn_about_clock(now - snapshot.observed_at)
            self.note_liquidations(reader, watches, snapshot)
        for number, chat_id, text in self.store.queued():
            if self.misses < MAX_MISSES and chat_id not in self.gone and self.send(chat_id, text):
                self.store.dequeue(number)
        # Read again: the steps above can reset state or remove a chat.
        for w in [w for reader in self.markets for w in self.store.watches(market=reader.market.key)]:
            if self.misses >= MAX_MISSES:
                break  # Telegram is unreachable, and each try can take 20 seconds; the next check retries
            if w.chat.chat_id in self.gone:
                continue
            try:
                self.check_one(w, snapshots[w.market])
            except Exception as e:  # one bad record must not silence everyone after it
                print(f"one watch failed: {type(e).__name__}", file=sys.stderr, flush=True)
        self.store.set("last_check", str(now))

    def check_one(self, w: Watch, snapshot: Optional[aave.Snapshot]) -> None:
        reading = snapshot.accounts.get(w.owner) if snapshot else None
        assessment = self.assess(reading, w.previous_level)
        if not assessment.known and w.previous_level == LEVEL_NO_DEBT:
            return  # nothing was at risk here, so an unreachable market is not worth a message
        decision = decide_alert(w.state, assessment, int(self.clock()), AlertPolicy(minimum_level=w.chat.minimum_level))
        level = assessment.level if assessment.known else w.previous_level
        if decision.alert:
            observed = reading.observed_at if reading else None
            text = "\n\n".join(messages.render(decision.alert, assessment, aave.MARKETS[w.market].protocol, w.owner, observed, lang)
                               for lang in messages.languages_for(w.chat.language))
            if not self.send(w.chat.chat_id, text):
                return
        if (level, decision.state) != (w.previous_level, w.state):
            self.store.save_state(w, level, decision.state)

    def note_interruption(self, watches: List[Watch], now: int) -> None:
        """After the bot was off (or the computer asleep), says so to everyone it should have been watching."""
        last = int(self.store.get("last_check", "0"))
        if last and now - last >= INTERRUPTION_SECONDS:
            chats = {w.chat.chat_id: w.chat.language for w in watches}
            self.store.queue([(chat_id, messages.interruption(last, now, language)) for chat_id, language in chats.items()],
                             "last_check", now)

    def note_liquidations(self, reader: MarketReader, watches: List[Watch], snapshot: Optional[aave.Snapshot]) -> None:
        """Tells users about liquidations since the last check. The health factor
        alone cannot: it rises after a liquidation, which looks like good news."""
        if not watches:
            self.store.set(reader.marker, "0")  # start afresh when somebody watches again
        if not watches or not snapshot:
            return
        market = reader.market
        last, seen = snapshot.block - market.settled_blocks, int(self.store.get(reader.marker, "0"))
        if not seen:
            self.store.set(reader.marker, str(last))
            return
        start = max(seen + 1, last - market.log_blocks + 1)
        for _ in range(MAX_LOG_REQUESTS):
            if start > last:
                return
            end = min(last, start + reader.log_span - 1)
            try:
                events = aave.read_liquidations(reader.rpc, start, end, market.pool)
            except (RpcUnavailable, RpcError) as e:
                if reader.log_span > MIN_LOG_SPAN and (isinstance(e, RpcError) or e.code in (400, 403, 413)):
                    reader.log_span = max(MIN_LOG_SPAN, reader.log_span // 5)  # some providers allow only short ranges
                    continue
                self.stats["readFailures"] += 1
                print(f"liquidations could not be read: {type(e).__name__}", file=sys.stderr, flush=True)
                return  # the marker stays, so the next check covers these blocks
            found: Dict[str, List[aave.Liquidation]] = defaultdict(list)
            for event in events:
                found[event.owner].append(event)
            hit = [w for w in watches if w.owner in found]
            self.store.queue([(w.chat.chat_id, messages.liquidation(
                market.protocol, w.owner, found[w.owner][-1].tx_hash, len(found[w.owner]), w.chat.language,
                market.explorer)) for w in hit], reader.marker, end, [(w.chat.chat_id, w.owner, market.key) for w in hit])
            start = end + 1

    @staticmethod
    def warn_about_clock(age: int) -> None:
        if age > Thresholds().max_data_age_seconds or age < -CLOCK_TOLERANCE_SECONDS:
            print(f"The latest block is {abs(age) // 60} minutes {'behind' if age > 0 else 'ahead of'} this computer's "
                  "clock, so every position is treated as unknown. Check the clock.", file=sys.stderr, flush=True)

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
        found: Dict[str, List[tuple]] = {w.owner: [] for w in watches}
        for reader in self.markets:
            snapshot = self.read(reader, list(found))
            for w in self.store.watches(chat.chat_id, reader.market.key):
                if w.owner in found:
                    reading = snapshot.accounts.get(w.owner) if snapshot else None
                    found[w.owner].append((reader.market, self.assess(reading, w.previous_level),
                                           snapshot.observed_at if snapshot else None))
        parts = []
        for owner, rows in found.items():
            shown = [(m.protocol, a, at) for m, a, at in rows if a.level != LEVEL_NO_DEBT]
            empty = [(m.chain, a, at) for m, a, at in rows if a.level == LEVEL_NO_DEBT]
            if empty:  # one line for every market where this address owes nothing
                shown.append((f"Aave V3 ({', '.join(chain for chain, _, _ in empty)})", empty[0][1],
                              min(at for _, _, at in empty)))
            parts += [messages.render_status(a, protocol, owner, at, chat.language) for protocol, a, at in shown]
        return "\n\n".join(parts)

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
                                  3 * CHECK_SECONDS, {"checkSeconds": CHECK_SECONDS, "markets": [r.market.protocol for r in self.markets]},
                                  summary=summary, status="ok",
                                  caveats=["Counts only. Chat IDs and addresses are never written to this report.",
                                           "A stale report means the bot has stopped and nobody is being alerted."]), out_dir)

    def run(self, out_dir: str, rounds: Optional[int] = None) -> None:
        next_check, failures = 0.0, 0
        while rounds is None or rounds > 0:
            rounds = None if rounds is None else rounds - 1
            now = self.clock()
            # The second condition covers a clock that was set back.
            if now >= next_check or next_check - now > CHECK_SECONDS:
                next_check = now + CHECK_SECONDS
                try:
                    self.check()
                    self.write_status(out_dir)
                except Exception as e:
                    print(f"check failed: {type(e).__name__}", file=sys.stderr, flush=True)
            try:
                self.poll(max(1, min(POLL_SECONDS, int(next_check - self.clock()))))
                failures = 0
            except TelegramError as e:
                if e.code in (401, 404):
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
        telegram = TelegramClient(os.environ.get(TOKEN_VARIABLE, "").strip())
    except ValueError:
        print(f"Set {TOKEN_VARIABLE} to the token from @BotFather.", file=sys.stderr)
        return 2
    bot = Bot(Store(a.db), telegram, {key: client_for(m.network, timeout=8, retries=1) for key, m in aave.MARKETS.items()})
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
