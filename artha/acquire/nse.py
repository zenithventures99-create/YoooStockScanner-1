"""NSE adapter: plain urllib + official RSS feeds. No impersonation.
Cursor advances to oldest item seen, not 'now', to prevent data loss."""
from __future__ import annotations

import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import parser

IST = timezone(timedelta(hours=5, minutes=30))
_UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
_TIMEOUT = 25
_CAP_RESULTS, _CAP_ORDERS = 10, 10
_DEADLINE = 180

_ANN_FEED = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
_RES_FEED = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"

_ORDER_KW = ("order received", "award of order", "notification of award",
             "letter of intent", "large order", "order for procurement",
             "awarding of order", "bagged an order", "letter of award",
             "repeat order", "additional order", "contract award",
             "contract order", "work order")

_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}


def _get(url: str) -> Optional[bytes]:
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            return r.read() if r.status == 200 else None
    except Exception:
        return None


def dt_ist(v: Any) -> Optional[datetime]:
    if not v:
        return None
    s = str(v).strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%d-%m-%Y",
                "%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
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
    body = _get(url)
    if body is None or len(body) < 1000:
        return None
    p = parser.extract_text(body)
    return {"body": body, "text": p.get("text", ""), "sha": p.get("artefact_sha256"),
            "parsed": p.get("attachment_parsed", False)}


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    start = time.time()
    since = _cursor(state, "nse", now)
    events: List[dict] = []
    seen_total = 0
    oldest_seen: Optional[datetime] = None
    ok = True
    detail_parts: List[str] = []

    # ========== BIG_ORDERS: Online_announcements ==========
    body = _get(_ANN_FEED)
    if body is None:
        ok = False
        detail_parts.append("ann_feed_unreachable")
        ann_items = []
    else:
        ann_items = _rss_items(body)

    seen_total += len(ann_items)
    n = 0
    for it in ann_items:
        if time.time() - start > _DEADLINE or n >= _CAP_ORDERS:
            break
        pub = dt_ist(it.get("pub"))
        if pub is None:
            continue
        if oldest_seen is None or pub < oldest_seen:
            oldest_seen = pub
        if pub < since:
            continue
        subj = (it.get("title") + " " + it.get("desc")).lower()
        if not any(k in subj for k in _ORDER_KW):
            continue
        link = it.get("link", "")
        if not link.lower().endswith((".pdf", ".xml")):
            continue
        ev = {"module": "BIG_ORDERS",
              "issuer": it.get("title", "").split("\n")[0].strip(),
              "company_name": it.get("title", "").split("\n")[0].strip(),
              "nse_symbol": None, "bse_code": None, "source_url": link,
              "event_timestamp": pub.isoformat(), "announcement_dt": pub.isoformat(),
              "text": it.get("title", ""), "attachment_parsed": False,
              "artefact_sha256": None, "retrieved_at": now.isoformat(),
              "retrieved_dt": now.isoformat(), "issuer_in_artefact": False,
              "financial_data_source": "NSE corporate announcement"}
        pdf = _fetch_pdf(link)
        if pdf is not None:
            ev["text"] = it.get("title", "") + "\n" + pdf["text"]
            ev["artefact_sha256"] = pdf["sha"]
            ev["attachment_parsed"] = pdf["parsed"]
            ev["issuer_in_artefact"] = bool(ev["issuer"]) and ev["issuer"].lower() in pdf["text"].lower()
        events.append(ev)
        n += 1

    # ========== RESULTS_SURGE: Integrated_Filing_Financials ==========
    body = _get(_RES_FEED)
    if body is None:
        ok = False
        detail_parts.append("results_feed_unreachable")
        res_items = []
    else:
        res_items = _rss_items(body)

    seen_total += len(res_items)
    m = 0
    for it in res_items:
        if time.time() - start > _DEADLINE or m >= _CAP_RESULTS:
            break
        pub = dt_ist(it.get("pub"))
        if pub is None:
            continue
        if oldest_seen is None or pub < oldest_seen:
            oldest_seen = pub
        if pub < since:
            continue
        link = it.get("link", "")
        if not link.lower().endswith((".pdf", ".xml")):
            continue
        period = period_from_to_date(it.get("title", ""))
        if period is None:
            continue
        basis = basis_of(it.get("title", ""))
        if basis is None:
            basis = "CONSOLIDATED"
        ev = {"module": "RESULTS_SURGE",
              "issuer": it.get("title", "").split("\n")[0].strip(),
              "company_name": it.get("title", "").split("\n")[0].strip(),
              "nse_symbol": None, "bse_code": None, "source_url": link,
              "event_timestamp": pub.isoformat(), "announcement_dt": pub.isoformat(),
              "period": dict(period, basis=basis),
              "prior_period": {"fy_start": period["fy_start"] - 1,
                               "fy_end": period["fy_start"],
                               "quarter": period["quarter"], "basis": basis},
              "accounting_basis": basis,
              "is_financial_sector": None, "audited": None,
              "pat_definition": "PAT", "revenue_metric": None, "restated": False,
              "attachment_parsed": False, "artefact_sha256": None,
              "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
              "issuer_in_artefact": False,
              "financial_data_source": "NSE integrated filing XBRL"}
        pdf = _fetch_pdf(link)
        if pdf is not None:
            f = parser.extract_financials(pdf["text"], pdf["body"])
            ev["text"] = pdf["text"]
            ev["artefact_sha256"] = pdf["sha"]
            ev["attachment_parsed"] = pdf["parsed"]
            ev["issuer_in_artefact"] = bool(ev["issuer"]) and ev["issuer"].lower() in pdf["text"].lower()
            ev["revenue_metric"] = f.get("revenue_metric")
            ev["basis"] = f.get("basis")
            for k in ("sales_current_paise", "sales_prior_paise", "pat_current_paise",
                      "pat_prior_paise", "exceptional_current_paise", "exceptional_prior_paise"):
                ev[k] = f.get(k)
            if period:
                ev["period"] = dict(period, basis=f.get("basis") or basis)
                ev["prior_period"] = {"fy_start": period["fy_start"] - 1,
                                      "fy_end": period["fy_start"],
                                      "quarter": period["quarter"],
                                      "basis": f.get("basis") or basis}
        events.append(ev)
        m += 1

    # CRITICAL FIX: Set cursor to oldest item seen, not 'now'
    if oldest_seen is not None:
        state.checkpoints.setdefault("acquire_cursor", {})["nse"] = oldest_seen.isoformat()
    else:
        state.checkpoints.setdefault("acquire_cursor", {})["nse"] = now.isoformat()

    detail = "; ".join(detail_parts) if detail_parts else "ok"
    return {"events": events, "ok": ok, "complete": ok,
            "truncated": False, "detail": "{} since {}".format(detail, since.isoformat()),
            "fetched": len(events), "seen": seen_total}