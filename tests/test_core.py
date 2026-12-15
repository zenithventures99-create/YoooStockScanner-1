"""Offline adversarial test suite for Project Artha.
Run: python -m pytest tests/test_core.py -v
"""
from __future__ import annotations

import json
import os
import sys
import pytest
from pathlib import Path
from datetime import datetime, timezone, timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha import financials as fin
from artha import policy as pol
from artha import sources as src
from artha import reports
from artha.engines import results_surge, big_orders
from artha.state import (
    Outbox, LocalStateStore, StateData, generate_alert_id,
    PART_SENT, PART_DELIVERY_UNKNOWN, PART_PENDING, PART_DELIVERY_FAILED,
)
from artha.locking import StateLock
from artha.telegram import FakeTransport, SendResult, OUTCOME_SENT, OUTCOME_UNKNOWN

SYNTH_HOST = "filings.synthetic.invalid"
SYNTH_URL = "https://filings.synthetic.invalid/announcement/0001"
HASH64 = "a" * 64
IST = timezone(timedelta(hours=5, minutes=30))


def approved_policy(**overrides):
    values = {
        "OD-1": "BOTH_TRIGGERS",
        "OD-2": "INCLUSIVE_GE",
        "OD-3": "SIMPLIFIED_FOUR_TIERS",
        "OD-4": "CONSOLIDATED_PAT",
        "OD-5": "FORCE_REVIEW",
        "OD-6": "REVENUE_FROM_OPERATIONS_QUARANTINE_FINANCIAL",
        "OD-7": "AUDITED_FY",
        "OD-8": "HEADLINE_TOTAL_TAX_AS_DISCLOSED_INR_ONLY",
        "OD-9": "FIRM_AWARD_ONLY",
    }
    values.update(overrides)
    doc = {
        "environment": "TEST_ONLY",
        "decisions": {
            od: {"status": "OWNER_APPROVED", "value": v, "approval_reference": "SYNTHETIC-TEST-REFERENCE-0001"}
            for od, v in values.items()
        },
    }
    return pol.parse_policy_document(json.dumps(doc))


@pytest.fixture
def allow_synthetic(monkeypatch):
    monkeypatch.setattr(src, "OFFICIAL_SOURCE_ALLOWLIST", frozenset({SYNTH_HOST}))


@pytest.fixture
def outbox(tmp_path):
    with StateLock(str(tmp_path / "state.lock")) as guard:
        store = LocalStateStore(str(tmp_path / "state.json"))
        ob = Outbox(store, guard)
        ob.load()
        yield ob


def rs_event(over):
    event = {
        "module": "RESULTS_SURGE",
        "issuer": "SYN001",
        "source_url": SYNTH_URL,
        "event_timestamp": "2026-01-01T10:00:00+00:00",
        "artefact_sha256": HASH64,
        "retrieved_at": "2026-01-01T12:00:00+00:00",
        "issuer_in_artefact": True,
        "attachment_parsed": True,
        "period": {"fy_start": 2025, "fy_end": 2026, "quarter": 3, "basis": "CONSOLIDATED"},
        "prior_period": {"fy_start": 2024, "fy_end": 2025, "quarter": 3, "basis": "CONSOLIDATED"},
        "pat_definition": "PAT",
        "revenue_metric": "REVENUE_FROM_OPERATIONS",
        "is_financial_sector": False,
        "restated": False,
        "sales_current_paise": 300 * 10**9,
        "sales_prior_paise": 100 * 10**9,
        "pat_current_paise": 30 * 10**9,
        "pat_prior_paise": 10 * 10**9,
        "exceptional_current_paise": 0,
        "exceptional_prior_paise": 0,
        "mcap_paise": 1500 * 10**9,
        "mcap_as_of": "2026-01-01T12:00:00+00:00",
    }
    event.update(over)
    return event


def bo_event(over):
    event = {
        "module": "BIG_ORDERS",
        "issuer": "SYN002",
        "source_url": SYNTH_URL,
        "event_timestamp": "2026-01-01T10:00:00+00:00",
        "artefact_sha256": HASH64,
        "retrieved_at": "2026-01-01T12:00:00+00:00",
        "issuer_in_artefact": True,
        "attachment_parsed": True,
        "text": "Received an order worth Rs 500 crore.",
        "revenue_paise": 100 * 10**9,
        "revenue_audit": "AUDITED",
        "revenue_fy": "FY2024-25",
    }
    event.update(over)
    return event


# ---------- FINANCIAL CALCULATIONS ----------

def test_fin_01_growth_exactly_100_not_triggered():
    assert fin.growth_exceeds_percent(200, 100) is False

def test_fin_02_growth_one_paise_above():
    assert fin.growth_exceeds_percent(201, 100) is True

def test_fin_03_zero_prior_not_evaluable():
    assert fin.growth_exceeds_percent(100, 0) is None

def test_fin_04_negative_prior_not_evaluable():
    assert fin.growth_exceeds_percent(100, -5) is None

def test_fin_05_mcap_boundary_inclusive():
    assert fin.mcap_meets_threshold(fin.MCAP_THRESHOLD_PAISE) is True
    assert fin.mcap_meets_threshold(fin.MCAP_THRESHOLD_PAISE - 1) is False

def test_fin_06_pat_floor_inclusive():
    assert fin.pat_floor_met(fin.PAT_FLOOR_PAISE, inclusive=True) is True

def test_fin_07_pat_floor_exclusive():
    assert fin.pat_floor_met(fin.PAT_FLOOR_PAISE, inclusive=False) is False

def test_fin_08_pat_floor_requires_bool():
    with pytest.raises(fin.MoneyError):
        fin.pat_floor_met(fin.PAT_FLOOR_PAISE, inclusive="yes")

def test_fin_09_indian_grouping():
    assert fin.parse_paise("Rs 1,25,000") == 125000 * 100

def test_fin_10_western_grouping():
    assert fin.parse_paise("Rs 1,250,000") == 1250000 * 100

def test_fin_11_1250_not_250():
    assert fin.parse_paise("Rs 1,250") == 1250 * 100

def test_fin_12_malformed_grouping_rejected():
    with pytest.raises(fin.GroupingError):
        fin.parse_paise("Rs 1,25")

def test_fin_13_sub_paise_rejected():
    with pytest.raises(fin.SubPaiseError):
        fin.parse_paise("Rs 1.005")

def test_fin_14_negative_display():
    assert fin.growth_display_x100(50, 100) == "-50.00%"

def test_fin_15_tier_no_tier():
    assert fin.classify_order_tier(20, 100) == "NO_TIER"

def test_fin_16_tier_material():
    assert fin.classify_order_tier(21, 100) == "MATERIAL"

def test_fin_17_tier_high_impact():
    assert fin.classify_order_tier(51, 100) == "HIGH_IMPACT"

def test_fin_18_tier_kai_guna():
    assert fin.classify_order_tier(101, 100) == "KAI_GUNA"

def test_fin_19_usd_not_inr():
    amt = fin.parse_amount("$500 crore")
    assert amt.currency == "USD"
    assert not amt.usable_for_inr

def test_fin_20_implied_inr_not_usable():
    amt = fin.parse_amount("500 crore")
    assert amt.confidence == "IMPLIED"
    assert not amt.usable_for_inr


# ---------- BIG ORDERS ----------

def test_bo_01_adjacent_amounts_not_contaminated():
    ev = src.extract_order_evidence("SYN", "Order value Rs 500 crore; project cost Rs 800 crore.", SYNTH_URL, "t", True)
    roles = {m.amount.paise: m.role for m in ev.mentions if m.amount.paise is not None}
    assert roles[500 * 10**9] == src.ROLE_ORDER_VALUE
    assert roles[800 * 10**9] == src.ROLE_PROJECT_COST

def test_bo_02_order_book_excluded():
    ev = src.extract_order_evidence("SYN", "Order book stands at Rs 5,000 crore.", SYNTH_URL, "t", True)
    assert ev.mentions[0].role == src.ROLE_ORDER_BOOK

def test_bo_03_consortium_without_share():
    ev = src.extract_order_evidence("SYN", "Consortium total Rs 900 crore.", SYNTH_URL, "t", True)
    assert src.AMB_CONSORTIUM_WITHOUT_SHARE in ev.ambiguities

def test_bo_04_multiple_order_values():
    ev = src.extract_order_evidence("SYN", "Order Rs 500 crore. Revised order Rs 700 crore.", SYNTH_URL, "t", True)
    assert src.AMB_MULTIPLE_ORDER_VALUES in ev.ambiguities

def test_bo_05_implied_currency_blocks():
    ev = src.extract_order_evidence("SYN", "Order worth 500 crore.", SYNTH_URL, "t", True)
    assert src.AMB_CURRENCY_NOT_EXPLICIT in ev.ambiguities

def test_bo_06_foreign_currency_blocks():
    ev = src.extract_order_evidence("SYN", "Order USD 500 crore.", SYNTH_URL, "t", True)
    assert src.AMB_FOREIGN_CURRENCY in ev.ambiguities

def test_bo_07_attachment_not_parsed():
    ev = src.extract_order_evidence("SYN", "Order Rs 500 crore.", SYNTH_URL, "t", False)
    assert src.AMB_ATTACHMENT_NOT_PARSED in ev.ambiguities

def test_bo_08_no_tier_rejected(outbox, allow_synthetic):
    event = bo_event({"text": "Received an order worth Rs 10 crore."})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "B1", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_bo_09_loi_rejected(outbox, allow_synthetic):
    event = bo_event({"text": "Letter of Intent signed for Rs 500 crore."})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "B2", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_bo_10_multi_year_annualisation(outbox, allow_synthetic):
    event = bo_event({"text": "Order Rs 500 crore over 36 months, equally distributed."})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "B3", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"
    detail = outbox.state.events["B3"]["detail"]
    assert detail["annualised_paise"] == (500 * 10**9 * 12) // 36
    assert src.LIM_MULTI_YEAR in detail["limitations"]

def test_bo_11_unresolved_policy_blocks(outbox):
    event = bo_event({})
    outcome = big_orders.evaluate_big_orders(event, pol.load_policy("missing.json"), outbox, "B4", src.IDENTITY_VERIFIED)
    assert outcome == "POLICY_BLOCKED"

def test_bo_12_identity_incomplete_reviews(outbox, allow_synthetic):
    event = bo_event({})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "B5", src.IDENTITY_INCOMPLETE)
    assert outcome == "REVIEW_REQUIRED"

def test_bo_13_source_unverified_reviews(outbox):
    event = bo_event({})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "B6", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_bo_14_attributable_required(outbox, allow_synthetic):
    event = bo_event({})
    pol_data = approved_policy(**{"OD-8": "ATTRIBUTABLE_SHARE_TAX_AS_DISCLOSED_INR_ONLY"})
    outcome = big_orders.evaluate_big_orders(event, pol_data, outbox, "B7", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_bo_15_ttm_denominator_enforced(outbox, allow_synthetic):
    event = bo_event({})
    pol_data = approved_policy(**{"OD-7": "TTM"})
    outcome = big_orders.evaluate_big_orders(event, pol_data, outbox, "B8", src.IDENTITY_VERIFIED)
    assert outcome == "NOT_EVALUABLE"

def test_bo_16_loa_with_policy(outbox, allow_synthetic):
    event = bo_event({"text": "Letter of Acceptance received for Rs 500 crore."})
    pol_data = approved_policy(**{"OD-9": "FIRM_AWARD_AND_LOA"})
    outcome = big_orders.evaluate_big_orders(event, pol_data, outbox, "B9", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"


# ---------- SOURCE AND EVIDENCE ----------

def test_src_01_complete_identity_stable():
    a = src.event_identity("M", "SYN", SYNTH_URL, "Q3", "text", "ts")
    b = src.event_identity("M", "SYN", SYNTH_URL, "Q3", "text", "ts")
    assert a == b
    assert a[0] == src.IDENTITY_VERIFIED

def test_src_02_incomplete_identity_idempotent():
    a = src.event_identity("M", None, None, None, "same", "same")
    b = src.event_identity("M", None, None, None, "same", "same")
    assert a == b
    assert a[0] == src.IDENTITY_INCOMPLETE

def test_src_03_different_incomplete_differ():
    a = src.event_identity("M", None, None, None, "text a", "t1")
    b = src.event_identity("M", None, None, None, "text b", "t2")
    assert a[1] != b[1]

def test_src_04_allowlist_shipped():
    assert src.OFFICIAL_SOURCE_ALLOWLIST == frozenset({
        "www.bseindia.com", "api.bseindia.com", "www.nseindia.com",
        "nsearchives.nseindia.com", "archives.nseindia.com",
        "nsearchives.nseindia.in", "archives.nseindia.in",
    })

def test_src_05_search_url_not_filing():
    assert src.is_filing_shaped("https://screener.in/full-text-search/?q=order") is False

def test_src_06_source_verified_with_allowlist(allow_synthetic):
    status, reasons = src.verify_source_authority(SYNTH_URL, HASH64, "2026-01-01T12:00:00+00:00", True, True)
    assert status == src.SOURCE_VERIFIED

def test_src_07_duplicate_rss_item(outbox):
    event_id = "E1"
    outbox.record_event(event_id, "RESULTS_SURGE", "QUALIFIED", {})
    assert outbox.is_duplicate(event_id)

def test_src_08_changed_filing_url(outbox):
    event_id = "E2"
    outbox.record_event(event_id, "BIG_ORDERS", "QUALIFIED", {})
    assert outbox.state.events[event_id]["module"] == "BIG_ORDERS"

def test_src_09_inaccessible_pdf(outbox, allow_synthetic):
    event = bo_event({"attachment_parsed": False})
    outcome = big_orders.evaluate_big_orders(event, approved_policy(), outbox, "E3", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_src_10_restated_filing(outbox, allow_synthetic):
    event = rs_event({"restated": True})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E4", src.IDENTITY_VERIFIED)
    assert outbox.state.events["E4"]["detail"].get("restated") is True

def test_src_11_incomplete_history(outbox, allow_synthetic):
    event = rs_event({})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E5", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"


# ---------- STATE AND DELIVERY ----------

def test_state_01_intent_persisted_before_send(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    assert outbox.get_alert("A1")["parts"][0]["status"] == "PENDING"

def test_state_02_message_id_persisted(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    transport = FakeTransport([SendResult(outcome=OUTCOME_SENT, message_id=42)])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    assert outbox.get_alert("A1")["parts"][0]["status"] == "SENT"
    assert outbox.get_alert("A1")["parts"][0]["message_id"] == 42

def test_state_03_no_resend_after_sent(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    transport = FakeTransport([SendResult(outcome=OUTCOME_SENT, message_id=1)])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    deliver_alert(outbox, "A1", transport)
    assert len(transport.sent) == 1

def test_state_04_timeout_is_unknown(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    transport = FakeTransport([TimeoutError()])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    assert outbox.get_alert("A1")["parts"][0]["status"] == "DELIVERY_UNKNOWN"

def test_state_05_connection_reset_is_unknown(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    transport = FakeTransport([ConnectionResetError()])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    assert outbox.get_alert("A1")["parts"][0]["status"] == "DELIVERY_UNKNOWN"

def test_state_06_multipart_partial(outbox):
    outbox.create_alert("A1", "E1", ["part1", "part2"])
    transport = FakeTransport([
        SendResult(outcome=OUTCOME_SENT, message_id=1),
        SendResult(outcome=OUTCOME_UNKNOWN, detail="500"),
    ])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    alert = outbox.get_alert("A1")
    assert alert["parts"][0]["status"] == "SENT"
    assert alert["parts"][1]["status"] == "DELIVERY_UNKNOWN"
    assert alert["status"] == "DELIVERY_UNKNOWN"

def test_state_07_restart_downgrades_sending(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    outbox.mark_part("A1", 0, "SENDING")
    downgraded = outbox.reconcile_after_restart()
    assert downgraded == ["A1#0"]
    assert outbox.get_alert("A1")["parts"][0]["status"] == "DELIVERY_UNKNOWN"

def test_state_08_alert_collision_protected(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    with pytest.raises(Exception):
        outbox.create_alert("A1", "E1", ["different"])

def test_state_09_manual_resolution(outbox):
    outbox.create_alert("A1", "E1", ["hello"])
    transport = FakeTransport([TimeoutError()])
    from artha.state import deliver_alert
    deliver_alert(outbox, "A1", transport)
    outbox.record_manual_action("A1", 0, "SENT", "operator", "checked chat", 999)
    assert outbox.get_alert("A1")["parts"][0]["message_id"] == 999

def test_state_10_corrupt_state_fails_closed(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json")
    store = LocalStateStore(str(path))
    with pytest.raises(Exception):
        store.load()

def test_state_11_dry_run_writes_nothing(tmp_path):
    path = tmp_path / "state.json"
    with StateLock(str(tmp_path / "state.lock")) as guard:
        store = LocalStateStore(str(path))
        outbox = Outbox(store, guard, dry_run=True)
        outbox.load()
        outbox.add_review("E", {"reason": "x"})
        outbox.save()
    assert not path.exists()

def test_state_12_review_survives_restart(tmp_path):
    path = str(tmp_path / "state.json")
    with StateLock(str(tmp_path / "state.lock")) as guard:
        store = LocalStateStore(path)
        outbox = Outbox(store, guard)
        outbox.load()
        outbox.add_review("E", {"reason": "AMBIGUOUS"})
    with StateLock(str(tmp_path / "state.lock")) as guard:
        store = LocalStateStore(path)
        outbox = Outbox(store, guard)
        outbox.load()
    assert outbox.state.reviews["E"]["reason"] == "AMBIGUOUS"


# ---------- REPORT RENDERING ----------

def test_rpt_01_utf16_split_preserves_content():
    text = "\U0001F600" * 400 + "tail"
    parts = reports.split_message(text, "AR-TEST", budget=100)
    assert "".join(p.split("\n", 1)[1] for p in parts) == text
    for part in parts:
        assert reports.utf16_length(part) <= 100

def test_rpt_02_emoji_counts_two():
    assert reports.utf16_length("\U0001F600") == 2

def test_rpt_03_long_company_name():
    text = "A" * 5000
    parts = reports.split_message(text, "AR-TEST", budget=3900)
    assert len(parts) > 1
    reconstructed = "".join(p.split("\n", 1)[1] for p in parts)
    assert reconstructed == text

def test_rpt_04_exact_budget():
    text = "A" * 3900
    parts = reports.split_message(text, "AR-TEST", budget=3900)
    assert len(parts) == 1

def test_rpt_05_over_budget():
    text = "A" * 3901
    parts = reports.split_message(text, "AR-TEST", budget=3900)
    assert len(parts) == 2

def test_rpt_06_alert_id_in_every_part():
    text = "A" * 5000
    parts = reports.split_message(text, "AR-TEST-123", budget=1000)
    for part in parts:
        assert "AR-TEST-123" in part

def test_rpt_07_part_numbering():
    text = "A" * 5000
    parts = reports.split_message(text, "AR-TEST", budget=1000)
    for i, part in enumerate(parts):
        assert "PART {}/{}".format(i + 1, len(parts)) in part

def test_rpt_08_no_truncation():
    text = "ABCDEFGHIJ" * 1000
    parts = reports.split_message(text, "AR-TEST", budget=1000)
    reconstructed = "".join(p.split("\n", 1)[1] for p in parts)
    assert reconstructed == text

def test_rpt_09_supplementary_plane():
    text = "\U0001F600\U0001F601\U0001F602" * 100
    parts = reports.split_message(text, "AR-TEST", budget=100)
    reconstructed = "".join(p.split("\n", 1)[1] for p in parts)
    assert reconstructed == text

def test_rpt_10_template_preservation():
    event = rs_event({})
    detail = {"status": "QUALIFIED", "trigger": "BOTH", "sales_trigger": True, "pat_trigger": True}
    report = reports.build_results_surge_report(event, detail, "fp123", [])
    assert "PROJECT ARTHA" in report
    assert "RESULTS SURGE ALERT" in report
    assert "Screening information only." in report


# ---------- POLICY ----------

def test_pol_01_shipped_policy_unresolved():
    pol_data = pol.load_policy(str(ROOT / "config" / "policy.json"))
    assert len(pol.all_unresolved(pol_data)) == 9

def test_pol_02_every_permitted_readable():
    for od in pol.OD_IDS:
        for value in pol.PERMITTED[od]:
            pol_data = approved_policy(**{od: value})
            assert pol.read_od(pol_data, od) == value

def test_pol_03_placeholder_reference_rejected():
    pol_data = approved_policy()
    pol_data["decisions"]["OD-1"]["approval_reference"] = "TEST_ONLY"
    assert "OD-1" in pol.unresolved_for_module("RESULTS_SURGE", pol_data)

def test_pol_04_short_reference_rejected():
    pol_data = approved_policy()
    pol_data["decisions"]["OD-1"]["approval_reference"] = "abc"
    assert "OD-1" in pol.unresolved_for_module("RESULTS_SURGE", pol_data)

def test_pol_05_invalid_value_rejected():
    pol_data = approved_policy()
    pol_data["decisions"]["OD-2"]["value"] = "MAYBE"
    assert "OD-2" in pol.unresolved_for_module("RESULTS_SURGE", pol_data)

def test_pol_06_duplicate_json_key_rejected():
    with pytest.raises(Exception):
        pol.parse_policy_document('{"decisions":{},"decisions":{}}')

def test_pol_07_unknown_decision_rejected():
    with pytest.raises(Exception):
        pol.parse_policy_document('{"decisions":{"OD-99":{}}}')

def test_pol_08_test_only_cannot_production():
    assert not pol.production_eligible(approved_policy())

def test_pol_09_module_isolation():
    pol_data = approved_policy()
    pol_data["decisions"]["OD-7"]["status"] = "UNRESOLVED"
    assert pol.unresolved_for_module("RESULTS_SURGE", pol_data) == ()
    assert pol.unresolved_for_module("BIG_ORDERS", pol_data) == ("OD-7",)

def test_pol_10_od3_presentation_only():
    pol_data = approved_policy()
    pol_data["decisions"]["OD-3"]["status"] = "UNRESOLVED"
    assert "OD-3" not in pol.unresolved_for_module("BIG_ORDERS", pol_data)


# ---------- RESULTS SURGE ----------

def test_rs_01_unresolved_policy_blocks(outbox, allow_synthetic):
    event = rs_event({})
    outcome = results_surge.evaluate_results_surge(event, pol.load_policy("missing.json"), outbox, "E1", src.IDENTITY_VERIFIED)
    assert outcome == "POLICY_BLOCKED"

def test_rs_02_incomplete_identity_reviews(outbox, allow_synthetic):
    event = rs_event({})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E2", src.IDENTITY_INCOMPLETE)
    assert outcome == "REVIEW_REQUIRED"

def test_rs_03_qualified(outbox, allow_synthetic):
    event = rs_event({})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E3", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"

def test_rs_04_unknown_trigger_not_rejected(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 100 * 10**9, "sales_prior_paise": 100 * 10**9, "pat_current_paise": None})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E4", src.IDENTITY_VERIFIED)
    assert outcome == "NOT_EVALUABLE"

def test_rs_05_mcap_below_rejects(outbox, allow_synthetic):
    event = rs_event({"mcap_paise": fin.MCAP_THRESHOLD_PAISE - 1})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E5", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_rs_06_basis_mismatch_reviews(outbox, allow_synthetic):
    event = rs_event({"prior_period": {"fy_start": 2024, "fy_end": 2025, "quarter": 3, "basis": "STANDALONE"}})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E6", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_rs_07_floor_scope_both_rejects(outbox, allow_synthetic):
    event = rs_event({"pat_prior_paise": fin.PAT_FLOOR_PAISE - 1})
    pol_data = approved_policy(**{"OD-1": "BOTH_TRIGGERS"})
    outcome = results_surge.evaluate_results_surge(event, pol_data, outbox, "E7", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_rs_08_floor_scope_profit_only_allows(outbox, allow_synthetic):
    event = rs_event({"pat_prior_paise": fin.PAT_FLOOR_PAISE - 1})
    pol_data = approved_policy(**{"OD-1": "PROFIT_TRIGGER_ONLY"})
    outcome = results_surge.evaluate_results_surge(event, pol_data, outbox, "E8", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"

def test_rs_09_exclusive_boundary(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 100 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_current_paise": 30 * 10**9, "pat_prior_paise": fin.PAT_FLOOR_PAISE})
    pol_data = approved_policy(**{"OD-2": "EXCLUSIVE_GT"})
    outcome = results_surge.evaluate_results_surge(event, pol_data, outbox, "E9", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_rs_10_exceptionals_force_review(outbox, allow_synthetic):
    event = rs_event({"exceptional_current_paise": 10**9})
    pol_data = approved_policy(**{"OD-5": "FORCE_REVIEW"})
    outcome = results_surge.evaluate_results_surge(event, pol_data, outbox, "E10", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_rs_11_financial_sector_quarantined(outbox, allow_synthetic):
    event = rs_event({"is_financial_sector": True})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E11", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_rs_12_loss_to_profit_reviews(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 100 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_prior_paise": -100, "pat_current_paise": 500})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E12", src.IDENTITY_VERIFIED)
    assert outcome == "REVIEW_REQUIRED"

def test_rs_13_pat_definition_enforced(outbox, allow_synthetic):
    pol_data = approved_policy(**{"OD-4": "PAT_ATTRIBUTABLE_TO_OWNERS"})
    outcome = results_surge.evaluate_results_surge(rs_event({}), pol_data, outbox, "E13", src.IDENTITY_VERIFIED)
    assert outcome == "NOT_EVALUABLE"

def test_rs_14_revenue_metric_enforced(outbox, allow_synthetic):
    pol_data = approved_policy(**{"OD-6": "TOTAL_INCOME_QUARANTINE_FINANCIAL"})
    outcome = results_surge.evaluate_results_surge(rs_event({}), pol_data, outbox, "E14", src.IDENTITY_VERIFIED)
    assert outcome == "NOT_EVALUABLE"

def test_rs_15_mcap_missing_not_evaluable(outbox, allow_synthetic):
    event = rs_event({"mcap_paise": None})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E15", src.IDENTITY_VERIFIED)
    assert outcome == "NOT_EVALUABLE"

def test_rs_16_no_trigger_rejected(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 150 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_current_paise": 15 * 10**9, "pat_prior_paise": 10 * 10**9})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E16", src.IDENTITY_VERIFIED)
    assert outcome == "REJECTED"

def test_rs_17_both_triggers(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 300 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_current_paise": 30 * 10**9, "pat_prior_paise": 10 * 10**9})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E17", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"
    assert outbox.state.events["E17"]["detail"]["trigger"] == "BOTH"

def test_rs_18_sales_only(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 300 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_current_paise": 15 * 10**9, "pat_prior_paise": 10 * 10**9})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E18", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"
    assert outbox.state.events["E18"]["detail"]["trigger"] == "SALES"

def test_rs_19_profit_only(outbox, allow_synthetic):
    event = rs_event({"sales_current_paise": 150 * 10**9, "sales_prior_paise": 100 * 10**9,
                      "pat_current_paise": 30 * 10**9, "pat_prior_paise": 10 * 10**9})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E19", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"
    assert outbox.state.events["E19"]["detail"]["trigger"] == "PROFIT"

def test_rs_20_restated_flagged(outbox, allow_synthetic):
    event = rs_event({"restated": True})
    outcome = results_surge.evaluate_results_surge(event, approved_policy(), outbox, "E20", src.IDENTITY_VERIFIED)
    assert outcome == "QUALIFIED"
    assert outbox.state.events["E20"]["detail"].get("restated") is True


# ---------- INTEGRATION ----------

def test_int_01_fixture_only_non_zero(tmp_path, monkeypatch):
    from artha.scanner import run
    monkeypatch.setenv("OPERATOR_CHAT_ID", "test-operator")
    fixtures = tmp_path / "f.json"
    fixtures.write_text(json.dumps({"events": []}))
    code, report = run(
        policy_path=str(ROOT / "config" / "policy.json"),
        state_path=str(tmp_path / "state.json"),
        fixtures_path=str(fixtures),
        dry_run=True,
    )
    assert code == 1
    assert report["acquisition_status"] == "ACQUISITION_NOT_IMPLEMENTED"
    assert report["operational_scan"] is False

def test_int_02_module_order():
    from artha.scanner import MODULE_RS, MODULE_BO
    assert MODULE_RS == "RESULTS_SURGE"
    assert MODULE_BO == "BIG_ORDERS"

def test_int_03_alert_id_format():
    alert_id = generate_alert_id("RESULTS_SURGE", "E-abc123def456", "20260101")
    assert alert_id.startswith("AR-PEAD-20260101-")

def test_int_04_no_buyback_module():
    assert not hasattr(results_surge, "evaluate_buyback")
    assert not hasattr(big_orders, "evaluate_buyback")

def test_int_05_state_size_guard(tmp_path):
    path = str(tmp_path / "state.json")
    with StateLock(str(tmp_path / "state.lock")) as guard:
        store = LocalStateStore(path)
        outbox = Outbox(store, guard)
        outbox.load()
        for i in range(10000):
            outbox.state.events["E{}".format(i)] = {"data": "x" * 100}
        with pytest.raises(Exception):
            outbox.save()