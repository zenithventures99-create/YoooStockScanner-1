"""Offline evidence-and-identity layer for Project Artha."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import financials as fin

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
ROLE_ATTRIBUTABLE = "ATTRIBUTABLE_SHARE"
AMB_CONSORTIUM_WITHOUT_SHARE = "CONSORTIUM_WITHOUT_SHARE"
AMB_MULTIPLE_ORDER_VALUES = "MULTIPLE_ORDER_VALUES"
AMB_CURRENCY_NOT_EXPLICIT = "CURRENCY_NOT_EXPLICIT"
AMB_FOREIGN_CURRENCY = "FOREIGN_CURRENCY"
AMB_ATTACHMENT_NOT_PARSED = "ATTACHMENT_NOT_PARSED"
LIM_MULTI_YEAR = "MULTI_YEAR_UNADJUSTED"

OFFICIAL_SOURCE_ALLOWLIST = frozenset({
    "www.bseindia.com", "api.bseindia.com", "www.nseindia.com",
    "nsearchives.nseindia.com", "archives.nseindia.com",
    "nsearchives.nseindia.in", "archives.nseindia.in",
})

_ATTRIB_RE = re.compile(r"attributable|our\s+share|company'?s\s+share|our\s+portion", re.IGNORECASE)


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

    def headline_values(self):
        return [m.amount for m in self.mentions
                if m.role == ROLE_ORDER_VALUE and m.amount.usable_for_inr]

    def attributable_values(self):
        return [m.amount for m in self.mentions
                if m.role == ROLE_ATTRIBUTABLE and m.amount.usable_for_inr]

    def to_dict(self):
        return {"issuer": self.issuer, "is_unambiguous": self.is_unambiguous,
                "ambiguities": list(self.ambiguities),
                "award_category": self.award_category,
                "tax_basis": self.tax_basis,
                "duration_months": self.duration_months,
                "revision_detected": self.revision_detected,
                "limitations": list(self.limitations)}


def event_identity(module, issuer, source_url, period_key, text, event_timestamp):
    verified = bool(issuer and source_url and event_timestamp)
    if module == "RESULTS_SURGE" and not period_key:
        verified = False
    h = hashlib.sha256()
    for part in (module, issuer or "", source_url or "", period_key or "",
                 text or "", event_timestamp or ""):
        h.update(str(part).encode("utf-8"))
    return (IDENTITY_VERIFIED if verified else IDENTITY_INCOMPLETE), h.hexdigest()


def exchange_event_identity(module, exchange, exchange_ann_id, period_key):
    """Stable identity from the exchange's own ID. Immune to PDF text drift."""
    h = hashlib.sha256()
    for part in (module, exchange or "", str(exchange_ann_id or ""), period_key or ""):
        h.update(str(part).encode("utf-8"))
    verified = bool(exchange and exchange_ann_id)
    if module == "RESULTS_SURGE" and not period_key:
        verified = False
    return (IDENTITY_VERIFIED if verified else IDENTITY_INCOMPLETE), h.hexdigest()


def verify_source_authority(source_url, artefact_sha256, retrieved_at,
                            issuer_in_artefact, attachment_parsed):
    reasons = []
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


def is_filing_shaped(url):
    if not url:
        return False
    try:
        parsed = urlparse(url)
        if parsed.hostname not in OFFICIAL_SOURCE_ALLOWLIST:
            return False
        return parsed.path.lower().endswith(".pdf") or "announcement" in parsed.path.lower()
    except Exception:
        return False


def extract_order_evidence(issuer, text, source_url, event_timestamp, attachment_parsed):
    ev = OrderEvidence(issuer=issuer, text=text, source_url=source_url,
                       event_timestamp=event_timestamp,
                       attachment_parsed=attachment_parsed)
    if not attachment_parsed:
        ev.is_unambiguous = False
        ev.ambiguities.append(AMB_ATTACHMENT_NOT_PARSED)
    tl = text.lower()
    if "letter of intent" in tl or "loi" in tl.split():
        ev.award_category = CATEGORY_LOI
    elif "letter of acceptance" in tl or "loa" in tl.split():
        ev.award_category = CATEGORY_LOA
    elif "memorandum of understanding" in tl or "mou" in tl.split():
        ev.award_category = CATEGORY_MOU
    elif "framework" in tl:
        ev.award_category = CATEGORY_FRAMEWORK
    elif "conditional" in tl:
        ev.award_category = CATEGORY_CONDITIONAL
    if "revised" in tl:
        ev.revision_detected = True
    dur = re.search(r"over\s+(\d+)\s+months", tl)
    if dur:
        ev.duration_months = int(dur.group(1))

    amt_re = re.compile(
        r"(?:(?P<cur>Rs|INR|\$|USD|EUR|\u20b9)\s*)?"
        r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
        r"(?P<unit>crore|cr|lakh|lac|million|mn|billion|bn|thousand|k)?",
        re.IGNORECASE)
    order_values = []
    for m in amt_re.finditer(text):
        cur, unit = m.group("cur"), m.group("unit")
        if not cur and not unit:
            continue
        context = text[max(0, m.start() - 40):m.start()].lower()
        try:
            amt = fin.parse_amount(m.group(0).strip())
        except fin.MoneyError:
            continue
        if "project cost" in context:
            role = ROLE_PROJECT_COST
        elif "order book" in context:
            role = ROLE_ORDER_BOOK
        elif _ATTRIB_RE.search(context):
            role = ROLE_ATTRIBUTABLE
        else:
            role = ROLE_ORDER_VALUE
        ev.mentions.append(Mention(amount=amt, role=role))
        if role == ROLE_ORDER_VALUE:
            order_values.append(amt)

    if "consortium" in tl and "share" not in tl and "attributable" not in tl and order_values:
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

    if "inclusive of tax" in tl or "including tax" in tl or "tax inclusive" in tl:
        ev.tax_basis = TAX_INCLUSIVE
    elif "exclusive of tax" in tl or "excluding tax" in tl or "tax exclusive" in tl:
        ev.tax_basis = TAX_EXCLUSIVE
    elif ev.headline_values() or ev.attributable_values():
        ev.tax_basis = TAX_AS_DISCLOSED
    else:
        ev.tax_basis = TAX_UNKNOWN
    return ev


__all__ = ["IDENTITY_VERIFIED", "IDENTITY_INCOMPLETE", "SOURCE_VERIFIED",
           "SOURCE_UNVERIFIED", "CATEGORY_FIRM_AWARD", "CATEGORY_LOA",
           "CATEGORY_LOI", "CATEGORY_MOU", "CATEGORY_FRAMEWORK",
           "CATEGORY_CONDITIONAL", "TAX_UNKNOWN", "TAX_INCLUSIVE",
           "TAX_EXCLUSIVE", "TAX_AS_DISCLOSED", "ROLE_ORDER_VALUE",
           "ROLE_PROJECT_COST", "ROLE_ORDER_BOOK", "ROLE_ATTRIBUTABLE",
           "AMB_CONSORTIUM_WITHOUT_SHARE", "AMB_MULTIPLE_ORDER_VALUES",
           "AMB_CURRENCY_NOT_EXPLICIT", "AMB_FOREIGN_CURRENCY",
           "AMB_ATTACHMENT_NOT_PARSED", "LIM_MULTI_YEAR",
           "OFFICIAL_SOURCE_ALLOWLIST", "Mention", "OrderEvidence",
           "event_identity", "exchange_event_identity", "verify_source_authority", "is_filing_shaped",
           "extract_order_evidence"]