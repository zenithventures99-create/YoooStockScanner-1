"""NSE adapter: Corp Ann (orders) + Fin Results (PEAD). curl_cffi + cursor."""
from __future__ import annotations
import random, time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from . import parser

try:
    from curl_cffi import requests as cffi
except ImportError:
    cffi = None

IST = timezone(timedelta(hours=5, minutes=30))
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
_ORDER_KW = ("order", "award", "contract", "bagged", "procurement", "supplied", "won")
_CAP_RESULTS, _CAP_ORDERS, _DEADLINE = 6, 6, 200


def _dt(v):
    if not v:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y"):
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


def _sess():
    s = cffi.Session(impersonate="chrome124")
    s.get("https://www.nseindia.com/", headers=_UA, timeout=15)
    time.sleep(random.uniform(1.0, 2.0))
    return s


def _full(u):
    return "" if not u else (u if str(u).startswith("http") else "https://www.nseindia.com" + str(u))


def fetch_announcements(now, state):
    if cffi is None:
        return {"events": [], "detail": "curl_cffi missing", "fetched": 0}
    since = _cursor(state, "nse", now)
    start = time.time()
    out = []
    try:
        s = _sess()
        r = s.get("https://www.nseindia.com/api/corporate-announcements?index=equities",
                  headers=_UA, timeout=20, impersonate="chrome124")
        rows = r.json() if r.status_code == 200 else []
        n = 0
        for it in rows if isinstance(rows, list) else []:
            if time.time() - start > _DEADLINE or n >= _CAP_ORDERS:
                break
            dt = _dt(it.get("an_dt"))
            if dt is None or dt < since:
                continue
            subj = str(it.get("desc") or it.get("subject") or "")
            if not any(k in subj.lower() for k in _ORDER_KW):
                continue
            url = _full(it.get("download") or it.get("attFilePath"))
            ev = {"module": "BIG_ORDERS", "issuer": it.get("company_name"),
                  "company_name": it.get("company_name"), "nse_symbol": it.get("symbol"),
                  "bse_code": None, "source_url": url,
                  "event_timestamp": dt.isoformat() if dt else None,
                  "text": subj, "attachment_parsed": False, "artefact_sha256": None,
                  "retrieved_at": now.isoformat(), "issuer_in_artefact": False}
            if url:
                try:
                    pr = s.get(url, headers=_UA, timeout=20, impersonate="chrome124")
                    if pr.status_code == 200:
                        p = parser.extract_text(pr.content)
                        ev["text"] = subj + "\n" + p["text"]
                        ev["artefact_sha256"] = p["artefact_sha256"]
                        ev["attachment_parsed"] = p["attachment_parsed"]
                        ev["issuer_in_artefact"] = bool(ev["issuer"]) and str(ev["issuer"]).lower() in p["text"].lower()
                except Exception:
                    pass
            out.append(ev); n += 1
        r2 = s.get("https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly",
                   headers=_UA, timeout=25, impersonate="chrome124")
        rows2 = r2.json() if r2.status_code == 200 else []
        m = 0
        for it in rows2 if isinstance(rows2, list) else []:
            if time.time() - start > _DEADLINE or m >= _CAP_RESULTS:
                break
            dt = _dt(it.get("published") or it.get("broadCastDate"))
            if dt is None or dt < since:
                continue
            url = _full(it.get("download"))
            period = parser.parse_period(str(it.get("period") or ""))
            ev = {"module": "RESULTS_SURGE", "issuer": it.get("companyName") or it.get("company_name"),
                  "company_name": it.get("companyName"), "nse_symbol": it.get("symbol"),
                  "bse_code": None, "source_url": url,
                  "event_timestamp": dt.isoformat() if dt else None,
                  "period": period, "prior_period": None, "pat_definition": "PAT",
                  "revenue_metric": None, "is_financial_sector": None, "restated": False,
                  "attachment_parsed": False, "artefact_sha256": None,
                  "retrieved_at": now.isoformat(), "issuer_in_artefact": False}
            if url:
                try:
                    pr = s.get(url, headers=_UA, timeout=20, impersonate="chrome124")
                    if pr.status_code == 200:
                        p = parser.extract_text(pr.content)
                        f = parser.extract_financials(p["text"], pr.content)
                        ev["text"] = p["text"]
                        ev["artefact_sha256"] = p["artefact_sha256"]
                        ev["attachment_parsed"] = p["attachment_parsed"]
                        ev["issuer_in_artefact"] = bool(ev["issuer"]) and str(ev["issuer"]).lower() in p["text"].lower()
                        ev["revenue_metric"] = f.get("revenue_metric")
                        _bank = str(it.get("bank") or "").strip().upper()
                        ev["is_financial_sector"] = True if _bank == "Y" else (False if _bank == "N" else None)
                        for k in ("sales_current_paise", "sales_prior_paise", "pat_current_paise",
                                  "pat_prior_paise", "exceptional_current_paise", "exceptional_prior_paise"):
                            ev[k] = f.get(k)
                        if period:
                            ev["period"] = dict(period, basis=f.get("basis"))
                            ev["prior_period"] = {"fy_start": period["fy_start"] - 1,
                                                  "fy_end": period["fy_start"],
                                                  "quarter": period["quarter"], "basis": f.get("basis")}
                except Exception:
                    pass
            out.append(ev); m += 1
        state.checkpoints.setdefault("acquire_cursor", {})["nse"] = now.isoformat()
        return {"events": out, "detail": "ok since {}".format(since.date()), "fetched": len(out)}
    except Exception as exc:
        return {"events": out, "detail": "{}: {}".format(type(exc).__name__, str(exc)[:120]), "fetched": len(out)}