
"""BIG_ORDERS screening engine.
Evaluates order announcements against owner-approved tier boundaries.
Uses integer-paise arithmetic exclusively.
"""
from __future__ import annotations
import re
from typing import Any, Dict, List, Optional, Tuple
from .. import financials as fin
from .. import policy as pol
from .. import sources as src
from ..sources import IDENTITY_INCOMPLETE, IDENTITY_VERIFIED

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

def _supports_even_distribution(evidence: Any) -> bool:
    if evidence is None: return False
    text = getattr(evidence, "text", evidence)
    if not isinstance(text, str) or not text.strip(): return False
    if _NON_EVEN_DIST_RE.search(text): return False
    return bool(_EVEN_DIST_RE.search(text))

def _annualise_if_supported(numerator_paise: Optional[int], duration_months: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
    if numerator_paise is None or duration_months is None: return None, None
    if isinstance(numerator_paise, bool) or not isinstance(numerator_paise, int): return None, None
    if isinstance(duration_months, bool) or not isinstance(duration_months, int): return None, None
    if numerator_paise <= 0 or duration_months <= 0: return None, None
    return divmod(numerator_paise * 12, duration_months)

def evaluate_big_orders(
    event: Dict[str, Any],
    policy: Dict[str, Any],
    outbox: Any,
    event_id: str,
    identity_status: str,
) -> str:
    # Gate 1: Policy
    unresolved = pol.unresolved_for_module("BIG_ORDERS", policy)
    if unresolved:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": POLICY_BLOCKED, "unresolved_ods": list(unresolved)})
        return POLICY_BLOCKED

    # Gate 2: Identity
    if identity_status != IDENTITY_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "IDENTITY_INCOMPLETE"})
        return REVIEW_REQUIRED

    # Gate 3: Source authority
    attachment_parsed = bool(event.get("attachment_parsed", True))
    authority, authority_reasons = src.verify_source_authority(
        event.get("source_url"), event.get("artefact_sha256"), event.get("retrieved_at"),
        bool(event.get("issuer_in_artefact")), attachment_parsed,
    )
    if authority != src.SOURCE_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "SOURCE_UNVERIFIED"})
        return REVIEW_REQUIRED

    # Gate 4: Evidence extraction
    evidence = src.extract_order_evidence(
        event.get("issuer"), event.get("text", ""), event.get("source_url"),
        event.get("event_timestamp"), attachment_parsed,
    )
    if not evidence.is_unambiguous:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "AMBIGUOUS_ORDER_EVIDENCE"})
        return REVIEW_REQUIRED

    # Gate 5: Award category (OD-9)
    categories = pol.read_award_categories(policy)
    allowed = {src.CATEGORY_FIRM_AWARD}
    if categories == "FIRM_AWARD_AND_LOA": allowed.add(src.CATEGORY_LOA)
    ineligible = (src.CATEGORY_LOI, src.CATEGORY_MOU, src.CATEGORY_FRAMEWORK, src.CATEGORY_CONDITIONAL)
    if evidence.award_category in ineligible:
        outbox.add_rejection(event_id, "CATEGORY_NOT_ELIGIBLE:{}".format(evidence.award_category))
        return REJECTED
    if evidence.award_category not in allowed:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "AWARD_CATEGORY_UNRESOLVED"})
        return REVIEW_REQUIRED

    # Gate 6: Order value role
    headline = evidence.headline_values()
    attributable = evidence.attributable_values()
    if not headline and not attributable:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "NO_INR_ORDER_VALUE_ROLE"})
        return REVIEW_REQUIRED

    # Gate 7: Tax basis
    if evidence.tax_basis == src.TAX_UNKNOWN:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "TAX_BASIS_UNKNOWN"})
        return REVIEW_REQUIRED

    # Gate 8: Numerator selection (OD-8)
    basis = pol.read_order_value_basis(policy)
    if basis.startswith("ATTRIBUTABLE_SHARE"):
        if not attributable:
            outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "ATTRIBUTABLE_SHARE_REQUIRED"})
            return REVIEW_REQUIRED
        numerator = attributable[0]
        attribution = "COMPANY'S ATTRIBUTABLE SHARE"
    else:
        values = headline or attributable
        numerator = values[0]
        attribution = "HEADLINE CONTRACT VALUE"

    # Gate 9: Revenue denominator (OD-7)
    denominator_mode = pol.read_order_denominator(policy)
    revenue = event.get("revenue_paise")
    revenue_positive = (isinstance(revenue, int) and not isinstance(revenue, bool) and revenue > 0)
    if denominator_mode == "AUDITED_FY":
        if not revenue_positive or event.get("revenue_audit") != "AUDITED" or not event.get("revenue_fy"):
            outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "AUDITED_FY_REVENUE_UNAVAILABLE"})
            return NOT_EVALUABLE
        revenue_period = event.get("revenue_fy")
        revenue_basis = "AUDITED FY"
    else:
        if not revenue_positive or not event.get("revenue_window"):
            outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "TTM_REVENUE_UNAVAILABLE"})
            return NOT_EVALUABLE
        revenue_period = event.get("revenue_window")
        revenue_basis = "TTM"

    # Gate 10: Tier classification
    tier = fin.classify_order_tier(numerator, revenue)
    if tier is None:
        outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "RATIO_NOT_COMPUTABLE"})
        return NOT_EVALUABLE

    # Gate 11: NO_TIER rejected
    if tier == fin.TIER_NO_TIER:
        outbox.add_rejection(event_id, "NO_TIER_NOT_ALERTABLE")
        return REJECTED

    # Gate 12: Annualisation
    limitations: List[str] = list(evidence.limitations)
    annualised: Optional[int] = None
    remainder: Optional[int] = None
    if evidence.duration_months is None:
        if LIM_ANNUALISATION_NOT_SUPPORTABLE not in limitations: limitations.append(LIM_ANNUALISATION_NOT_SUPPORTABLE)
    elif not _supports_even_distribution(evidence):
        if LIM_ANNUALISATION_NOT_SUPPORTABLE not in limitations: limitations.append(LIM_ANNUALISATION_NOT_SUPPORTABLE)
    else:
        annualised, remainder = _annualise_if_supported(numerator, evidence.duration_months)
        if annualised is None and LIM_ANNUALISATION_NOT_SUPPORTABLE not in limitations:
            limitations.append(LIM_ANNUALISATION_NOT_SUPPORTABLE)
        elif evidence.duration_months > 12 and LIM_MULTI_YEAR not in limitations:
            limitations.append(LIM_MULTI_YEAR)

    presentation = pol.read_tier_presentation(policy)
    if presentation == "SIMPLIFIED_WITH_DISPLAY_SUBLABELS" and LIM_OD3_PROVISIONAL not in limitations:
        limitations.append(LIM_OD3_PROVISIONAL)

    # QUALIFIED
    ratio_bp = fin.ratio_x100(numerator, revenue)
    annualised_ratio_bp = fin.ratio_x100(annualised, revenue) if annualised is not None else None
    annualised_ratio_pct = fin.format_percent_x100(annualised_ratio_bp) if annualised_ratio_bp is not None else "NOT CALCULABLE"

    outbox.record_event(event_id, "BIG_ORDERS", QUALIFIED, {
        "status": QUALIFIED, "tier": tier, "numerator_paise": numerator, "denominator_paise": revenue,
        "ratio_pct": fin.format_percent_x100(ratio_bp), "annualised_paise": annualised,
        "annualised_ratio_pct": annualised_ratio_pct, "duration_months": evidence.duration_months,
        "tax_basis": evidence.tax_basis, "attribution": attribution, "award_category": evidence.award_category,
        "revenue_period": revenue_period, "revenue_basis": revenue_basis, "limitations": limitations,
        "order_eligibility": "PASS", "cross_source_verification": "NOT VERIFIED", "data_completeness": "PARTIAL",
    })
    return QUALIFIED

__all__ = ["QUALIFIED", "REVIEW_REQUIRED", "REJECTED", "NOT_EVALUABLE", "POLICY_BLOCKED", "evaluate_big_orders"]