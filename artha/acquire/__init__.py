"""Acquisition package. Shared helpers live here; adapters import from '.'.
Adapters are imported LAZILY inside acquire_events so a broken adapter can
never block importing artha.acquire.xbrl or other submodules.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .base import AcquisitionResult

IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)",
      "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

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


def http_get(url: str, timeout: int = 30) -> Tuple[Any, Optional[bytes], str]:
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return r.status, None, "HTTP {}".format(r.status)
            return 200, r.read(), ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, "HTTP {}".format(exc.code)
    except Exception as exc:
        return "ERR", None, "{}:{}".format(type(exc).__name__, str(exc)[:90])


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


def doc_key(url: str) -> str:
    return (url or "").rsplit("/", 1)[-1] or (url or "")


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
                   processed: List[datetime], remaining: List[datetime],
                   now: datetime,
                   feed_oldest: Optional[datetime],
                   feed_newest: Optional[datetime]) -> None:
    """Never advance past an unaccounted record."""
    b = _bucket(state)
    rec = dict(b.get(source) or {})
    prev = parse_dt(rec.get("watermark"))
    if remaining:
        target = min(remaining) - timedelta(seconds=1)
    elif processed:
        target = max(processed)
    elif prev is not None:
        target = prev
    else:
        target = now - timedelta(hours=2)
    if prev is not None and not remaining and target < prev:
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
    rows.append({"t": now.isoformat(), "hour": now.hour, "d": m.discovered,
                 "r": m.retrieved, "ok": m.ok, "p": ",".join(m.paths)})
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
    rows = [r for r in (state.checkpoints.get("acq_hist", {}).get(source) or [])
            if r.get("hour") == now.hour and r.get("ok")]
    if len(rows) >= 5:
        vals = sorted(r.get("d", 0) for r in rows)
        med = vals[len(vals) // 2]
        if med >= 20 and m.discovered < med * 0.2:
            out.append("{}:VOLUME_COLLAPSE {} vs median {}".format(source, m.discovered, med))
    newest = parse_dt(m.feed_newest)
    if newest is not None and (now - newest) > timedelta(hours=6) and 9 <= now.hour < 16:
        out.append("{}:STALE_FEED {}".format(source, m.feed_newest[:19]))
    return out


__all__ = ["acquire_events", "AcquisitionResult", "IST", "UA", "parse_dt",
           "http_get", "rss_items", "json_rows", "norm_url", "doc_key",
           "bse_scrip", "bse_company", "classify", "Metrics", "scan_window",
           "advance_cursor", "push_history", "detect_anomalies"]


def acquire_events(now: datetime, state: Any) -> AcquisitionResult:
    from . import nse, bse, market          # LAZY: never blocks submodule imports

    events: List[dict] = []
    status: Dict[str, Dict[str, Any]] = {}
    alerts: List[str] = []
    for name, fn in (("nse", nse.fetch_announcements), ("bse", bse.fetch_announcements)):
        try:
            res = fn(now, state)
            if not isinstance(res, dict):
                raise TypeError("adapter returned " + type(res).__name__)
            events.extend(res.get("events") or [])
            status[name] = {k: v for k, v in res.items() if k != "events"}
            mm = Metrics(source=name)
            for k in ("discovered", "retrieved", "enqueued", "parse_failed",
                      "unresolved", "rej_bad_date"):
                setattr(mm, k, int(res.get(k, 0) or 0))
            mm.ok = bool(res.get("ok"))
            mm.truncated = bool(res.get("truncated"))
            mm.paths = list(res.get("paths") or [])
            mm.feed_newest = str(res.get("feed_newest") or "")
            push_history(state, name, mm, now)
            alerts.extend(detect_anomalies(state, name, mm, now))
        except Exception as exc:
            status[name] = {"ok": False, "complete": False, "truncated": False,
                            "detail": "{}: {}".format(type(exc).__name__, str(exc)[:160]),
                            "fetched": 0, "seen": 0}
            alerts.append("{}:ADAPTER_CRASH {}".format(name, type(exc).__name__))

    symmap = state.checkpoints.get("nse_symbol_map", {})
    for ev in events:
        if not ev.get("nse_symbol") and ev.get("company_name"):
            ev["nse_symbol"] = symmap.get(str(ev["company_name"]).strip().lower())
        if ev.get("mcap_paise") is None:
            ev["mcap_paise"] = market.get_market_cap_paise(ev.get("nse_symbol"), state)
        ev.setdefault("mcap_as_of", now.isoformat())
        ev.setdefault("mcap_as_of_dt", now.isoformat())
        ev.setdefault("market_data_source", "yfinance (secondary, market cap only)")
        ev.setdefault("market_data_as_of_dt", now.isoformat())
    state.checkpoints["acq_alerts"] = alerts
    return AcquisitionResult(events=events, source_status=status)