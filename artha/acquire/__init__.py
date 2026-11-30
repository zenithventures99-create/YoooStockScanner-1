"""Acquisition orchestrator. Independent adapters, mcap attach, dedupe-aware."""
from __future__ import annotations
from datetime import datetime
from typing import Any, Dict, List
from .base import AcquisitionResult
from . import nse, bse, market

__all__ = ["acquire_events", "AcquisitionResult"]


def acquire_events(now: datetime, state: Any) -> AcquisitionResult:
    events: List[dict] = []
    status: Dict[str, Dict[str, Any]] = {}
    for name, fn in (("nse", nse.fetch_announcements), ("bse", bse.fetch_announcements)):
        try:
            res = fn(now, state)
            events.extend(res.get("events", []))
            status[name] = {"ok": True, "detail": res.get("detail", "ok"),
                            "fetched": res.get("fetched", 0)}
        except Exception as exc:
            status[name] = {"ok": False,
                            "detail": "{}: {}".format(type(exc).__name__, str(exc)[:120]),
                            "fetched": 0}
    for ev in events:
        if ev.get("mcap_paise") is None:
            ev["mcap_paise"] = market.get_market_cap_paise(ev.get("nse_symbol"), state)
            ev["mcap_as_of"] = now.isoformat()
        ev.setdefault("mcap_as_of", now.isoformat())
    return AcquisitionResult(events=events, source_status=status)