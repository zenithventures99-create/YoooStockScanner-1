"""BIG_ORDERS screening engine."""
from __future__ import annotations
import re
from typing import Any, Dict, List, Optional, Tuple
from .. import financials as fin
from .. import policy as pol
from .. import sources as src
from ..sources import IDENTITY_VERIFIED

QUALIFIED = "QUALIFIED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
REJECTED = "REJECTED"
NOT_EVALUABLE = "NOT_EVALUABLE"
POLICY_BLOCKED = "POLICY_BLOCKED"
LIM_MULTI_YEAR = "MULTI_YEAR_UNADJUSTED"
LIM_ANNUALISATION_NOT_SUPPORTABLE = "ANNUALISATION_NOT_SUPPORTABLE"
LIM_OD3_PROVISIONAL = "OD-3_PROVISIONAL_BASE_TIERS_USED"

_EVEN_DIST_RE = re.compile(r"\bequally\b|\bevenly\b|\buniform(?:ly)?\b", re.IGNORECASE)
_NON_EVEN_DIST_RE = re.compile(r"\bmilestone\b|\bstage[\s-]?wise\b|\bpartial\b|\bframework\b", re.IGNORECASE)

def _supports_even_distribution(ev):
    if ev is None: return False
    text = getattr(ev, "text", ev)
    if not isinstance(text, str) or not text.strip(): return False
    if _NON_EVEN_DIST_RE.search(text): return False
    return bool(_EVEN_DIST_RE.search(text))

def _annualise_if_supported(num, dur):
    if num is None or dur is None: return None, None
    if not isinstance(num, int) or isinstance(num, bool) or num <= 0: return None, None
    if not isinstance(dur, int) or isinstance(dur, bool) or dur <= 0: return None, None
    return divmod(num * 12, dur)

def evaluate_big_orders(event, policy, outbox, event_id, identity_status):
    unresolved = pol.unresolved_for_module("BIG_ORDERS", policy)
    if unresolved:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": POLICY_BLOCKED, "unresolved_ods": list(unresolved)})
        return POLICY_BLOCKED

    if identity_status != IDENTITY_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "IDENTITY_INCOMPLETE"})
        return REVIEW_REQUIRED

    attachment_parsed = bool(event.get("attachment_parsed", True))
    authority, _ = src.verify_source_authority(event.get("source_url"), event.get("artefact_sha256"), event.get("retrieved_at"), bool(event.get("issuer_in_artefact")), attachment_parsed)
    if authority != src.SOURCE_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "SOURCE_UNVERIFIED"})
        return REVIEW_REQUIRED

    evidence = src.extract_order_evidence(event.get("issuer"), event.get("text", ""), event.get("source_url"), event.get("event_timestamp"), attachment_parsed)
    if not evidence.is_unambiguous:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "AMBIGUOUS_ORDER_EVIDENCE"})
        return REVIEW_REQUIRED

    categories = pol.read_award_categories(policy)
    allowed = {src.CATEGORY_FIRM_AWARD}
    if categories == "FIRM_AWARD_AND_LOA": allowed.add(src.CATEGORY_LOA)
    if evidence.award_category in (src.CATEGORY_LOI, src.CATEGORY_MOU, src.CATEGORY_FRAMEWORK, src.CATEGORY_CONDITIONAL):
        outbox.add_rejection(event_id, "CATEGORY_NOT_ELIGIBLE:{}".format(evidence.award_category))
        return REJECTED
    if evidence.award_category not in allowed:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "AWARD_CATEGORY_UNRESOLVED"})
        return REVIEW_REQUIRED

    headline = evidence.headline_values()
    attributable = evidence.attributable_values()
    if not headline and not attributable:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "NO_INR_ORDER_VALUE_ROLE"})
        return REVIEW_REQUIRED

    if evidence.tax_basis == src.TAX_UNKNOWN:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "TAX_BASIS_UNKNOWN"})
        return REVIEW_REQUIRED

    basis = pol.read_order_value_basis(policy)
    if basis.startswith("ATTRIBUTABLE_SHARE"):
        if not attributable:
            outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "ATTRIBUTABLE_SHARE_REQUIRED"})
            return REVIEW_REQUIRED
        numerator = attributable[0]
        attribution = "ATTRIBUTABLE"
    else:
        values = headline or attributable
        numerator = values[0]
        attribution = "HEADLINE"

    denominator_mode = pol.read_order_denominator(policy)
    revenue = event.get("revenue_paise")
    rev_pos = isinstance(revenue, int) and not isinstance(revenue, bool) and revenue > 0
    if denominator_mode == "AUDITED_FY":
        if not rev_pos or event.get("revenue_audit") != "AUDITED" or not event.get("revenue_fy"):
            outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "AUDITED_FY_REVENUE_UNAVAILABLE"})
            return NOT_EVALUABLE
        rev_period = event.get("revenue_fy")
        rev_basis = "AUDITED FY"
    else:
        if not rev_pos or not event.get("revenue_window"):
            outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "TTM_REVENUE_UNAVAILABLE"})
            return NOT_EVALUABLE
        rev_period = event.get("revenue_window")
        rev_basis = "TTM"

    tier = fin.classify_order_tier(numerator.paise, revenue)
    if tier is None:
        outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "RATIO_NOT_COMPUTABLE"})
        return NOT_EVALUABLE
    if tier == fin.TIER_NO_TIER:
        outbox.add_rejection(event_id, "NO_TIER_NOT_ALERTABLE")
        return REJECTED

    limitations = list(evidence.limitations)
    annualised, _ = _annualise_if_supported(numerator.paise, evidence.duration_months)
    if evidence.duration_months is None or not _supports_even_distribution(evidence):
        if LIM_ANNUALISATION_NOT_SUPPORTABLE not in limitations: limitations.append(LIM_ANNUALISATION_NOT_SUPPORTABLE)
    elif evidence.duration_months > 12 and LIM_MULTI_YEAR not in limitations:
        limitations.append(LIM_MULTI_YEAR)

    if pol.read_tier_presentation(policy) == "SIMPLIFIED_WITH_DISPLAY_SUBLABELS" and LIM_OD3_PROVISIONAL not in limitations:
        limitations.append(LIM_OD3_PROVISIONAL)

    ratio_bp = fin.ratio_x100(numerator.paise, revenue)
    ann_ratio_bp = fin.ratio_x100(annualised, revenue) if annualised is not None else None
    ann_ratio_pct = fin.format_percent_x100(ann_ratio_bp) if ann_ratio_bp is not None else "NOT CALCULABLE"

    outbox.record_event(event_id, "BIG_ORDERS", QUALIFIED, {
        "status": QUALIFIED, "tier": tier, "numerator_paise": numerator.paise, "denominator_paise": revenue,
        "ratio_pct": fin.format_percent_x100(ratio_bp), "annualised_paise": annualised,
        "annualised_ratio_pct": ann_ratio_pct, "duration_months": evidence.duration_months,
        "tax_basis": evidence.tax_basis, "attribution": attribution, "award_category": evidence.award_category,
        "revenue_period": rev_period, "revenue_basis": rev_basis, "limitations": limitations,
    })
    return QUALIFIED