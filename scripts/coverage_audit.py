"""Wide-window coverage audit. No heredoc, no YAML fragility."""
from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

IST = timezone(timedelta(hours=5, minutes=30))


def main() -> int:
    try:
        from artha.acquire import acquire_events
        from artha.state import StateData
    except Exception:
        print("IMPORT FAILED:\n" + traceback.format_exc())
        return 1
    now = datetime.now(IST)
    st = StateData()
    st.checkpoints["acq_v2"] = {
        s: {"watermark": (now - timedelta(hours=72)).isoformat()}
        for s in ("nse", "bse")}
    try:
        r = acquire_events(now, st)
    except Exception:
        print("ACQUIRE FAILED:\n" + traceback.format_exc())
        return 1
    for s, v in r.source_status.items():
        print(s, json.dumps(v, indent=2, default=str))
    print("ALERTS:", st.checkpoints.get("acq_alerts"))
    print("PENDING:", len(st.checkpoints.get("pending_docs") or {}))
    print("CURSORS:", json.dumps(st.checkpoints.get("acq_v2"), indent=2))
    print("EVENTS:", len(r.events))
    for e in r.events[:8]:
        print(" ", e.get("module"), e.get("nse_symbol"), e.get("bse_code"),
              str(e.get("event_timestamp"))[:19], str(e.get("source_url"))[:90],
              "figures_reason=", e.get("figures_reason"),
              "yoy=", e.get("yoy_resolved"))
    return 0


if __name__ == "__main__":
    sys.exit(main())