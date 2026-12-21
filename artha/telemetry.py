"""Structured JSON telemetry and metric counters for Project Artha.

Every emitted line carries timestamp, level, module, event_id,
policy_fingerprint and message. Metrics are int-only and are written to the
bound :class:`~artha.ledger.LedgerStore` when one is available.
"""
from __future__ import annotations

import inspect
import json
import sys
from datetime import datetime, timezone
from typing import Any, Optional

_CONTEXT: dict = {"event_id": None, "policy_fingerprint": None, "ledger": None}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _caller_module() -> str:
    frame = inspect.currentframe()
    try:
        for _ in range(3):
            frame = frame.f_back if frame is not None else None
            if frame is None:
                break
            name = frame.f_globals.get("__name__", "")
            if name and name != __name__:
                return name
    finally:
        del frame
    return "artha"


def set_context(*, event_id: Optional[str] = None,
                policy_fingerprint: Optional[str] = None) -> None:
    """Set process-wide defaults for emitted records."""
    if event_id is not None:
        _CONTEXT["event_id"] = event_id
    if policy_fingerprint is not None:
        _CONTEXT["policy_fingerprint"] = policy_fingerprint


def bind_ledger(store: Any) -> None:
    """Bind the local ledger used for metric increments (None unbinds)."""
    _CONTEXT["ledger"] = store


def reset() -> None:
    """Clear bound context. Intended for test isolation."""
    _CONTEXT["event_id"] = None
    _CONTEXT["policy_fingerprint"] = None
    _CONTEXT["ledger"] = None


def format_record(level: str, message: str, *, module: Optional[str] = None,
                  event_id: Optional[str] = None,
                  policy_fingerprint: Optional[str] = None,
                  **extra: Any) -> str:
    """Return one canonical JSON log line."""
    record = {
        "timestamp": _now_iso(),
        "level": str(level).upper(),
        "module": str(module or _caller_module()),
        "event_id": event_id if event_id is not None else _CONTEXT["event_id"],
        "policy_fingerprint": (policy_fingerprint if policy_fingerprint is not None
                               else _CONTEXT["policy_fingerprint"]),
        "message": str(message),
    }
    for key, value in extra.items():
        if key not in record:
            record[key] = value
    return json.dumps(record, sort_keys=True, ensure_ascii=False)


def emit(level: str, message: str, **kwargs: Any) -> dict:
    """Emit a structured record to stdout and return the decoded record."""
    line = format_record(level, message, **kwargs)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    return json.loads(line)


def bump(name: str, amount: int = 1) -> int:
    """Increment an int counter in the bound ledger; never fails the caller."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise TypeError("metric amount must be an int")
    store = _CONTEXT["ledger"]
    if store is not None and hasattr(store, "bump_metric"):
        return int(store.bump_metric(str(name), amount))
    emit("METRIC", "metric_increment", name=str(name), value=amount,
         module="artha.telemetry")
    return 0


def get_ledger() -> Any:
    return _CONTEXT["ledger"]


__all__ = ["set_context", "bind_ledger", "reset", "format_record",
           "emit", "bump", "get_ledger"]
