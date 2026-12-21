"""Headless fallback behaves fail-closed without playwright installed."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha import telemetry  # noqa: E402
from artha.acquire import common, headless  # noqa: E402
from artha.ledger import LedgerStore  # noqa: E402


@pytest.fixture
def metrics(tmp_path):
    ledger = LedgerStore(str(tmp_path / "ledger.sqlite3"))
    telemetry.bind_ledger(ledger)
    yield ledger
    telemetry.bind_ledger(None)
    ledger.close()


def test_unavailable_raises_clear_error(monkeypatch):
    monkeypatch.setattr(headless, "sync_playwright", None)
    assert headless.available() is False
    with pytest.raises(headless.HeadlessUnavailable) as exc:
        headless.fetch("https://example.invalid/doc")
    assert "playwright" in str(exc.value)


def test_fetch_with_mocked_playwright_module(monkeypatch):
    class FakePage:
        def goto(self, url, **kwargs):
            assert url == "https://example.invalid/doc"
            return type("Response", (), {"status": 200})()

        def content(self):
            return "<html>rendered</html>"

    class FakeBrowser:
        def new_page(self, **kwargs):
            return FakePage()

        def close(self):
            pass

    class FakeChromium:
        def launch(self, **kwargs):
            assert kwargs.get("headless") is True
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

    class FakeSession:
        def __enter__(self):
            return FakePW()

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(headless, "sync_playwright", lambda: FakeSession())
    assert headless.available() is True
    assert headless.fetch("https://example.invalid/doc") == b"<html>rendered</html>"


def test_http_403_unavailable_returns_original_error(monkeypatch, metrics):
    monkeypatch.setattr(common, "_plain_http_get",
                        lambda url, timeout: (403, None, "HTTP 403"))

    def unavailable(url):
        raise headless.HeadlessUnavailable("playwright is not installed")

    monkeypatch.setattr(headless, "fetch", unavailable)
    assert common.http_get("https://example.invalid/doc") == (403, None, "HTTP 403")
    assert metrics.get_metrics("headless_unavailable") == 1
    assert metrics.get_metrics("api_latency_ms") >= 0


def test_http_js_challenge_falls_back_when_available(monkeypatch, metrics):
    challenge = b"<html><title>Just a moment...</title></html>"
    monkeypatch.setattr(common, "_plain_http_get",
                        lambda url, timeout: (200, challenge, ""))
    monkeypatch.setattr(headless, "fetch", lambda url: b"<html>real filing</html>")
    assert common.http_get("https://example.invalid/doc") == (
        200, b"<html>real filing</html>", "")
    assert metrics.get_metrics("headless_fallback_ok") == 1
