"""Audited full-FY revenue resolver for BIG_ORDERS denominator (OD-7)."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Optional, Tuple

from . import xbrl
from .common import http_get, json_rows, norm_url, parse_dt

_FIN_API_ANNUAL = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Annual"
_TTL_DAYS = 30
_CAP = 400


def _prune_cache(d: dict, now_ts: float) -> None:
    cutoff = now_ts - _TTL_DAYS * 86400
    for k, v in list(d.items()):
        if not isinstance(v, dict) or float(v.get("t", 0)) < cutoff:
            d.pop(k, None)
    if len(d) > _CAP:
        items = sorted(d.items(), key=lambda kv: float((kv[1] or {}).get("t", 0)))
        for k, _ in items[: len(d) - _CAP]:
            d.pop(k, None)


def get_audited_fy_revenue(symbol: Optional[str], state: Any, now: datetime) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """Return (paise, fy_label, 'AUDITED') or (None, None, None)."""
    if not symbol:
        return None, None, None
    sym = symbol.upper().strip()
    cache = state.checkpoints.setdefault("fy_revenue", {})
    now_ts = time.time()
    hit = cache.get(sym)
    if isinstance(hit, dict) and (now_ts - float(hit.get("t", 0)) < _TTL_DAYS * 86400):
        if hit.get("paise") and hit.get("audit") == "AUDITED":
            return int(hit["paise"]), hit.get("fy"), "AUDITED"
        # cached miss; don't refetch too often
        return None, None, None

    annual_archive = state.checkpoints.setdefault("annual_archive", {})
    # build candidates from annual archive (symbol -> list of urls/meta)
    candidates = []
    sym_rows = annual_archive.get(sym) or []
    if isinstance(sym_rows, list):
        candidates.extend(sym_rows)

    # refresh annual JSON (best-effort)
    st, body, err = http_get(_FIN_API_ANNUAL, timeout=30)
    if body is None:
        state.checkpoints.setdefault("acq_notes", {})["annual_api"] = err
    else:
        rows, ok = json_rows(body)
        if ok:
            # keep rows for symbol
            picked = []
            for r in rows:
                rsym = (r.get("symbol") or "").strip().upper()
                if rsym != sym:
                    continue
                audited = str(r.get("audited") or "").strip().lower()
                consolidated = str(r.get("consolidated") or "").strip().lower()
                if audited != "audited":
                    continue
                # OD-4 requires consolidated; prefer consolidated
                if consolidated not in ("consolidated",):
                    continue
                url = norm_url(r.get("xbrl"))
                if not url:
                    continue
                picked.append({
                    "url": url,
                    "toDate": r.get("toDate") or r.get("toDate_") or "",
                    "fromDate": r.get("fromDate") or "",
                    "audited": r.get("audited"),
                    "consolidated": r.get("consolidated"),
                })
            # sort by toDate desc
            picked.sort(key=lambda x: str(x.get("toDate") or ""), reverse=True)
            if picked:
                annual_archive[sym] = picked[:10]
                candidates = picked + [c for c in candidates if c.get("url") not in {p["url"] for p in picked}]
        else:
            state.checkpoints.setdefault("acq_notes", {})["annual_api"] = "parse_failed"

    # Try candidates
    for c in candidates:
        url = c.get("url")
        if not url:
            continue
        st2, raw, err2 = http_get(url, timeout=35)
        if raw is None or len(raw) < 512:
            continue
        xr = xbrl.extract_annual_revenue(raw)
        if not xr.get("ok"):
            continue
        fy_start = xr.get("fy_start")
        fy_end = xr.get("fy_end")
        fy_label = "FY{}-{:02d}".format(fy_start, int(str(fy_end)[-2:])) if fy_start and fy_end else None
        rec = {"paise": xr["revenue_paise"], "fy": fy_label, "audit": "AUDITED",
               "url": url, "t": now_ts, "basis": xr.get("basis")}
        cache[sym] = rec
        _prune_cache(cache, now_ts)
        return int(xr["revenue_paise"]), fy_label, "AUDITED"

    # cache miss
    cache[sym] = {"paise": None, "fy": None, "audit": None, "t": now_ts, "reason": "NO_AUDITED_FY_FILING"}
    _prune_cache(cache, now_ts)
    return None, None, None
