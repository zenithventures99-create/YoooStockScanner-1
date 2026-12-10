"""NSE acquisition: official JSON APIs (primary) + RSS (fallback).
Plain urllib only. No impersonation. Honest ok/complete. Cursor never
advances past unprocessed records.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import parser

IST = timezone(timedelta(hours=5, minutes=30))
_UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
_TIMEOUT = 25
_DEADLINE = 200
_CAP = 40

_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_FIN_API = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly"
_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"

ORDER_KW = ("order received", "award of order", "notification of award",
            "letter of intent", "large order", "order for procurement",
            "awarding of order", "bagged an order", "letter of award",
            "repeat order", "additional order", "contract award",
            "contract order", "work order")

_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}


def _get(url: str) -> Tuple[Optional[bytes], str]:
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            if r.status != 200:
                return None, "HTTP {}".format(r.status)
            return r.read(), ""
    except urllib.error.HTTPError as exc:
        return None, "HTTP {}".format(exc.code)
    except Exception as exc:
        return None, "{}:{}".format(type(exc).__name__, str(exc)[:80])


def dt_ist(v: Any) -> Optional[datetime]:
    """Exchange-native strings are IST. Never stamp them UTC."""
    if not v:
        return None
    s = str(v).strip()
    for f in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S",
              "%Y-%m-%d %H:%M:%S", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, f).replace(tzinfo=IST)
        except ValueError:
            continue
    try:
        p = datetime.fromisoformat(s)
        return p if p.tzinfo else p.replace(tzinfo=IST)
    except ValueError:
        return None


def period_from_to_date(td: Any) -> Optional[Dict[str, Any]]:
    d = dt_ist(td)
    if d is None or d.month not in _Q:
        return None
    q, off = _Q[d.month]
    fy = d.year + off
    return {"fy_start": fy, "fy_end": fy + 1, "quarter": q}


def basis_of(c: Any) -> Optional[str]:
    c = (c or "").strip().lower()
    if c == "consolidated":
        return "CONSOLIDATED"
    if c in ("non-consolidated", "standalone"):
        return "STANDALONE"
    return None


def is_financial_sector(bank: Any, reind: Any, indas: Any) -> Optional[bool]:
    b = (bank or "").strip().upper()
    r = (reind or "").strip().upper()
    if b in ("Y", "F") or r == "F" or "NBFC" in (indas or "").upper():
        return True
    if b == "N" and r == "N":
        return False
    return None


def _cursor(state: Any, key: str, now: datetime) -> datetime:
    cp = state.checkpoints.setdefault("acquire_cursor", {})
    raw = cp.get(key)
    dt = None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            dt = None
    if dt is None or dt > now:
        return now - timedelta(hours=24)
    return dt


def _advance(state: Any, key: str, processed: List[datetime],
             unprocessed: bool, now: datetime) -> None:
    """Advance only to the oldest processed record when work was truncated."""
    cp = state.checkpoints.setdefault("acquire_cursor", {})
    if unprocessed and processed:
        cp[key] = min(processed).isoformat()
    else:
        cp[key] = now.isoformat()


def _json_rows(body: bytes) -> Tuple[List[dict], bool]:
    try:
        d = json.loads(body)
    except Exception:
        return [], False
    if isinstance(d, list):
        return [r for r in d if isinstance(r, dict)], True
    if isinstance(d, dict):
        for k in ("data", "Table", "rows"):
            if isinstance(d.get(k), list):
                return [r for r in d[k] if isinstance(r, dict)], True
    return [], False


def _rss(body: bytes) -> Tuple[List[dict], bool]:
    try:
        root = ET.fromstring(body)
    except Exception:
        return [], False
    out = []
    for it in root.iter("item"):
        def tx(t):
            e = it.find(t)
            return (e.text or "").strip() if e is not None and e.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            link = enc.get("url", "") if enc is not None else ""
        out.append({"title": tx("title"), "link": link,
                    "pub": tx("pubDate"), "desc": tx("description")})
    return out, True


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    start = time.time()
    since = _cursor(state, "nse", now)
    events: List[dict] = []
    seen = 0
    proc: List[datetime] = []
    truncated = False
    notes: List[str] = []
    api_ok = True

    # ---------- BIG_ORDERS : announcements ----------
    body, err = _get(_ANN_API)
    rows: List[dict] = []
    if body is None:
        api_ok = False
        notes.append("ann_api:" + err)
        body, err2 = _get(_ANN_RSS)
        if body is None:
            notes.append("ann_rss:" + err2)
        else:
            items, ok = _rss(body)
            if not ok:
                notes.append("ann_rss_parse_failed")
            seen += len(items)
            rows = [{"sm_name": i["title"].split("\n")[0].strip(),
                     "attchmntFile": i["link"], "attchmntText": i["desc"],
                     "desc": i["title"], "an_dt": i["pub"], "symbol": None}
                    for i in items]
            notes.append("ann_via_rss_fallback")
    else:
        rows, ok = _json_rows(body)
        if not ok:
            api_ok = False
            notes.append("ann_api_parse_failed")
        seen += len(rows)

    for r in rows:
        if time.time() - start > _DEADLINE or len(events) >= _CAP:
            truncated = True
            break
        ts = dt_ist(r.get("an_dt") or r.get("sort_date"))
        if ts is None or ts < since:
            continue
        text = "{} {}".format(r.get("attchmntText") or "", r.get("desc") or "")
        if not any(k in text.lower() for k in ORDER_KW):
            continue
        url = r.get("attchmntFile") or r.get("attFilePath") or ""
        if not url:
            continue
        proc.append(ts)
        events.append({
            "module": "BIG_ORDERS",
            "issuer": r.get("sm_name"), "company_name": r.get("sm_name"),
            "nse_symbol": (r.get("symbol") or "").strip() or None,
            "sector": r.get("smIndustry"), "bse_code": None,
            "source_url": url, "exchange_ann_id": r.get("seq_id"),
            "event_timestamp": ts.isoformat(), "announcement_dt": ts.isoformat(),
            "text": text, "attachment_parsed": False, "artefact_sha256": None,
            "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
            "issuer_in_artefact": False,
            "financial_data_source": "NSE corporate announcement",
        })

    # ---------- RESULTS_SURGE : financial results ----------
    body, err = _get(_FIN_API)
    if body is None:
        api_ok = False
        notes.append("fin_api:" + err)
        frows: List[dict] = []
    else:
        frows, ok = _json_rows(body)
        if not ok:
            api_ok = False
            notes.append("fin_api_parse_failed")
    seen += len(frows)

    for r in frows:
        if time.time() - start > _DEADLINE or len(events) >= _CAP:
            truncated = True
            break
        ts = dt_ist(r.get("broadCastDate") or r.get("filingDate"))
        if ts is None or ts < since:
            continue
        p = period_from_to_date(r.get("toDate"))
        b = basis_of(r.get("consolidated"))
        if p is None or b is None:
            continue
        url = r.get("xbrl") or ""
        if not url:
            continue
        proc.append(ts)
        events.append({
            "module": "RESULTS_SURGE",
            "issuer": r.get("companyName"), "company_name": r.get("companyName"),
            "nse_symbol": (r.get("symbol") or "").strip() or None,
            "sector": r.get("industry"), "bse_code": None,
            "source_url": url, "exchange_ann_id": r.get("seqNumber"),
            "event_timestamp": ts.isoformat(), "announcement_dt": ts.isoformat(),
            "period": dict(p, basis=b),
            "prior_period": {"fy_start": p["fy_start"] - 1, "fy_end": p["fy_start"],
                             "quarter": p["quarter"], "basis": b},
            "accounting_basis": b,
            "is_financial_sector": is_financial_sector(r.get("bank"), r.get("reInd"), r.get("indAs")),
            "audited": r.get("audited"), "pat_definition": "PAT",
            "revenue_metric": None, "restated": False,
            "attachment_parsed": False, "artefact_sha256": None,
            "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
            "issuer_in_artefact": False,
            "financial_data_source": "NSE integrated filing XBRL",
        })

    _advance(state, "nse", proc, truncated, now)
    detail = "; ".join(notes) if notes else "ok"
    return {"events": events, "ok": api_ok, "complete": api_ok and not truncated,
            "truncated": truncated, "detail": "{} since {}".format(detail, since.isoformat()),
            "fetched": len(events), "seen": seen}