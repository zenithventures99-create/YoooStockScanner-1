#!/usr/bin/env python3
"""Project Artha - Source Probe. Tests BSE/NSE endpoints from GitHub runner."""
from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

HAS_YF = False
try:
    import yfinance as yf
    HAS_YF = True
except ImportError:
    pass

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
TIMEOUT = 15
MAX_ATTEMPTS = 3


def get_runner_ip_info():
    try:
        req = urllib.request.Request("http://ip-api.com/json/?fields=city,regionName,country,isp,query", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return f"{data.get('city','?')}, {data.get('regionName','?')}, {data.get('country','?')} (ISP: {data.get('isp','?')}, IP: {data.get('query','?')})"
    except Exception:
        return "Unknown"


def parse_body_count(text, content_type):
    if not text:
        return "-"
    stripped = text.strip()
    if "json" in content_type or stripped.startswith(("{", "[")):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return str(len(data))
            if isinstance(data, dict):
                for k in ("data", "Table", "result", "items"):
                    if k in data and isinstance(data[k], list):
                        return str(len(data[k]))
                return str(len(data))
        except Exception:
            pass
    if "xml" in content_type or stripped.startswith("<"):
        try:
            root = ET.fromstring(text)
            return str(len(list(root.iter())))
        except Exception:
            pass
    return "-"


def preview_body(text, limit=160):
    if not text:
        return ""
    return text[:limit].replace("\n", " ").replace("\r", " ").replace("\t", " ")


def probe_once(url, headers):
    start = time.time()
    result = {"status": "-", "ctype": "-", "size": 0, "elapsed": 0.0, "preview": "", "rows": "-", "error": ""}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
            result["status"] = resp.status
            result["ctype"] = resp.headers.get("Content-Type", "")
            result["size"] = len(raw)
            text = raw.decode("utf-8", errors="replace")
            result["preview"] = preview_body(text)
            result["rows"] = parse_body_count(text, result["ctype"])
    except urllib.error.HTTPError as exc:
        result["status"] = exc.code
        result["ctype"] = exc.headers.get("Content-Type", "") if exc.headers else "-"
        try:
            result["preview"] = preview_body(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            pass
        result["error"] = f"HTTP {exc.code}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    result["elapsed"] = round(time.time() - start, 2)
    return result


def probe_endpoint(name, url, extra_headers, base_headers):
    headers = {**base_headers, **extra_headers}
    rows = []
    statuses = []
    sizes = []
    times = []
    last_result = {}
    for attempt in range(MAX_ATTEMPTS):
        r = probe_once(url, headers)
        statuses.append(str(r["status"]))
        sizes.append(r["size"])
        times.append(r["elapsed"])
        if r["status"] not in ("-", 0, "0", None):
            last_result = r
        if attempt < MAX_ATTEMPTS - 1:
            time.sleep(random.uniform(2.0, 6.0))
    rows.append({
        "endpoint": name, "client": "urllib", "statuses": ",".join(statuses),
        "last_size": last_result.get("size", 0), "total_time": round(sum(times), 1),
        "rows": last_result.get("rows", "-"), "preview": last_result.get("preview", ""),
        "error": last_result.get("error", ""),
    })
    return rows


def build_candidates():
    ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    date_str = ist_now.strftime("%Y%m%d")
    return [
        ("NSE Home", "https://www.nseindia.com/", {"Accept": "text/html"}),
        ("NSE Corp Ann", "https://www.nseindia.com/api/corporate-announcements?index=equities", {"Accept": "application/json"}),
        ("NSE Fin Results", "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly", {"Accept": "application/json"}),
        ("NSE RSS Ann", "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml", {"Accept": "application/xml"}),
        ("NSE RSS Fin", "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml", {"Accept": "application/xml"}),
        ("BSE Ann XML", "https://www.bseindia.com/data/xml/announcements.xml", {"Accept": "application/xml"}),
        ("BSE Ann API", f"https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w?pageno=1&strCat=-1&strPrevDate={date_str}&strScrip=&strSearch=P&strToDate={date_str}&strType=C", {"Referer": "https://www.bseindia.com/", "Accept": "application/json"}),
    ]


def probe_yfinance():
    if not HAS_YF:
        return [{"endpoint": "yfinance", "client": "yf", "statuses": "-", "last_size": 0, "total_time": 0, "rows": "-", "preview": "", "error": "yfinance not installed"}]
    rows = []
    for symbol in ("RELIANCE.NS", "SUZLON.NS"):
        start = time.time()
        try:
            t = yf.Ticker(symbol)
            info = t.info
            mcap = info.get("marketCap", "N/A")
            prev = info.get("previousClose", "N/A")
            elapsed = round(time.time() - start, 2)
            rows.append({"endpoint": f"yfinance:{symbol}", "client": "yf", "statuses": "200", "last_size": len(json.dumps(info, default=str)), "total_time": elapsed, "rows": "-", "preview": f"mcap={mcap} prev_close={prev}", "error": ""})
        except Exception as exc:
            elapsed = round(time.time() - start, 2)
            rows.append({"endpoint": f"yfinance:{symbol}", "client": "yf", "statuses": "ERR", "last_size": 0, "total_time": elapsed, "rows": "-", "preview": "", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
    return rows


def main():
    print("=" * 120)
    print("PROJECT ARTHA - SOURCE PROBE")
    print("=" * 120)
    print(f"Runner IP / Region : {get_runner_ip_info()}")
    print(f"Time (UTC)         : {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    print(f"yfinance installed : {HAS_YF}")
    print()

    base_headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    candidates = build_candidates()
    all_rows = []

    for name, url, extra in candidates:
        print(f"[probe] {name}")
        rows = probe_endpoint(name, url, extra, base_headers)
        all_rows.extend(rows)
        time.sleep(random.uniform(1.0, 3.0))

    print("[probe] yfinance")
    all_rows.extend(probe_yfinance())

    print()
    print("=" * 120)
    header = f"{'Endpoint':<20} | {'Client':<6} | {'Statuses':<18} | {'Bytes':<8} | {'Secs':<6} | {'Rows':<6} | Preview / Error"
    print(header)
    print("-" * 120)
    for r in all_rows:
        display = r["preview"] if not r["error"] else r["error"]
        print(f"{r['endpoint']:<20} | {r['client']:<6} | {r['statuses']:<18} | {r['last_size']:<8} | {r['total_time']:<6} | {r['rows']:<6} | {display[:70]}")
    print("=" * 120)
    print()
    print("Probe complete. Paste this output back to the engineer.")


if __name__ == "__main__":
    main()
