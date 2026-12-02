"""Master orchestrator for Project Artha. 
Exit codes: 0 clean LIVE, 1 fixture/failure, 2 degraded, 3 lock/corrupt."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import policy, reports, sources
from .engines import results_surge, big_orders
from .locking import StateLock, LockUnavailable
from .state import (
    LocalStateStore, GitHubStateStore, Outbox, generate_alert_id,
    deliver_alert, CorruptStateError, ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL
)
from .telegram import get_transport, TelegramError

IST = timezone(timedelta(hours=5, minutes=30))
MODULE_RS, MODULE_BO = "RESULTS_SURGE", "BIG_ORDERS"
QUALIFIED = "QUALIFIED"
ACQ_NI, ACQ_ON, ACQ_UN = "ACQUISITION_NOT_IMPLEMENTED", "ACQUISITION_ACTIVE", "ACQUISITION_UNAVAILABLE"
_DT = ("announcement_dt", "detection_dt", "mcap_as_of_dt", "market_data_as_of_dt", "retrieved_dt")


def _send_operator_alert(message: str):
    """Send silent alert to operator if OPERATOR_CHAT_ID is set."""
    op_chat = os.environ.get("OPERATOR_CHAT_ID")
    token = os.environ.get("BOT_TOKEN")
    if not op_chat or not token:
        return
    try:
        import urllib.request
        url = "https://api.telegram.org/bot{}/sendMessage".format(token)
        payload = json.dumps({
            "chat_id": op_chat,
            "text": "⚠️ ARTHA SYSTEM ALERT\n{}".format(message)
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json"}
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass  # Fail silent, never block the scanner


def _pdt(v):
    if isinstance(v, datetime): 
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v.strip():
        try:
            p = datetime.fromisoformat(v)
            return p if p.tzinfo else p.replace(tzinfo=timezone.utc)
        except ValueError: 
            return None
    return None


def _hydrate(e, det):
    h = dict(e)
    for k in _DT:
        if k != "detection_dt": 
            h[k] = _pdt(h.get(k))
    h["detection_dt"] = _pdt(h.get("detection_dt")) or det
    return h


def _pk(e):
    p = e.get("period")
    if isinstance(p, dict) and p.get("fy_start") is not None and p.get("quarter") is not None:
        return "{}-Q{}".format(p["fy_start"], p["quarter"])
    return None


def _load_fixtures(path):
    if not path or not Path(path).is_file(): 
        return []
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        return [e for e in doc.get("events", []) if isinstance(e, dict)]
    except Exception: 
        return []


def run(policy_path, state_path, fixtures_path=None, *, dry_run=True, mode="FIXTURE"):
    rep = {
        "mode": mode, "dry_run": dry_run, "operational_scan": False,
        "acquisition_status": ACQ_NI, "started_at": datetime.now(IST).isoformat(),
        "events_processed": 0, "qualified": 0, "alerts_sent": 0, 
        "failures": [], "source_status": {}
    }
    
    pol = policy.load_policy(policy_path)
    
    if mode == "LIVE" and not dry_run and not policy.production_eligible(pol):
        rep["failures"].append("POLICY_NOT_PRODUCTION")
        return 1, rep
        
    try:
        with StateLock(state_path + ".lock") as guard:
            if os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_TOKEN") and not dry_run:
                store = GitHubStateStore(
                    os.environ["GITHUB_REPOSITORY"], "state.json",
                    os.environ["GITHUB_TOKEN"], os.environ.get("STATE_BRANCH", "artha-state")
                )
            else:
                store = LocalStateStore(state_path)
                
            ob = Outbox(store, guard, dry_run=dry_run)
            ob.load()
            ob.reconcile_after_restart()
            ob.state.last_run_utc = datetime.now(timezone.utc).isoformat()
            
            events = []
            if mode == "FIXTURE":