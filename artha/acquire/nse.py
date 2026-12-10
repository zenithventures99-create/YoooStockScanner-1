"""NSE adapter: RSS primary (recent items), JSON fallback (historical).
Plain urllib only. No impersonation. Honest ok/complete/truncated.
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

# RSS feeds (recent items only)
_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
_RES_RSS = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"

# JSON APIs (historical dumps — fallback only)
_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_FIN_API = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly"

_ORDER_KW = ("order received", "award of order", "notification of award",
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
    if not v:
        return None
    s = str(v).strip()
    for f in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S",
              "%Y-%m-%d %H:%M:%S", "%d-%m-%Y",
              "%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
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


def _rss_items(body: bytes) -> List[Dict[str, str]]:
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        def tx(t):
            el = it.find(t)
            return (el.text or "").strip() if el is not None and el.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            link = enc.get("url", "") if enc is not None else ""
        out.append({"title": tx("title"), "link": link, "pub": tx("pubDate"),
                    "guid": tx("guid"), "desc": tx("description")})
    return out


def _fetch_pdf(url: str) -> Optional[Dict[str, Any]]:
    body, _ = _get(url)
    if body is None or len(body) < 1000:
        return None
    p = parser.extract_text(body)
    return {"body": body, "text": p.get("text", ""), "sha": p.get("artefact_sha256"),
            "parsed": p.get("attachment_parsed", False)}


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    start = time.time()
    since = _cursor(state, "nse", now)
    events: List[dict] = []
    seen = 0
    proc: List[datetime] = []
    truncated = False
    notes: List[str] = []
    api_ok = True

    # ========== BIG_ORDERS: RSS primary, JSON fallback ==========
    body, err = _get(_ANN_RSS)
    ann_items: List[dict] = []
    if body is None:
        notes.append("ann_rss:" + err)
        body2, err2 = _get(_ANN_API)
        if body2 is None:
            api_ok = False
            notes.append("ann_api:" + err2)
        else:
            rows, ok = _json_rows(body2)
            if not ok:
                api_ok = False
                notes.append("ann_api_parse_failed")
            else:
                ann_items = [{"sm_name": r.get("sm_name") or r.get("company_name"),
                              "attchmntFile": r.get("attchmntFile") or r.get("attFilePath"),
                              "attchmntText": r.get("attchmntText") or r.get("desc"),
                              "desc": r.get("desc"), "an_dt": r.get("an_dt") or r.get("sort_date"),
                              "symbol": r.get("symbol")} for r in rows]
                notes.append("ann_via_json_fallback")
    else:
        ann_items = _rss_items(body)

    seen += len(ann_items)
    n = 0
    for it in ann_items:
        if time.time() - start > _DEADLINE or n >= _CAP:
            truncated = True
            break
        ts = dt_ist(it.get("an_dt") or it.get("pub"))
        if ts is None or ts < since:
            continue
        text = "{} {}".format(it.get("attchmntText") or "", it.get("desc") or "").lower()
        if not any(k in text for k in _ORDER_KW):
            continue
        url = it.get("attchmntFile") or it.get("link") or ""
        if not url:
            continue
        proc.append(ts)
        events.append({
            "module": "BIG_ORDERS",
            "issuer": it.get("sm_name") or it.get("title", "").split("\n")[0].strip(),
            "company_name": it.get("sm_name") or it.get("title", "").split("\n")[0].strip(),
            "nse_symbol": (it.get("symbol") or "").strip() or None,
            "sector": it.get("smIndustry"), "bse_code": None,
            "source_url": url, "exchange_ann_id": it.get("seq_id") or it.get("guid"),
            "event_timestamp": ts.isoformat(), "announcement_dt": ts.isoformat(),
            "text": it.get("attchmntText") or it.get("title", ""),
            "attachment_parsed": False, "artefact_sha256": None,
            "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
            "issuer_in_artefact": False,
            "financial_data_source": "NSE corporate announcement",
        })
        n += 1

    # ========== RESULTS_SURGE: RSS primary, JSON fallback ==========
    body, err = _get(_RES_RSS)
    res_items: List[dict] = []
    if body is None:
        notes.append("res_rss:" + err)
        body2, err2 = _get(_FIN_API)
        if body2 is None:
            api_ok = False
            notes.append("fin_api:" + err2)
        else:
            rows, ok = _json_rows(body2)
            if not ok:
                api_ok = False
                notes.append("fin_api_parse_failed")
            else:
                res_items = rows
                notes.append("fin_via_json_fallback")
    else:
        res_items = _rss_items(body)

    seen += len(res_items)
    m = 0
    for it in res_items:
        if time.time() - start > _DEADLINE or m >= _CAP:
            truncated = True
            break
        ts = dt_ist(it.get("pub") or it.get("broadCastDate") or it.get("filingDate"))
        if ts is None or ts < since:
            continue
        # RSS items have title like "Company Name\nRELATING TO:..."
        title = it.get("title", "")
        desc = it.get("desc", "")
        link = it.get("link", "")
        if not link.lower().endswith((".pdf", ".xml")):
            continue
        period = period_from_to_date(title)
        if period is None:
            period = period_from_to_date(desc)
        basis = basis_of(title)
        if period is None or basis is None:
            continue
        proc.append(ts)
        events.append({
            "module": "RESULTS_SURGE",
            "issuer": title.split("\n")[0].strip() if title else None,
            "company_name": title.split("\n")[0].strip() if title else None,
            "nse_symbol": None, "sector": None, "bse_code": None,
            "source_url": link, "exchange_ann_id": it.get("guid"),
            "event_timestamp": ts.isoformat(), "announcement_dt": ts.isoformat(),
            "period": dict(period, basis=basis),
            "prior_period": {"fy_start": period["fy_start"] - 1, "fy_end": period["fy_start"],
                             "quarter": period["quarter"], "basis": basis},
            "accounting_basis": basis,
            "is_financial_sector": None,
            "audited": None, "pat_definition": "PAT",
            "revenue_metric": None, "restated": False,
            "attachment_parsed": False, "artefact_sha256": None,
            "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
            "issuer_in_artefact": False,
            "financial_data_source": "NSE integrated filing XBRL",
        })
        m += 1

    _advance(state, "nse", proc, truncated, now)
    detail = "; ".join(notes) if notes else "ok"
    return {"events": events, "ok": api_ok, "complete": api_ok and not truncated,
            "truncated": truncated, "detail": "{} since {}".format(detail, since.isoformat()),
            "fetched": len(events), "seen": seen}