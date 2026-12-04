"""Acquisition orchestration. A blocked or incomplete source is NEVER 'ok'."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from .base import AcquisitionResult
from . import nse, bse, market

__all__ = ["acquire_events", "AcquisitionResult"]


def acquire_events(now: datetime, state: Any) -> AcquisitionResult:
    events: List[dict] = []
    status: Dict[str, Dict[str, Any]] = {}

    for name, fn in (("nse", nse.fetch_announcements),
                     ("bse", bse.fetch_announcements)):
        try:
            res = fn(now, state)
            if not isinstance(res, dict):
                raise TypeError("adapter returned {}".format(type(res).__name__))
            events.extend(res.get("events") or [])
            # Adapters MUST declare ok explicitly. Absent => not ok.
            ok = bool(res.get("ok", False))
            status[name] = {
                "ok": ok,
                "complete": bool(res.get("complete", False)),
                "detail": str(res.get("detail", ""))[:200],
                "fetched": int(res.get("fetched", 0) or 0),
                "seen": int(res.get("seen", 0) or 0),
            }
        except Exception as exc:
            status[name] = {"ok": False, "complete": False,
                            "detail": "{}: {}".format(type(exc).__name__,
                                                      str(exc)[:160]),
                            "fetched": 0, "seen": 0}

    for ev in events:
        if ev.get("mcap_paise") is None:
            ev["mcap_paise"] = market.get_market_cap_paise(ev.get("nse_symbol"), state)
        ev.setdefault("mcap_as_of", now.isoformat())

    return AcquisitionResult(events=events, source_status=status)