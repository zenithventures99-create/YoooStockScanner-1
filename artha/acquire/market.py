"""Market cap via yfinance, cached in state. Returns paise or None."""
from __future__ import annotations
import time
from typing import Any, Optional

_CACHE_TTL = 6 * 3600


def get_market_cap_paise(symbol: Optional[str], state: Any) -> Optional[int]:
    if not symbol:
        return None
    cache = state.checkpoints.setdefault("mcap_cache", {})
    hit = cache.get(symbol)
    now = time.time()
    if hit and now - hit.get("t", 0) < _CACHE_TTL:
        return hit.get("paise")
    try:
        import yfinance as yf
        info = yf.Ticker(symbol + ".NS").info
        mc = info.get("marketCap")
        paise = int(mc) * 100 if isinstance(mc, (int, float)) and mc > 0 else None
    except Exception:
        paise = None
    cache[symbol] = {"paise": paise, "t": now}
    return paise