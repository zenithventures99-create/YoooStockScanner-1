"""Optional headless acquisition fallback.

Playwright is NOT installed by default (notably on Termux / Python 3.13).
Import is guarded: when unavailable :func:`fetch` raises
:class:`HeadlessUnavailable` so callers fail closed without crashing a suite.
"""
from __future__ import annotations

from typing import Any, Optional

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None  # type: ignore[assignment]


class HeadlessUnavailable(RuntimeError):
    """Raised when the optional headless backend cannot be used."""


_UA = "ProjectArtha/1.0 (official-filing research)"


def available() -> bool:
    return sync_playwright is not None


def fetch(url: str, *, timeout: int = 30000) -> bytes:
    """Render ``url`` with headless Chromium and return the HTML bytes."""
    if sync_playwright is None:
        raise HeadlessUnavailable(
            "playwright is not installed; headless fallback unavailable")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent=_UA, java_script_enabled=True)
                response = page.goto(url, wait_until="domcontentloaded",
                                     timeout=int(timeout))
                if response is None:
                    raise HeadlessUnavailable("headless navigation returned no response")
                status = getattr(response, "status", 200)
                if int(status) >= 400:
                    raise HeadlessUnavailable(
                        "headless navigation returned HTTP {}".format(status))
                body = page.content()
                if isinstance(body, bytes):
                    return body
                return str(body).encode("utf-8")
            finally:
                browser.close()
    except ImportError as exc:
        raise HeadlessUnavailable("playwright import failed: {}".format(exc)) from exc


__all__ = ["HeadlessUnavailable", "available", "fetch", "sync_playwright"]
