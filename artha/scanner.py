"""Master orchestrator for Project Artha.
RESULTS_SURGE is processed before BIG_ORDERS. Rendering is owned by
artha/reports.py. Live delivery requires policy.production_eligible()
AND not dry_run. Fail-closed everywhere.
EXIT CODES: 0 = clean operational (or LIVE dry) run, all sources ok;
1 = fixture-only run, or operational/policy failure;
2 = degraded (some source failed but run completed);
3 = lock unavailable or corrupt state.
"""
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
    LocalStateStore, GitHubStateStore, Outbox, generate_alert_id, deliver_alert,
    StateError, CorruptStateError,
    ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL,
)
from .telegram import get_transport, TelegramError

IST = timezone(timedelta(hours=5, minutes=30))
MODULE_RS = "RESULTS_SURGE"
MODULE_BO = "BIG_ORDERS"
QUALIFIED = "QUALIFIED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
REJECTED = "REJECTED"
NOT_EVALUABLE = "NOT_EVALUABLE"
POLICY_BLOCKED = "POLICY_BLOCKED"
ACQUISITION_NOT_IMPLEMENTED = "ACQUISITION_NOT_IMPLEMENTED"
ACQUISITION_ACTIVE = "ACQUISITION_ACTIVE"
ACQUISITION_UNAVAILABLE = "ACQUISITION_UNAVAILABLE"

_DT_KEYS = ("announcement_dt", "detection_dt", "mcap_as_of_dt",
            "market_data_as_of_dt", "retrieved_dt")


def _now_ist() -> datetime:
    return datetime.now(IST)


def load_fixtures(path: Optional[str]) -> List[dict]:
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    try:
        with p.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    events = doc.get("events")
    if not isinstance(events, list):
        return []
    return [e for e in events if isinstance(e, dict)]


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _hydrate_event(event: Dict[str, Any], detection_dt: datetime) -> Dict[str, Any]:
    hydrated = dict(event)
    for key in _DT_KEYS:
        if key == "detection_dt":
            continue
        hydrated[key] = _parse_dt(hydrated.get(key))
    hydrated["detection_dt"] = _parse_dt(hydrated.get("detection_dt")) or detection_dt
    return hydrated


def _period_key(event: Dict[str, Any]) -> Optional[str]:
    period = event.get("period")
    if not isinstance(period, dict):
        return None
    fy_start = period.get("fy_start")
    quarter = period.get("quarter")
    if fy_start is None or quarter is None:
        return None
    return "{}-Q{}".format(fy_start, quarter)


def _rs_detail_for_render(detail: Dict[str, Any], alert_id: str) -> Dict[str, Any]:
    enriched = dict(detail)
    enriched["alert_id"] = alert_id
    enriched["status"] = QUALIFIED
    enriched["sales_trigger"] = detail.get("sales_growth")
    enriched["pat_trigger"] = detail.get("pat_growth")
    enriched.setdefault("pat_floor_status", "PASS")
    enriched.setdefault("mcap_status", "PASS")
    enriched.setdefault("cross_source_verification", "NOT VERIFIED")
    enriched.setdefault(
        "restatement_status", "RESTATED" if detail.get("restated") else "UNKNOWN")
    enriched.setdefault("data_completeness", "PARTIAL")
    flags = list(detail.get("limitations") or [])
    if detail.get("restated") and "RESTATED" not in flags:
        flags.append("RESTATED")
    if detail.get("loss_to_profit") and "LOSS_TO_PROFIT" not in flags:
        flags.append("LOSS_TO_PROFIT")
    enriched["limitations"] = flags
    return enriched


def _bo_detail_for_render(detail: Dict[str, Any], alert_id: str) -> Dict[str, Any]:
    enriched = dict(detail)
    enriched["alert_id"] = alert_id
    enriched["status"] = QUALIFIED
    enriched.setdefault("cross_source_verification", "NOT VERIFIED")
    enriched.setdefault("data_completeness", "PARTIAL")
    enriched["limitations"] = list(detail.get("limitations") or [])
    return enriched


def run(policy_path: str, state_path: str, fixtures_path: Optional[str] = None,
        dry_run: bool = True, mode: str = "FIXTURE") -> Tuple[int, Dict[str, Any]]:
    report: Dict[str, Any] = {
        "mode": mode, "dry_run": dry_run, "operational_scan": False,
        "acquisition_status": ACQUISITION_NOT_IMPLEMENTED,
        "started_at": _now_ist().isoformat(),
        "events_processed": 0, "qualified": 0, "alerts_sent": 0,
        "failures": [], "source_status": {},
    }
    try:
        pol = policy.load_policy(policy_path)
    except Exception as exc:
        report["failures"].append("policy_load: {}".format(exc))
        return 1, report

    if mode == "LIVE" and not dry_run and not policy.production_eligible(pol):
        report["failures"].append("POLICY_NOT_PRODUCTION")
        return 1, report

    try:
        with StateLock(state_path + ".lock") as guard:
            if (os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_TOKEN")
                    and not dry_run):
                store: Any = GitHubStateStore(
                    os.environ["GITHUB_REPOSITORY"], "state.json",
                    os.environ["GITHUB_TOKEN"],
                    os.environ.get("STATE_BRANCH", "artha-state"))
            else:
                store = LocalStateStore(state_path)
            outbox = Outbox(store, guard, dry_run=dry_run)
            outbox.load()
            outbox.reconcile_after_restart()
            outbox.state.last_run_utc = datetime.now(timezone.utc).isoformat()

            events: List[dict] = []
            if mode == "FIXTURE":
                events = load_fixtures(fixtures_path)
            else:
                try:
                    from .acquire import acquire_events
                except ImportError:
                    report["acquisition_status"] = ACQUISITION_UNAVAILABLE
                    report["failures"].append("ACQUISITION_UNAVAILABLE")
                    outbox.save()
                    return 1, report
                try:
                    result = acquire_events(_now_ist(), outbox.state)
                    events = result.events
                    report["source_status"] = result.source_status
                    report["acquisition_status"] = ACQUISITION_ACTIVE
                    report["operational_scan"] = True
                except Exception as exc:
                    report["acquisition_status"] = "ACQUISITION_FAILED"
                    report["failures"].append("acquisition: {}".format(exc))
                    outbox.save()
                    return 1, report

            detection_dt = _now_ist()
            detection_date = detection_dt.strftime("%Y%m%d")
            unresolved_all = list(policy.all_unresolved(pol))
            fingerprint = pol["policy_fingerprint"]

            for raw_event in [e for e in events if e.get("module") == MODULE_RS]:
                report["events_processed"] += 1
                identity_status, event_id = sources.event_identity(
                    MODULE_RS, raw_event.get("issuer"), raw_event.get("source_url"),
                    _period_key(raw_event), raw_event.get("text", ""),
                    raw_event.get("event_timestamp"))
                if outbox.is_duplicate(event_id):
                    continue
                outcome = results_surge.evaluate_results_surge(
                    raw_event, pol, outbox, event_id, identity_status)
                if outcome != QUALIFIED:
                    continue
                report["qualified"] += 1
                alert_id = generate_alert_id(MODULE_RS, event_id, detection_date)
                detail = _rs_detail_for_render(
                    dict(outbox.state.events[event_id]["detail"]), alert_id)
                try:
                    report_text = reports.build_results_surge_report(
                        _hydrate_event(raw_event, detection_dt), detail,
                        fingerprint, unresolved_all)
                    parts = reports.split_message(report_text, alert_id)
                    outbox.create_alert(alert_id, event_id, parts)
                except (ValueError, TypeError) as exc:
                    report["failures"].append(
                        "RENDER_FAILED:{}:{}".format(event_id, type(exc).__name__))

            for raw_event in [e for e in events if e.get("module") == MODULE_BO]:
                report["events_processed"] += 1
                identity_status, event_id = sources.event_identity(
                    MODULE_BO, raw_event.get("issuer"), raw_event.get("source_url"),
                    None, raw_event.get("text", ""), raw_event.get("event_timestamp"))
                if outbox.is_duplicate(event_id):
                    continue
                outcome = big_orders.evaluate_big_orders(
                    raw_event, pol, outbox, event_id, identity_status)
                if outcome != QUALIFIED:
                    continue
                report["qualified"] += 1
                alert_id = generate_alert_id(MODULE_BO, event_id, detection_date)
                detail = _bo_detail_for_render(
                    dict(outbox.state.events[event_id]["detail"]), alert_id)
                try:
                    report_text = reports.build_big_orders_report(
                        _hydrate_event(raw_event, detection_dt), detail,
                        fingerprint, unresolved_all)
                    parts = reports.split_message(report_text, alert_id)
                    outbox.create_alert(alert_id, event_id, parts)
                except (ValueError, TypeError) as exc:
                    report["failures"].append(
                        "RENDER_FAILED:{}:{}".format(event_id, type(exc).__name__))

            live_gate = policy.production_eligible(pol) and not dry_run
            if live_gate:
                try:
                    transport = get_transport(live=True)
                except TelegramError as exc:
                    transport = None
                    report["failures"].append("TRANSPORT_UNAVAILABLE: {}".format(exc))
                if transport is not None:
                    chat_unused = os.environ.get("CHAT_ID")
                    for alert_id in sorted(outbox.state.alerts):
                        alert = outbox.state.alerts[alert_id]
                        if alert["status"] in (ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL):
                            deliver_alert(outbox, alert_id, transport)
                            report["alerts_sent"] += 1

            outbox.save()
    except LockUnavailable as exc:
        return 3, {"fatal": "LOCK_UNAVAILABLE", "detail": str(exc)}
    except CorruptStateError as exc:
        return 3, {"fatal": "CORRUPT_STATE", "detail": str(exc)}

    exit_code = 0
    if mode == "FIXTURE":
        exit_code = 1
    if report["failures"]:
        exit_code = 1
    if report["source_status"] and not all(
            s.get("ok") for s in report["source_status"].values()):
        exit_code = 2
    return exit_code, report


def main() -> int:
    dry_run = os.environ.get("DRY_RUN", "1") == "1"
    mode = os.environ.get("SCAN_MODE", "LIVE")
    if not dry_run:
        mode = "LIVE"
    exit_code, run_report = run(
        os.environ.get("POLICY_PATH", "config/policy.json"),
        os.environ.get("STATE_PATH", "state.json"),
        os.environ.get("FIXTURES_PATH"),
        dry_run,
        mode,
    )
    print(json.dumps(run_report, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())