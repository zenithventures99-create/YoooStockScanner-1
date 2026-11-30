"""Fetch + parse NSE/BSE filing PDFs. Never fabricates numbers."""
from __future__ import annotations
import hashlib
import re
from typing import Any, Dict, Optional

_MONTH_Q = {"Jan": 4, "Feb": 4, "Mar": 4, "Apr": 1, "May": 1, "Jun": 1,
            "Jul": 2, "Aug": 2, "Sep": 2, "Oct": 3, "Nov": 3, "Dec": 3}


def _paise_from_cr(text: str) -> Optional[int]:
    m = re.search(r"[-\u2013]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", text)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    neg = text.strip().startswith(("-", "\u2013"))
    paise = int(round(val * 1_000_000_000))
    return -paise if neg else paise


def parse_period(period_str: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d+,\s*(\d{4})",
                  period_str or "")
    if not m:
        return None
    month, year = m.group(1), int(m.group(2))
    q = _MONTH_Q[month]
    fy_start = year if q <= 3 else year - 1
    return {"fy_start": fy_start, "fy_end": fy_start + 1, "quarter": q,
            "basis": None}


def extract_text(pdf_bytes: bytes) -> Dict[str, Any]:
    out = {"text": "", "artefact_sha256": hashlib.sha256(pdf_bytes).hexdigest(),
           "attachment_parsed": False, "parse_failed": True}
    try:
        import pdfplumber, io
        parts = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages[:6]:
                parts.append(page.extract_text() or "")
        text = "\n".join(parts)
        out["text"] = text
        out["attachment_parsed"] = bool(text.strip())
        out["parse_failed"] = not bool(text.strip())
    except Exception as exc:
        out["text"] = ""
        out["parse_failed"] = True
        out["error"] = type(exc).__name__
    return out


def extract_financials(text: str) -> Dict[str, Any]:
    """Pull current-quarter and YoY figures from a consolidated results table."""
    res: Dict[str, Any] = {}
    basis = "CONSOLIDATED" if "consolidated" in text.lower() else (
        "STANDALONE" if "standalone" in text.lower() else None)
    res["basis"] = basis

    def _row(label: str) -> Optional[Dict[str, int]]:
        m = re.search(label + r"[^0-9\-]{0,40}(-?\s*[0-9][0-9,]*(?:\.[0-9]+)?)"
                      r"[^0-9\-]{0,40}(-?\s*[0-9][0-9,]*(?:\.[0-9]+)?)",
                      text, re.IGNORECASE)
        if not m:
            return None
        cur = _paise_from_cr(m.group(1))
        pri = _paise_from_cr(m.group(2))
        if cur is None or pri is None:
            return None
        return {"current": cur, "prior": pri}

    rev = _row(r"Revenue from operations") or _row(r"Total income")
    pat = _row(r"Profit for the period") or _row(r"Net profit") or _row(r"Profit after tax")
    exc = _row(r"Exceptional items")
    if rev:
        res["sales_current_paise"] = rev["current"]
        res["sales_prior_paise"] = rev["prior"]
    if pat:
        res["pat_current_paise"] = pat["current"]
        res["pat_prior_paise"] = pat["prior"]
    if exc:
        res["exceptional_current_paise"] = exc["current"]
        res["exceptional_prior_paise"] = exc["prior"]
    res["revenue_metric"] = ("REVENUE_FROM_OPERATIONS" if "revenue from operations" in text.lower()
                             else "TOTAL_INCOME" if rev else None)
    return res