"""Telegram Bot API delivery transport for Project Artha."""
from __future__ import annotations
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, List, Optional

class TelegramError(RuntimeError): pass

OUTCOME_SENT = "SENT"
OUTCOME_RETRYABLE = "FAILED_RETRYABLE"
OUTCOME_PERMANENT = "FAILED_PERMANENT"
OUTCOME_UNKNOWN = "DELIVERY_UNKNOWN"

@dataclass
class SendResult:
    outcome: str
    message_id: Optional[int] = None
    detail: str = ""
    retry_after: Optional[int] = None

class FakeTransport:
    def __init__(self, script: Optional[List[Any]] = None):
        self.script = list(script or [])
        self.sent: List[str] = []
        self._i = 0

    def send(self, chat_id: str, text: str) -> SendResult:
        self.sent.append(text)
        if self._i < len(self.script):
            item = self.script[self._i]
            self._i += 1
            if isinstance(item, Exception): raise item
            if isinstance(item, SendResult): return item
        return SendResult(outcome=OUTCOME_SENT, message_id=999999 + self._i)

class LiveTelegramTransport:
    def __init__(self, token: str, timeout: int = 30):
        self.token = token
        self.timeout = timeout
        self.api_url = f"https://api.telegram.org/bot{token}/sendMessage"

    def send(self, chat_id: str, text: str) -> SendResult:
        payload = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode("utf-8")
        req = urllib.request.Request(self.api_url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    msg_id = data.get("result", {}).get("message_id")
                    if msg_id is None: return SendResult(outcome=OUTCOME_UNKNOWN, detail="missing message_id")
                    return SendResult(outcome=OUTCOME_SENT, message_id=int(msg_id))
                return SendResult(outcome=OUTCOME_PERMANENT, detail=data.get("description", "unknown"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429: return SendResult(outcome=OUTCOME_RETRYABLE, detail="429 rate limit")
            if exc.code in (400, 401, 403, 404): return SendResult(outcome=OUTCOME_PERMANENT, detail=f"HTTP {exc.code}")
            return SendResult(outcome=OUTCOME_UNKNOWN, detail=f"HTTP {exc.code}")
        except Exception as exc:
            return SendResult(outcome=OUTCOME_UNKNOWN, detail=f"{type(exc).__name__}: {exc}")

def get_transport(live: bool = False) -> Any:
    token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()
    if live:
        if not token or not chat_id:
            raise TelegramError("BOT_TOKEN and CHAT_ID are required for live delivery")
        return LiveTelegramTransport(token)
    if os.environ.get("ARTHA_FAKE_TRANSPORT", "").strip() == "1":
        return FakeTransport()
    raise TelegramError("FakeTransport is only allowed when ARTHA_FAKE_TRANSPORT=1 is explicitly set")