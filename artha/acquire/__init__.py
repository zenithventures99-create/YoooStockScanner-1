"""Orchestration. Adapters imported lazily so a broken adapter cannot block
importing artha.acquire.xbrl or artha.acquire.common.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from .base import AcquisitionResult
from .common import (
    Metrics,
    advance_cursor,
    bse_company,
    bse_scrip,
    classify,
    detect_anomalies,
    doc_key,
    http_get,
    json_rows,
    norm_url,
    parse_dt,
    push_history,
    rss_items,
    scan_window,
)

__all__ = [
    "acquire_events",
    "AcquisitionResult",
    "parse_dt",
    "rss_items",
    "json_rows",
    "http_get",
    "norm_url",
    "doc_key",
    "advance_cursor",
    "scan_window",
    "classify",
    "bse_scrip",
    "bse_company",
    "Metrics",
    "detect_anomalies",
    "push_history",
]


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
    from . import bse, market, nse, revenue
    from ..state import prune_state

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
            # record source outage
            outages = state.source_outages
            outages.append({"source_id": name, "timestamp": now.isoformat(),
                            "detail": status[name]["detail"]})
            del outages[:-200]

    symmap = state.checkpoints.get("nse_symbol_map", {})
    for ev in events:
        if not ev.get("nse_symbol") and ev.get("company_name"):
            ev["nse_symbol"] = symmap.get(str(ev["company_name"]).strip().lower())
        if ev.get("mcap_paise") is None:
            ev["mcap_paise"] = market.get_market_cap_paise(ev.get("nse_symbol"), state)
            if ev.get("mcap_paise") is None and ev.get("nse_symbol"):
                ev["mcap_unavailable_reason"] = "MCAP_UNAVAILABLE"
                alerts.append("MCAP_UNAVAILABLE {}".format(ev.get("nse_symbol")))
        ev.setdefault("mcap_as_of", now.isoformat())
        ev.setdefault("mcap_as_of_dt", now.isoformat())
        ev.setdefault("market_data_source", "yfinance (secondary, market cap only)")
        ev.setdefault("market_data_as_of_dt", now.isoformat())

        # C4: populate audited FY revenue for BIG_ORDERS
        if ev.get("module") == "BIG_ORDERS" and ev.get("nse_symbol"):
            rev_paise, fy_label, audit_flag = revenue.get_audited_fy_revenue(
                ev.get("nse_symbol"), state, now)
            if rev_paise is not None and audit_flag == "AUDITED":
                ev["revenue_paise"] = rev_paise
                ev["revenue_audit"] = "AUDITED"
                ev["revenue_fy"] = fy_label
            else:
                ev.setdefault("figures_reason", "AUDITED_FY_REVENUE_UNAVAILABLE")
    state.checkpoints["acq_alerts"] = alerts
    prune_state(state, now)
    return AcquisitionResult(events=events, source_status=status)
