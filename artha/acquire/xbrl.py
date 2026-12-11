"""NSE integrated-filing XBRL reader. Element names VERIFIED against live filings.

Facts are absolute INR rupees. LevelOfRounding is presentation-only and is
NEVER applied as a multiplier. A single filing carries no YoY comparative;
prior-year figures must come from a separate filing.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from .. import financials as fin

_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}

_REV = ("revenuefromoperations",)
_PAT = ("profitlossforperiod", "profitlossfortheperiod")
_EXC = ("exceptionalitemsbeforetax", "exceptionalitems")
_ATTR = ("profitorlossattributabletoownersofparent",)


def _local(t: str) -> str:
    return t.split("}")[-1]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _d(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.strptime(s.strip()[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _contexts(root) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for el in root.iter():
        if _local(el.tag) != "context":
            continue
        cid = el.get("id")
        if not cid:
            continue
        start = end = inst = None
        dims: List[str] = []
        for sub in el.iter():
            ln = _local(sub.tag)
            if ln == "startDate":
                start = _d(sub.text)
            elif ln == "endDate":
                end = _d(sub.text)
            elif ln == "instant":
                inst = _d(sub.text)
            elif ln in ("explicitMember", "typedMember"):
                dims.append((sub.text or "").strip())
        out[cid] = {"start": start, "end": end, "instant": inst, "dims": dims}
    return out


def _units(root) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for el in root.iter():
        if _local(el.tag) != "unit":
            continue
        uid = el.get("id")
        if not uid:
            continue
        ms = [(s.text or "").strip() for s in el.iter() if _local(s.tag) == "measure"]
        out[uid] = ms[0] if ms else ""
    return out


def _facts(root) -> List[dict]:
    out = []
    for el in root.iter():
        cid = el.get("contextRef")
        if not cid:
            continue
        txt = (el.text or "").strip()
        if not txt:
            continue
        out.append({"name": _local(el.tag), "norm": _norm(_local(el.tag)),
                    "ctx": cid, "unit": el.get("unitRef"),
                    "scale": el.get("scale"), "sign": el.get("sign"),
                    "text": txt})
    return out


def _text_fact(facts: List[dict], name: str) -> Optional[str]:
    n = _norm(name)
    for f in facts:
        if f["norm"] == n and not f["unit"]:
            return f["text"]
    return None


def _paise(f: dict, units: Dict[str, str]) -> Optional[int]:
    if "INR" not in units.get(f.get("unit") or "", "").upper():
        return None
    try:
        val = Decimal(f["text"].replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not val.is_finite():
        return None
    if f.get("sign") == "-":
        val = -val
    sc = f.get("scale")
    if sc:
        try:
            val = val * (Decimal(10) ** int(sc))
        except (ValueError, InvalidOperation):
            return None
    try:
        return fin.to_paise(val, "")   # absolute rupees -> paise
    except fin.MoneyError:
        return None


def _pick(facts: List[dict], names: Tuple[str, ...], ctx: str,
          units: Dict[str, str]) -> Optional[int]:
    for n in names:
        hits = [f for f in facts if f["norm"] == n and f["ctx"] == ctx]
        if len(hits) == 1:
            return _paise(hits[0], units)
        if len(hits) > 1:
            return None
    return None


def _current_ctx(ctxs: Dict[str, dict]) -> Optional[Tuple[str, dict]]:
    """Prefer the undimensioned ~90-day duration with the latest end date."""
    best = None
    for cid, c in ctxs.items():
        if c["dims"] or not c["start"] or not c["end"]:
            continue
        days = (c["end"] - c["start"]).days
        if not (80 <= days <= 100) or c["end"].month not in _Q:
            continue
        if best is None or c["end"] > best[1]["end"]:
            best = (cid, c)
    return best


def describe(raw: bytes, limit: int = 40) -> dict:
    root = ET.fromstring(raw)
    ctxs, units, facts = _contexts(root), _units(root), _facts(root)
    return {
        "contexts": {k: {"start": str(v["start"])[:10], "end": str(v["end"])[:10],
                         "instant": str(v["instant"])[:10], "dims": v["dims"]}
                     for k, v in list(ctxs.items())[:20]},
        "units": units,
        "fact_names": sorted({f["name"] for f in facts}),
        "sample_facts": [{"name": f["name"], "ctx": f["ctx"], "unit": f["unit"],
                          "scale": f["scale"], "value": f["text"]}
                         for f in facts[:limit]],
    }


def extract(raw: bytes) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "ok": False, "reason": "", "period": None, "prior_period": None,
        "basis": None, "revenue_metric": None, "symbol": None,
        "scrip_code": None, "company_name": None, "audited": None,
        "period_type": None, "level_of_rounding": None, "currency": None,
        "sales_current_paise": None, "sales_prior_paise": None,
        "pat_current_paise": None, "pat_prior_paise": None,
        "exceptional_current_paise": None, "exceptional_prior_paise": None,
        "pat_owners_current_paise": None,
    }
    try:
        root = ET.fromstring(raw)
    except Exception as exc:
        res["reason"] = "XML_PARSE_FAILED:" + type(exc).__name__
        return res

    ctxs, units, facts = _contexts(root), _units(root), _facts(root)
    if not facts:
        res["reason"] = "NO_FACTS"
        return res

    res["symbol"] = _text_fact(facts, "Symbol")
    res["scrip_code"] = _text_fact(facts, "ScripCode")
    res["company_name"] = _text_fact(facts, "NameOfTheCompany")
    res["period_type"] = _text_fact(facts, "TypeOfReportingPeriod")
    res["level_of_rounding"] = _text_fact(facts, "LevelOfRounding")
    res["currency"] = _text_fact(facts, "DescriptionOfPresentationCurrency")
    res["audited"] = _text_fact(facts, "WhetherResultsAreAuditedOrUnaudited")

    nb = (_text_fact(facts, "NatureOfReportStandaloneConsolidated") or "").lower()
    if "consolidated" in nb and "standalone" not in nb:
        res["basis"] = "CONSOLIDATED"
    elif "standalone" in nb:
        res["basis"] = "STANDALONE"

    if res["currency"] and res["currency"].upper() != "INR":
        res["reason"] = "NON_INR_PRESENTATION"
        return res

    if res["period_type"] and "quarter" not in res["period_type"].lower():
        res["reason"] = "REPORTING_PERIOD_NOT_QUARTERLY:" + res["period_type"]
        return res

    qc = _current_ctx(ctxs)
    if qc is None:
        res["reason"] = "QUARTER_CONTEXT_UNRESOLVED"
        return res
    cid, cur = qc
    q, off = _Q[cur["end"].month]
    fy = cur["end"].year + off
    res["period"] = {"fy_start": fy, "fy_end": fy + 1, "quarter": q}

    rev = _pick(facts, _REV, cid, units)
    res["revenue_metric"] = "REVENUE_FROM_OPERATIONS" if rev is not None else None
    res["sales_current_paise"] = rev
    res["pat_current_paise"] = _pick(facts, _PAT, cid, units)
    res["pat_owners_current_paise"] = _pick(facts, _ATTR, cid, units)
    exc = _pick(facts, _EXC, cid, units)
    res["exceptional_current_paise"] = exc if exc is not None else 0

    if rev is not None or res["pat_current_paise"] is not None:
        res["ok"] = True
        res["reason"] = "NO_YOY_IN_SINGLE_FILING"
    else:
        res["reason"] = "CURRENT_FIGURES_UNREADABLE"
    return res


def figures_key(symbol: str, basis: Optional[str], period: dict) -> str:
    return "{}|{}|{}|Q{}".format((symbol or "").upper(), basis or "UNKNOWN",
                                 period["fy_start"], period["quarter"])


__all__ = ["describe", "extract", "figures_key"]