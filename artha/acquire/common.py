"""Shared acquisition primitives: IST time, HTTP, feeds, windows, cursors, metrics."""
from __future__ import annotations

import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .. import telemetry

IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)",
      "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

# Shared cookie jar for hosts that require a browser-like first hit (NSE API).
# Requests that opt in via use_cookies=True go through this opener so the
# cookies picked up during warm-up are replayed on the subsequent API calls.
_COOKIE_JAR = http.cookiejar.CookieJar()
_COOKIE_OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(_COOKIE_JAR))

NSE_HOME = "https://www.nseindia.com/"
_RETRY_STATUS = frozenset({403, 429, 500, 502, 503, 504})

_NAIVE = ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y",
          "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
          "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")
_AWARE = ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M %z")

PEAD_KW = ("financial result", "unaudited", "audited", "integrated filing",
           "quarterly result", "half year", "nine month", "annual result")
ORDER_KW = ("order received", "award of order", "notification of award",
            "letter of intent", "large order", "order for procurement",
            "awarding of order", "bagged an order", "letter of award",
            "repeat order", "additional order", "contract award",
            "contract order", "work order", "purchase order",
            "letter of acceptance")


def parse_dt(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=IST)
    s = str(v).strip()
    if not s:
        return None
    for f in _AWARE:
        try:
            return datetime.strptime(s, f).astimezone(IST)
        except ValueError:
            pass
    for f in _NAIVE:
        try:
            return datetime.strptime(s, f).replace(tzinfo=IST)
        except ValueError:
            pass
    try:
        p = datetime.fromisoformat(s)
        return (p if p.tzinfo else p.replace(tzinfo=IST)).astimezone(IST)
    except ValueError:
        return None


def _response_status(r: Any) -> Any:
    status = getattr(r, "status", None)
    if status is None:
        getter = getattr(r, "getcode", None)
        status = getter() if callable(getter) else 200
    return status


def http_get(url: str, timeout: int = 30, retries: int = 3,
             backoff: float = 2.0, use_cookies: bool = False) -> Tuple[Any, Optional[bytes], str]:
    """Fetch a URL with bounded exponential-backoff retries.

    Retries only on transient/blocklist HTTP codes; all other outcomes are
    returned immediately so existing callers keep their previous contract.
    Pass use_cookies=True for NSE API endpoints after warm-up.
    """
    attempts = max(1, int(retries))
    code: Any = "ERR"
    err = ""
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=UA)
            if use_cookies:
                handle = _COOKIE_OPENER.open(req, timeout=timeout)
            else:
                handle = urllib.request.urlopen(req, timeout=timeout)
            with handle as r:
                status = _response_status(r)
                if status == 200:
                    return 200, r.read(), ""
                code, err = status, "HTTP {}".format(status)
        except urllib.error.HTTPError as exc:
            code, err = exc.code, "HTTP {}".format(exc.code)
        except Exception as exc:
            return "ERR", None, "{}:{}".format(type(exc).__name__, str(exc)[:90])
        if code not in _RETRY_STATUS or attempt == attempts - 1:
            break
        if backoff > 0:
            time.sleep(backoff * (2 ** attempt))
    return code, None, err


def warmup_nse_cookies(timeout: int = 15) -> Tuple[Any, Optional[bytes], str]:
    """Prime the shared cookie jar with a browser-like first hit on NSE.

    Must be called before cookie-protected /api/ endpoints on cloud runner IPs.
    """
    return http_get(NSE_HOME, timeout=timeout, use_cookies=True)


def http_get(url: str, timeout: int = 30) -> Tuple[Any, Optional[bytes], str]:
    """Plain HTTP first. Headless is an optional, fail-closed fallback."""
    started = time.monotonic()
    try:
        status, body, err = _plain_http_get(url, timeout)
        if status in (403, 429) or _is_js_challenge(status, body):
            try:
                from . import headless
            except ImportError as exc:
                telemetry.bump("headless_unavailable")
                telemetry.emit("WARN", "headless_unavailable", module=__name__,
                               reason="ImportError:{}".format(type(exc).__name__))
                return status, body, err
            try:
                rendered = headless.fetch(url)
            except (ImportError, headless.HeadlessUnavailable) as exc:
                telemetry.bump("headless_unavailable")
                telemetry.emit("WARN", "headless_unavailable", module=__name__,
                               reason=type(exc).__name__)
                return status, body, err
            except Exception as exc:
                telemetry.bump("headless_failed")
                telemetry.emit("WARN", "headless_failed", module=__name__,
                               reason=type(exc).__name__)
                return status, body, err
            if rendered:
                telemetry.bump("headless_fallback_ok")
                return 200, rendered, ""
            telemetry.bump("headless_unavailable")
        return status, body, err
    finally:
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        telemetry.bump("api_latency_ms", max(elapsed_ms, 0))


def rss_items(body: bytes) -> Tuple[List[dict], bool]:
    try:
        root = ET.fromstring(body)
    except Exception:
        return [], False
    out = []
    for it in root.iter("item"):
        def tx(tag):
            el = it.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            link = enc.get("url", "") if enc is not None else ""
        out.append({"title": tx("title"), "link": link, "pub": tx("pubDate"),
                    "guid": tx("guid"), "desc": tx("description")})
    return out, True


def json_rows(body: bytes) -> Tuple[List[dict], bool]:
    try:
        d = json.loads(body)
    except Exception:
        return [], False
    if isinstance(d, list):
        return [r for r in d if isinstance(r, dict)], True
    if isinstance(d, dict):
        for k in ("data", "Table", "rows", "result"):
            if isinstance(d.get(k), list):
                return [r for r in d[k] if isinstance(r, dict)], True
        return [], True
    return [], False


def norm_url(u: Any) -> str:
    s = str(u or "").strip()
    if not s:
        return ""
    if s.startswith("http"):
        return s
    return "https://www.nseindia.com" + ("" if s.startswith("/") else "/") + s


def doc_key(url: Any) -> str:
    s = str(url or "").strip()
    return s.rsplit("/", 1)[-1] if s else ""


def bse_scrip(title: str) -> Optional[str]:
    m = re.search(r"\((\d{6})\)\s*$", title or "")
    return m.group(1) if m else None


def bse_company(title: str) -> str:
    return re.sub(r"\s*\(\d+\)\s*$", "", title or "").strip()


def classify(text: str) -> Optional[str]:
    t = (text or "").lower()
    if any(k in t for k in ORDER_KW):
        return "BIG_ORDERS"
    if any(k in t for k in PEAD_KW):
        return "RESULTS_SURGE"
    return None


@dataclass
class Metrics:
    source: str = ""
    discovered: int = 0
    in_window: int = 0
    new: int = 0
    enqueued: int = 0
    retrieved: int = 0
    parsed: int = 0
    figures: int = 0
    pead: int = 0
    bo: int = 0
    duplicate: int = 0
    rej_no_url: int = 0
    rej_bad_date: int = 0
    rej_out_window: int = 0
    rej_irrelevant: int = 0
    retrieval_failed: int = 0
    parse_failed: int = 0
    pending_retry: int = 0
    unresolved: int = 0
    truncated: bool = False
    ok: bool = False
    complete: bool = False
    paths: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    feed_oldest: str = ""
    feed_newest: str = ""
    window_start: str = ""
    window_end: str = ""

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["detail"] = ("; ".join(self.notes)[:200] or "ok") + \
                      " | window {}".format(self.window_start[:19])
        d["fetched"] = self.enqueued
        d["seen"] = self.discovered
        return d


def _bucket(state: Any) -> dict:
    return state.checkpoints.setdefault("acq_v2", {})


def scan_window(state: Any, source: str, now: datetime,
                overlap_h: int = 2, max_lookback_h: int = 72) -> Tuple[datetime, datetime]:
    rec = _bucket(state).get(source) or {}
    wm = parse_dt(rec.get("watermark"))
    if wm is None or wm > now:
        start = now - timedelta(hours=max_lookback_h)
    else:
        start = max(wm - timedelta(hours=overlap_h),
                    now - timedelta(hours=max_lookback_h))
    return start, now


def advance_cursor(state: Any, source: str,
                   processed: List[datetime], unprocessed: List[datetime],
                   truncated: bool, now: datetime,
                   feed_oldest: Optional[datetime],
                   feed_newest: Optional[datetime]) -> None:
    b = _bucket(state)
    rec = dict(b.get(source) or {})
    prev = parse_dt(rec.get("watermark"))
    if prev is not None:
        rec["prev_watermark"] = prev.isoformat()
    if truncated and unprocessed:
        target = min(unprocessed) - timedelta(seconds=1)
    elif processed:
        target = max(processed)
    elif prev is not None:
        target = prev
    else:
        target = now - timedelta(hours=2)
    if prev is not None and target < prev and not truncated:
        target = prev
    iso = target.isoformat()
    rec["watermark"] = iso
    rec["pubdate"] = iso
    rec["last_run"] = now.isoformat()
    rec["feed_oldest"] = feed_oldest.isoformat() if feed_oldest else ""
    rec["feed_newest"] = feed_newest.isoformat() if feed_newest else ""
    b[source] = rec


def push_history(state: Any, source: str, m: Metrics, now: datetime) -> None:
    h = state.checkpoints.setdefault("acq_hist", {})
    rows = list(h.get(source) or [])
    rows.append({"t": now.isoformat(), "hour": now.hour,
                 "discovered": m.discovered, "retrieved": m.retrieved,
                 "ok": m.ok, "paths": ",".join(m.paths)})
    h[source] = rows[-60:]


def detect_anomalies(state: Any, source: str, m: Metrics, now: datetime) -> List[str]:
    out: List[str] = []
    if not m.ok:
        out.append("{}:SOURCE_UNREACHABLE".format(source))
    if m.rej_bad_date:
        out.append("{}:UNPARSEABLE_DATES {}".format(source, m.rej_bad_date))
    if m.enqueued > 0 and m.retrieved == 0:
        out.append("{}:RETRIEVAL_TOTAL_FAILURE".format(source))
    if m.truncated:
        out.append("{}:TRUNCATED_CURSOR_HELD".format(source))
    if m.retrieved > 0 and m.parse_failed >= m.retrieved:
        out.append("{}:PARSE_TOTAL_FAILURE".format(source))
    if m.unresolved:
        out.append("{}:UNRESOLVED {}".format(source, m.unresolved))
    # M2: rolling-window gap detection
    prev = None
    try:
        prev = parse_dt(((state.checkpoints.get("acq_v2") or {}).get(source) or {}).get("prev_watermark"))
    except Exception:
        prev = None
    oldest = parse_dt(m.feed_oldest)
    if prev is not None and oldest is not None and oldest > prev:
        out.append("{}:COVERAGE_GAP_POSSIBLE feed_oldest={} prev_watermark={}".format(source, m.feed_oldest[:19], prev.isoformat()[:19]))
    rows = [r for r in (state.checkpoints.get("acq_hist", {}).get(source) or [])
            if r.get("hour") == now.hour and r.get("ok")]
    if len(rows) >= 5:
        vals = sorted(r.get("discovered", 0) for r in rows)
        med = vals[len(vals) // 2]
        if med >= 20 and m.discovered < med * 0.2:
            out.append("{}:VOLUME_COLLAPSE {} vs median {}".format(source, m.discovered, med))
    newest = parse_dt(m.feed_newest)
    if newest is not None and (now - newest) > timedelta(hours=6) and 9 <= now.hour < 16:
        out.append("{}:STALE_FEED {}".format(source, m.feed_newest[:19]))
    return out


__all__ = ["IST", "UA", "NSE_HOME", "parse_dt", "http_get", "warmup_nse_cookies",
           "rss_items", "json_rows", "norm_url", "doc_key", "bse_scrip",
           "bse_company", "classify", "Metrics", "scan_window", "advance_cursor",
           "push_history", "detect_anomalies", "PEAD_KW", "ORDER_KW"]
