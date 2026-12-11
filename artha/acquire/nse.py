"""NSE acquisition. JSON primary + RSS supplement. Plain urllib, no impersonation.
Imports shared helpers from the package (__init__), NOT from a common module.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import parser
from . import (IST, Metrics, advance_cursor, classify, http_get, json_rows,
               norm_url, parse_dt, rss_items, scan_window)

_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_FIN_API = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly"
_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
_RES_RSS = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"
_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}
_BUDGET = 150


def _period(to_date: Any) -> Optional[Dict[str, Any]]:
    d = parse_dt(to_date)
    if d is None or d.month not in _Q:
        return None
    q, off = _Q[d.month]
    fy = d.year + off
    return {"fy_start": fy, "fy_end": fy + 1, "quarter": q}


def _basis(v: Any) -> Optional[str]:
    s = (v or "").strip().lower()
    if s == "consolidated":
        return "CONSOLIDATED"
    if s in ("non-consolidated", "standalone"):
        return "STANDALONE"
    return None


def _sector(bank: Any, reind: Any, indas: Any) -> Optional[bool]:
    b, r = (bank or "").strip().upper(), (reind or "").strip().upper()
    if b in ("Y", "F") or r == "F" or "NBFC" in (indas or "").upper():
        return True
    if b == "N" and r == "N":
        return False
    return None


def _symbol_map(state: Any, rows: List[dict]) -> Dict[str, str]:
    cache = state.checkpoints.setdefault("nse_symbol_map", {})
    for r in rows:
        n = (r.get("companyName") or "").strip().lower()
        s = (r.get("symbol") or "").strip()
        if n and s:
            cache[n] = s
    return cache


def _base_event(module, company, symbol, url, pub, now, eid, sector=None):
    return {
        "module": module, "issuer": company, "company_name": company,
        "nse_symbol": symbol, "bse_code": None, "sector": sector,
        "source_url": url, "exchange": "NSE", "exchange_ann_id": eid,
        "event_timestamp": pub.isoformat(), "announcement_dt": pub.isoformat(),
        "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
        "text": "", "attachment_parsed": False, "artefact_sha256": None,
        "issuer_in_artefact": False, "pat_definition": "PAT",
        "revenue_metric": None, "restated": False,
        "financial_data_source": "NSE official filing",
    }


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    t0 = time.time()
    m = Metrics(source="nse")
    start, end = scan_window(state, "nse", now)
    m.window_start, m.window_end = start.isoformat(), end.isoformat()
    processed: List[datetime] = []
    remaining: List[datetime] = []
    feed_times: List[datetime] = []
    queue = state.checkpoints.setdefault("pending_docs", {})
    known = state.checkpoints.setdefault("nse_known_ids", [])
    known_set = set(known)
    symmap = state.checkpoints.setdefault("nse_symbol_map", {})
    api_ok = True

    def enqueue(ev, pub):
        k = "nse:" + str(ev.get("exchange_ann_id") or ev["source_url"])
        if k in queue:
            return
        queue[k] = {"ev": ev, "attempts": 0, "src": "nse"}
        m.new += 1
        m.enqueued += 1
        if ev["module"] == "RESULTS_SURGE":
            m.pead += 1
        else:
            m.bo += 1
        remaining.append(pub)

    # RESULTS: JSON primary
    st, body, err = http_get(_FIN_API, timeout=35)
    fin_rows: List[dict] = []
    if body is not None:
        fin_rows, ok = json_rows(body)
        if not ok:
            api_ok = False
            m.notes.append("fin_json_parse_failed")
        else:
            m.paths.append("fin_json")
            symmap = _symbol_map(state, fin_rows)
    else:
        api_ok = False
        m.notes.append("fin_json:" + err)
    m.discovered += len(fin_rows)
    for r in fin_rows:
        pub = parse_dt(r.get("broadCastDate") or r.get("filingDate"))
        if pub is None:
            m.rej_bad_date += 1
            continue
        feed_times.append(pub)
        if pub < start or pub > end:
            m.rej_out_window += 1
            continue
        m.in_window += 1
        eid = "FIN:" + str(r.get("seqNumber") or "")
        if eid in known_set:
            m.duplicate += 1
            processed.append(pub)
            continue
        url = norm_url(r.get("xbrl"))
        if not url:
            m.rej_no_url += 1
            processed.append(pub)
            continue
        p, b = _period(r.get("toDate")), _basis(r.get("consolidated"))
        ev = _base_event("RESULTS_SURGE", r.get("companyName"),
                         (r.get("symbol") or "").strip() or None, url, pub, now,
                         eid, r.get("industry"))
        ev["accounting_basis"] = b
        ev["audited"] = r.get("audited")
        ev["is_financial_sector"] = _sector(r.get("bank"), r.get("reInd"), r.get("indAs"))
        if p and b:
            ev["period"] = dict(p, basis=b)
            ev["prior_period"] = {"fy_start": p["fy_start"] - 1, "fy_end": p["fy_start"],
                                  "quarter": p["quarter"], "basis": b}
        else:
            ev["period"] = None
            ev["prior_period"] = None
            ev["metadata_incomplete"] = True
        enqueue(ev, pub)
        known_set.add(eid)

    # RESULTS: RSS supplement
    st, body, err = http_get(_RES_RSS)
    if body is None:
        m.notes.append("res_rss:" + err)
        if not fin_rows:
            api_ok = False
    else:
        items, ok = rss_items(body)
        if not ok:
            m.notes.append("res_rss_parse_failed")
            if not fin_rows:
                api_ok = False
        else:
            m.paths.append("res_rss")
            m.discovered += len(items)
            for it in items:
                pub = parse_dt(it.get("pub"))
                if pub is None:
                    m.rej_bad_date += 1
                    continue
                feed_times.append(pub)
                if pub < start or pub > end:
                    m.rej_out_window += 1
                    continue
                m.in_window += 1
                url = norm_url(it.get("link"))
                if not url:
                    m.rej_no_url += 1
                    processed.append(pub)
                    continue
                eid = "RFIN:" + url.rsplit("/", 1)[-1]
                if eid in known_set:
                    m.duplicate += 1
                    processed.append(pub)
                    continue
                company = (it.get("title") or "").split("\n")[0].strip()
                ev = _base_event("RESULTS_SURGE", company, symmap.get(company.lower()),
                                 url, pub, now, eid)
                ev["period"] = None
                ev["prior_period"] = None
                ev["is_financial_sector"] = None
                ev["metadata_incomplete"] = True
                ev["figures_reason"] = "XBRL_SCHEMA_UNMAPPED"
                enqueue(ev, pub)
                known_set.add(eid)

    # ORDERS: JSON primary
    st, body, err = http_get(_ANN_API, timeout=30)
    ann_rows: List[dict] = []
    if body is not None:
        ann_rows, ok = json_rows(body)
        if ok:
            m.paths.append("ann_json")
        else:
            m.notes.append("ann_json_parse_failed")
    else:
        m.notes.append("ann_json:" + err)
    m.discovered += len(ann_rows)
    for r in ann_rows:
        pub = parse_dt(r.get("an_dt") or r.get("sort_date"))
        if pub is None:
            m.rej_bad_date += 1
            continue
        feed_times.append(pub)
        if pub < start or pub > end:
            m.rej_out_window += 1
            continue
        m.in_window += 1
        text = "{} {}".format(r.get("attchmntText") or "", r.get("desc") or "")
        if classify(text) != "BIG_ORDERS":
            m.rej_irrelevant += 1
            processed.append(pub)
            continue
        eid = "ANN:" + str(r.get("seq_id") or "")
        if eid in known_set:
            m.duplicate += 1
            processed.append(pub)
            continue
        url = norm_url(r.get("attchmntFile") or r.get("attFilePath"))
        if not url:
            m.rej_no_url += 1
            processed.append(pub)
            continue
        ev = _base_event("BIG_ORDERS", r.get("sm_name"),
                         (r.get("symbol") or "").strip() or None, url, pub, now,
                         eid, r.get("smIndustry"))
        ev["text"] = text
        enqueue(ev, pub)
        known_set.add(eid)

    # ORDERS: RSS supplement
    st, body, err = http_get(_ANN_RSS)
    if body is None:
        m.notes.append("ann_rss:" + err)
        if not ann_rows:
            api_ok = False
    else:
        items, ok = rss_items(body)
        if not ok:
            m.notes.append("ann_rss_parse_failed")
            if not ann_rows:
                api_ok = False
        else:
            m.paths.append("ann_rss")
            m.discovered += len(items)
            for it in items:
                pub = parse_dt(it.get("pub"))
                if pub is None:
                    m.rej_bad_date += 1
                    continue
                feed_times.append(pub)
                if pub < start or pub > end:
                    m.rej_out_window += 1
                    continue
                m.in_window += 1
                text = "{} {}".format(it.get("title") or "", it.get("desc") or "")
                if classify(text) != "BIG_ORDERS":
                    m.rej_irrelevant += 1
                    processed.append(pub)
                    continue
                url = norm_url(it.get("link"))
                if not url:
                    m.rej_no_url += 1
                    processed.append(pub)
                    continue
                eid = "RANN:" + url.rsplit("/", 1)[-1]
                if eid in known_set:
                    m.duplicate += 1
                    processed.append(pub)
                    continue
                company = (it.get("title") or "").split("\n")[0].strip()
                ev = _base_event("BIG_ORDERS", company, symmap.get(company.lower()),
                                 url, pub, now, eid)
                ev["text"] = text
                enqueue(ev, pub)
                known_set.add(eid)

    # Retrieval: drain queue within budget; leftovers persist
    events: List[dict] = []
    for k, item in list(queue.items()):
        if item.get("src") != "nse":
            continue
        if time.time() - t0 > _BUDGET:
            m.pending_retry += 1
            continue
        ev = item["ev"]
        pub = parse_dt(ev.get("event_timestamp"))
        st, doc, err = http_get(ev["source_url"], timeout=35)
        if doc is None or len(doc) < 512:
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["last_error"] = err or "EMPTY"
            m.retrieval_failed += 1
            if item["attempts"] >= 5:
                m.unresolved += 1
                ev["retrieval_status"] = "UNRESOLVED"
                events.append(ev)
                del queue[k]
                if pub in remaining:
                    remaining.remove(pub)
                if pub is not None:
                    processed.append(pub)
            continue
        m.retrieved += 1
        p = parser.extract_text(doc)
        ev["artefact_sha256"] = p.get("artefact_sha256")
        ev["text"] = (ev.get("text") or "") + "\n" + (p.get("text") or "")
        ev["attachment_parsed"] = bool(p.get("attachment_parsed"))
        ev["issuer_in_artefact"] = bool(ev["issuer"]) and str(ev["issuer"]).lower() in (p.get("text") or "").lower()
        if not ev["attachment_parsed"]:
            m.parse_failed += 1
            ev["parse_reason"] = p.get("reason") or "NO_TEXT"
        else:
            m.parsed += 1
        if ev["module"] == "RESULTS_SURGE" and ev["source_url"].lower().endswith(".pdf"):
            f = parser.extract_financials(p.get("text") or "", doc)
            for kk in ("sales_current_paise", "sales_prior_paise", "pat_current_paise",
                       "pat_prior_paise", "exceptional_current_paise", "exceptional_prior_paise"):
                ev[kk] = f.get(kk)
            ev["revenue_metric"] = f.get("revenue_metric")
            if f.get("basis") and ev.get("period"):
                ev["period"] = dict(ev["period"], basis=f["basis"])
            if any(f.get(x) is not None for x in ("sales_current_paise", "pat_current_paise")):
                m.figures += 1
        events.append(ev)
        del queue[k]
        if pub in remaining:
            remaining.remove(pub)
        if pub is not None:
            processed.append(pub)

    state.checkpoints["nse_known_ids"] = list(known_set)[-8000:]
    fo = min(feed_times) if feed_times else None
    fn = max(feed_times) if feed_times else None
    m.feed_oldest = fo.isoformat() if fo else ""
    m.feed_newest = fn.isoformat() if fn else ""
    m.truncated = bool(remaining)
    m.ok = api_ok or bool(m.paths)
    m.complete = m.ok and not m.truncated
    advance_cursor(state, "nse", processed, remaining, now, fo, fn)
    out = m.to_dict()
    out["events"] = events
    return out