"""NSE acquisition. JSON primary, RSS supplement. Plain urllib, no impersonation.
Uncapped discovery; budgeted retrieval with a persistent queue.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import parser, xbrl
from .common import (Metrics, advance_cursor, classify, doc_key, http_get,
                     json_rows, norm_url, parse_dt, rss_items, scan_window,
                     warmup_nse_cookies)

_ANN_API = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_FIN_API = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly"
_ANN_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
_RES_RSS = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"
_Q = {6: (1, 0), 9: (2, 0), 12: (3, 0), 3: (4, -1)}
_BUDGET = 150


def _period(td: Any) -> Optional[Dict[str, Any]]:
    d = parse_dt(td)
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


def _symmap(state: Any, rows: List[dict]) -> Dict[str, str]:
    c = state.checkpoints.setdefault("nse_symbol_map", {})
    for r in rows:
        n = (r.get("companyName") or "").strip().lower()
        s = (r.get("symbol") or "").strip()
        if n and s:
            c[n] = s
    return c


def _base(module, company, symbol, url, pub, now, eid, sector=None):
    return {"module": module, "issuer": company, "company_name": company,
            "nse_symbol": symbol, "bse_code": None, "sector": sector,
            "source_url": url, "exchange": "NSE", "exchange_ann_id": eid,
            "event_timestamp": pub.isoformat(), "announcement_dt": pub.isoformat(),
            "retrieved_at": now.isoformat(), "retrieved_dt": now.isoformat(),
            "text": "", "attachment_parsed": False, "artefact_sha256": None,
            "issuer_in_artefact": False, "pat_definition": "PAT",
            "revenue_metric": None, "restated": False,
            "financial_data_source": "NSE official filing"}


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    t0 = time.time()
    m = Metrics(source="nse")
    start, end = scan_window(state, "nse", now)
    m.window_start, m.window_end = start.isoformat(), end.isoformat()
    processed: List[datetime] = []
    unaccounted: List[datetime] = []
    feeds: List[datetime] = []
    
    # Top Edit 2: Change pending_documents [] to pending_docs {}
    queue = state.checkpoints.setdefault("pending_docs", {})
    known = set(state.checkpoints.setdefault("nse_known_ids", []))
    symmap = state.checkpoints.setdefault("nse_symbol_map", {})
    api_ok = True

    # NSE /api/ endpoints reject cloud runner IPs unless the session has first
    # visited the site and replayed the cookies it sets. Warm the shared jar
    # before any API call; RSS hosts need no cookies and keep the default.
    warm_code, _, warm_err = warmup_nse_cookies()
    if warm_code != 200:
        m.notes.append("cookie_warmup:{}".format(warm_err or warm_code))

    def enqueue(ev, pub):
        k = "nse:" + str(ev.get("exchange_ann_id") or doc_key(ev["source_url"]))
        if k in queue:
            return
        # This is the exact line you pointed out from the image
        queue[k] = {"ev": ev, "attempts": 0, "src": "nse"}
        known.add(ev["exchange_ann_id"])
        m.new += 1
        m.enqueued += 1
        if ev["module"] == "RESULTS_SURGE":
            m.pead += 1
        else:
            m.bo += 1
        unaccounted.append(pub)

    # RESULTS: JSON primary
    st, body, err = http_get(_FIN_API, timeout=35, use_cookies=True)
    fin_rows: List[dict] = []
    if body is None:
        api_ok = False
        m.notes.append("fin_json:" + err)
    else:
        fin_rows, ok = json_rows(body)
        if not ok:
            api_ok = False
            m.notes.append("fin_json_parse_failed")
        else:
            m.paths.append("fin_json")
            symmap = _symmap(state, fin_rows)
    m.discovered += len(fin_rows)
    for r in fin_rows:
        pub = parse_dt(r.get("broadCastDate") or r.get("filingDate"))
        if pub is None:
            m.rej_bad_date += 1
            continue
        feeds.append(pub)
        if pub < start or pub > end:
            m.rej_out_window += 1
            continue
        m.in_window += 1
        eid = "FIN:" + str(r.get("seqNumber") or "")
        if eid in known:
            m.duplicate += 1
            processed.append(pub)
            continue
        url = norm_url(r.get("xbrl"))
        if not url:
            m.rej_no_url += 1
            processed.append(pub)
            continue
        p, b = _period(r.get("toDate")), _basis(r.get("consolidated"))
        ev = _base("RESULTS_SURGE", r.get("companyName"),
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
                feeds.append(pub)
                if pub < start or pub > end:
                    m.rej_out_window += 1
                    continue
                m.in_window += 1
                url = norm_url(it.get("link"))
                if not url:
                    m.rej_no_url += 1
                    processed.append(pub)
                    continue
                eid = "RFIN:" + doc_key(url)
                if eid in known:
                    m.duplicate += 1
                    processed.append(pub)
                    continue
                company = (it.get("title") or "").split("\n")[0].strip()
                ev = _base("RESULTS_SURGE", company, symmap.get(company.lower()),
                           url, pub, now, eid)
                ev["period"] = None
                ev["prior_period"] = None
                ev["is_financial_sector"] = None
                ev["metadata_incomplete"] = True
                enqueue(ev, pub)

    # ORDERS: JSON primary
    st, body, err = http_get(_ANN_API, timeout=30, use_cookies=True)
    ann_rows: List[dict] = []
    if body is None:
        m.notes.append("ann_json:" + err)
        if not fin_rows:
            api_ok = False
    else:
        ann_rows, ok = json_rows(body)
        if ok:
            m.paths.append("ann_json")
        else:
            m.notes.append("ann_json_parse_failed")
    m.discovered += len(ann_rows)
    for r in ann_rows:
        pub = parse_dt(r.get("an_dt") or r.get("sort_date"))
        if pub is None:
            m.rej_bad_date += 1
            continue
        feeds.append(pub)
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
        if eid in known:
            m.duplicate += 1
            processed.append(pub)
            continue
        url = norm_url(r.get("attchmntFile") or r.get("attFilePath"))
        if not url:
            m.rej_no_url += 1
            processed.append(pub)
            continue
        ev = _base("BIG_ORDERS", r.get("sm_name"),
                   (r.get("symbol") or "").strip() or None, url, pub, now,
                   eid, r.get("smIndustry"))
        ev["text"] = text
        enqueue(ev, pub)

    # ORDERS: RSS supplement
    st, body, err = http_get(_ANN_RSS)
    if body is None:
        m.notes.append("ann_rss:" + err)
    else:
        items, ok = rss_items(body)
        if not ok:
            m.notes.append("ann_rss_parse_failed")
        else:
            m.paths.append("ann_rss")
            m.discovered += len(items)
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
                eid = "RANN:" + doc_key(url)
                if eid in known:
                    m.duplicate += 1
                    processed.append(pub)
                    continue
                company = (it.get("title") or "").split("\n")[0].strip()
                ev = _base("BIG_ORDERS", company, symmap.get(company.lower()),
                           url, pub, now, eid)
                ev["text"] = text
                enqueue(ev, pub)

    # ---- Archive index: (symbol|basis|fy|Qn) -> xbrl url, from the JSON feed ----
    archive = state.checkpoints.setdefault("pead_archive", {})
    annual_archive = state.checkpoints.setdefault("annual_archive", {})
    for r in fin_rows:
        ap = _period(r.get("toDate"))
        ab = _basis(r.get("consolidated"))
        asym = (r.get("symbol") or "").strip().upper()
        aurl = norm_url(r.get("xbrl"))
        if ap and ab and asym and aurl:
            archive["{}|{}|{}|Q{}".format(asym, ab, ap["fy_start"], ap["quarter"])] = aurl
        # annual archive candidates for OD-7 denominator resolution
        ptxt = str(r.get("period") or r.get("period_ended") or "").lower()
        to_date = str(r.get("toDate") or "")
        if asym and aurl and ("annual" in ptxt or str(r.get("quarter") or "").lower() in ("", "null", "none")):
            # best-effort: keep rows that look annual
            rows = annual_archive.setdefault(asym, [])
            if isinstance(rows, list) and not any(x.get("url")==aurl for x in rows if isinstance(x, dict)):
                rows.append({"url": aurl, "toDate": to_date, "audited": r.get("audited"), "consolidated": r.get("consolidated")})
                annual_archive[asym] = rows[-10:]
    if len(archive) > 1200:
        for k in list(archive)[:len(archive) - 1200]:
            archive.pop(k, None)

    figs = state.checkpoints.setdefault("pead_figures", {})
    backfill = state.checkpoints.setdefault("backfill_queue", {})

    def _load_prior(symbol, basis, period):
        if not symbol or not basis or not period:
            return None
        key = "{}|{}|{}|Q{}".format(symbol.upper(), basis,
                                    period["fy_start"] - 1, period["quarter"])
        if key in figs:
            return figs[key]
        url = archive.get(key)
        if not url:
            # C5: enqueue backfill (bounded)
            if len(backfill) < 200:
                backfill.setdefault(key, {"symbol": symbol.upper(), "basis": basis,
                                          "fy_start": period["fy_start"] - 1,
                                          "quarter": period["quarter"], "attempts": 0})
            return None
        if time.time() - t0 > _BUDGET:
            return None
        st2, raw2, err2 = http_get(url, timeout=35)
        if raw2 is None or len(raw2) < 512:
            return None
        px = xbrl.extract(raw2)
        if not px.get("ok"):
            return None
        rec = {"sales": px.get("sales_current_paise"), "pat": px.get("pat_current_paise"),
               "exc": px.get("exceptional_current_paise"), "url": url, "parsed": True}
        figs[key] = rec
        return rec

    # C5: drain small backfill budget
    drained = 0
    for bk, item in list(backfill.items()):
        if drained >= 3 or time.time() - t0 > _BUDGET:
            break
        if not isinstance(item, dict):
            backfill.pop(bk, None); continue
        if int(item.get("attempts", 0)) >= 5:
            continue
        item["attempts"] = int(item.get("attempts", 0)) + 1
        sym = item.get("symbol"); basis = item.get("basis"); fy = item.get("fy_start"); q = item.get("quarter")
        url = archive.get(bk)
        if not url:
            # try quarterly JSON lookup
            stq, bodyq, _ = http_get(_FIN_API, timeout=30, use_cookies=True)
            if bodyq:
                rowsq, okq = json_rows(bodyq)
                if okq:
                    for rr in rowsq:
                        rs = (rr.get("symbol") or "").strip().upper()
                        rb = _basis(rr.get("consolidated"))
                        rp = _period(rr.get("toDate"))
                        if rs == sym and rb == basis and rp and rp["fy_start"] == fy and rp["quarter"] == q:
                            url = norm_url(rr.get("xbrl"))
                            if url:
                                archive[bk] = url
                            break
        if not url:
            continue
        st2, raw2, err2 = http_get(url, timeout=35)
        drained += 1
        if raw2 is None or len(raw2) < 512:
            continue
        px = xbrl.extract(raw2)
        if not px.get("ok"):
            continue
        figs[bk] = {"sales": px.get("sales_current_paise"), "pat": px.get("pat_current_paise"),
                    "exc": px.get("exceptional_current_paise"), "url": url, "parsed": True}
        backfill.pop(bk, None)

    # ---- Retrieval ----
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
                if pub in unaccounted:
                    unaccounted.remove(pub)
                if pub is not None:
                    processed.append(pub)
            continue
        m.retrieved += 1

        if ev["module"] == "RESULTS_SURGE" and ev["source_url"].lower().endswith(".xml"):
            import hashlib
            ev["artefact_sha256"] = hashlib.sha256(doc).hexdigest()
            x = xbrl.extract(doc)
            ev["attachment_parsed"] = bool(x.get("ok") or x.get("sales_current_paise") is not None or x.get("pat_current_paise") is not None)
            ev["figures_reason"] = x.get("reason") or ""
            ev["level_of_rounding"] = x.get("level_of_rounding")
            ev["period_type"] = x.get("period_type")
            if x.get("symbol"):
                ev["nse_symbol"] = x["symbol"]
            if x.get("scrip_code") and x["scrip_code"] != "000000":
                ev["bse_code"] = x["scrip_code"]
            if x.get("company_name"):
                ev["company_name"] = x["company_name"]
            # populate current figures from XBRL
            for kk in ("sales_current_paise", "sales_prior_paise",
                       "pat_current_paise", "pat_prior_paise",
                       "exceptional_current_paise", "exceptional_prior_paise"):
                if x.get(kk) is not None:
                    ev[kk] = x.get(kk)
            if x.get("period"):
                ev["period"] = x.get("period")
                p = x.get("period")
                if p and ev.get("accounting_basis"):
                    ev["period"] = dict(p, basis=ev.get("accounting_basis"))
                    ev["prior_period"] = {"fy_start": p["fy_start"] - 1, "fy_end": p["fy_start"],
                                          "quarter": p["quarter"], "basis": ev.get("accounting_basis")}
            if x.get("basis"):
                ev["accounting_basis"] = x.get("basis")
            if x.get("revenue_metric"):
                ev["revenue_metric"] = x.get("revenue_metric")
            # YoY resolution (C5): try to fill prior-year from archive/figures
            sym = (ev.get("nse_symbol") or "").upper()
            basis = ev.get("accounting_basis") or ev.get("basis")
            period = ev.get("period")
            if sym and basis and period:
                prior = _load_prior(sym, basis, period)
                if prior and prior.get("parsed"):
                    if ev.get("sales_prior_paise") is None and prior.get("sales") is not None:
                        ev["sales_prior_paise"] = prior.get("sales")
                    if ev.get("pat_prior_paise") is None and prior.get("pat") is not None:
                        ev["pat_prior_paise"] = prior.get("pat")
                    # exceptional prior: only default to 0 when prior parsed and had no exceptional fact
                    if ev.get("exceptional_prior_paise") is None:
                        ev["exceptional_prior_paise"] = prior.get("exc") if prior.get("exc") is not None else 0
                    ev["yoy_resolved"] = True
                else:
                    ev["yoy_resolved"] = False
                    ev.setdefault("figures_reason", "PRIOR_YEAR_FILING_UNAVAILABLE")
                    # do not guess exceptional_prior_paise; leave None
                    # increment unresolved-like signal via notes
                    m.unresolved += 1
            else:
                ev["yoy_resolved"] = False
            if any(ev.get(z) is not None for z in ("sales_current_paise","pat_current_paise")):
                m.figures += 1
                ev["issuer"] = x["company_name"]
            if x.get("audited"):
                ev["audited"] = x["audited"]
            if x["ok"]:
                m.parsed += 1
            else:
                m.parse_failed += 1
            b = x.get("basis") or ev.get("accounting_basis")
            if x.get("period"):
                ev["period"] = dict(x["period"], basis=b)
                ev["accounting_basis"] = b
                ev["prior_period"] = {"fy_start": x["period"]["fy_start"] - 1,
                                      "fy_end": x["period"]["fy_start"],
                                      "quarter": x["period"]["quarter"], "basis": b}
            for kk in ("sales_current_paise", "pat_current_paise",
                       "exceptional_current_paise"):
                if x.get(kk) is not None:
                    ev[kk] = x[kk]
            if x.get("revenue_metric"):
                ev["revenue_metric"] = x["revenue_metric"]
            if x.get("pat_owners_current_paise") is not None:
                ev["pat_owners_current_paise"] = x["pat_owners_current_paise"]
            if x["ok"]:
                m.figures += 1
                cur_key = "{}|{}|{}|Q{}".format(
                    (ev.get("nse_symbol") or "").upper(), b or "UNKNOWN",
                    ev["period"]["fy_start"], ev["period"]["quarter"]) if ev.get("period") else None
                if cur_key:
                    figs[cur_key] = {"sales": ev.get("sales_current_paise"),
                                     "pat": ev.get("pat_current_paise"),
                                     "exc": ev.get("exceptional_current_paise"),
                                     "url": ev["source_url"]}
                pr = _load_prior(ev.get("nse_symbol"), b, ev.get("period"))
                if pr:
                    ev["sales_prior_paise"] = pr["sales"]
                    ev["pat_prior_paise"] = pr["pat"]
                    ev["exceptional_prior_paise"] = pr["exc"]
                    ev["prior_source_url"] = pr["url"]
                    ev["yoy_resolved"] = True
                else:
                    ev["yoy_resolved"] = False
                    ev["figures_reason"] = "PRIOR_YEAR_FILING_UNAVAILABLE"
        else:
            p = parser.extract_text(doc)
            ev["artefact_sha256"] = p.get("artefact_sha256")
            ev["text"] = (ev.get("text") or "") + "\n" + (p.get("text") or "")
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
                if f.get("basis") and ev.get("period"):
                    ev["period"] = dict(ev["period"], basis=f["basis"])
                if any(f.get(z) is not None for z in
                       ("sales_current_paise", "pat_current_paise")):
                    m.figures += 1

        events.append(ev)
        del queue[k]
        if pub in unaccounted:
            unaccounted.remove(pub)
        if pub is not None:
            processed.append(pub)

    if len(figs) > 6000:
        for kk in list(figs)[:len(figs) - 6000]:
            figs.pop(kk, None)
            
    state.checkpoints["pending_docs"] = queue
    state.checkpoints["nse_known_ids"] = sorted(known)[-8000:]
    fo = min(feeds) if feeds else None
    fn = max(feeds) if feeds else None
    m.feed_oldest = fo.isoformat() if fo else ""
    m.feed_newest = fn.isoformat() if fn else ""
    m.truncated = bool(unaccounted) or m.pending_retry > 0
    m.ok = api_ok or bool(m.paths)
    m.complete = m.ok and not m.truncated
    advance_cursor(state, "nse", processed, unaccounted, m.truncated, now, fo, fn)
    out = m.to_dict()
    out["events"] = events
    return out