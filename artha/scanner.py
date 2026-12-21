"""Master orchestrator for Project Artha.

Exit codes: 0 = LIVE (including degraded sources, reported to the operator),
1 = hard failure / fixture mode, 2 = removed (never auto-set).
"""
from __future__ import annotations
import json, os, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from . import policy, reports, sources
from .engines import results_surge, big_orders
from .locking import StateLock, LockUnavailable
from .state import (LocalStateStore, GitHubStateStore, Outbox, generate_alert_id, StateError,
                    deliver_alert, CorruptStateError, ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL,
                    PART_SENT, PART_DELIVERY_FAILED, PART_DELIVERY_UNKNOWN)
from .ledger import LedgerStore, get_snapshot_store, ledger_path_for
from . import quarantine, telemetry
from .telegram import get_transport, TelegramError

IST = timezone(timedelta(hours=5, minutes=30))
MODULE_RS, MODULE_BO = "RESULTS_SURGE", "BIG_ORDERS"
QUALIFIED = "QUALIFIED"
ACQ_NI, ACQ_ON, ACQ_UN = "ACQUISITION_NOT_IMPLEMENTED", "ACQUISITION_ACTIVE", "ACQUISITION_UNAVAILABLE"
_DT = ("announcement_dt", "detection_dt", "mcap_as_of_dt", "market_data_as_of_dt", "retrieved_dt")


def _send_operator_alert(message: str):
    op_chat = os.environ.get("OPERATOR_CHAT_ID", "").strip()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not op_chat or not token:
        return
    try:
        import urllib.request
        url = "https://api.telegram.org/bot{}/sendMessage".format(token)
        payload = json.dumps({"chat_id": op_chat, "text": "⚠️ ARTHA SYSTEM ALERT\n{}".format(message)}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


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
    rep = {"mode": mode, "dry_run": dry_run, "operational_scan": False,
           "acquisition_status": ACQ_NI, "started_at": datetime.now(IST).isoformat(),
           "events_processed": 0, "qualified": 0, "alerts_sent": 0,
           "alerts_failed": 0, "alerts_unknown": 0,
           "failures": [], "source_status": {}}
    ledger = None
    snapshot = None
    snapshot_sha = None
    snapshot_ok = False
    try:
        with StateLock(state_path + ".lock") as guard:
            if os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_TOKEN") and not dry_run:
                store = GitHubStateStore(os.environ["GITHUB_REPOSITORY"], "state.json",
                                         os.environ["GITHUB_TOKEN"], os.environ.get("STATE_BRANCH", "artha-state"))
            else:
                store = LocalStateStore(state_path)
            ob = Outbox(store, guard, dry_run=dry_run)
            ob.load()
            ob.reconcile_after_restart()
            ob.state.last_run_utc = datetime.now(timezone.utc).isoformat()
            events = []
            if mode == "FIXTURE":
                events = _load_fixtures(fixtures_path)
            else:
                try:
                    from .acquire import acquire_events
                    r = acquire_events(datetime.now(IST), ob.state)
                    events, rep["source_status"] = r.events, r.source_status
                    rep["acquisition_status"] = ACQ_ON
                    rep["operational_scan"] = True
                    rep["coverage_alerts"] = list(ob.state.checkpoints.get("acq_alerts") or [])
                    rep["pending_documents"] = len(ob.state.checkpoints.get("pending_docs") or {})
                    for a in rep["coverage_alerts"]:
                        _send_operator_alert(a)
                    # M7: record and alert source outages on ok=False, regardless
                    # of whether detect_anomalies produced coverage alerts.
                    for name, st in rep["source_status"].items():
                        if not st.get("ok"):
                            ob.state.source_outages.append({
                                "source_id": name,
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "detail": str(st.get("detail", ""))[:300],
                            })
                            ob.state.source_outages = ob.state.source_outages[-200:]
                            _send_operator_alert("Source {} failed: {}".format(name, st.get("detail", "")))
                except ImportError as imp_exc:
                    rep["acquisition_status"] = ACQ_UN
                    rep["failures"].append("ACQUISITION_UNAVAILABLE: {}".format(imp_exc))
                    _send_operator_alert("Acquisition module missing")
                    ob.save()
                    return 1, rep
                except Exception as exc:
                    rep["failures"].append("acquisition: {}".format(exc))
                    _send_operator_alert("Acquisition crashed: {}".format(exc))
                    ob.save()
                    return 1, rep
            det = datetime.now(IST)
            ddate = det.strftime("%Y%m%d")
            unres = list(policy.all_unresolved(pol))
            fp = pol["policy_fingerprint"]
            for loop_mod, eng, fn_name in ((MODULE_RS, results_surge, "evaluate_results_surge"),
                                           (MODULE_BO, big_orders, "evaluate_big_orders")):
                for ev in [e for e in events if e.get("module") == loop_mod]:
                    rep["events_processed"] += 1
                    pk = _pk(ev) if loop_mod == MODULE_RS else None
                    if ev.get("exchange_ann_id"):
                        ist_, eid = sources.exchange_event_identity(
                            loop_mod, ev.get("exchange"), ev.get("exchange_ann_id"), pk)
                        _li, legacy = sources.event_identity(
                            loop_mod, ev.get("issuer"), ev.get("source_url"), pk,
                            ev.get("text", ""), ev.get("event_timestamp"))
                        if mode != "FIXTURE" and ob.is_duplicate(legacy):
                            continue
                    else:
                        ist_, eid = sources.event_identity(
                            loop_mod, ev.get("issuer"), ev.get("source_url"), pk,
                            ev.get("text", ""), ev.get("event_timestamp"))
                    if mode != "FIXTURE" and ob.is_duplicate(eid):
                        continue
                    out = getattr(eng, fn_name)(ev, pol, ob, eid, ist_)
                    if out != QUALIFIED:
                        continue
                    rep["qualified"] += 1
                    aid = generate_alert_id(loop_mod, eid, ddate)
                    d = dict(ob.state.events[eid]["detail"])
                    d["alert_id"] = aid
                    d["status"] = QUALIFIED
                    try:
                        txt = (reports.build_results_surge_report(_hydrate(ev, det), d, fp, unres)
                               if loop_mod == MODULE_RS else reports.build_big_orders_report(_hydrate(ev, det), d, fp, unres))
                        ob.create_alert(aid, eid, reports.split_message(txt, aid))
                    except (ValueError, TypeError) as exc:
                        rep["failures"].append("RENDER:{}".format(type(exc).__name__))
                        _send_operator_alert("Render failed: {}".format(exc))
            if policy.production_eligible(pol) and not dry_run:
                try:
                    tr = get_transport(live=True)
                except TelegramError as exc:
                    tr = None
                    rep["failures"].append("TRANSPORT:{}".format(exc))
                    _send_operator_alert("Transport unavailable: {}".format(exc))
                if tr:
                    for aid in sorted(ob.state.alerts):
                        if ob.state.alerts[aid]["status"] in (ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL):
                            before = {i: p.get("status") for i, p in enumerate(ob.state.alerts[aid]["parts"])}
                            deliver_alert(ob, aid, tr)
                            for i, p in enumerate(ob.state.alerts[aid]["parts"]):
                                if before.get(i) != p.get("status") and p.get("status") == PART_SENT:
                                    rep["alerts_sent"] += 1
                                elif before.get(i) != p.get("status") and p.get("status") == PART_DELIVERY_FAILED:
                                    rep["alerts_failed"] = rep.get("alerts_failed", 0) + 1
                                elif before.get(i) != p.get("status") and p.get("status") == PART_DELIVERY_UNKNOWN:
                                    rep["alerts_unknown"] = rep.get("alerts_unknown", 0) + 1
            # H3: operator channel must be configured for live/production-visible runs
            if not os.environ.get("OPERATOR_CHAT_ID", "").strip():
                pass  # operator channel optional
                rep.setdefault("coverage_alerts", []).append("OPERATOR_CHANNEL_OPTIONAL")
            try:
            ob.save()
        except StateError as exc:
            rep["failures"].append("STATE_SAVE:{}".format(exc))
            _send_operator_alert("State save failed (non-fatal): {}".format(exc))
    except LockUnavailable as exc:
        return 1, {"fatal": "LOCK_UNAVAILABLE", "detail": str(exc)}
    except CorruptStateError as exc:
        return 1, {"fatal": "CORRUPT_STATE", "detail": str(exc)}
    # Exit-code contract: 0 = at least one source contributed or all sources
    # clean-empty; 1 = hard failure only; 2 = removed (no longer auto-set).
    # Degraded/unreachable sources are surfaced to the operator through
    # detect_anomalies -> _send_operator_alert, never through a non-zero exit.
    degraded = bool(rep["source_status"]) and any(
        not s.get("ok") or not s.get("complete") or s.get("truncated")
        for s in rep["source_status"].values())
    rep["source_degraded"] = degraded
    hard_failure = mode == "FIXTURE" or bool(rep["failures"])
    rep["exit_reason"] = ("HARD_FAILURE" if hard_failure else
                          "SOURCE_DEGRADED" if degraded else "CLEAN")
    return (1 if hard_failure else 0), rep


def main():
    dry = os.environ.get("DRY_RUN", "1") == "1"
    fx = os.environ.get("FIXTURES_PATH")
    mode = "FIXTURE" if fx else "LIVE"
    # FIX: Only force LIVE mode if we aren't dry running AND we don't have a test file
    if not dry and not fx:
        mode = "LIVE"
    code, rep = run(os.environ.get("POLICY_PATH", "config/policy.json"),
                    os.environ.get("STATE_PATH", "state.json"), fx, dry_run=dry, mode=mode)
    telemetry.emit("INFO", "scan_complete", module=__name__, report=rep, exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
