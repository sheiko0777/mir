"""Minimal Telegram Bot API client. Standard library only.

The bot token is part of the request URL, so no error raised here includes the
URL, and exception chaining is suppressed.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

TOKEN = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,80}$")


class TelegramError(Exception):
    def __init__(self, reason: str, code: Optional[int] = None, retry_after: int = 0):
        super().__init__(reason)
        self.code, self.retry_after = code, retry_after

    @property
    def chat_gone(self) -> bool:
        """The user blocked the bot or deleted the chat."""
        text = str(self).lower()
        return self.code == 403 or (self.code == 400 and "chat not found" in text)


class TelegramClient:
    def __init__(self, token: str, opener=None, base: str = "https://api.telegram.org"):
        if not TOKEN.match(token or ""):
            raise ValueError("the Telegram bot token is missing or malformed")
        self._prefix = f"{base}/bot{token}/"
        self._open = opener or urllib.request.urlopen

    def _call(self, method: str, payload: Dict[str, Any], timeout: int = 20) -> Any:
        request = urllib.request.Request(self._prefix + method, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with self._open(request, timeout=timeout) as response:
                body = json.loads(response.read(8 * 1024 * 1024))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read(100_000))
            except (ValueError, OSError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            retry = (body.get("parameters") or {}).get("retry_after", 0)
            raise TelegramError(str(body.get("description", f"HTTP {e.code}"))[:200], e.code, int(retry)) from None
        except (OSError, ValueError) as e:
            raise TelegramError(type(e).__name__) from None
        if not isinstance(body, dict) or not body.get("ok"):
            raise TelegramError("unexpected response")
        return body.get("result")

    def updates(self, offset: int, wait: int) -> List[Dict[str, Any]]:
        return self._call("getUpdates", {"offset": offset, "timeout": wait, "allowed_updates": ["message"]}, wait + 15)

    def send(self, chat_id: int, text: str) -> None:
        self._call("sendMessage", {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}})

    def set_commands(self, commands: Dict[str, str], language: str = "") -> None:
        self._call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in commands.items()],
                                     "language_code": language})
