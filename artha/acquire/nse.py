"""NSE adapter: plain urllib + official RSS feeds. No impersonation."""
from __future__ import annotations
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import parser

_UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
_TIMEOUT = 25
_CAP_RESULTS, _CAP_ORDERS = 10, 10
_DEADLINE = 180  # seconds per adapter call

_ANN_FEED = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
_RES_FEED = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"
_ORDER_KW = ("order", "award", "contract", "bagged", "procurement", "supplied", "won", "work order")


def _get(url: str) -> Optional[bytes]:
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            return r.read() if r.status == 200 else None
    except Exception:
        return None


def _dt(v: str) -> Optional[datetime]:
    if not v: return None
    v = v.strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y",
                "%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
        except ValueError: continue
    return None


def _cursor(state, key, now):
    cp = state.checkpoints.setdefault("acquire_cursor", {})
    dt = None
    if cp.get(key):
        try: dt = datetime.fromisoformat(cp[key])
        except ValueError: dt = None
    if dt is None or dt > now: dt = now - timedelta(hours=24)
    return dt


def _rss_items(body: bytes) -> List[Dict[str, str]]:
    try: root = ET.fromstring(body)
    except Exception: return []
    out = []
    for it in root.iter("item"):
        def tx(tag):
            el = it.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            if enc is not None: link = enc.get("url", "")
        out.append({"title": tx("title"), "link": link, "pub": tx("pubDate"),
                    "guid": tx("guid"), "desc": tx("description")})
    return out


def _fetch_pdf(url: str) -> Optional[Dict[str, Any]]:
    body = _get(url)
    if body is None or len(body) < 1000: return None
    p = parser.extract_text(body)
    return {"body": body, "text": p.get("text", ""), "sha": p.get("artefact_sha256"),
            "parsed": p.get("attachment_parsed", False)}


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    since = _cursor(state, "nse", now)
    start = time.time()
    out: List[dict] = []
    seen_urls: set = set()
    seen_total = 0
    ok = True
    detail_parts: List[str] = []

    # --- BIG_ORDERS from Online_announcements ---
    body = _get(_ANN_FEED)
    if body is None:
        ok = False; detail_parts.append("ann_feed_unreachable")
    else:
        items = _rss_items(body)
        seen_total += len(items)
        n = 0
        for it in items:
            if time.time() - start > _DEADLINE or n >= _CAP_ORDERS: break
            pub = _dt(it.get("pub"))
            if pub is None or pub < since: continue
            subj = (it.get("title") + " " + it.get("desc")).lower()
            if not any(k in subj for k in _ORDER_KW): continue
            link = it.get("link", "")
            if not link.lower().endswith((".pdf", ".xml")): continue
            if link in seen_urls: continue
            seen_urls.add(link)
            ev = {"module": "BIG_ORDERS", "issuer": it.get("title", "").split("\n")[0].strip(),
                  "company_name": it.get("title", "").split("\n")[0].strip(),
                  "nse_symbol": None, "bse_code": None, "source_url": link,
                  "event_timestamp": pub.isoformat() if pub else None,
                  "text": it.get("title", ""), "attachment_parsed": False,
                  "artefact_sha256": None, "retrieved_at": now.isoformat(),
                  "issuer_in_artefact": False}
            pdf = _fetch_pdf(link)
            if pdf is not None:
                ev["text"] = it.get("title", "") + "\n" + pdf["text"]
                ev["artefact_sha256"] = pdf["sha"]
                ev["attachment_parsed"] = pdf["parsed"]
                ev["issuer_in_artefact"] = bool(ev["issuer"]) and ev["issuer"].lower() in pdf["text"].lower()
            out.append(ev); n += 1

    # --- RESULTS_SURGE from Integrated_Filing_Financials ---
    body = _get(_RES_FEED)
    if body is None:
        ok = False; detail_parts.append("results_feed_unreachable")
    else:
        items = _rss_items(body)
        seen_total += len(items)
        m = 0
        for it in items:
            if time.time() - start > _DEADLINE or m >= _CAP_RESULTS: break
            pub = _dt(it.get("pub"))
            if pub is None or pub < since: continue
            link = it.get("link", "")
            if not link.lower().endswith((".pdf", ".xml")): continue
            if link in seen_urls: continue
            seen_urls.add(link)
            period = parser.parse_period(it.get("title", ""))
            ev = {"module": "RESULTS_SURGE", "issuer": it.get("title", "").split("\n")[0].strip(),
                  "company_name": it.get("title", "").split("\n")[0].strip(),
                  "nse_symbol": None, "bse_code": None, "source_url": link,
                  "event_timestamp": pub.isoformat() if pub else None,
                  "period": period, "prior_period": None, "pat_definition": "PAT",
                  "revenue_metric": None, "is_financial_sector": None, "restated": False,
                  "attachment_parsed": False, "artefact_sha256": None,
                  "retrieved_at": now.isoformat(), "issuer_in_artefact": False}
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
                    ev["period"] = dict(period, basis=f.get("basis"))
                    ev["prior_period"] = {"fy_start": period["fy_start"] - 1,
                                          "fy_end": period["fy_start"],
                                          "quarter": period["quarter"], "basis": f.get("basis")}
            out.append(ev); m += 1

    state.checkpoints.setdefault("acquire_cursor", {})["nse"] = now.isoformat()
    detail = "; ".join(detail_parts) if detail_parts else "ok since {}".format(since.date())
    return {"events": out, "ok": ok, "complete": True, "detail": detail,
            "fetched": len(out), "seen": seen_total}