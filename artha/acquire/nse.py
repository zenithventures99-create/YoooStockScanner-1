"""NSE adapter. Corp Ann (orders) + Fin Results (PEAD). curl_cffi."""
from __future__ import annotations
import random, time
from datetime import datetime, timezone
from typing import Any, Dict, List
from . import parser

try:
    from curl_cffi import requests as cffi
except ImportError:
    cffi = None

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
_ORDER_KW = ("order", "award", "contract", "bagged", "procurement", "supplied", "won")
_CAP_RESULTS, _CAP_ORDERS, _DEADLINE = 6, 6, 200


def _sess():
    s = cffi.Session(impersonate="chrome124")
    s.get("https://www.nseindia.com/", headers=_UA, timeout=15)
    time.sleep(random.uniform(1.0, 2.0))
    return s


def _full(url: Any) -> str:
    if not url:
        return ""
    return url if url.startswith("http") else "https://www.nseindia.com" + url


def _ts(v: Any) -> str:
    if not v:
        return ""
    try:
        return datetime.strptime(str(v), "%d-%b-%Y %H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return str(v)


def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    if cffi is None:
        return {"events": [], "detail": "curl_cffi missing", "fetched": 0}
    start = time.time()
    out: List[dict] = []
    try:
        s = _sess()
        # ---- orders from corporate announcements ----
        r = s.get("https://www.nseindia.com/api/corporate-announcements?index=equities",
                  headers=_UA, timeout=20, impersonate="chrome124")
        rows = r.json() if r.status_code == 200 else []
        n_ord = 0
        for it in rows if isinstance(rows, list) else []:
            if time.time() - start > _DEADLINE or n_ord >= _CAP_ORDERS:
                break
            subj = str(it.get("desc") or it.get("subject") or "")
            if not any(k in subj.lower() for k in _ORDER_KW):
                continue
            url = _full(it.get("download") or it.get("attFilePath"))
            ev = {"module": "BIG_ORDERS", "issuer": it.get("company_name"),
                  "company_name": it.get("company_name"), "nse_symbol": it.get("symbol"),
                  "bse_code": None, "source_url": url, "event_timestamp": _ts(it.get("an_dt")),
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
            out.append(ev); n_ord += 1
        # ---- results from financial results feed ----
        r2 = s.get("https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly",
                   headers=_UA, timeout=25, impersonate="chrome124")
        rows2 = r2.json() if r2.status_code == 200 else []
        n_res = 0
        for it in rows2 if isinstance(rows2, list) else []:
            if time.time() - start > _DEADLINE or n_res >= _CAP_RESULTS:
                break
            url = _full(it.get("download"))
            period = parser.parse_period(str(it.get("period") or ""))
            ev = {"module": "RESULTS_SURGE", "issuer": it.get("companyName") or it.get("company_name"),
                  "company_name": it.get("companyName"), "nse_symbol": it.get("symbol"),
                  "bse_code": None, "source_url": url, "event_timestamp": _ts(it.get("published")),
                  "period": period, "prior_period": None, "pat_definition": "PAT",
                  "revenue_metric": None, "is_financial_sector": None, "restated": False,
                  "attachment_parsed": False, "artefact_sha256": None,
                  "retrieved_at": now.isoformat(), "issuer_in_artefact": False}
            if url:
                try:
                    pr = s.get(url, headers=_UA, timeout=20, impersonate="chrome124")
                    if pr.status_code == 200:
                        p = parser.extract_text(pr.content)
                        fin = parser.extract_financials(p["text"])
                        ev["text"] = p["text"]
                        ev["artefact_sha256"] = p["artefact_sha256"]
                        ev["attachment_parsed"] = p["attachment_parsed"]
                        ev["issuer_in_artefact"] = bool(ev["issuer"]) and str(ev["issuer"]).lower() in p["text"].lower()
                        _bank = str(it.get("bank") or "").strip().upper()
                        ev["is_financial_sector"] = True if _bank == "Y" else (False if _bank == "N" else None)
                        ev["revenue_metric"] = fin.get("revenue_metric")
                        ev["exceptional_current_paise"] = fin.get("exceptional_current_paise")
                        ev["exceptional_prior_paise"] = fin.get("exceptional_prior_paise")
                        if period:
                            q = period["quarter"]
                            ev["period"] = {**period, "basis": fin.get("basis")}
                            ev["prior_period"] = {"fy_start": period["fy_start"] - 1,
                                                  "fy_end": period["fy_start"], "quarter": q,
                                                  "basis": fin.get("basis")}
                        for k in ("sales_current_paise", "sales_prior_paise",
                                  "pat_current_paise", "pat_prior_paise"):
                            ev[k] = fin.get(k)
                except Exception:
                    pass
            out.append(ev); n_res += 1
        return {"events": out, "detail": "ok", "fetched": len(out)}
    except Exception as exc:
        return {"events": out, "detail": "{}: {}".format(type(exc).__name__, str(exc)[:120]),
                "fetched": len(out)}