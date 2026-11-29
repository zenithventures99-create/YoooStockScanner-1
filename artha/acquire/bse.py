"""NSE acquisition adapter using curl_cffi for WAF evasion."""
from __future__ import annotations
import time, random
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
        sess.get("https://www.nseindia.com/", timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        time.sleep(random.uniform(1.0, 2.5))
        resp = sess.get("https://www.nseindia.com/api/corporate-announcements?index=equities", timeout=15, headers={"Accept": "application/json"})
        if resp.status_code != 200: return {"events": [], "detail": f"HTTP {resp.status_code}", "fetched": 0}
        items = resp.json() if isinstance(resp.json(), list) else resp.json().get("data", [])
        events = []
        for item in items:
            subj = (item.get("subject") or "").lower()
            events.append({
                "module": "RESULTS_SURGE" if "financial" in subj or "result" in subj else "BIG_ORDERS",
                "issuer": item.get("company_name"), "source_url": item.get("attachment"),
                "event_timestamp": item.get("sm_date"), "text": item.get("subject", ""), "attachment_parsed": False,
            })
        return {"events": events, "detail": "ok", "fetched": len(events)}
    except Exception as e:
        return {"events": [], "detail": f"{type(e).__name__}: {str(e)[:100]}", "fetched": 0}