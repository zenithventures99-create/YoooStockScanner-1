"""Operator self-test: proves Telegram delivery + UTF-16 splitting.
Sends ONLY to CHAT_ID. NOT a market alert. No figures.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha.telegram import LiveTelegramTransport, OUTCOME_SENT
from artha import reports


def main() -> int:
    token = os.environ.get("BOT_TOKEN", "").strip()
    chat = os.environ.get("CHAT_ID", "").strip()
    if not token or not chat:
        print("FAIL: BOT_TOKEN and CHAT_ID required")
        return 1
    print("chat_id length:", len(chat), "starts_with_minus:", chat.startswith("-"))
    t = LiveTelegramTransport(token, chat)
    banner = ("PROJECT ARTHA SELF-TEST\n"
              "Delivery test, NOT a market alert.\n"
              "No financial figures included.\n"
              "If received, Telegram delivery works.")
    r = t.send(banner)
    print("banner:", r.outcome, r.message_id, r.detail)
    if r.outcome != OUTCOME_SENT:
        print("DELIVERY FAILED. See detail above.")
        return 1
    body = "SELF-TEST CONTENT LINE. " * 400
    parts = reports.split_message(body, "AR-SELFTEST")
    ok = True
    for i, p in enumerate(parts):
        rr = t.send(p)
        print("part", i + 1, "of", len(parts), rr.outcome, rr.message_id, rr.detail)
        ok = ok and rr.outcome == OUTCOME_SENT
    print("SELF-TEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())