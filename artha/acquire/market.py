"""Market cap via yfinance: retry + fast_info fallback. Returns paise or None."""
from __future__ import annotations
import time
from typing import Any, Optional

_CACHE_TTL = 6 * 3600


def _mc_info(t):
    try:
        mc = t.info.get("marketCap")
        if isinstance(mc, (int, float)) and mc > 0:
            return int(mc) * 100
    except Exception:
        pass
    return None


def _mc_fast(t):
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
    hit = cache.get(symbol)
    now = time.time()
    if hit and now - hit.get("t", 0) < _CACHE_TTL:
        return hit.get("paise")
    paise = None
    try:
        import yfinance as yf
        t = yf.Ticker(symbol + ".NS")
        paise = _mc_info(t) or _mc_fast(t)
        if paise is None:
            time.sleep(1.0)
            paise = _mc_info(t) or _mc_fast(t)
    except Exception:
        paise = None
    cache[symbol] = {"paise": paise, "t": now}
    return paise