"""BSE adapter: curl_cffi only (urllib=403). Handles 'No Record Found!' string response."""
from __future__ import annotations
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from . import parser

try:
    from curl_cffi import requests as cffi
except ImportError:
    cffi = None

IST = timezone(timedelta(hours=5, minutes=30))
_H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
      "Referer": "https://www.bseindia.com/", "Accept": "application/json"}
_CAP, _DEADLINE = 6, 120


def _dt(v):
    if not v:
        return None
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(str(v).strip(), fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _cursor(state, key, now):
    cp = state.checkpoints.setdefault("acquire_cursor", {})
    dt = None
    if cp.get(key):
        try:
            dt = datetime.fromisoformat(cp[key])
        except ValueError:
            dt = None
    if dt is None or dt > now:
        dt = now - timedelta(hours=24)
    return dt


def fetch_announcements(now, state):
    if cffi is None:
        return {"events": [], "detail": "curl_cffi missing", "fetched": 0}
    since = _cursor(state, "bse", now)
    start = time.time()
    out = []
    try:
        s = cffi.Session(impersonate="chrome124")
        d_to = now.strftime("%Y%m%d")
        d_prev = since.strftime("%Y%m%d")
        url = ("https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w?pageno=1&strCat=-1"
               "&strPrevDate={}&strScrip=&strSearch=P&strToDate={}&strType=C".format(d_prev, d_to))
        r = s.get(url, headers=_H, timeout=20, impersonate="chrome124")
        if r.status_code != 200:
            return {"events": [], "detail": "HTTP {}".format(r.status_code), "fetched": 0}
        
        # BSE returns "No Record Found!" as a plain string when empty
        try:
            data = r.json()
        except ValueError:
            data = None
        
        if isinstance(data, str):
            # "No Record Found!" or similar string response
            rows = []
        elif isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("Table", [])
        else:
            rows = []
        
        if isinstance(rows, dict):
            rows = [rows]
        
        n = 0
        for it in rows if isinstance(rows, list) else []:
            if time.time() - start > _DEADLINE or n >= _CAP:
                break
            dt = _dt(it.get("dt") or it.get("DateTime"))
            if dt is None or dt < since:
                continue
            subj = str(it.get("Subject") or it.get("subject") or "")
            if not subj:
                continue
            mod = "RESULTS_SURGE" if ("result" in subj.lower() or "financial" in subj.lower()) else "BIG_ORDERS"
            att = it.get("attachmentname") or it.get("ATTACHMENTNAME") or ""
            aurl = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/" + att if att else ""
            ev = {"module": mod, "issuer": it.get("companyname") or it.get("CompanyName"),
                  "company_name": it.get("companyname"), "nse_symbol": None,
                  "bse_code": str(it.get("Scrip_Code") or it.get("scripcode") or "") or None,
                  "source_url": aurl, "event_timestamp": dt.isoformat() if dt else None,
                  "text": subj, "attachment_parsed": False, "artefact_sha256": None,
                  "retrieved_at": now.isoformat(), "issuer_in_artefact": False}
            if aurl:
                try:
                    pr = s.get(aurl, headers=_H, timeout=20, impersonate="chrome124")
                    if pr.status_code == 200:
                        p = parser.extract_text(pr.content)
                        ev["text"] = subj + "\n" + p["text"]
                        ev["artefact_sha256"] = p["artefact_sha256"]
                        ev["attachment_parsed"] = p["attachment_parsed"]
                        ev["issuer_in_artefact"] = bool(ev["issuer"]) and str(ev["issuer"]).lower() in p["text"].lower()
                        if mod == "RESULTS_SURGE":
                            f = parser.extract_financials(p["text"], pr.content)
                            ev["period"] = None
                            ev["prior_period"] = None
                            ev["pat_definition"] = "PAT"
                            ev["revenue_metric"] = f.get("revenue_metric")
                            ev["is_financial_sector"] = f.get("is_financial_sector")
                            ev["restated"] = False
                            for k in ("sales_current_paise", "sales_prior_paise", "pat_current_paise",
                                      "pat_prior_paise", "exceptional_current_paise", "exceptional_prior_paise"):
                                ev[k] = f.get(k)
                except Exception:
                    pass
            out.append(ev); n += 1
        state.checkpoints.setdefault("acquire_cursor", {})["bse"] = now.isoformat()
        return {"events": out, "detail": "ok since {}".format(since.date()), "fetched": len(out)}
    except Exception as exc:
        return {"events": out, "detail": "{}: {}".format(type(exc).__name__, str(exc)[:120]), "fetched": len(out)}