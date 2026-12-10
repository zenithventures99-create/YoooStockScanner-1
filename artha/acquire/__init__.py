"""Orchestration: honest status, per-source metrics, anomaly detection."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from .base import AcquisitionResult
from . import nse, bse, market
from .common import detect_anomalies, push_history

__all__ = ["acquire_events", "AcquisitionResult"]


def acquire_events(now: datetime, state: Any) -> AcquisitionResult:
    events: List[dict] = []
    status: Dict[str, Dict[str, Any]] = {}
    alerts: List[str] = []

    for name, fn in (("nse", nse.fetch_announcements), ("bse", bse.fetch_announcements)):
        try:
            res = fn(now, state)
            if not isinstance(res, dict):
                raise TypeError("adapter returned " + type(res).__name__)
            events.extend(res.get("events") or [])
            status[name] = {k: v for k, v in res.items()
                            if k not in ("events", "metrics")}
            push_history(state, name, _M(res), now)
            alerts.extend(detect_anomalies(state, name, _M(res), now))
        except Exception as exc:
            status[name] = {"ok": False, "complete": False, "truncated": False,
                            "detail": "{}: {}".format(type(exc).__name__, str(exc)[:160]),
                            "fetched": 0, "seen": 0}
            alerts.append("{}:ADAPTER_CRASH {}".format(name, type(exc).__name__))

    symmap = state.checkpoints.get("nse_symbol_map", {})
    for ev in events:
        if not ev.get("nse_symbol") and ev.get("company_name"):
            ev["nse_symbol"] = symmap.get(str(ev["company_name"]).strip().lower())
        if ev.get("mcap_paise") is None:
            ev["mcap_paise"] = market.get_market_cap_paise(ev.get("nse_symbol"), state)
        ev.setdefault("mcap_as_of", now.isoformat())
        ev.setdefault("mcap_as_of_dt", now.isoformat())
        ev.setdefault("market_data_source", "yfinance (secondary, market cap only)")
        ev.setdefault("market_data_as_of_dt", now.isoformat())

    state.checkpoints["acq_alerts"] = alerts
    return AcquisitionResult(events=events, source_status=status)


class _M:
    """Adapter dict -> Metrics-shaped view for history/anomaly helpers."""
    def __init__(self, d):
        self.discovered = d.get("seen", 0)
        self.retrieved = d.get("retrieved", 0)
        self.enqueued = d.get("fetched", 0)
        self.ok = d.get("ok", False)
        self.truncated = d.get("truncated", False)
        self.parse_failed = d.get("parse_failed", 0)
        self.paths = d.get("paths", [])
        self.feed_newest = d.get("feed_newest", "")