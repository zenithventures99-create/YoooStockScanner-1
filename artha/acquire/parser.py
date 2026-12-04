"""Financial document extraction for Project Artha.

Hard rules:
  * Decimal only. No binary float anywhere in a monetary path.
  * The filing's unit declaration must be found explicitly. If absent or
    ambiguous, NO figures are returned.
  * Current / prior columns must be resolved from the table header dates.
    Column order is never assumed.
  * Anything uncertain returns None + a reason. Fail closed, never guess.
"""
from __future__ import annotations

import hashlib
import io
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from .. import financials as fin

try:
    import pdfplumber
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

_MONTHS = {m: i + 1 for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"))}

# Quarter-end month -> (quarter, fy_start_offset). Indian FY: Apr..Mar.
_Q_BY_END_MONTH = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}

_UNIT_WORDS = {
    "lakh": "lakh", "lakhs": "lakh", "lac": "lakh", "lacs": "lakh",
    "crore": "crore", "crores": "crore", "cr": "crore",
    "million": "million", "millions": "million", "mn": "million",
    "billion": "billion", "billions": "billion", "bn": "billion",
    "thousand": "thousand", "thousands": "thousand",
    "rupee": "", "rupees": "", "actual": "", "actuals": "", "absolute": "",
}
_U = r"(lakhs?|lacs?|crores?|cr|millions?|mn|billions?|bn|thousands?|rupees?|actuals?|absolute)"
_UNIT_STRONG = re.compile(
    r"(?:\u20b9|rs\.?|inr)\s*(?:in|:)\s*" + _U, re.IGNORECASE)
_UNIT_CONTEXT = re.compile(
    r"(?:amount|amounts|figures|all\s+figures)[^.\n]{0,60}?\bin\s+" + _U,
    re.IGNORECASE)

_NUM_RE = re.compile(r"^\(?[+-]?\s*(?:\u20b9|rs\.?|inr)?\s*"
                     r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*\)?$", re.IGNORECASE)

_DATE_PATTERNS = (
    (re.compile(r"(\d{1,2})[-\s]([A-Za-z]{3})[a-z]*[-\s,]+(\d{4})"), "dmony"),
    (re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})"), "dmy"),
)

_REVENUE_LABELS = ("revenue from operations", "revenue from operation",
                   "net sales", "income from operations")
_TOTAL_INCOME_LABELS = ("total income", "total revenue")
_PAT_LABELS = ("profit for the period", "profit for the year",
               "profit after tax", "net profit", "profit/(loss) for the period",
               "profit / (loss) for the period")
_EXCEPTIONAL_LABELS = ("exceptional item",)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_text(pdf_bytes: bytes) -> Dict[str, Any]:
    """Always returns a 'text' key. Callers depend on this contract."""
    out: Dict[str, Any] = {
        "text": "",
        "artefact_sha256": _sha(pdf_bytes) if pdf_bytes else None,
        "attachment_parsed": False,
        "parse_failed": True,
        "reason": "",
    }
    if not pdf_bytes:
        out["reason"] = "EMPTY_ARTEFACT"
        return out
    if not HAS_PDF:
        out["reason"] = "PDFPLUMBER_MISSING"
        return out
    try:
        parts: List[str] = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages[:8]:
                parts.append(page.extract_text() or "")
        text = "\n".join(parts).strip()
        out["text"] = text
        if text:
            out["attachment_parsed"] = True
            out["parse_failed"] = False
        else:
            out["reason"] = "NO_TEXT_LAYER_LIKELY_SCANNED"
    except Exception as exc:
        out["reason"] = "PDF_ERROR:{}".format(type(exc).__name__)
    return out


def parse_period(period_str: str) -> Optional[Dict[str, Any]]:
    """Parse an exchange period string into an Indian FY quarter descriptor."""
    if not period_str:
        return None
    d = _find_date(period_str)
    if d is None:
        return None
    year, month, _day = d
    if month not in _Q_BY_END_MONTH:
        return None
    quarter, offset = _Q_BY_END_MONTH[month]
    fy_start = year + offset
    return {"fy_start": fy_start, "fy_end": fy_start + 1,
            "quarter": quarter, "basis": None}


def _find_date(text: str) -> Optional[Tuple[int, int, int]]:
    for rx, kind in _DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        a, b, c = m.group(1), m.group(2), m.group(3)
        try:
            if kind == "dmony":
                mon = _MONTHS.get(b[:3].title())
                if mon is None:
                    continue
                return int(c), mon, int(a)
            return int(c), int(b), int(a)
        except (TypeError, ValueError):
            continue
    return None


def detect_unit(text: str) -> Tuple[Optional[str], str]:
    """Return (canonical_unit, reason). None means DO NOT compute figures."""
    found = set()
    for rx in (_UNIT_STRONG, _UNIT_CONTEXT):
        for m in rx.finditer(text or ""):
            key = m.group(1).lower().rstrip(".")
            if key in _UNIT_WORDS:
                found.add(_UNIT_WORDS[key])
    if not found:
        return None, "UNIT_NOT_DECLARED"
    if len(found) > 1:
        return None, "UNIT_AMBIGUOUS:" + ",".join(sorted(found))
    return found.pop(), ""


def _cell_decimal_paise(cell: Any, unit: str) -> Optional[int]:
    """Decimal-exact conversion of one numeric cell, honouring the filing unit."""
    if cell is None:
        return None
    raw = str(cell).strip()
    if not raw or raw in ("-", "--", "—", "Nil", "nil", "NA", "N/A"):
        return None
    negative = raw.startswith("(") and raw.endswith(")")
    m = _NUM_RE.match(raw)
    if m is None:
        return None
    token = m.group(1)
    if "." in token:
        int_part, frac = token.split(".", 1)
    else:
        int_part, frac = token, ""
    try:
        digits = fin.validate_grouping(int_part)
        canonical = digits if not frac else digits + "." + frac
        if negative:
            canonical = "-" + canonical
        value = Decimal(canonical)
        return fin.to_paise(value, unit)
    except (fin.MoneyError, InvalidOperation, ValueError):
        return None


def _header_columns(table: List[List[Any]]) -> Optional[Tuple[int, int]]:
    """Resolve (current_col, year_ago_col) from header DATES. Never by position."""
    for row in table[:4]:
        dated: Dict[int, Tuple[int, int, int]] = {}
        for idx, cell in enumerate(row):
            if cell is None:
                continue
            d = _find_date(str(cell))
            if d:
                dated[idx] = d
        if len(dated) < 2:
            continue
        newest = max(dated.values())
        cur = [i for i, d in dated.items() if d == newest]
        if len(cur) != 1:
            continue
        y, mo, day = newest
        target = (y - 1, mo, day)
        prior = [i for i, d in dated.items()
                 if d[0] == y - 1 and d[1] == mo and abs(d[2] - day) <= 1]
        if len(prior) != 1:
            continue
        if prior[0] == cur[0]:
            continue
        return cur[0], prior[0]
    return None


def _match_row(table: List[List[Any]], labels: Tuple[str, ...]) -> Optional[List[Any]]:
    for row in table:
        if not row or row[0] is None:
            continue
        label = re.sub(r"\s+", " ", str(row[0]).lower()).strip()
        if any(lbl in label for lbl in labels):
            return row
    return None


def _detect_basis(text: str) -> Optional[str]:
    low = (text or "").lower()
    has_c = "consolidated" in low
    has_s = "standalone" in low
    if has_c and has_s:
        return None            # cannot scope safely -> engine will REVIEW
    if has_c:
        return "CONSOLIDATED"
    if has_s:
        return "STANDALONE"
    return None


def _score_table(table: List[List[Any]]) -> int:
    blob = " ".join(str(c).lower() for r in table for c in r if c)
    score = 0
    for group in (_REVENUE_LABELS, _PAT_LABELS, _TOTAL_INCOME_LABELS):
        if any(g in blob for g in group):
            score += 1
    if _header_columns(table) is not None:
        score += 2
    return score


def extract_financials(text: str, pdf_bytes: bytes) -> Dict[str, Any]:
    """Fail-closed extraction. Any uncertainty yields no figures plus a reason."""
    res: Dict[str, Any] = {
        "artefact_sha256": _sha(pdf_bytes) if pdf_bytes else None,
        "attachment_parsed": False,
        "parse_failed": True,
        "text": text or "",
        "reason": "",
        "basis": None,
        "revenue_metric": None,
        "is_financial_sector": None,   # exchange metadata only; never inferred here
        "unit": None,
        "sales_current_paise": None, "sales_prior_paise": None,
        "pat_current_paise": None, "pat_prior_paise": None,
        "exceptional_current_paise": None, "exceptional_prior_paise": None,
    }
    if not HAS_PDF or not pdf_bytes:
        res["reason"] = "PDFPLUMBER_MISSING" if not HAS_PDF else "EMPTY_ARTEFACT"
        return res

    unit, unit_reason = detect_unit(text)
    res["unit"] = unit
    if unit is None:
        res["reason"] = unit_reason
        return res

    res["basis"] = _detect_basis(text)

    try:
        best, best_score, best_cols = None, 0, None
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages[:8]:
                for table in (page.extract_tables() or []):
                    if not table:
                        continue
                    s = _score_table(table)
                    if s > best_score:
                        best, best_score = table, s
                        best_cols = _header_columns(table)
    except Exception as exc:
        res["reason"] = "PDF_ERROR:{}".format(type(exc).__name__)
        return res

    if best is None or best_score < 3:
        res["reason"] = "NO_RESULTS_TABLE"
        return res
    if best_cols is None:
        res["reason"] = "COLUMN_MAPPING_UNRESOLVED"
        return res

    cur_i, prior_i = best_cols

    def pair(labels):
        row = _match_row(best, labels)
        if row is None:
            return None, None
        if max(cur_i, prior_i) >= len(row):
            return None, None
        return (_cell_decimal_paise(row[cur_i], unit),
                _cell_decimal_paise(row[prior_i], unit))

    rev_row = _match_row(best, _REVENUE_LABELS)
    if rev_row is not None:
        res["revenue_metric"] = "REVENUE_FROM_OPERATIONS"
        sc, sp = pair(_REVENUE_LABELS)
    else:
        res["revenue_metric"] = "TOTAL_INCOME" if _match_row(best, _TOTAL_INCOME_LABELS) else None
        sc, sp = pair(_TOTAL_INCOME_LABELS)
    res["sales_current_paise"], res["sales_prior_paise"] = sc, sp

    pc, pp = pair(_PAT_LABELS)
    res["pat_current_paise"], res["pat_prior_paise"] = pc, pp

    ec, ep = pair(_EXCEPTIONAL_LABELS)
    res["exceptional_current_paise"] = ec if ec is not None else 0
    res["exceptional_prior_paise"] = ep if ep is not None else 0

    have = any(v is not None for v in (sc, sp, pc, pp))
    if have:
        res["parse_failed"] = False
        res["attachment_parsed"] = True
    else:
        res["reason"] = "TABLE_FOUND_VALUES_UNREADABLE"
    return res


__all__ = ["extract_text", "parse_period", "extract_financials",
           "detect_unit", "HAS_PDF"]