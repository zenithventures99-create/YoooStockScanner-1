"""Offline evidence-and-identity layer for Project Artha.
No network, no downloads. Standard library + artha.financials only.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import financials as fin

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
IDENTITY_VERIFIED = "IDENTITY_VERIFIED"
IDENTITY_INCOMPLETE = "IDENTITY_INCOMPLETE"

SOURCE_VERIFIED = "SOURCE_VERIFIED"
SOURCE_UNVERIFIED = "SOURCE_UNVERIFIED"

CATEGORY_FIRM_AWARD = "FIRM_AWARD"
CATEGORY_LOA = "LOA"
CATEGORY_LOI = "LOI"
CATEGORY_MOU = "MOU"
CATEGORY_FRAMEWORK = "FRAMEWORK"
CATEGORY_CONDITIONAL = "CONDITIONAL"

TAX_UNKNOWN = "UNKNOWN"
TAX_INCLUSIVE = "INCLUSIVE"
TAX_EXCLUSIVE = "EXCLUSIVE"
TAX_AS_DISCLOSED = "AS_DISCLOSED"

ROLE_ORDER_VALUE = "ORDER_VALUE"
ROLE_PROJECT_COST = "PROJECT_COST"
ROLE_ORDER_BOOK = "ORDER_BOOK"

AMB_CONSORTIUM_WITHOUT_SHARE = "CONSORTIUM_WITHOUT_SHARE"
AMB_MULTIPLE_ORDER_VALUES = "MULTIPLE_ORDER_VALUES"
AMB_CURRENCY_NOT_EXPLICIT = "CURRENCY_NOT_EXPLICIT"
AMB_FOREIGN_CURRENCY = "FOREIGN_CURRENCY"
AMB_ATTACHMENT_NOT_PARSED = "ATTACHMENT_NOT_PARSED"

LIM_MULTI_YEAR = "MULTI_YEAR_UNADJUSTED"

OFFICIAL_SOURCE_ALLOWLIST = frozenset({
    "www.bseindia.com",
    "api.bseindia.com",
    "www.nseindia.com",
    "nsearchives.nseindia.com",
    "archives.nseindia.com",
})

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------
@dataclass
class Mention:
    amount: fin.MoneyAmount
    role: str

@dataclass
class OrderEvidence:
    issuer: str
    text: str
    source_url: str
    event_timestamp: str
    attachment_parsed: bool
    is_unambiguous: bool = True
    ambiguities: List[str] = field(default_factory=list)
    review_reasons: List[str] = field(default_factory=list)
    award_category: str = CATEGORY_FIRM_AWARD
    limitations: List[str] = field(default_factory=list)
    revision_detected: bool = False
    duration_months: Optional[int] = None
    tax_basis: str = TAX_UNKNOWN
    mentions: List[Mention] = field(default_factory=list)

    def headline_values(self) -> List[fin.MoneyAmount]:
        return [m.amount for m in self.mentions if m.role == ROLE_ORDER_VALUE and m.amount.usable_for_inr]

    def attributable_values(self) -> List[fin.MoneyAmount]:
        return self.headline_values()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "issuer": self.issuer,
            "is_unambiguous": self.is_unambiguous,
            "ambiguities": list(self.ambiguities),
            "award_category": self.award_category,
            "tax_basis": self.tax_basis,
            "duration_months": self.duration_months,
            "revision_detected": self.revision_detected,
            "limitations": list(self.limitations),
        }

# ---------------------------------------------------------------------------
# Identity and Source Authority
# ---------------------------------------------------------------------------
def event_identity(
    module: str,
    issuer: Optional[str],
    source_url: Optional[str],
    period_key: Optional[str],
    text: str,
    event_timestamp: Optional[str],
) -> Tuple[str, str]:
    """Deterministic event identity. IDENTITY_VERIFIED only when required fields present."""
    verified = bool(issuer and source_url and event_timestamp)
    if module == "RESULTS_SURGE" and not period_key:
        verified = False
    h = hashlib.sha256()
    h.update(str(module).encode("utf-8"))
    h.update(str(issuer or "").encode("utf-8"))
    h.update(str(source_url or "").encode("utf-8"))
    h.update(str(period_key or "").encode("utf-8"))
    h.update(str(text or "").encode("utf-8"))
    h.update(str(event_timestamp or "").encode("utf-8"))
    event_id = h.hexdigest()
    status = IDENTITY_VERIFIED if verified else IDENTITY_INCOMPLETE
    return status, event_id

def verify_source_authority(
    source_url: Optional[str],
    artefact_sha256: Optional[str],
    retrieved_at: Any,
    issuer_in_artefact: bool,
    attachment_parsed: bool,
) -> Tuple[str, List[str]]:
    """A non-empty URL alone is never authority."""
    reasons: List[str] = []
    if not source_url:
        reasons.append("MISSING_URL")
    else:
        try:
            parsed = urlparse(source_url)
            if parsed.scheme != "https":
                reasons.append("NOT_HTTPS")
            if parsed.hostname not in OFFICIAL_SOURCE_ALLOWLIST:
                reasons.append("HOST_NOT_ALLOWLISTED")
        except Exception:
            reasons.append("INVALID_URL")
    if not artefact_sha256 or not isinstance(artefact_sha256, str) or len(artefact_sha256) != 64:
        reasons.append("INVALID_HASH")
    else:
        try:
            int(artefact_sha256, 16)
        except ValueError:
            reasons.append("INVALID_HASH_HEX")
    if not retrieved_at:
        reasons.append("MISSING_TIMESTAMP")
    if not issuer_in_artefact:
        reasons.append("ISSUER_NOT_IN_ARTEFACT")
    if not attachment_parsed:
        reasons.append("ATTACHMENT_NOT_PARSED")
    return (SOURCE_UNVERIFIED, reasons) if reasons else (SOURCE_VERIFIED, [])

def is_filing_shaped(url: str) -> bool:
    """Check if a URL looks like an official exchange filing."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
        if parsed.hostname not in OFFICIAL_SOURCE_ALLOWLIST:
            return False
        return parsed.path.lower().endswith(".pdf") or "announcement" in parsed.path.lower()
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Order Evidence Extraction
# ---------------------------------------------------------------------------
def extract_order_evidence(
    issuer: str,
    text: str,
    source_url: str,
    event_timestamp: str,
    attachment_parsed: bool,
) -> OrderEvidence:
    """Extract structured order evidence from text."""
    ev = OrderEvidence(
        issuer=issuer,
        text=text,
        source_url=source_url,
        event_timestamp=event_timestamp,
        attachment_parsed=attachment_parsed,
    )
    if not attachment_parsed:
        ev.is_unambiguous = False
        ev.ambiguities.append(AMB_ATTACHMENT_NOT_PARSED)
    text_lower = text.lower()
    if "letter of intent" in text_lower or "loi" in text_lower.split():
        ev.award_category = CATEGORY_LOI
    elif "letter of acceptance" in text_lower or "loa" in text_lower.split():
        ev.award_category = CATEGORY_LOA
    elif "memorandum of understanding" in text_lower or "mou" in text_lower.split():
        ev.award_category = CATEGORY_MOU
    elif "framework" in text_lower:
        ev.award_category = CATEGORY_FRAMEWORK
    elif "conditional" in text_lower:
        ev.award_category = CATEGORY_CONDITIONAL
    if "revised" in text_lower:
        ev.revision_detected = True
    dur_match = re.search(r"over\s+(\d+)\s+months", text_lower)
    if dur_match:
        ev.duration_months = int(dur_match.group(1))
    strict_amt_re = re.compile(
        r"(?:(?P<cur>Rs|INR|\$|USD|EUR|\u20b9)\s*)?"
        r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
        r"(?P<unit>crore|cr|lakh|lac|million|mn|billion|bn|thousand|k)?",
        re.IGNORECASE,
    )
    order_values: List[fin.MoneyAmount] = []
    for m in strict_amt_re.finditer(text):
        cur, num, unit = m.group("cur"), m.group("num"), m.group("unit")
        if not cur and not unit:
            continue
        raw = m.group(0).strip()
        context = text[max(0, m.start()-30):m.start()].lower()
        try:
            amt = fin.parse_amount(raw)
        except fin.MoneyError:
            continue
        role = ROLE_PROJECT_COST if "project cost" in context else (ROLE_ORDER_BOOK if "order book" in context else ROLE_ORDER_VALUE)
        ev.mentions.append(Mention(amount=amt, role=role))
        if role == ROLE_ORDER_VALUE:
            order_values.append(amt)
    if "consortium" in text_lower and "share" not in text_lower and "attributable" not in text_lower and order_values:
        ev.is_unambiguous = False
        ev.ambiguities.append(AMB_CONSORTIUM_WITHOUT_SHARE)
    if len(order_values) > 1:
        ev.is_unambiguous = False
        ev.ambiguities.append(AMB_MULTIPLE_ORDER_VALUES)
    for amt in order_values:
        if amt.confidence == fin.CONF_IMPLIED:
            ev.is_unambiguous = False
            ev.ambiguities.append(AMB_CURRENCY_NOT_EXPLICIT)
        elif amt.currency != fin.CURRENCY_INR:
            ev.is_unambiguous = False
            ev.ambiguities.append(AMB_FOREIGN_CURRENCY)
    return ev

__all__ = [
    "IDENTITY_VERIFIED", "IDENTITY_INCOMPLETE",
    "SOURCE_VERIFIED", "SOURCE_UNVERIFIED",
    "CATEGORY_FIRM_AWARD", "CATEGORY_LOA", "CATEGORY_LOI", "CATEGORY_MOU",
    "CATEGORY_FRAMEWORK", "CATEGORY_CONDITIONAL",
    "TAX_UNKNOWN", "TAX_INCLUSIVE", "TAX_EXCLUSIVE", "TAX_AS_DISCLOSED",
    "ROLE_ORDER_VALUE", "ROLE_PROJECT_COST", "ROLE_ORDER_BOOK",
    "AMB_CONSORTIUM_WITHOUT_SHARE", "AMB_MULTIPLE_ORDER_VALUES",
    "AMB_CURRENCY_NOT_EXPLICIT", "AMB_FOREIGN_CURRENCY", "AMB_ATTACHMENT_NOT_PARSED",
    "LIM_MULTI_YEAR", "OFFICIAL_SOURCE_ALLOWLIST",
    "Mention", "OrderEvidence",
    "event_identity", "verify_source_authority", "is_filing_shaped", "extract_order_evidence",
]