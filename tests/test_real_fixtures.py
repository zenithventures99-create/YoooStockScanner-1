"""Real-fixture regression tests.

These tests assert exact extracted paise values against committed real filings.
They skip explicitly when fixtures are absent (never silently pass).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIX_DIR = ROOT / "tests" / "fixtures" / "real"
MANIFEST = FIX_DIR / "manifest.json"


def _load_manifest():
    if not MANIFEST.is_file():
        pytest.skip("fixtures absent: tests/fixtures/real/manifest.json not committed")
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_real_fixtures_manifest_present_or_skipped():
    data = _load_manifest()
    assert isinstance(data.get("documents"), list)
    assert len(data["documents"]) >= 15


@pytest.mark.parametrize("doc", _load_manifest().get("documents", []) if MANIFEST.is_file() else [])
def test_real_fixture_document(doc):
    data = _load_manifest()
    # parametrize above is evaluated at import; guard again
    path = FIX_DIR / doc["file"]
    if not path.exists():
        pytest.skip(f"fixture file missing: {doc['file']}")
    raw = path.read_bytes()
    kind = doc.get("kind")
    if kind == "quarterly_xbrl":
        from artha.acquire import xbrl
        x = xbrl.extract(raw)
        exp = doc["expected"]
        assert x.get("ok") is True
        assert x.get("sales_current_paise") == exp["sales_current_paise"]
        assert x.get("pat_current_paise") == exp["pat_current_paise"]
        if "basis" in exp:
            assert x.get("basis") == exp["basis"]
    elif kind == "annual_xbrl":
        from artha.acquire import xbrl
        x = xbrl.extract_annual_revenue(raw)
        exp = doc["expected"]
        assert x.get("ok") is True
        assert x.get("revenue_paise") == exp["revenue_paise"]
        assert x.get("audited") is True
    elif kind == "order_pdf":
        from artha.acquire import parser
        p = parser.extract_text(raw)
        assert p.get("attachment_parsed") is True
        exp = doc.get("expected", {})
        for needle in exp.get("must_contain", []):
            assert needle.lower() in (p.get("text") or "").lower()
    else:
        pytest.skip(f"unknown fixture kind: {kind}")
