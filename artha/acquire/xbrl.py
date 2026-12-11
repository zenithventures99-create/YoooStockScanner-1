"""XBRL reader for Indian exchange integrated filings.

Fail-closed: a figure is returned ONLY when element identity, unit, and
period context are all unambiguous. Otherwise None + a reason.
`describe()` dumps the real taxonomy so mappings can be verified.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from .. import financials as fin

_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}

# HYPOTHESES (Ind-AS local names). Confirmed only when exactly one match
# exists in the resolved context; otherwise no figure is produced.
_REV = ("revenuefromoperations",)
_TI = ("totalincome",)
_PAT = ("profitlossfortheperiod", "profitaftertax",
        "profitlossattributabletoownersofthecompany")
_EXC = ("exceptionalitemsbeforetax", "exceptionalitems")


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _d(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s = s.strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d")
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
        measures = [(s.text or "").strip() for s in el.iter()
                    if _local(s.tag) == "measure"]
        out[uid] = measures[0] if measures else ""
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
                    "decimals": el.get("decimals"), "scale": el.get("scale"),
                    "sign": el.get("sign"), "text": txt})
    return out


def _paise(f: dict, units: Dict[str, str]) -> Optional[int]:
    unit = units.get(f.get("unit") or "", "")
    if "INR" not in unit.upper():
        return None
    try:
        val = Decimal(f["text"].replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not val.is_finite():
        return None
    if f.get("sign") == "-":
        val = -val
    scale = f.get("scale")
    if scale:
        try:
            val = val * (Decimal(10) ** int(scale))
        except (ValueError, InvalidOperation):
            return None
    try:
        return fin.to_paise(val, "")
    except fin.MoneyError:
        return None


def _quarter_ctx(ctxs: Dict[str, dict]) -> Optional[Tuple[str, dict]]:
    """The ~90-day duration context with the latest end date, no dimensions."""
    best = None
    for cid, c in ctxs.items():
        if c["dims"] or not c["start"] or not c["end"]:
            continue
        days = (c["end"] - c["start"]).days
        if not (80 <= days <= 100):
            continue
        if c["end"].month not in _Q:
            continue
        if best is None or c["end"] > best[1]["end"]:
            best = (cid, c)
    return best


def _prior_ctx(ctxs: Dict[str, dict], cur: dict) -> Optional[str]:
    want = cur["end"].replace(year=cur["end"].year - 1)
    hits = [cid for cid, c in ctxs.items()
            if not c["dims"] and c["end"] and c["start"]
            and abs((c["end"] - want).days) <= 2
            and 80 <= (c["end"] - c["start"]).days <= 100]
    return hits[0] if len(hits) == 1 else None


def _basis(ctxs: Dict[str, dict], facts: List[dict]) -> Optional[str]:
    seen = set()
    for f in facts:
        for d in ctxs.get(f["ctx"], {}).get("dims", []):
            dl = d.lower()
            if "consolidated" in dl and "non" not in dl:
                seen.add("CONSOLIDATED")
            elif "standalone" in dl or "non-consolidated" in dl:
                seen.add("STANDALONE")
    return seen.pop() if len(seen) == 1 else None


def _pick(facts: List[dict], names: Tuple[str, ...], ctx: str,
          units: Dict[str, str]) -> Optional[int]:
    for n in names:
        hits = [f for f in facts if f["norm"] == n and f["ctx"] == ctx]
        if len(hits) == 1:
            return _paise(hits[0], units)
        if len(hits) > 1:
            return None
    return None


def describe(raw: bytes, limit: int = 60) -> dict:
    """Full taxonomy dump for verification. No interpretation."""
    root = ET.fromstring(raw)
    ctxs, units, facts = _contexts(root), _units(root), _facts(root)
    return {
        "contexts": {k: {"start": str(v["start"])[:10], "end": str(v["end"])[:10],
                         "instant": str(v["instant"])[:10], "dims": v["dims"]}
                     for k, v in list(ctxs.items())[:25]},
        "units": units,
        "fact_names": sorted({f["name"] for f in facts}),
        "sample_facts": [{"name": f["name"], "ctx": f["ctx"], "unit": f["unit"],
                          "decimals": f["decimals"], "scale": f["scale"],
                          "value": f["text"]} for f in facts[:limit]],
    }


def extract(raw: bytes) -> Dict[str, Any]:
    """Return period/basis/figures. Any ambiguity => None + reason."""
    res: Dict[str, Any] = {"ok": False, "reason": "", "period": None,
                           "prior_period": None, "basis": None,
                           "revenue_metric": None,
                           "sales_current_paise": None, "sales_prior_paise": None,
                           "pat_current_paise": None, "pat_prior_paise": None,
                           "exceptional_current_paise": None,
                           "exceptional_prior_paise": None}
    try:
        root = ET.fromstring(raw)
    except Exception as exc:
        res["reason"] = "XML_PARSE_FAILED:" + type(exc).__name__
        return res
    ctxs, units, facts = _contexts(root), _units(root), _facts(root)
    if not facts:
        res["reason"] = "NO_FACTS"
        return res
    qc = _quarter_ctx(ctxs)
    if qc is None:
        res["reason"] = "QUARTER_CONTEXT_UNRESOLVED"
        return res
    cur_id, cur = qc
    pri_id = _prior_ctx(ctxs, cur)
    q, off = _Q[cur["end"].month]
    fy = cur["end"].year + off
    res["period"] = {"fy_start": fy, "fy_end": fy + 1, "quarter": q}
    if pri_id:
        res["prior_period"] = {"fy_start": fy - 1, "fy_end": fy, "quarter": q}
    res["basis"] = _basis(ctxs, facts)

    rev_cur = _pick(facts, _REV, cur_id, units)
    metric = "REVENUE_FROM_OPERATIONS"
    if rev_cur is None:
        rev_cur = _pick(facts, _TI, cur_id, units)
        metric = "TOTAL_INCOME" if rev_cur is not None else None
    res["revenue_metric"] = metric
    res["sales_current_paise"] = rev_cur
    if pri_id:
        res["sales_prior_paise"] = _pick(facts, _REV if metric == "REVENUE_FROM_OPERATIONS"
                                         else _TI, pri_id, units)
        res["pat_prior_paise"] = _pick(facts, _PAT, pri_id, units)
        res["exceptional_prior_paise"] = _pick(facts, _EXC, pri_id, units)
    res["pat_current_paise"] = _pick(facts, _PAT, cur_id, units)
    res["exceptional_current_paise"] = _pick(facts, _EXC, cur_id, units)

    got = [v for v in (res["sales_current_paise"], res["pat_current_paise"])
           if v is not None]
    if got:
        res["ok"] = True
        if not pri_id:
            res["reason"] = "PRIOR_CONTEXT_UNRESOLVED"
        elif res["sales_prior_paise"] is None and res["pat_prior_paise"] is None:
            res["reason"] = "PRIOR_FIGURES_UNMAPPED"
    else:
        res["reason"] = "ELEMENT_NAMES_UNMAPPED"
    return res