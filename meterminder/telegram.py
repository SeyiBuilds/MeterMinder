"""Telegram: the household's interface. Messages in, live status, approvals and the kill switch.

TelegramAPI talks to the real Bot API. FakeTelegram keeps an inbox and outbox in files so
mock mode and tests behave the same way with no bot token.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol


class TelegramError(Exception):
    pass


class Bot(Protocol):
    def get_updates(self, offset: int | None) -> list[dict[str, Any]]: ...
    def send(self, chat_id: int, text: str, buttons: list[list[dict[str, str]]] | None = None) -> int | None: ...
    def edit(self, chat_id: int, message_id: int, text: str) -> None: ...
    def answer_callback(self, callback_id: str, text: str) -> None: ...


class TelegramAPI:
    def __init__(self, token: str, timeout: float = 15):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._timeout = timeout

    def _call(self, method: str, payload: dict[str, Any]) -> Any:
        request = urllib.request.Request(self._base + method, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("description", "")
            except ValueError:
                detail = ""
            raise TelegramError(f"{method} failed: HTTP {exc.code} {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise TelegramError(f"{method} failed: {type(exc).__name__}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method} failed: {data.get('description')}")
        return data.get("result")

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe", {})

    def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload) or []

    def send(self, chat_id: int, text: str, buttons=None) -> int | None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        result = self._call("sendMessage", payload)
        return result.get("message_id") if isinstance(result, dict) else None

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self._call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]})
        except TelegramError as exc:
            if "not modified" not in str(exc):
                raise

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})


class FakeTelegram:
    """File-backed stand-in. `say()` and `tap()` queue updates as if a person sent them."""

    def __init__(self, directory: str | Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.inbox = self.dir / "telegram_inbox.jsonl"
        self.outbox = self.dir / "telegram_outbox.jsonl"

    def _queue(self, update: dict[str, Any]) -> None:
        existing = self._read(self.inbox)
        update["update_id"] = (max((u["update_id"] for u in existing), default=0) + 1)
        with self.inbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(update) + "\n")

    def say(self, user_id: int, text: str, name: str = "Household") -> None:
        self._queue({"message": {"from": {"id": user_id, "first_name": name}, "chat": {"id": user_id}, "text": text}})

    def tap(self, user_id: int, data: str) -> None:
        cb: dict[str, Any] = {"id": f"cb{user_id}", "from": {"id": user_id}, "data": data}
        for m in reversed(self._read(self.outbox)):
            if m.get("op") == "send" and any(b.get("callback_data") == data for row in (m.get("buttons") or []) for b in row):
                cb["message"] = {"chat": {"id": m["chat_id"]}, "message_id": m["message_id"], "text": m["text"]}
                break
        self._queue({"callback_query": cb})

    @staticmethod
    def _read(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        return [u for u in self._read(self.inbox) if offset is None or u["update_id"] >= offset]

    def _out(self, record: dict[str, Any]) -> None:
        with self.outbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def send(self, chat_id: int, text: str, buttons=None) -> int | None:
        message_id = len(self._read(self.outbox)) + 1
        self._out({"op": "send", "chat_id": chat_id, "message_id": message_id, "text": text, "buttons": buttons})
        return message_id

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        self._out({"op": "edit", "chat_id": chat_id, "message_id": message_id, "text": text})

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._out({"op": "answer", "callback_id": callback_id, "text": text})

    def messages(self) -> list[dict[str, Any]]:
        return self._read(self.outbox)
