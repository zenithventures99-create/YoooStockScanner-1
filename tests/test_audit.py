"""Audit-chain continuity and tamper detection."""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from artha.ledger import GENESIS_HASH, LedgerStore  # noqa: E402
from verify_audit_trail import verify  # noqa: E402


def test_audit_chain_clean_passes(tmp_path):
    ledger = LedgerStore(str(tmp_path / "clean.sqlite3"))
    first = ledger.append_audit_log("QUALIFIED", "E1")
    second = ledger.append_audit_log("ALERT_SENT", "A1#0")
    rows = ledger.audit_rows()
    assert [row["action"] for row in rows] == ["QUALIFIED", "ALERT_SENT"]
    assert rows[0]["prev_hash"] == GENESIS_HASH
    assert rows[1]["prev_hash"] == first
    expected = hashlib.sha256(
        (GENESIS_HASH + "QUALIFIED" + "E1" + rows[0]["ts"]).encode("utf-8")
    ).hexdigest()
    assert first == expected
    assert second != first
    ledger.close()
    ok, issues = verify(ledger.path)
    assert ok is True and issues == []

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_audit_trail.py"), ledger.path],
        cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_tampered_row_fails_verification(tmp_path):
    ledger = LedgerStore(str(tmp_path / "tampered.sqlite3"))
    ledger.append_audit_log("QUALIFIED", "E1")
    ledger.append_audit_log("ALERT_SENT", "A1#0")
    ledger.close()
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "tampered.sqlite3"))
    conn.execute("UPDATE audit_log SET action='TAMPERED' WHERE seq=1")
    conn.commit()
    conn.close()

    ok, issues = verify(str(tmp_path / "tampered.sqlite3"))
    assert ok is False
    assert issues

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_audit_trail.py"),
         str(tmp_path / "tampered.sqlite3")],
        cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
