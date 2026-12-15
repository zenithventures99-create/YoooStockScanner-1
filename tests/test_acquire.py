"""Coverage regression locks. Never weaken these to make a run green."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha import acquire as C
from artha import sources as src
from artha.state import StateData

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=IST)


def test_ist_naive_not_utc():
    d = C.parse_dt("11-Dec-2026 00:30:14")
    assert d.utcoffset() == timedelta(hours=5, minutes=30)
    assert d.astimezone(timezone.utc).hour == 19


def test_rfc822_offset_honoured():
    d = C.parse_dt("Fri, 04 Dec 2026 13:47:17 +0530")
    assert d.hour == 13


def test_parse_failure_not_empty():
    items, ok = C.rss_items(b"<not xml")
    assert items == [] and ok is False


def test_valid_empty_feed_is_ok():
    items, ok = C.rss_items(b"<rss><channel></channel></rss>")
    assert items == [] and ok is True


def test_cursor_held_behind_unaccounted():
    st = StateData()
    un = [NOW - timedelta(hours=3)]
    C.advance_cursor(st, "x", [NOW - timedelta(hours=6)], un, True, NOW, None, None)
    wm = C.parse_dt(st.checkpoints["acq_v2"]["x"]["watermark"])
    assert wm < un[0] and wm < NOW


def test_cursor_advances_to_max_accounted():
    st = StateData()
    p = NOW - timedelta(hours=2)
    C.advance_cursor(st, "x", [p], [], False, NOW, None, None)
    assert C.parse_dt(st.checkpoints["acq_v2"]["x"]["watermark"]) == p


def test_cursor_never_wallclock_on_empty():
    st = StateData()
    C.advance_cursor(st, "x", [], [], False, NOW, None, None)
    assert C.parse_dt(st.checkpoints["acq_v2"]["x"]["watermark"]) < NOW


def test_window_has_overlap():
    st = StateData()
    C.advance_cursor(st, "x", [NOW - timedelta(hours=1)], [], False, NOW, None, None)
    start, _ = C.scan_window(st, "x", NOW + timedelta(minutes=10))
    assert start < NOW - timedelta(hours=1)


def test_irrelevant_not_big_orders():
    assert C.classify("Redemption of Commercial Paper") is None
    assert C.classify("Outcome of Board Meeting") is None
    assert C.classify("Company has bagged an order worth Rs 900 crore") == "BIG_ORDERS"
    assert C.classify("Notification of Award from NHAI") == "BIG_ORDERS"
    assert C.classify("Unaudited Financial Results for the quarter") == "RESULTS_SURGE"


def test_bse_scrip():
    assert C.bse_scrip("India Home Loan Ltd (530979)") == "530979"
    assert C.bse_company("India Home Loan Ltd (530979)") == "India Home Loan Ltd"


def test_exchange_identity_stable_across_text_drift():
    a = src.exchange_event_identity("BIG_ORDERS", "NSE", "ANN:123", None)
    b = src.exchange_event_identity("BIG_ORDERS", "NSE", "ANN:123", None)
    assert a == b and a[0] == src.IDENTITY_VERIFIED


def test_volume_collapse_flag():
    st = StateData()
    st.checkpoints["acq_hist"] = {"x": [
        {"t": NOW.isoformat(), "hour": NOW.hour, "discovered": 500, "retrieved": 50, "ok": True, "paths": "xml"}
        for _ in range(6)]}
    m = C.Metrics(source="x", discovered=3, retrieved=3, enqueued=3, ok=True, paths=["xml"])
    assert any("VOLUME_COLLAPSE" in a for a in C.detect_anomalies(st, "x", m, NOW))


def test_retrieval_total_failure_flag():
    st = StateData()
    m = C.Metrics(source="x", discovered=50, enqueued=10, retrieved=0, ok=True, paths=["xml"])
    assert any("RETRIEVAL_TOTAL_FAILURE" in a for a in C.detect_anomalies(st, "x", m, NOW))


def test_unparseable_date_flag():
    st = StateData()
    m = C.Metrics(source="x", ok=True, rej_bad_date=4, paths=["xml"])
    assert any("UNPARSEABLE_DATES" in a for a in C.detect_anomalies(st, "x", m, NOW))


def test_pending_queue_union_survives_merge():
    a, b = StateData(), StateData()
    a.checkpoints["pending_docs"] = {"k1": {"attempts": 1}}
    b.checkpoints["pending_docs"] = {"k2": {"attempts": 0}}
    a.merge(b)
    assert set(a.checkpoints["pending_docs"]) == {"k1", "k2"}