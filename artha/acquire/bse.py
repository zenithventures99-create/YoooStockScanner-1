"""BSE acquisition adapter using curl_cffi."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Any, Dict
try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except ImportError:
    HAS_CFFI = False

def fetch_announcements(now: datetime, state: Any) -> Dict[str, Any]:
    if not HAS_CFFI: return {"events": [], "detail": "curl_cffi missing", "fetched": 0}
    sess = cffi_requests.Session(impersonate="chrome124")
    try:
        date_str = now.strftime("%Y%m%d")
        url = f"https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w?pageno=1&strCat=-1&strPrevDate={date_str}&strScrip=&strSearch=P&strToDate={date_str}&strType=C"
        headers = {"Referer": "https://www.bseindia.com/", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}
        resp = sess.get(url, timeout=15, headers=headers)
        if resp.status_code != 200: return {"events": [], "detail": f"HTTP {resp.status_code}", "fetched": 0}
        items = resp.json() if isinstance(resp.json(), list) else resp.json().get("Table", [])
        events = []
        for item in items:
            att_name = item.get("ATTACHMENTNAME") or item.get("attachmentname")
            att_url = f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{att_name}" if att_name else ""
            subj = (item.get("Subject") or "").lower()
            events.append({
                "module": "RESULTS_SURGE" if "financial" in subj or "result" in subj else "BIG_ORDERS",
                "issuer": item.get("CompanyName"), "source_url": att_url,
                "event_timestamp": item.get("DateTime"), "text": item.get("Subject", ""), "attachment_parsed": False,
            })
        return {"events": events, "detail": "ok", "fetched": len(events)}
    except Exception as e:
        return {"events": [], "detail": f"{type(e).__name__}: {str(e)[:100]}", "fetched": 0}