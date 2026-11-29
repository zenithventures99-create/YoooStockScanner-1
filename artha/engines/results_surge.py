"""RESULTS_SURGE (PEAD) screening engine.
Evaluates quarterly financial results against owner-approved thresholds.
Uses integer-paise arithmetic exclusively.
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional, Tuple
from .. import financials as fin
from .. import policy as pol
from ..sources import IDENTITY_INCOMPLETE, IDENTITY_VERIFIED

QUALIFIED = "QUALIFIED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
REJECTED = "REJECTED"
NOT_EVALUABLE = "NOT_EVALUABLE"
POLICY_BLOCKED = "POLICY_BLOCKED"

TRIGGER_SALES = "SALES"
TRIGGER_PROFIT = "PROFIT"
TRIGGER_BOTH = "BOTH"
TRIGGER_NONE = "NONE"

def _periods_comparable(current: Dict[str, Any], prior: Dict[str, Any]) -> bool:
    try:
        cur_q = int(current.get("quarter"))
        pri_q = int(prior.get("quarter"))
        cur_fy_start = int(current.get("fy_start"))
        pri_fy_start = int(prior.get("fy_start"))
    except (TypeError, ValueError):
        return False
    if cur_q != pri_q: return False
    if cur_fy_start != pri_fy_start + 1: return False
    if not (1 <= cur_q <= 4): return False
    return True

def _basis_consistent(current: Dict[str, Any], prior: Dict[str, Any]) -> bool:
    cur_basis = current.get("basis")
    pri_basis = prior.get("basis")
    if cur_basis is None or pri_basis is None: return False
    if cur_basis not in ("CONSOLIDATED", "STANDALONE"): return False
    if pri_basis not in ("CONSOLIDATED", "STANDALONE"): return False
    return cur_basis == pri_basis

def evaluate_results_surge(
    event: Dict[str, Any],
    policy: Dict[str, Any],
    outbox: Any,
    event_id: str,
    identity_status: str,
) -> str:
    # Gate 1: Policy
    unresolved = pol.unresolved_for_module("RESULTS_SURGE", policy)
    if unresolved:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": POLICY_BLOCKED, "unresolved_ods": list(unresolved)})
        return POLICY_BLOCKED

    # Gate 2: Identity
    if identity_status != IDENTITY_VERIFIED:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "IDENTITY_INCOMPLETE"})
        return REVIEW_REQUIRED

    # Gate 3: Period comparability
    current = event.get("period") or {}
    prior = event.get("prior_period") or {}
    if not _periods_comparable(current, prior):
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "PERIODS_NOT_COMPARABLE"})
        return REVIEW_REQUIRED

    # Gate 4: Basis consistency
    if not _basis_consistent(current, prior):
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "BASIS_MISMATCH_OR_UNKNOWN"})
        return REVIEW_REQUIRED

    # Gate 5: PAT definition (OD-4)
    approved_pat = pol.read_pat_definition(policy)
    if approved_pat == "CONSOLIDATED_PAT" and current.get("basis") != "CONSOLIDATED":
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "APPROVED_BASIS_UNAVAILABLE"})
        return NOT_EVALUABLE
    elif approved_pat == "STANDALONE_PAT" and current.get("basis") != "STANDALONE":
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "APPROVED_BASIS_UNAVAILABLE"})
        return NOT_EVALUABLE
    elif approved_pat == "PAT_ATTRIBUTABLE_TO_OWNERS" and event.get("pat_definition") != "ATTRIBUTABLE_TO_OWNERS":
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "ATTRIBUTABLE_PAT_UNAVAILABLE"})
        return NOT_EVALUABLE

    # Gate 6: Revenue metric (OD-6)
    approved_metric = pol.read_revenue_metric(policy)
    input_metric = event.get("revenue_metric")
    if approved_metric.startswith("REVENUE_FROM_OPERATIONS") and input_metric != "REVENUE_FROM_OPERATIONS":
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "APPROVED_REVENUE_METRIC_UNAVAILABLE"})
        return NOT_EVALUABLE
    elif approved_metric.startswith("TOTAL_INCOME") and input_metric != "TOTAL_INCOME":
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "APPROVED_REVENUE_METRIC_UNAVAILABLE"})
        return NOT_EVALUABLE

    # Gate 7: Financial sector (OD-6)
    if event.get("is_financial_sector") is not False:
        outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "FINANCIAL_SECTOR_OR_UNKNOWN"})
        return REVIEW_REQUIRED

    # Gate 8: Market cap
    mcap = fin.mcap_meets_threshold(event.get("mcap_paise"))
    if mcap is False:
        outbox.add_rejection(event_id, "MCAP_BELOW_THRESHOLD")
        return REJECTED
    if mcap is None or not event.get("mcap_as_of"):
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "MCAP_MISSING_OR_UNDATED"})
        return NOT_EVALUABLE

    # Gate 9: PAT floor (OD-1, OD-2)
    scope = pol.read_pat_floor_scope(policy)
    boundary = pol.read_pat_floor_boundary(policy)
    inclusive = (boundary == "INCLUSIVE_GE")
    prior_pat = event.get("pat_prior_paise")
    floor = fin.pat_floor_met(prior_pat, inclusive)
    if scope == "BOTH_TRIGGERS":
        if floor is None:
            outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "PAT_FLOOR_UNKNOWN"})
            return NOT_EVALUABLE
        if floor is False:
            outbox.add_rejection(event_id, "PAT_FLOOR_FAIL_BOTH_TRIGGERS")
            return REJECTED

    # Gate 10: Growth calculations
    sales_current = event.get("sales_current_paise")
    sales_prior = event.get("sales_prior_paise")
    pat_current = event.get("pat_current_paise")
    pat_prior = event.get("pat_prior_paise")
    sales_growth = fin.growth_exceeds_percent(sales_current, sales_prior)
    pat_growth = fin.growth_exceeds_percent(pat_current, pat_prior)

    loss_to_profit = (isinstance(pat_prior, int) and pat_prior < 0 and isinstance(pat_current, int) and pat_current > 0)

    # Gate 11: Exceptional items (OD-5)
    exc_cur = event.get("exceptional_current_paise")
    exc_pri = event.get("exceptional_prior_paise")
    exceptionals_unknown = (exc_cur is None or exc_pri is None)
    exceptionals_nonzero = bool(exc_cur) or bool(exc_pri)

    # Trigger evaluation
    sales_ok = (sales_growth is True)
    pat_ok = (pat_growth is True)
    if scope == "PROFIT_TRIGGER_ONLY" and pat_ok and floor is not True:
        pat_ok = False

    # Outcome determination
    if sales_ok or pat_ok:
        if pat_ok and (exceptionals_unknown or exceptionals_nonzero):
            exceptional_policy = pol.read_exceptional_policy(policy)
            if exceptionals_unknown or exceptional_policy == "FORCE_REVIEW":
                outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "EXCEPTIONAL_ITEMS_REQUIRE_REVIEW"})
                return REVIEW_REQUIRED
        trigger = TRIGGER_BOTH if (sales_ok and pat_ok) else (TRIGGER_SALES if sales_ok else TRIGGER_PROFIT)
        outbox.record_event(event_id, "RESULTS_SURGE", QUALIFIED, {
            "trigger": trigger, "sales_growth": sales_growth, "pat_growth": pat_growth,
            "loss_to_profit": loss_to_profit, "restated": event.get("restated", False),
        })
        return QUALIFIED

    if sales_growth is None or pat_growth is None or loss_to_profit:
        if loss_to_profit:
            outbox.add_review(event_id, {"module": "RESULTS_SURGE", "outcome": REVIEW_REQUIRED, "reason": "LOSS_TO_PROFIT_NO_APPROVED_PATH"})
            return REVIEW_REQUIRED
        outbox.record_event(event_id, "RESULTS_SURGE", NOT_EVALUABLE, {"reason": "TRIGGER_UNKNOWN"})
        return NOT_EVALUABLE

    outbox.add_rejection(event_id, "NO_TRIGGER")
    return REJECTED

__all__ = ["QUALIFIED", "REVIEW_REQUIRED", "REJECTED", "NOT_EVALUABLE", "POLICY_BLOCKED", "evaluate_results_surge"]
