"""RESULTS_SURGE screening engine."""
from __future__ import annotations
from .. import financials as fin
from .. import policy as pol
from ..sources import IDENTITY_VERIFIED

QUALIFIED = "QUALIFIED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
REJECTED = "REJECTED"
NOT_EVALUABLE = "NOT_EVALUABLE"
POLICY_BLOCKED = "POLICY_BLOCKED"


def _comparable(cur, pri):
    try:
        cq, pq = int(cur.get("quarter")), int(pri.get("quarter"))
        cs, ps = int(cur.get("fy_start")), int(pri.get("fy_start"))
    except (TypeError, ValueError):
        return False
    return cq == pq and cs == ps + 1 and 1 <= cq <= 4


def _basis_ok(cur, pri):
    cb, pb = cur.get("basis"), pri.get("basis")
    return cb in ("CONSOLIDATED", "STANDALONE") and cb == pb


def evaluate_results_surge(event, policy, outbox, event_id, identity_status):
    unresolved = pol.unresolved_for_module("RESULTS_SURGE", policy)
    if unresolved:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": POLICY_BLOCKED, "unresolved_ods": list(unresolved)})
        return POLICY_BLOCKED
    if identity_status != IDENTITY_VERIFIED:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "IDENTITY_INCOMPLETE"})
        return REVIEW_REQUIRED
    cur = event.get("period") or {}
    pri = event.get("prior_period") or {}
    if not _comparable(cur, pri):
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "PERIODS_NOT_COMPARABLE"})
        return REVIEW_REQUIRED
    if not _basis_ok(cur, pri):
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "BASIS_MISMATCH_OR_UNKNOWN"})
        return REVIEW_REQUIRED
    ap = pol.read_pat_definition(policy)
    if ap == "CONSOLIDATED_PAT" and cur.get("basis") != "CONSOLIDATED":
        return NOT_EVALUABLE
    if ap == "STANDALONE_PAT" and cur.get("basis") != "STANDALONE":
        return NOT_EVALUABLE
    if ap == "PAT_ATTRIBUTABLE_TO_OWNERS" and event.get("pat_definition") != "ATTRIBUTABLE_TO_OWNERS":
        return NOT_EVALUABLE
    am = pol.read_revenue_metric(policy)
    im = event.get("revenue_metric")
    if am.startswith("REVENUE_FROM_OPERATIONS") and im != "REVENUE_FROM_OPERATIONS":
        return NOT_EVALUABLE
    if am.startswith("TOTAL_INCOME") and im != "TOTAL_INCOME":
        return NOT_EVALUABLE
    if event.get("is_financial_sector") is not False:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "FINANCIAL_SECTOR_OR_UNKNOWN"})
        return REVIEW_REQUIRED

    # Loss-to-profit REVIEW outranks every REJECTED / NOT_EVALUABLE gate below.
    pc = event.get("pat_current_paise")
    pp = event.get("pat_prior_paise")
    l2p = (isinstance(pp, int) and not isinstance(pp, bool) and pp < 0
           and isinstance(pc, int) and not isinstance(pc, bool) and pc > 0)
    if l2p:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "LOSS_TO_PROFIT_NO_APPROVED_PATH"})
        return REVIEW_REQUIRED

    mcap = fin.mcap_meets_threshold(event.get("mcap_paise"))
    if mcap is False:
        outbox.add_rejection(event_id, "MCAP_BELOW_THRESHOLD")
        return REJECTED
    if mcap is None or not event.get("mcap_as_of"):
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "MCAP_MISSING_OR_UNDATED"})
        return NOT_EVALUABLE
    scope = pol.read_pat_floor_scope(policy)
    inclusive = (pol.read_pat_floor_boundary(policy) == "INCLUSIVE_GE")
    floor = fin.pat_floor_met(pp, inclusive)
    if scope == "BOTH_TRIGGERS":
        if floor is None:
            return NOT_EVALUABLE
        if floor is False:
            outbox.add_rejection(event_id, "PAT_FLOOR_FAIL_BOTH_TRIGGERS")
            return REJECTED
    sc, sp = event.get("sales_current_paise"), event.get("sales_prior_paise")
    sg = fin.growth_exceeds_percent(sc, sp)
    pg = fin.growth_exceeds_percent(pc, pp)
    ec, ep = event.get("exceptional_current_paise"), event.get("exceptional_prior_paise")
    exc_unk = (ec is None or ep is None)
    exc_nz = bool(ec) or bool(ep)
    s_ok, p_ok = (sg is True), (pg is True)
    if scope == "PROFIT_TRIGGER_ONLY" and p_ok and floor is not True:
        p_ok = False
    if s_ok or p_ok:
        if p_ok and (exc_unk or exc_nz):
            if exc_unk or pol.read_exceptional_policy(policy) == "FORCE_REVIEW":
                outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "EXCEPTIONAL_ITEMS_REQUIRE_REVIEW"})
                return REVIEW_REQUIRED
        trigger = "BOTH" if (s_ok and p_ok) else ("SALES" if s_ok else "PROFIT")
        outbox.record_event(event_id, "RESULTS_SURGE", QUALIFIED, {
            "trigger": trigger, "sales_growth": sg, "pat_growth": pg,
            "sales_trigger": s_ok, "pat_trigger": p_ok,
            "pat_floor_status": "PASS" if floor is True else "NOT CONFIGURED",
            "mcap_status": "PASS",
            "cross_source_verification": "NOT VERIFIED",
            "restatement_status": "RESTATED" if event.get("restated") else "UNKNOWN",
            "data_completeness": "PARTIAL",
            "loss_to_profit": l2p, "restated": event.get("restated", False),
            "limitations": [],
        })
        return QUALIFIED
    if sg is None or pg is None:
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "TRIGGER_UNKNOWN"})
        return NOT_EVALUABLE
    outbox.add_rejection(event_id, "NO_TRIGGER")
    return REJECTED