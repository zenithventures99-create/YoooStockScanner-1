"""Quarantine and DLQ reprocessing tests."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha import quarantine, telemetry  # noqa: E402
from artha.acquire import parser, xbrl  # noqa: E402
from artha.ledger import LedgerStore  # noqa: E402


def _xbrl(start, end):
    return (
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:us="http://example.invalid/us-gaap">'
        '<xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>'
        '<xbrli:context id="c"><xbrli:startDate>{}</xbrli:startDate>'
        '<xbrli:endDate>{}</xbrli:endDate></xbrli:context>'
        '<us:RevenueFromOperations contextRef="c" unitRef="INR">1000000</us:RevenueFromOperations>'
        '</xbrli:xbrl>'
    ).format(start, end).encode("utf-8")


BAD_XBRL = _xbrl("2025-09-01", "2025-09-30")   # 30 days: no quarter context
GOOD_XBRL = _xbrl("2025-07-01", "2025-09-30")  # 91 days: Q2 context


@pytest.fixture
def bound(tmp_path):
    ledger = LedgerStore(str(tmp_path / "ledger.sqlite3"))
    root = tmp_path / "quarantine"
    quarantine.configure(ledger=ledger, root=root)
    telemetry.bind_ledger(ledger)
    yield ledger, root
    telemetry.bind_ledger(None)
    quarantine.reset()
    ledger.close()


def test_parser_failure_is_quarantined_not_dropped(bound):
    ledger, root = bound
    raw = b"%PDF-1.4 not actually parseable"
    result = parser.extract_text(raw)
    assert result["parse_failed"] is True
    sha = hashlib.sha256(raw).hexdigest()
    assert (root / "{}.pdf".format(sha)).read_bytes() == raw
    rows = ledger.quarantine_rows("PENDING")
    assert [row["sha256"] for row in rows] == [sha]
    assert rows[0]["kind"] == "parser_text"
    assert ledger.get_metrics("events_quarantined") == 1


def test_xbrl_context_failure_is_quarantined(bound):
    ledger, root = bound
    result = xbrl.extract(BAD_XBRL)
    assert result["ok"] is False
    assert "QUARTER_CONTEXT_UNRESOLVED" in result["reason"]
    sha = hashlib.sha256(BAD_XBRL).hexdigest()
    assert (root / "{}.xml".format(sha)).read_bytes() == BAD_XBRL
    rows = ledger.quarantine_rows("PENDING")
    assert rows[0]["kind"] == "xbrl_context"
    assert rows[0]["sha256"] == sha


def test_reprocess_quarantine_works(bound):
    ledger, root = bound
    assert xbrl.extract(BAD_XBRL)["ok"] is False
    sha = hashlib.sha256(BAD_XBRL).hexdigest()
    # Fix the stored bytes; reprocessing must use current logic on the file.
    (root / "{}.xml".format(sha)).write_bytes(GOOD_XBRL)
    summary = quarantine.reprocess_pending(ledger, root=root)
    assert summary["reprocessed"] == 1
    assert summary["failed"] == 0
    row = ledger.quarantine_rows()[0]
    assert row["status"] == "REPROCESSED"
    assert ledger.get_metrics("events_parsed") >= 1

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "reprocess_quarantine.py"),
         "--db", ledger.path, "--quarantine-dir", str(root)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["seen"] == 0  # idempotent: no pending rows
