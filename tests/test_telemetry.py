"""Structured telemetry output and integer metric increments."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha import telemetry  # noqa: E402
from artha.ledger import LedgerStore  # noqa: E402


def test_structured_output_has_required_fields(capsys):
    telemetry.reset()
    record = telemetry.emit("info", "scanner started", module="artha.scanner",
                            event_id="E1", policy_fingerprint="fp123", detail="x")
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed == record
    for key in ("timestamp", "level", "module", "event_id",
                "policy_fingerprint", "message"):
        assert key in parsed
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "scanner started"


def test_context_defaults_and_metric_increments(tmp_path):
    ledger = LedgerStore(str(tmp_path / "telemetry.sqlite3"))
    telemetry.reset()
    telemetry.bind_ledger(ledger)
    telemetry.set_context(event_id="E1", policy_fingerprint="fp456")
    try:
        record = json.loads(telemetry.format_record("WARN", "careful", module="artha.ledger"))
        assert record["event_id"] == "E1"
        assert record["policy_fingerprint"] == "fp456"

        assert telemetry.bump("events_discovered", 3) == 3
        assert telemetry.bump("events_discovered", 2) == 5
        assert telemetry.bump("api_latency_ms", 12) == 12
        assert ledger.get_metrics("events_discovered") == 5
        assert ledger.get_metrics()["api_latency_ms"] == 12
        with pytest.raises(TypeError):
            telemetry.bump("events_discovered", True)
    finally:
        telemetry.reset()
        ledger.close()
