"""Ledger commit/rollback, migration, crash-safety and snapshot-count tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha.ledger import LedgerStore, ledger_path_for  # noqa: E402
from artha.state import LocalStateStore, StateData  # noqa: E402


def _event(eid):
    return {"module": "RESULTS_SURGE", "outcome": "QUALIFIED",
            "detail": {"trigger": "BOTH"}, "at": "2026-01-01T00:00:00+00:00"}


def test_ledger_commit_and_cas_rollback(tmp_path, monkeypatch):
    store = LedgerStore(str(tmp_path / "ledger.sqlite3"))
    state = StateData(events={"E1": _event("E1")})
    assert store.save(state, None) is True
    loaded, sha = store.load()
    assert sha and loaded.events["E1"]["detail"]["trigger"] == "BOTH"

    other = StateData(revision=loaded.revision + 1, events={"E2": _event("E2")})
    assert store.save(other, "definitely-not-the-sha") is False
    assert "E2" not in store.load()[0].events

    def boom(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(store, "_write_state", boom)
    with pytest.raises(RuntimeError):
        store.save(other, sha)
    monkeypatch.undo()
    assert "E2" not in store.load()[0].events
    assert store.load()[1] == sha
    store.close()


def test_ledger_hydrate_export_round_trip(tmp_path):
    snapshot = StateData(
        revision=7,
        events={"E1": _event("E1")},
        reviews={"E1": {"event_id": "E1", "reason": "AMBIGUOUS",
                        "recorded_at": "2026-01-01T01:00:00+00:00"}},
        rejections={"E2": {"reason": "NO_TIER", "at": "2026-01-01T02:00:00+00:00"}},
        alerts={"A1": {
            "event_id": "E1", "status": "DELIVERY_CONFIRMED",
            "created_at": "2026-01-01T03:00:00+00:00",
            "updated_at": "2026-01-01T04:00:00+00:00",
            "parts": [
                {"idx": 0, "total": 1, "text": "hello", "status": "SENT",
                 "message_id": 42, "attempts": 1, "detail": "",
                 "next_attempt_at": None},
                {"idx": 1, "total": 2, "text": "world", "status": "PENDING",
                 "message_id": None, "attempts": 0, "detail": "x",
                 "next_attempt_at": "2026-01-02T00:00:00+00:00"},
            ],
        }},
        seq_counters={"RESULTS_SURGE": {"20260101": 3}},
        checkpoints={"acq_v2": {"nse": {"watermark": "2026-01-01T00:00:00+00:00"}}},
        source_outages=[{"source_id": "nse", "timestamp": "2026-01-01T00:00:00+00:00",
                         "detail": "timeout"}],
        coverage={"nse": {"timestamp": "2026-01-01T00:00:00+00:00", "ok": True}},
        last_run_utc="2026-01-01T05:00:00+00:00",
        manual_actions=[{"alert_id": "A1", "idx": 0, "at": "2026-01-01T06:00:00+00:00",
                         "resolution": "SENT", "actor": "operator", "reason": "checked",
                         "message_id": 99}],
    )
    first = LedgerStore(str(tmp_path / "a.sqlite3"))
    first.hydrate(snapshot)
    assert first.export().to_dict() == snapshot.to_dict()
    first.hydrate(snapshot)  # idempotent
    assert first.export().to_dict() == snapshot.to_dict()

    second = LedgerStore(str(tmp_path / "b.sqlite3"))
    second.from_dict(snapshot.to_dict())
    assert second.export().to_dict() == snapshot.to_dict()
    first.close()
    second.close()


def test_ledger_schema_migration_is_idempotent(tmp_path):
    path = str(tmp_path / "schema.sqlite3")
    store = LedgerStore(path)
    store.migrate_schema()
    store.migrate_schema()
    tables = {row[0] for row in store._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"events", "alerts", "alerts_parts", "reviews", "rejections",
                "checkpoints", "source_outages", "audit_log", "meta", "metrics",
                "quarantine"}
    assert required <= tables
    meta = store._conn.execute("SELECT * FROM meta WHERE id=1").fetchone()
    assert meta["schema_version"] == "1.0"
    assert store._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    store.close()


def test_ledger_crash_mid_write_reopens_intact(tmp_path):
    db = str(tmp_path / "crash.sqlite3")
    script = """
import os, sys
sys.path.insert(0, {root!r})
from artha.ledger import LedgerStore
from artha.state import StateData
class Crash(LedgerStore):
    calls = 0
    def _finish_write(self):
        Crash.calls += 1
        if Crash.calls >= 2:
            os._exit(9)
        super()._finish_write()
store = Crash({db!r})
store.hydrate(StateData(events={{"KEEP": {{"module": "M", "outcome": "OK",
    "detail": {{}}, "at": "2026-01-01T00:00:00+00:00"}}}}))
store.save(StateData(revision=1, events={{"NEW": {{"module": "M", "outcome": "OK",
    "detail": {{}}, "at": "2026-01-01T01:00:00+00:00"}}}}), None)
""".format(root=str(ROOT), db=db)
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 9, proc.stderr
    reopened = LedgerStore(db)
    events = reopened.load()[0].events
    assert "KEEP" in events
    assert "NEW" not in events
    reopened.close()


def test_scanner_saves_snapshot_exactly_once_per_run(tmp_path, monkeypatch):
    import artha.scanner as scanner

    class CountingStore:
        instances = []
        saves = 0

        def __init__(self, *args, **kwargs):
            self.loads = 0
            CountingStore.instances.append(self)

        def load(self):
            self.loads += 1
            return StateData(), None

        def save(self, state, sha):
            CountingStore.saves += 1
            return True

    monkeypatch.setattr(scanner, "LocalStateStore", CountingStore)
    monkeypatch.setattr(scanner, "GitHubStateStore", CountingStore)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    fixtures = tmp_path / "fixtures.json"
    fixtures.write_text(json.dumps({"events": []}), encoding="utf-8")
    args = (str(ROOT / "config" / "policy.json"), str(tmp_path / "state.json"),
            str(fixtures))
    code, _rep = scanner.run(*args, dry_run=True, mode="FIXTURE")
    assert code == 1
    assert CountingStore.saves == 1
    assert CountingStore.instances[0].loads == 1

    # Every early return also pushes exactly one snapshot.
    code, _rep = scanner.run(*args, dry_run=False, mode="LIVE")
    assert code == 1
    assert CountingStore.saves == 2
    assert CountingStore.instances[1].loads == 1


def test_ledger_path_for_is_stable():
    assert ledger_path_for("state.json").endswith("state.json.sqlite3")
    assert isinstance(LocalStateStore("x.json"), LocalStateStore)
