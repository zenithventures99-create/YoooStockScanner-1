#!/usr/bin/env python3
"""
Project Artha — Source Probe
Tests every candidate BSE/NSE endpoint from a GitHub-hosted runner.
Outputs one table row per (endpoint, client) combination.
Never prints secrets. Never stores credentials.
"""
from __future__ import annotations

import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Optional dependencies
# ---------------------------------------------------------------------------
HAS_CFFI = False
try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except ImportError:
    pass

HAS_YF = False
try:
    import yfinance as yf
    HAS_YF = True
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
TIMEOUT = 15
MAX_ATTEMPTS = 3
MIN_PAUSE = 2.0
MAX_PAUSE = 6.0

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def get_runner_ip_info() -> str:
    """Best-effort public IP region. Never secrets."""
    services = [
        "http://ip-api.com/json/?fields=city,regionName,country,isp,query",
        "https://ipinfo.io/json",
    ]
    for url in services:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if "ip-api.com" in url:
                return (
                    f"{data.get('city','?')}, "
                    f"{data.get('regionName','?')}, "
                    f"{data.get('country','?')} "
                    f"(ISP: {data.get('isp','?')}, IP: {data.get('query','?')})"
                )
            return (
                f"{data.get('city','?')}, "
                f"{data.get('region','?')}, "
                f"{data.get('country','?')} "
                f"(ISP: {data.get('org','?')}, IP: {data.get('ip','?')})"
            )
        except Exception:
            continue
    return "Unknown (all IP services unreachable)"


def parse_body_count(text: str, content_type: str) -> str:
    """Return row count if body is JSON or XML, else '-'."""
    if not text:
        return "-"
    stripped = text.strip()
    if "json" in content_type or stripped.startswith(("{", "[")):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return str(len(data))
            if isinstance(data, dict):
                for key in ("data", "Table", "result", "items", "Announcements"):
                    if key in data and isinstance(data[key], list):
                        return str(len(data[key]))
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


def preview_body(text: str, limit: int = 160) -> str:
    """First N characters with newlines collapsed."""
    if not text:
        return ""
    return text[:limit].replace("\n", " ").replace("\r", " ").replace("\t", " ")


# ---------------------------------------------------------------------------
# Probe logic
# ---------------------------------------------------------------------------
def probe_once(
    url: str,
    headers: Dict[str, str],
    client: str,
    session: Any = None,
) -> Dict[str, Any]:
    """One attempt. Returns dict with status, ctype, size, elapsed, preview, rows, error."""
    start = time.time()
    result: Dict[str, Any] = {
        "status": "-",
        "ctype": "-",
        "size": 0,
        "elapsed": 0.0,
        "preview": "",
        "rows": "-",
        "error": "",
    }
    try:
        if client == "cffi":
            if not HAS_CFFI:
                result["error"] = "curl_cffi not installed"
                result["elapsed"] = time.time() - start
                return result
            if session is not None:
                resp = session.get(url, headers=headers, timeout=TIMEOUT, impersonate="chrome124")
            else:
                resp = cffi_requests.get(url, headers=headers, timeout=TIMEOUT, impersonate="chrome124")
            result["status"] = resp.status_code
            result["ctype"] = resp.headers.get("content-type", "")
            result["size"] = len(resp.content)
            result["preview"] = preview_body(resp.text)
            result["rows"] = parse_body_count(resp.text, result["ctype"])
        else:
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
            err_body = exc.read().decode("utf-8", errors="replace")
            result["preview"] = preview_body(err_body)
        except Exception:
            pass
        result["error"] = f"HTTP {exc.code}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
    result["elapsed"] = round(time.time() - start, 2)
    return result


def probe_endpoint(
    name: str,
    url: str,
    extra_headers: Dict[str, str],
    base_headers: Dict[str, str],
    session: Any,
) -> List[Dict[str, Any]]:
    """3 attempts per client. Returns list of result dicts."""
    headers = {**base_headers, **extra_headers}
    rows: List[Dict[str, Any]] = []
    for client in ("cffi", "urllib"):
        statuses: List[str] = []
        sizes: List[int] = []
        times: List[float] = []
        last_result: Dict[str, Any] = {}
        for attempt in range(MAX_ATTEMPTS):
            r = probe_once(url, headers, client, session=session if client == "cffi" else None)
            statuses.append(str(r["status"]))
            sizes.append(r["size"])
            times.append(r["elapsed"])
            if r["status"] not in ("-", 0, "0", None):
                last_result = r
            # Random pause between attempts (not after last)
            if attempt < MAX_ATTEMPTS - 1:
                time.sleep(random.uniform(MIN_PAUSE, MAX_PAUSE))
        rows.append({
            "endpoint": name,
            "client": client,
            "statuses": ",".join(statuses),
            "last_size": last_result.get("size", 0),
            "total_time": round(sum(times), 1),
            "rows": last_result.get("rows", "-"),
            "preview": last_result.get("preview", ""),
            "error": last_result.get("error", ""),
        })
    return rows


# ---------------------------------------------------------------------------
# Candidate endpoints
# ---------------------------------------------------------------------------
def build_candidates() -> List[Tuple[str, str, Dict[str, str]]]:
    """(name, url, extra_headers). Dates are today IST."""
    ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    date_str = ist_now.strftime("%Y%m%d")
    return [
        (
            "NSE Home",
            "https://www.nseindia.com/",
            {"Accept": "text/html"},
        ),
        (
            "NSE Corp Ann",
            "https://www.nseindia.com/api/corporate-announcements?index=equities",
            {"Accept": "application/json"},
        ),
        (
            "NSE Fin Results",
            "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly",
            {"Accept": "application/json"},
        ),
        (
            "NSE RSS Ann",
            "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
            {"Accept": "application/xml"},
        ),
        (
            "NSE RSS Fin",
            "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml",
            {"Accept": "application/xml"},
        ),
        (
            "BSE Ann API",
            (
                "https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w"
                f"?pageno=1&strCat=-1&strPrevDate={date_str}"
                f"&strScrip=&strSearch=P&strToDate={date_str}&strType=C"
            ),
            {
                "Referer": "https://www.bseindia.com/",
                "Accept": "application/json",
            },
        ),
    ]


# ---------------------------------------------------------------------------
# yfinance probe
# ---------------------------------------------------------------------------
def probe_yfinance() -> List[Dict[str, Any]]:
    if not HAS_YF:
        return [{"endpoint": "yfinance", "client": "yf", "error": "yfinance not installed"}]
    rows = []
    for symbol in ("RELIANCE.NS", "SUZLON.NS"):
        start = time.time()
        try:
            t = yf.Ticker(symbol)
            info = t.info
            mcap = info.get("marketCap", "N/A")
            prev = info.get("previousClose", "N/A")
            elapsed = round(time.time() - start, 2)
            rows.append({
                "endpoint": f"yfinance:{symbol}",
                "client": "yf",
                "statuses": "200",
                "last_size": len(json.dumps(info)),
                "total_time": elapsed,
                "rows": "-",
                "preview": f"mcap={mcap} prev_close={prev}",
                "error": "",
            })
        except Exception as exc:
            elapsed = round(time.time() - start, 2)
            rows.append({
                "endpoint": f"yfinance:{symbol}",
                "client": "yf",
                "statuses": "ERR",
                "last_size": 0,
                "total_time": elapsed,
                "rows": "-",
                "preview": "",
                "error": f"{type(exc).__name__}: {str(exc)[:80]}",
            })
    return rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    print("=" * 120)
    print("PROJECT ARTHA — SOURCE PROBE")
    print("=" * 120)
    print(f"Runner IP / Region : {get_runner_ip_info()}")
    print(f"Time (UTC)         : {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    print(f"curl_cffi installed: {HAS_CFFI}")
    print(f"yfinance installed : {HAS_YF}")
    print()

    base_headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
    }

    cffi_session = None
    if HAS_CFFI:
        cffi_session = cffi_requests.Session(impersonate="chrome124")
        # Bootstrap NSE cookies
        try:
            print("[bootstrap] NSE homepage cookie fetch...")
            cffi_session.get(
                "https://www.nseindia.com/",
                headers=base_headers,
                timeout=TIMEOUT,
                impersonate="chrome124",
            )
            time.sleep(random.uniform(1.0, 2.0))
            print("[bootstrap] OK")
        except Exception as exc:
            print(f"[bootstrap] FAILED: {exc}")

    candidates = build_candidates()
    all_rows: List[Dict[str, Any]] = []

    for name, url, extra in candidates:
        print(f"[probe] {name}")
        rows = probe_endpoint(name, url, extra, base_headers, cffi_session)
        all_rows.extend(rows)
        # Pause between endpoints
        time.sleep(random.uniform(MIN_PAUSE, MAX_PAUSE))

    # yfinance
    print("[probe] yfinance")
    all_rows.extend(probe_yfinance())

    # Print table
    print()
    print("=" * 120)
    header = (
        f"{'Endpoint':<16} | {'Client':<6} | {'Statuses':<14} | "
        f"{'Bytes':<7} | {'Secs':<5} | {'Rows':<5} | Preview / Error"
    )
    print(header)
    print("-" * 120)
    for r in all_rows:
        display = r["preview"] if not r["error"] else r["error"]
        print(
            f"{r['endpoint']:<16} | {r['client']:<6} | {r['statuses']:<14} | "
            f"{r['last_size']:<7} | {r['total_time']:<5} | {r['rows']:<5} | "
            f"{display[:60]}"
        )
    print("=" * 120)
    print()
    print("Probe complete. Paste this output back to the engineer.")


if __name__ == "__main__":
    main()
