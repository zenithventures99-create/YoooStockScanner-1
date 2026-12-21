"""SQLite ledger and snapshot-backend factory for Project Artha.

The ledger is the local, transactional, per-mutation store. Snapshot backends
(``LocalStateStore`` / ``GitHubStateStore`` from :mod:`artha.state`) are only
read once at run start and written once at run end by the orchestrator.

Durability swap: change :func:`get_snapshot_store` only. The engine and the
scanner never construct a backend directly.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .state import (
    SCHEMA_VERSION,
    CorruptStateError,
    StateData,
    StateError,
    StateStore,
)

LEDGER_SCHEMA_VERSION = "artha-ledger-1"
GENESIS_HASH = "0" * 64

_DDL = (
    """CREATE TABLE IF NOT EXISTS meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        schema_version TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        state_sha TEXT,
        last_run_utc TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        eid TEXT PRIMARY KEY,
        module TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '{}',
        at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS alerts (
        aid TEXT PRIMARY KEY,
        event_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS alerts_parts (
        aid TEXT NOT NULL,
        idx INTEGER NOT NULL,
        total INTEGER NOT NULL DEFAULT 0,
        text TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT '',
        next_attempt_at TEXT,
        PRIMARY KEY (aid, idx)
    )""",
    """CREATE TABLE IF NOT EXISTS reviews (
        eid TEXT PRIMARY KEY,
        recorded_at TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS rejections (
        eid TEXT PRIMARY KEY,
        reason TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS checkpoints (
        source TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS source_outages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        dedupe TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS coverage (
        source TEXT PRIMARY KEY,
        timestamp TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS seq_counters (
        module TEXT NOT NULL,
        date TEXT NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (module, date)
    )""",
    """CREATE TABLE IF NOT EXISTS manual_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe TEXT NOT NULL UNIQUE,
        payload TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        prev_hash TEXT NOT NULL,
        action TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        hash TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS metrics (
        name TEXT PRIMARY KEY,
        value INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS quarantine (
        sha256 TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT '',
        ext TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        event_id TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_events_at ON events(at)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status)",
    "CREATE INDEX IF NOT EXISTS idx_parts_aid ON alerts_parts(aid, idx)",
    "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)",
    "CREATE INDEX IF NOT EXISTS idx_quarantine_status ON quarantine(status)",
)

_STATE_TABLES = (
    "events", "alerts", "alerts_parts", "reviews", "rejections",
    "checkpoints", "source_outages", "coverage", "seq_counters",
    "manual_actions",
)


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _canonical_sha(state: StateData) -> str:
    return hashlib.sha256(_dumps(state.to_dict()).encode("utf-8")).hexdigest()


def ledger_path_for(state_path: str) -> str:
    """Derive the local ledger database path from a snapshot path."""
    return str(state_path) + ".sqlite3"


class LedgerStore(StateStore):
    """SQLite/WAL implementation of the StateStore interface.

    ``save`` is always a local write: no HTTP, no GitHub calls, no network.
    """

    def __init__(self, path: str, *, timeout: int = 30):
        if not isinstance(path, str) or not path:
            raise StateError("ledger path must be a non-empty string")
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.migrate_schema()

    # ---------- lifecycle / schema ----------
    def migrate_schema(self) -> None:
        """Idempotent DDL. Safe to call on every open."""
        for statement in _DDL:
            self._conn.execute(statement)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(id, schema_version, revision) VALUES(1, ?, 0)",
            (SCHEMA_VERSION,),
        )

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "LedgerStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _finish_write(self) -> None:
        self._conn.commit()

    def _rollback(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    # ---------- StateData <-> rows ----------
    def _clear_state_tables(self) -> None:
        for table in _STATE_TABLES:
            self._conn.execute("DELETE FROM {}".format(table))

    def _write_state(self, state: StateData) -> None:
        conn = self._conn
        sha = _canonical_sha(state)
        conn.execute(
            "UPDATE meta SET schema_version=?, revision=?, state_sha=?, last_run_utc=? WHERE id=1",
            (state.schema_version, int(state.revision), sha, state.last_run_utc),
        )
        for eid, rec in state.events.items():
            conn.execute(
                "INSERT OR REPLACE INTO events(eid, module, outcome, detail, at) VALUES(?,?,?,?,?)",
                (str(eid), str(rec.get("module", "")), str(rec.get("outcome", "")),
                 _dumps(rec.get("detail") or {}), str(rec.get("at", ""))),
            )
        for aid, alert in state.alerts.items():
            conn.execute(
                "INSERT OR REPLACE INTO alerts(aid, event_id, status, created_at, updated_at) VALUES(?,?,?,?,?)",
                (str(aid), str(alert.get("event_id", "")), str(alert.get("status", "")),
                 str(alert.get("created_at", "")), str(alert.get("updated_at", ""))),
            )
            for part in alert.get("parts", []):
                conn.execute(
                    "INSERT OR REPLACE INTO alerts_parts(aid, idx, total, text, status, "
                    "message_id, attempts, detail, next_attempt_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (str(aid), _as_int(part.get("idx")), _as_int(part.get("total")),
                     str(part.get("text", "")), str(part.get("status", "")),
                     part.get("message_id"), _as_int(part.get("attempts")),
                     str(part.get("detail", "")), part.get("next_attempt_at")),
                )
        for eid, rec in state.reviews.items():
            conn.execute(
                "INSERT OR REPLACE INTO reviews(eid, recorded_at, payload) VALUES(?,?,?)",
                (str(eid), str(rec.get("recorded_at", "")), _dumps(rec)),
            )
        for eid, rec in state.rejections.items():
            conn.execute(
                "INSERT OR REPLACE INTO rejections(eid, reason, at) VALUES(?,?,?)",
                (str(eid), str(rec.get("reason", "")), str(rec.get("at", ""))),
            )
        for source, cp in state.checkpoints.items():
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints(source, value) VALUES(?,?)",
                (str(source), _dumps(cp)),
            )
        for outage in state.source_outages:
            sid, ts = str(outage.get("source_id", "")), str(outage.get("timestamp", ""))
            conn.execute(
                "INSERT OR IGNORE INTO source_outages(source_id, timestamp, detail, dedupe) VALUES(?,?,?,?)",
                (sid, ts, str(outage.get("detail", "")), sid + "\x00" + ts),
            )
        for source, cov in state.coverage.items():
            conn.execute(
                "INSERT OR REPLACE INTO coverage(source, timestamp, payload) VALUES(?,?,?)",
                (str(source), str(cov.get("timestamp", "")), _dumps(cov)),
            )
        for module, dates in state.seq_counters.items():
            for date, seq in dates.items():
                conn.execute(
                    "INSERT OR REPLACE INTO seq_counters(module, date, seq) VALUES(?,?,?)",
                    (str(module), str(date), _as_int(seq)),
                )
        for action in state.manual_actions:
            dedupe = "{}|{}|{}".format(action.get("alert_id", ""),
                                       action.get("idx", ""), action.get("at", ""))
            conn.execute(
                "INSERT OR IGNORE INTO manual_actions(dedupe, payload) VALUES(?,?)",
                (dedupe, _dumps(action)),
            )

    def _load_locked(self) -> Tuple[StateData, Optional[str]]:
        conn = self._conn
        meta = conn.execute("SELECT * FROM meta WHERE id=1").fetchone()
        if meta is None:
            raise CorruptStateError("ledger meta row missing")
        sha = meta["state_sha"]
        document: Dict[str, Any] = {
            "schema_version": meta["schema_version"],
            "revision": _as_int(meta["revision"]),
            "events": {}, "reviews": {}, "rejections": {}, "alerts": {},
            "seq_counters": {}, "checkpoints": {}, "source_outages": [],
            "coverage": {}, "last_run_utc": meta["last_run_utc"],
            "manual_actions": [],
        }
        for row in conn.execute("SELECT * FROM events ORDER BY eid"):
            document["events"][row["eid"]] = {
                "module": row["module"], "outcome": row["outcome"],
                "detail": _loads(row["detail"], {}), "at": row["at"],
            }
        alerts: Dict[str, dict] = {}
        for row in conn.execute("SELECT * FROM alerts ORDER BY aid"):
            alerts[row["aid"]] = {
                "event_id": row["event_id"], "status": row["status"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "parts": [],
            }
        for row in conn.execute("SELECT * FROM alerts_parts ORDER BY aid, idx"):
            alert = alerts.get(row["aid"])
            if alert is None:
                continue
            alert["parts"].append({
                "idx": _as_int(row["idx"]), "total": _as_int(row["total"]),
                "text": row["text"], "status": row["status"],
                "message_id": row["message_id"], "attempts": _as_int(row["attempts"]),
                "detail": row["detail"], "next_attempt_at": row["next_attempt_at"],
            })
        document["alerts"] = alerts
        for row in conn.execute("SELECT * FROM reviews ORDER BY eid"):
            document["reviews"][row["eid"]] = _loads(row["payload"], {})
        for row in conn.execute("SELECT * FROM rejections ORDER BY eid"):
            document["rejections"][row["eid"]] = {
                "reason": row["reason"], "at": row["at"]}
        for row in conn.execute("SELECT * FROM checkpoints ORDER BY source"):
            document["checkpoints"][row["source"]] = _loads(row["value"], {})
        for row in conn.execute("SELECT * FROM source_outages ORDER BY id"):
            document["source_outages"].append({
                "source_id": row["source_id"], "timestamp": row["timestamp"],
                "detail": row["detail"],
            })
        for row in conn.execute("SELECT * FROM coverage ORDER BY source"):
            document["coverage"][row["source"]] = _loads(row["payload"], {})
        for row in conn.execute("SELECT * FROM seq_counters ORDER BY module, date"):
            document["seq_counters"].setdefault(row["module"], {})[row["date"]] = _as_int(row["seq"])
        for row in conn.execute("SELECT * FROM manual_actions ORDER BY id"):
            document["manual_actions"].append(_loads(row["payload"], {}))
        return StateData.from_dict(document), sha

    # ---------- StateStore interface ----------
    def load(self) -> Tuple[StateData, Optional[str]]:
        return self._load_locked()

    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        """Commit one local snapshot of ``state``; compare-and-swap on sha."""
        self._begin()
        try:
            row = self._conn.execute("SELECT state_sha FROM meta WHERE id=1").fetchone()
            current_sha = row["state_sha"] if row is not None else None
            if expected_sha is not None and expected_sha != current_sha:
                self._conn.execute("ROLLBACK")
                return False
            self._write_state(state)
            self._append_audit_locked("STATE_MUTATION", "rev:{}".format(int(state.revision)))
            self._finish_write()
            return True
        except Exception:
            self._rollback()
            raise

    # ---------- snapshot seed / read ----------
    def hydrate(self, snapshot: StateData) -> None:
        """Seed state tables from a snapshot; local history tables are kept."""
        if not isinstance(snapshot, StateData):
            raise TypeError("hydrate expects StateData")
        self._begin()
        try:
            self._clear_state_tables()
            self._write_state(snapshot)
            self._append_audit_locked("HYDRATE", "rev:{}".format(int(snapshot.revision)))
            self._finish_write()
        except Exception:
            self._rollback()
            raise

    def export(self) -> StateData:
        """Return the current committed state for the snapshot backend."""
        return self.load()[0]

    def to_dict(self) -> dict:
        return self.export().to_dict()

    def from_dict(self, data: dict) -> None:
        self.hydrate(StateData.from_dict(data))

    # ---------- metrics ----------
    def bump_metric(self, name: str, amount: int = 1) -> int:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise StateError("metric amount must be an int")
        key = str(name)
        self._conn.execute(
            "INSERT INTO metrics(name, value) VALUES(?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
            (key, amount),
        )
        row = self._conn.execute("SELECT value FROM metrics WHERE name=?", (key,)).fetchone()
        return _as_int(row["value"])

    def get_metrics(self, name: Optional[str] = None) -> Any:
        if name is not None:
            row = self._conn.execute("SELECT value FROM metrics WHERE name=?", (str(name),)).fetchone()
            return _as_int(row["value"]) if row is not None else 0
        return {row["name"]: _as_int(row["value"])
                for row in self._conn.execute("SELECT name, value FROM metrics ORDER BY name")}

    # ---------- quarantine ----------
    def insert_quarantine(self, *, sha256: str, kind: str = "", ext: str = "",
                          path: str = "", source_url: str = "", event_id: str = "",
                          reason: str = "") -> str:
        digest = str(sha256)
        self._begin()
        try:
            self._conn.execute(
                "INSERT OR IGNORE INTO quarantine(sha256, kind, ext, path, source_url, "
                "event_id, reason, created_at, status, attempts) "
                "VALUES(?,?,?,?,?,?,?,?,'PENDING',0)",
                (digest, str(kind), str(ext), str(path), str(source_url),
                 str(event_id), str(reason), datetime.now(timezone.utc).isoformat()),
            )
            self._append_audit_locked("QUARANTINE", digest)
            self._finish_write()
        except Exception:
            self._rollback()
            raise
        return digest

    def quarantine_rows(self, status: Optional[str] = None) -> List[dict]:
        if status is None:
            rows = self._conn.execute("SELECT * FROM quarantine ORDER BY created_at, sha256")
        else:
            rows = self._conn.execute(
                "SELECT * FROM quarantine WHERE status=? ORDER BY created_at, sha256", (str(status),))
        return [dict(row) for row in rows]

    def update_quarantine(self, sha256: str, **fields: Any) -> None:
        allowed = {"status", "attempts", "last_error", "reason", "path"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        assignments = ", ".join("{}=?".format(k) for k in sorted(updates))
        values = [updates[k] for k in sorted(updates)] + [str(sha256)]
        self._begin()
        try:
            self._conn.execute(
                "UPDATE quarantine SET {} WHERE sha256=?".format(assignments), values)
            self._append_audit_locked("QUARANTINE_UPDATE", str(sha256))
            self._finish_write()
        except Exception:
            self._rollback()
            raise

    # ---------- audit chain ----------
    def append_audit_log(self, action: str, entity_id: str) -> str:
        """Append ``sha256(prev_hash + action + entity_id + ts)`` to the chain."""
        self._begin()
        try:
            digest = self._append_audit_locked(action, entity_id)
            self._finish_write()
            return digest
        except Exception:
            self._rollback()
            raise

    def _append_audit_locked(self, action: str, entity_id: str) -> str:
        ts = datetime.now(timezone.utc).isoformat()
        row = self._conn.execute(
            "SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        prev_hash = row["hash"] if row is not None else GENESIS_HASH
        digest = hashlib.sha256(
            (prev_hash + str(action) + str(entity_id) + ts).encode("utf-8")
        ).hexdigest()
        self._conn.execute(
            "INSERT INTO audit_log(prev_hash, action, entity_id, ts, hash) VALUES(?,?,?,?,?)",
            (prev_hash, str(action), str(entity_id), ts, digest),
        )
        return digest

    def audit_rows(self) -> List[dict]:
        return [dict(row) for row in self._conn.execute(
            "SELECT seq, prev_hash, action, entity_id, ts, hash FROM audit_log ORDER BY seq")]


def get_snapshot_store(
    env: Optional[Mapping[str, str]] = None,
    *,
    local_cls: Any = None,
    github_cls: Any = None,
) -> StateStore:
    """Return the single configured snapshot backend for a run.

    Swap GitHub for a free-tier database by changing only this function: the
    returned object must implement ``load()`` and ``save(state, sha)``.

    ``GITHUB_TOKEN`` selects the GitHub backend; otherwise the local JSON file
    at ``STATE_PATH`` is used. Class overrides exist so callers can inject
    instrumented backends without touching the engine.
    """
    from .state import GitHubStateStore, LocalStateStore

    source = os.environ if env is None else env
    local = local_cls if local_cls is not None else LocalStateStore
    github = github_cls if github_cls is not None else GitHubStateStore
    token = str(source.get("GITHUB_TOKEN", "") or "").strip()
    if token:
        repo = str(source.get("GITHUB_REPOSITORY", "") or "").strip()
        return github(repo, "state.json", token,
                      str(source.get("STATE_BRANCH", "artha-state") or "artha-state"))
    return local(str(source.get("STATE_PATH", "state.json") or "state.json"))


__all__ = [
    "LEDGER_SCHEMA_VERSION", "GENESIS_HASH", "LedgerStore",
    "ledger_path_for", "get_snapshot_store",
]
