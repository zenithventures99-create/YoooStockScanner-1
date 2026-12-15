"""Telegram Bot API delivery transport for Project Artha.
send(text) signature: the chat id is bound at construction, matching
artha.state.deliver_alert which calls transport.send(part_text).
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, List, Optional

OUTCOME_SENT = "SENT"
OUTCOME_RETRYABLE = "FAILED_RETRYABLE"
OUTCOME_PERMANENT = "FAILED_PERMANENT"
OUTCOME_UNKNOWN = "DELIVERY_UNKNOWN"


class TelegramError(RuntimeError):
    pass


@dataclass
class SendResult:
    outcome: str
    message_id: Optional[int] = None
    detail: str = ""
    retry_after: Optional[int] = None

    def __post_init__(self) -> None:
        if self.outcome not in (OUTCOME_SENT, OUTCOME_RETRYABLE,
                                OUTCOME_PERMANENT, OUTCOME_UNKNOWN):
            raise TelegramError("invalid outcome: {}".format(self.outcome))
        if self.outcome == OUTCOME_SENT and self.message_id is None:
            raise TelegramError("SENT outcome must carry a message_id")
        if self.outcome != OUTCOME_SENT and self.message_id is not None:
            raise TelegramError("non-SENT outcome must not carry message_id")


class FakeTransport:
    """Offline test transport with scripted responses."""

    def __init__(self, script: Optional[List[Any]] = None):
        self.script = list(script or [])
        self.sent: List[str] = []
        self._i = 0

    def send(self, text: str) -> SendResult:
        self.sent.append(text)
        if self._i < len(self.script):
            item = self.script[self._i]
            self._i += 1
            if isinstance(item, Exception):
                raise item
            if isinstance(item, SendResult):
                return item
            raise TelegramError("script item must be SendResult or Exception")
        return SendResult(outcome=OUTCOME_SENT, message_id=1000 + self._i)


class LiveTelegramTransport:
    def __init__(self, token: str, chat_id: str, timeout: int = 30):
        if not token or not chat_id:
            raise TelegramError("BOT_TOKEN and CHAT_ID required")
        self.token = token
        self.chat_id = chat_id
        self.timeout = timeout
        self.api_url = "https://api.telegram.org/bot{}/sendMessage".format(token)

    def send(self, text: str) -> SendResult:
        payload = json.dumps(
            {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        ).encode("utf-8")
        req = urllib.request.Request(
            self.api_url, data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                message_id = data.get("result", {}).get("message_id")
                if message_id is None:
                    return SendResult(outcome=OUTCOME_UNKNOWN,
                                      detail="ok=true but no message_id")
                return SendResult(outcome=OUTCOME_SENT, message_id=int(message_id))
            return SendResult(outcome=OUTCOME_PERMANENT,
                              detail=str(data.get("description", ""))[:300])
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            retry_after = None
            desc = ""
            try:
                j = json.loads(body) if body else {}
                params = j.get("parameters") or {}
                if "retry_after" in params:
                    retry_after = int(params.get("retry_after"))
                desc = str(j.get("description") or "")
            except Exception:
                desc = body[:200]
            if exc.code == 429:
                return SendResult(outcome=OUTCOME_RETRYABLE,
                                  detail=("429 rate limit" + (": " + desc if desc else ""))[:300],
                                  retry_after=retry_after)
            if exc.code in (400, 401, 403, 404):
                return SendResult(outcome=OUTCOME_PERMANENT,
                                  detail=("HTTP {} {}".format(exc.code, desc)).strip()[:300])
            return SendResult(outcome=OUTCOME_UNKNOWN,
                              detail=("HTTP {} {}".format(exc.code, desc)).strip()[:300])
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            return SendResult(outcome=OUTCOME_UNKNOWN, detail=str(exc)[:200])
        except Exception as exc:
            return SendResult(outcome=OUTCOME_UNKNOWN,
                              detail="unexpected: {}".format(type(exc).__name__))


def get_transport(live: bool = False) -> Any:
    token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()
    if live:
        if not token or not chat_id:
            raise TelegramError("BOT_TOKEN and CHAT_ID are required for live delivery")
        return LiveTelegramTransport(token, chat_id)
    if os.environ.get("ARTHA_FAKE_TRANSPORT", "").strip() == "1":
        return FakeTransport()
    raise TelegramError(
        "FakeTransport is only allowed when ARTHA_FAKE_TRANSPORT=1 is explicitly set")


__all__ = [
    "OUTCOME_SENT", "OUTCOME_RETRYABLE", "OUTCOME_PERMANENT", "OUTCOME_UNKNOWN",
    "TelegramError", "SendResult", "FakeTransport", "LiveTelegramTransport",
    "get_transport",
]
