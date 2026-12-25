"""SQLite storage for the Guardian bot: the chat ID, the watched addresses,
the user's settings, what they were last told and notices not delivered yet."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

from services.guardian.risk import LEVEL_DANGER, AlertState

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
  chat_id INTEGER PRIMARY KEY, language TEXT NOT NULL DEFAULT 'both',
  minimum_level TEXT NOT NULL DEFAULT 'DANGER');
CREATE TABLE IF NOT EXISTS watches (
  chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, owner TEXT NOT NULL,
  PRIMARY KEY (chat_id, owner));
CREATE TABLE IF NOT EXISTS states (
  chat_id INTEGER NOT NULL, owner TEXT NOT NULL, market TEXT NOT NULL,
  previous_level TEXT, told_level TEXT, told_distance INTEGER, last_alert_at INTEGER,
  blind_since INTEGER, blind_told INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (chat_id, owner, market),
  FOREIGN KEY (chat_id, owner) REFERENCES watches (chat_id, owner) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
# Version 0 kept one alert state inside each watch, for Ethereum only.
MIGRATE_0_TO_1 = """
BEGIN;
INSERT INTO states SELECT chat_id, owner, 'ethereum', previous_level, told_level, told_distance, last_alert_at,
  blind_since, blind_told FROM watches ORDER BY rowid;
CREATE TABLE new_watches (
  chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, owner TEXT NOT NULL,
  PRIMARY KEY (chat_id, owner));
INSERT INTO new_watches (chat_id, owner) SELECT chat_id, owner FROM watches ORDER BY rowid;
DROP TABLE watches;
ALTER TABLE new_watches RENAME TO watches;
COMMIT;
"""
VERSION = 1


@dataclass(frozen=True)
class Chat:
    chat_id: int
    language: str = "both"
    minimum_level: str = LEVEL_DANGER


@dataclass(frozen=True)
class Watch:
    chat: Chat
    owner: str
    market: str
    previous_level: Optional[str]
    state: AlertState


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)
            # Created private: the file links Telegram chats to wallet addresses.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA secure_delete = ON")
        if self.db.execute("PRAGMA user_version").fetchone()[0] > VERSION:
            raise ValueError("this database was written by a newer version of the bot")
        self.db.executescript(SCHEMA)
        # Decided by the table itself, so an interrupted migration is simply repeated.
        if "previous_level" in {row[1] for row in self.db.execute("PRAGMA table_info(watches)")}:
            self.db.executescript(MIGRATE_0_TO_1)  # foreign keys are still off, as rebuilding a table needs
        self.db.execute(f"PRAGMA user_version = {VERSION}")
        self.db.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.db.close()

    # chats ---------------------------------------------------------------
    def chat(self, chat_id: int) -> Chat:
        row = self.db.execute("SELECT chat_id, language, minimum_level FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return Chat(*row) if row else Chat(chat_id)

    def save_chat(self, chat: Chat) -> None:
        with self.db:
            self.db.execute("INSERT INTO chats VALUES (?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                            "language = excluded.language, minimum_level = excluded.minimum_level",
                            (chat.chat_id, chat.language, chat.minimum_level))

    def delete_chat(self, chat_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM chats WHERE chat_id = ?", (chat_id,))

    # watches -------------------------------------------------------------
    def add_watch(self, chat: Chat, owner: str) -> None:
        self.save_chat(chat)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO watches (chat_id, owner) VALUES (?, ?)", (chat.chat_id, owner))

    def remove_watch(self, chat_id: int, owner: str) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM watches WHERE chat_id = ? AND owner = ?", (chat_id, owner)).rowcount > 0

    def watches(self, chat_id: Optional[int] = None, market: str = "ethereum") -> List[Watch]:
        """Every watched address, with its alert state in one market."""
        rows = self.db.execute(
            "SELECT c.chat_id, c.language, c.minimum_level, w.owner, s.previous_level, s.told_level, s.told_distance, "
            "s.last_alert_at, s.blind_since, s.blind_told FROM watches w JOIN chats c USING (chat_id) "
            "LEFT JOIN states s ON s.chat_id = w.chat_id AND s.owner = w.owner AND s.market = :market "
            "WHERE :chat IS NULL OR c.chat_id = :chat ORDER BY w.rowid", {"chat": chat_id, "market": market}).fetchall()
        return [Watch(Chat(*r[:3]), r[3], market, r[4], AlertState(r[5], r[6], r[7], r[8], bool(r[9]))) for r in rows]

    def save_state(self, watch: Watch, previous_level: Optional[str], state: AlertState) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (watch.chat.chat_id, watch.owner, watch.market, previous_level, state.level,
                             state.distance_bps, state.last_alert_at, state.blind_since, int(state.blind_told)))

    def counts(self) -> dict:
        one = lambda q: self.db.execute(q).fetchone()[0]
        return {"users": one("SELECT COUNT(DISTINCT chat_id) FROM watches"), "watches": one("SELECT COUNT(*) FROM watches")}

    # one-off notices -------------------------------------------------------
    def queue(self, notices: Iterable[Tuple[int, str]], marker: str, value: int,
              reset: Iterable[Tuple[int, str, str]] = ()) -> None:
        """Queues (chat_id, text) notices and moves a progress marker in one
        transaction, so a crash can neither lose nor repeat an event. Alert
        state is cleared for each (chat_id, owner, market) in `reset`."""
        with self.db:
            self.db.executemany("INSERT INTO outbox (chat_id, text) VALUES (?, ?)", list(notices))
            self.db.executemany("UPDATE states SET previous_level = NULL, told_level = NULL, told_distance = NULL, "
                                "last_alert_at = NULL WHERE chat_id = ? AND owner = ? AND market = ?", list(reset))
            self._put(marker, str(value))

    def queued(self) -> List[Tuple[int, int, str]]:
        return self.db.execute("SELECT id, chat_id, text FROM outbox ORDER BY id").fetchall()

    def dequeue(self, number: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE id = ?", (number,))

    # meta ----------------------------------------------------------------
    def get(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        with self.db:
            self._put(key, value)

    def _put(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
