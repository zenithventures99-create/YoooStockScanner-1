"""Market cap via yfinance: retry + fast_info fallback. Returns paise or None."""
from __future__ import annotations
import time
from typing import Any, Optional

_CACHE_TTL_SUCCESS = 6 * 3600
_CACHE_TTL_FAILURE = 15 * 60
_CACHE_CAP = 300


def _mc_info(t) -> Optional[int]:
    try:
        mc = t.info.get("marketCap")
        if isinstance(mc, (int, float)) and mc > 0:
            return int(mc) * 100
    except Exception:
        pass
    return None


def _mc_fast(t) -> Optional[int]:
    try:
        fi = t.fast_info
        mc = fi.get("market_cap") if hasattr(fi, "get") else getattr(fi, "market_cap", None)
        if isinstance(mc, (int, float)) and mc > 0:
            return int(mc) * 100
    except Exception:
        pass
    return None


def get_market_cap_paise(symbol: Optional[str], state: Any) -> Optional[int]:
    if not symbol:
        return None
    cache = state.checkpoints.setdefault("mcap_cache", {})
    now = time.time()
    hit = cache.get(symbol)
    if isinstance(hit, dict):
        ttl = _CACHE_TTL_SUCCESS if hit.get("paise") is not None else _CACHE_TTL_FAILURE
        if now - float(hit.get("t", 0)) < ttl:
            return hit.get("paise")
    paise = None
    try:
        import yfinance as yf
        t = yf.Ticker(symbol + ".NS")
        paise = _mc_info(t) or _mc_fast(t)
        if paise is None:
            time.sleep(1.0)
            paise = _mc_info(t) or _mc_fast(t)
        if paise is None:
            time.sleep(1.0)
            paise = _mc_info(t) or _mc_fast(t)
    except Exception:
        paise = None
    cache[symbol] = {"paise": paise, "t": now}
    # cap cache
    if len(cache) > _CACHE_CAP:
        items = sorted(cache.items(), key=lambda kv: float((kv[1] or {}).get("t", 0)))
        for k, _ in items[: len(cache) - _CACHE_CAP]:
            cache.pop(k, None)
    return paise
