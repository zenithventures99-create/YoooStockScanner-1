"""Orchestration. Adapters imported lazily so a broken adapter cannot block
importing artha.acquire.xbrl or artha.acquire.common.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from .base import AcquisitionResult
from .common import Metrics, detect_anomalies, push_history

__all__ = ["acquire_events", "AcquisitionResult"]


def _view(d: dict) -> Metrics:
    m = Metrics()
    for k in ("discovered", "retrieved", "enqueued", "parse_failed",
              "unresolved", "rej_bad_date"):
        setattr(m, k, int(d.get(k, 0) or 0))
    m.ok = bool(d.get("ok"))
    m.truncated = bool(d.get("truncated"))
    m.paths = list(d.get("paths") or [])
    m.feed_newest = str(d.get("feed_newest") or "")
    return m


def acquire_events(now: datetime, state: Any) -> AcquisitionResult:
    from . import nse, bse, market

    events: List[dict] = []
    status: Dict[str, Dict[str, Any]] = {}
    alerts: List[str] = []
    for name, fn in (("nse", nse.fetch_announcements),
                     ("bse", bse.fetch_announcements)):
        try:
            res = fn(now, state)
            if not isinstance(res, dict):
                raise TypeError("adapter returned " + type(res).__name__)
            events.extend(res.get("events") or [])
            status[name] = {k: v for k, v in res.items() if k != "events"}
            push_history(state, name, _view(res), now)
            alerts.extend(detect_anomalies(state, name, _view(res), now))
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