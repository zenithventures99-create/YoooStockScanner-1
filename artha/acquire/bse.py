"""BSE acquisition via the official XML dump. Plain urllib, no impersonation."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, List

from . import parser
from .common import (Metrics, advance_cursor, bse_company, bse_scrip, classify,
                     doc_key, http_get, parse_dt, rss_items, scan_window)

_FEED = "https://www.bseindia.com/data/xml/announcements.xml"
_BUDGET = 150


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    t0 = time.time()
    m = Metrics(source="bse")
    start, end = scan_window(state, "bse", now)
    m.window_start, m.window_end = start.isoformat(), end.isoformat()
    processed: List[datetime] = []
    unaccounted: List[datetime] = []
    feeds: List[datetime] = []
    queue = state.checkpoints.setdefault("pending_docs", {})
    known = set(state.checkpoints.setdefault("bse_known_ids", []))

    st, body, err = http_get(_FEED, timeout=40, retries=3, backoff=2.0)
    if body is None:
        m.ok = False
        m.notes.append("feed:" + err)
        out = m.to_dict(); out["events"] = []
        return out
    items, ok = rss_items(body)
    if not ok:
        m.ok = False
        m.notes.append("feed_parse_failed")
        out = m.to_dict(); out["events"] = []
        return out

    m.paths.append("xml")
    m.discovered = len(items)
    for it in items:
        pub = parse_dt(it.get("pub"))
        if pub is None:
            m.rej_bad_date += 1
            continue
        feeds.append(pub)
        if pub < start or pub > end:
            m.rej_out_window += 1
            continue
        m.in_window += 1
        title = it.get("title") or ""
        desc = it.get("desc") or ""
        mod = classify(title + " " + desc)
        # H1: if classification blind, try PDF title+text when link is pdf and budget allows
        if mod is None:
            url0 = (it.get("link") or "").strip()
            if url0.lower().endswith('.pdf') and (time.time() - t0) <= _BUDGET:
                stp, docp, errp = http_get(url0, timeout=20, retries=3, backoff=2.0)
                if docp and len(docp) > 512:
                    try:
                        ptxt = parser.extract_text(docp).get('text') or ''
                    except Exception:
                        ptxt = ''
                    mod = classify(title + " " + desc + " " + ptxt[:4000])
                    if mod is not None:
                        m.notes.append('classified_from_document')
            if mod is None:
                m.rej_irrelevant += 1
                processed.append(pub)
                continue
        url = (it.get("link") or "").strip()
        if not url:
            m.rej_no_url += 1
            processed.append(pub)
            continue
        eid = "BSE:" + doc_key(url)
        if eid in known:
            m.duplicate += 1
            processed.append(pub)
            continue
        company = bse_company(title)
        ev = {"module": mod, "issuer": company, "company_name": company,
              "nse_symbol": None, "bse_code": bse_scrip(title), "sector": None,
              "source_url": url, "exchange": "BSE", "exchange_ann_id": eid,
              "event_timestamp": pub.isoformat(), "announcement_dt": pub.isoformat(),
              "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
              "text": title + "\n" + desc, "attachment_parsed": False,
              "artefact_sha256": None, "issuer_in_artefact": False,
              "pat_definition": "PAT", "revenue_metric": None, "restated": False,
              "period": None, "prior_period": None, "is_financial_sector": None,
              "metadata_incomplete": mod == "RESULTS_SURGE",
              "financial_data_source": "BSE official announcement"}
        k = "bse:" + eid
        if k not in queue:
            queue[k] = {"ev": ev, "attempts": 0, "src": "bse"}
            known.add(eid)
            m.new += 1
            m.enqueued += 1
            if mod == "RESULTS_SURGE":
                m.pead += 1
            else:
                m.bo += 1
            unaccounted.append(pub)

    events: List[dict] = []
    for k, item in list(queue.items()):
        if item.get("src") != "bse":
            continue
        if time.time() - t0 > _BUDGET:
            m.pending_retry += 1
            continue
        ev = item["ev"]
        pub = parse_dt(ev.get("event_timestamp"))
        st, doc, err = http_get(ev["source_url"], timeout=35, retries=3, backoff=2.0)
        if doc is None or len(doc) < 512:
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["last_error"] = err or "EMPTY"
            m.retrieval_failed += 1
            if item["attempts"] >= 5:
                m.unresolved += 1
                ev["retrieval_status"] = "UNRESOLVED"
                events.append(ev)
                del queue[k]
                if pub in unaccounted:
                    unaccounted.remove(pub)
                if pub is not None:
                    processed.append(pub)
            continue
        m.retrieved += 1
        p = parser.extract_text(doc)
        ev["artefact_sha256"] = p.get("artefact_sha256")
        ev["text"] = ev["text"] + "\n" + (p.get("text") or "")
        ev["attachment_parsed"] = bool(p.get("attachment_parsed"))
        ev["issuer_in_artefact"] = bool(ev["issuer"]) and \
            str(ev["issuer"]).lower() in (p.get("text") or "").lower()
        if not ev["attachment_parsed"]:
            m.parse_failed += 1
            ev["parse_reason"] = p.get("reason") or "NO_TEXT"
        else:
            m.parsed += 1
        if ev["module"] == "RESULTS_SURGE":
            f = parser.extract_financials(p.get("text") or "", doc)
            for kk in ("sales_current_paise", "sales_prior_paise",
                       "pat_current_paise", "pat_prior_paise",
                       "exceptional_current_paise", "exceptional_prior_paise"):
                ev[kk] = f.get(kk)
            ev["revenue_metric"] = f.get("revenue_metric")
            if any(f.get(z) is not None for z in
                   ("sales_current_paise", "pat_current_paise")):
                m.figures += 1
        events.append(ev)
        del queue[k]
        if pub in unaccounted:
            unaccounted.remove(pub)
        if pub is not None:
            processed.append(pub)

    state.checkpoints["pending_docs"] = queue
    state.checkpoints["bse_known_ids"] = sorted(known)[-8000:]
    fo = min(feeds) if feeds else None
    fn = max(feeds) if feeds else None
    m.feed_oldest = fo.isoformat() if fo else ""
    m.feed_newest = fn.isoformat() if fn else ""
    m.truncated = bool(unaccounted) or m.pending_retry > 0
    m.ok = True
    m.complete = not m.truncated
    advance_cursor(state, "bse", processed, unaccounted, m.truncated, now, fo, fn)
    out = m.to_dict(); out["events"] = events
    return out