"""Dead-letter quarantine for artefacts that cannot be parsed.

Raw bytes are never dropped: they are written to
``quarantine/{sha256}.{ext}`` and a row is inserted into the local ledger.
Reprocessing re-runs today's parsers against the stored bytes.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Optional

from . import telemetry

_SINK: dict = {"ledger": None, "root": None}

_JSEXT = {"pdf": "pdf", "xml": "xml", "xbrl": "xml", "txt": "txt", "bin": "bin"}


def _root(root: Optional[Any] = None) -> Path:
    chosen = root if root is not None else _SINK["root"]
    if chosen is None:
        chosen = os.environ.get("ARTHA_QUARANTINE_DIR", "quarantine")
    return Path(chosen)


def configure(ledger: Any = None, root: Optional[Any] = None) -> None:
    """Bind the ledger and quarantine directory for this run (idempotent)."""
    _SINK["ledger"] = ledger
    _SINK["root"] = Path(root) if root is not None else None


bind = configure


def sink() -> dict:
    return dict(_SINK)


def reset() -> None:
    _SINK["ledger"] = None
    _SINK["root"] = None


def quarantine_path(sha256: str, ext: str, root: Optional[Any] = None) -> Path:
    suffix = _JSEXT.get(str(ext).lower().lstrip("."), "bin")
    return _root(root) / "{}.{}".format(sha256, suffix)


def capture(raw: bytes, *, kind: str = "", reason: str = "", ext: str = "bin",
            source_url: str = "", event_id: str = "",
            ledger: Any = None, root: Optional[Any] = None) -> Optional[str]:
    """Persist raw bytes and insert one quarantine row. Returns its sha256."""
    if not raw:
        return None
    sha256 = hashlib.sha256(raw).hexdigest()
    path = quarantine_path(sha256, ext, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_name(path.name + ".tmp-{}".format(os.getpid()))
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    store = ledger if ledger is not None else _SINK["ledger"]
    if store is not None and hasattr(store, "insert_quarantine"):
        store.insert_quarantine(
            sha256=sha256, kind=kind, ext=path.suffix.lstrip("."),
            path=str(path), source_url=source_url, event_id=event_id, reason=reason)
    telemetry.bump("events_quarantined")
    telemetry.emit("WARN", "artefact_quarantined", module="artha.quarantine",
                   event_id=event_id or None, sha256=sha256, kind=kind, reason=reason)
    return sha256


def reprocess_pending(ledger: Any, root: Optional[Any] = None,
                      limit: Optional[int] = None, force: bool = False) -> dict:
    """Re-parse quarantined bytes with the current parser logic."""
    from .acquire import parser, xbrl

    result = {"seen": 0, "reprocessed": 0, "failed": 0, "missing": 0, "skipped": 0}
    rows = ledger.quarantine_rows(None) if force else ledger.quarantine_rows("PENDING")
    for row in rows:
        if not force and row.get("status") != "PENDING":
            result["skipped"] += 1
            continue
        if limit is not None and result["seen"] >= int(limit):
            break
        result["seen"] += 1
        sha256 = row["sha256"]
        path = Path(row["path"] or str(quarantine_path(sha256, row["ext"], root)))
        if not path.is_file() and root is not None:
            path = quarantine_path(sha256, row["ext"], root)
        if not path.is_file():
            ledger.update_quarantine(sha256, status="REPROCESS_FAILED",
                                     last_error="MISSING_ARTEFACT")
            result["missing"] += 1
            continue
        # Mark first: re-parsing must not silently reset the row to PENDING.
        ledger.update_quarantine(sha256, status="REPROCESSING",
                                 attempts=int(row.get("attempts", 0)) + 1)
        try:
            raw = path.read_bytes()
            ext = str(row.get("ext") or "").lower().lstrip(".")
            if ext in ("xml", "xbrl"):
                parsed = xbrl.extract(raw)
                ok = bool(parsed.get("ok"))
                reason = str(parsed.get("reason") or "")
            elif ext in ("pdf", "txt"):
                parsed = parser.extract_text(raw)
                ok = bool(parsed.get("attachment_parsed"))
                reason = str(parsed.get("reason") or "")
            else:
                ok, reason = False, "UNSUPPORTED_EXTENSION"
            if ok:
                ledger.update_quarantine(sha256, status="REPROCESSED", last_error="")
                telemetry.bump("events_parsed")
                result["reprocessed"] += 1
            else:
                ledger.update_quarantine(sha256, status="REPROCESS_FAILED",
                                         last_error=reason[:200])
                result["failed"] += 1
        except Exception as exc:
            ledger.update_quarantine(sha256, status="REPROCESS_FAILED",
                                     last_error="{}:{}".format(type(exc).__name__, str(exc)[:150]))
            result["failed"] += 1
    return result


__all__ = ["configure", "bind", "sink", "reset", "quarantine_path",
           "capture", "reprocess_pending"]
