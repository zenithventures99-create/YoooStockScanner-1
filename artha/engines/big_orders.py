"""BIG_ORDERS screening engine."""
from __future__ import annotations
import re
from typing import Any, Dict, List, Optional
from .. import financials as fin
from .. import policy as pol
from .. import sources as src
from ..sources import IDENTITY_VERIFIED, IDENTITY_INCOMPLETE

QUALIFIED = "QUALIFIED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
REJECTED = "REJECTED"
NOT_EVALUABLE = "NOT_EVALUABLE"
POLICY_BLOCKED = "POLICY_BLOCKED"

def evaluate_big_orders(event: Dict[str, Any], policy: Dict[str, Any], outbox: Any, event_id: str, identity_status: str) -> str:
    unresolved = pol.unresolved_for_module("BIG_ORDERS", policy)
    if unresolved:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": POLICY_BLOCKED, "unresolved_ods": list(unresolved)})
        return POLICY_BLOCKED

    if identity_status != IDENTITY_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "IDENTITY_INCOMPLETE"})
        return REVIEW_REQUIRED

    attachment_parsed = bool(event.get("attachment_parsed", True))
    authority, reasons = src.verify_source_authority(
        event.get("source_url"), event.get("artefact_sha256"), 
        event.get("retrieved_at"), bool(event.get("issuer_in_artefact")), attachment_parsed
    )
    if authority != src.SOURCE_VERIFIED:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "SOURCE_UNVERIFIED"})
        return REVIEW_REQUIRED

    evidence = src.extract_order_evidence(
        event.get("issuer"), event.get("text", ""), event.get("source_url"),
        event.get("event_timestamp"), attachment_parsed
    )
    if not evidence.is_unambiguous:
        outbox.add_review(event_id, {"module": "BIG_ORDERS", "outcome": REVIEW_REQUIRED, "reason": "AMBIGUOUS_ORDER_EVIDENCE"})
        return REVIEW_REQUIRED

    # Tier classification
    revenue = event.get("revenue_paise")
    headline = evidence.headline_values()
    if not headline or not revenue:
        outbox.record_event(event_id, "BIG_ORDERS", NOT_EVALUABLE, {"reason": "RATIO_NOT_COMPUTABLE"})
        return NOT_EVALUABLE
        
    tier = fin.classify_order_tier(headline[0].paise, revenue)
    if tier == fin.TIER_NO_TIER:
        outbox.add_rejection(event_id, "NO_TIER_NOT_ALERTABLE")
        return REJECTED

    outbox.record_event(event_id, "BIG_ORDERS", QUALIFIED, {
        "status": QUALIFIED, "tier": tier, "numerator_paise": headline[0].paise, 
        "denominator_paise": revenue, "limitations": []
    })
    return QUALIFIED