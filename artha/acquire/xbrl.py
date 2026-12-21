"""NSE integrated-filing XBRL reader. Fail-closed.
Facts are absolute INR rupees. LevelOfRounding is presentation-only and is
NEVER applied as a multiplier. A single filing has no YoY comparative.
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
        return fin.to_paise(val, "")
    except fin.MoneyError:
        return None


def _fact_value(f: dict, units: Dict[str, str]) -> Optional[int]:
    return _paise(f, units)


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


def _pick_pat(facts: List[dict], ctxs: Dict[str, dict], ctx: str, cur: dict,
              units: Dict[str, str]) -> Tuple[Optional[int], Optional[str], List[dict]]:
    """Return (pat_paise, reason_if_none, candidates)."""
    candidates = []
    for f in facts:
        if f["norm"] in _PAT and f["ctx"] == ctx:
            candidates.append({"name": f["name"], "ctx": f["ctx"], "unit": f.get("unit"),
                               "value": f["text"], "paise": _fact_value(f, units)})
    if len(candidates) == 1:
        return candidates[0]["paise"], None, candidates
    if len(candidates) > 1:
        # prefer profitlossforperiod over longer variants, then undimensioned INR
        def score(c):
            n = _norm(c["name"])
            exact = 0 if n == "profitlossforperiod" else 1
            unit = 0 if "INR" in str(units.get(c.get("unit") or "", "")).upper() else 1
            dims = 0 if not (ctxs.get(c["ctx"], {}).get("dims")) else 1
            return (exact, dims, unit)
        ranked = sorted(candidates, key=score)
        best = ranked[0]
        # ambiguous if top two have same score but different values
        if len(ranked) > 1 and score(ranked[0]) == score(ranked[1]) and ranked[0]["paise"] != ranked[1]["paise"]:
            return None, "PAT_AMBIGUOUS_IN_CONTEXT", candidates
        return best["paise"], None, candidates

    # 0 hits in quarter context: search undimensioned contexts with same window
    window_hits = []
    for cid, c in ctxs.items():
        if c.get("dims") or not c.get("start") or not c.get("end"):
            continue
        if c["start"] == cur["start"] and c["end"] == cur["end"] and cid != ctx:
            for f in facts:
                if f["norm"] in _PAT and f["ctx"] == cid:
                    window_hits.append({"name": f["name"], "ctx": cid, "unit": f.get("unit"),
                                        "value": f["text"], "paise": _fact_value(f, units)})
    if len(window_hits) == 1:
        return window_hits[0]["paise"], None, window_hits
    if len(window_hits) > 1:
        # same preference
        def score(c):
            n = _norm(c["name"])
            exact = 0 if n == "profitlossforperiod" else 1
            unit = 0 if "INR" in str(units.get(c.get("unit") or "", "")).upper() else 1
            return (exact, unit)
        ranked = sorted(window_hits, key=score)
        if len(ranked) > 1 and score(ranked[0]) == score(ranked[1]) and ranked[0]["paise"] != ranked[1]["paise"]:
            return None, "PAT_AMBIGUOUS_IN_CONTEXT", window_hits
        return ranked[0]["paise"], None, window_hits
    return None, None, []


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


def _extract_impl(raw: bytes) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "ok": False, "reason": "", "period": None, "prior_period": None,
        "basis": None, "revenue_metric": None, "symbol": None,
        "scrip_code": None, "company_name": None, "audited": None,
        "period_type": None, "level_of_rounding": None, "currency": None,
        "sales_current_paise": None, "sales_prior_paise": None,
        "pat_current_paise": None, "pat_prior_paise": None,
        "exceptional_current_paise": None, "exceptional_prior_paise": None,
        "pat_owners_current_paise": None, "pat_candidates": [],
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
    pat, pat_reason, pat_candidates = _pick_pat(facts, ctxs, cid, cur, units)
    res["pat_current_paise"] = pat
    res["pat_candidates"] = pat_candidates
    if pat_reason:
        res["reason"] = pat_reason
    res["pat_owners_current_paise"] = _pick(facts, _ATTR, cid, units)
    exc = _pick(facts, _EXC, cid, units)
    res["exceptional_current_paise"] = exc if exc is not None else 0

    if rev is not None or res["pat_current_paise"] is not None:
        res["ok"] = True
        if not res["reason"]:
            res["reason"] = "NO_YOY_IN_SINGLE_FILING"
    else:
        if not res["reason"]:
            res["reason"] = "CURRENT_FIGURES_UNREADABLE"
    return res


def _extract_annual_impl(raw: bytes) -> Dict[str, Any]:
    """Return annual audited RevenueFromOperations for a full-FY context.
    Fail-closed on ambiguity.
    """
    res: Dict[str, Any] = {
        "ok": False, "reason": "", "revenue_paise": None,
        "fy_start": None, "fy_end": None, "audited": None, "basis": None,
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
    audited_txt = (_text_fact(facts, "WhetherResultsAreAuditedOrUnaudited") or "")
    audited_lower = audited_txt.lower()
    is_audited = ("audited" in audited_lower) and ("unaudited" not in audited_lower)
    res["audited"] = is_audited
    nb = (_text_fact(facts, "NatureOfReportStandaloneConsolidated") or "").lower()
    if "consolidated" in nb and "standalone" not in nb:
        res["basis"] = "CONSOLIDATED"
    elif "standalone" in nb:
        res["basis"] = "STANDALONE"
    # find full-year undimensioned context 350-380 days
    fy_ctx = None
    for cid, c in ctxs.items():
        if c.get("dims") or not c.get("start") or not c.get("end"):
            continue
        days = (c["end"] - c["start"]).days
        if 350 <= days <= 380:
            if fy_ctx is None or c["end"] > fy_ctx[1]["end"]:
                fy_ctx = (cid, c)
    if fy_ctx is None:
        res["reason"] = "FY_CONTEXT_UNRESOLVED"
        return res
    cid, c = fy_ctx
    res["fy_start"] = c["start"].year
    res["fy_end"] = c["end"].year
    # revenue fact in that context
    hits = [f for f in facts if f["norm"] in _REV and f["ctx"] == cid]
    if len(hits) != 1:
        res["reason"] = "FY_REVENUE_AMBIGUOUS" if len(hits) > 1 else "FY_REVENUE_NOT_FOUND"
        return res
    paise = _paise(hits[0], units)
    if paise is None or paise <= 0:
        res["reason"] = "FY_REVENUE_UNREADABLE"
        return res
    res["revenue_paise"] = paise
    if not is_audited:
        res["reason"] = "FY_NOT_AUDITED"
        return res
    res["ok"] = True
    res["reason"] = "OK"
    return res


def _quarantine_failure(raw: bytes, res: dict, kind: str) -> None:
    from .. import quarantine

    if raw and not res.get("ok") and res.get("reason"):
        quarantine.capture(raw, kind=kind, reason=str(res["reason"]),
                           ext="xml", event_id=str(res.get("symbol") or "")[:16])


def extract(raw: bytes) -> Dict[str, Any]:
    """Parse a quarterly filing, quarantining the bytes on context failure."""
    res = _extract_impl(raw)
    _quarantine_failure(raw, res, "xbrl_context")
    return res


def extract_annual_revenue(raw: bytes) -> Dict[str, Any]:
    """Parse an annual filing, quarantining the bytes on context failure."""
    res = _extract_annual_impl(raw)
    _quarantine_failure(raw, res, "xbrl_context")
    return res


__all__ = ["describe", "extract", "extract_annual_revenue"]
