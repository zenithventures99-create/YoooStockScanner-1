"""Durable state persistence and transactional outbox for Project Artha."""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .locking import LockGuard, require_lock

SCHEMA_VERSION = "1.0"
MAX_STATE_BYTES = 500_000
MAX_RETRIES = 3

PART_PENDING = "PENDING"
PART_SENDING = "SENDING"
PART_SENT = "SENT"
PART_DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"
PART_DELIVERY_FAILED = "DELIVERY_FAILED"

ALERT_QUEUED = "QUEUED"
ALERT_IN_PROGRESS = "IN_PROGRESS"
ALERT_PARTIAL = "PARTIAL"
ALERT_DELIVERY_CONFIRMED = "DELIVERY_CONFIRMED"
ALERT_FAILED = "FAILED"
ALERT_DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"

OUTCOME_SENT = "SENT"
OUTCOME_RETRYABLE = "FAILED_RETRYABLE"
OUTCOME_PERMANENT = "FAILED_PERMANENT"
OUTCOME_UNKNOWN = "DELIVERY_UNKNOWN"


class StateError(RuntimeError):
    pass


class CorruptStateError(StateError):
    pass


class AlertCollision(StateError):
    pass


class StateSizeExceeded(StateError):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _alert_status_from_parts(parts: List[dict]) -> str:
    statuses = {p["status"] for p in parts}
    if statuses == {PART_SENT}:
        return ALERT_DELIVERY_CONFIRMED
    if PART_DELIVERY_UNKNOWN in statuses:
        return ALERT_DELIVERY_UNKNOWN
    if statuses == {PART_DELIVERY_FAILED}:
        return ALERT_FAILED
    if PART_SENT in statuses:
        return ALERT_PARTIAL
    if PART_SENDING in statuses:
        return ALERT_IN_PROGRESS
    return ALERT_QUEUED


def generate_alert_id(module: str, event_id: str, detection_date: str) -> str:
    tag = "PEAD" if module == "RESULTS_SURGE" else "ORD"
    return "AR-{}-{}-{}".format(tag, detection_date, event_id[:8])


@dataclass
class StateData:
    schema_version: str = SCHEMA_VERSION
    revision: int = 0
    events: Dict[str, dict] = field(default_factory=dict)
    reviews: Dict[str, dict] = field(default_factory=dict)
    rejections: Dict[str, dict] = field(default_factory=dict)
    alerts: Dict[str, dict] = field(default_factory=dict)
    seq_counters: Dict[str, Dict[str, int]] = field(default_factory=dict)
    checkpoints: Dict[str, dict] = field(default_factory=dict)
    source_outages: List[dict] = field(default_factory=list)
    coverage: Dict[str, dict] = field(default_factory=dict)
    last_run_utc: Optional[str] = None
    manual_actions: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "events": self.events,
            "reviews": self.reviews,
            "rejections": self.rejections,
            "alerts": self.alerts,
            "seq_counters": self.seq_counters,
            "checkpoints": self.checkpoints,
            "source_outages": self.source_outages,
            "coverage": self.coverage,
            "last_run_utc": self.last_run_utc,
            "manual_actions": self.manual_actions,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StateData":
        if not isinstance(data, dict):
            raise CorruptStateError("state must be a dict")
        version = data.get("schema_version", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise CorruptStateError("unsupported schema version: {}".format(version))
        for section in ("events", "reviews", "rejections", "alerts",
                        "seq_counters", "checkpoints", "coverage"):
            if not isinstance(data.get(section, {}), dict):
                raise CorruptStateError("state section '{}' corrupt".format(section))
        if not isinstance(data.get("source_outages", []), list):
            raise CorruptStateError("source_outages corrupt")
        if not isinstance(data.get("manual_actions", []), list):
            raise CorruptStateError("manual_actions corrupt")
        return cls(
            schema_version=version,
            revision=data.get("revision", 0),
            events=data.get("events", {}),
            reviews=data.get("reviews", {}),
            rejections=data.get("rejections", {}),
            alerts=data.get("alerts", {}),
            seq_counters=data.get("seq_counters", {}),
            checkpoints=data.get("checkpoints", {}),
            source_outages=data.get("source_outages", []),
            coverage=data.get("coverage", {}),
            last_run_utc=data.get("last_run_utc"),
            manual_actions=data.get("manual_actions", []),
        )

    def merge(self, other: "StateData") -> None:
        for eid, rec in other.events.items():
            if eid not in self.events or rec.get("at", "") > self.events[eid].get("at", ""):
                self.events[eid] = rec
        for eid, rec in other.reviews.items():
            if eid not in self.reviews or rec.get("recorded_at", "") > self.reviews[eid].get("recorded_at", ""):
                self.reviews[eid] = rec
        for eid, rec in other.rejections.items():
            if eid not in self.rejections or rec.get("at", "") > self.rejections[eid].get("at", ""):
                self.rejections[eid] = rec
        for aid, alert in other.alerts.items():
            if aid not in self.alerts:
                self.alerts[aid] = alert
            else:
                mine = self.alerts[aid]
                for i, other_part in enumerate(alert["parts"]):
                    if i < len(mine["parts"]):
                        my_part = mine["parts"][i]
                        if other_part["status"] in (PART_SENT, PART_DELIVERY_FAILED):
                            mine["parts"][i] = other_part
                        elif my_part["status"] not in (PART_SENT, PART_DELIVERY_FAILED):
                            if other_part.get("attempts", 0) > my_part.get("attempts", 0):
                                mine["parts"][i] = other_part
                mine["status"] = _alert_status_from_parts(mine["parts"])
                mine["updated_at"] = max(mine.get("updated_at", ""), alert.get("updated_at", ""))
        for module, dates in other.seq_counters.items():
            bucket = self.seq_counters.setdefault(module, {})
            for date, seq in dates.items():
                bucket[date] = max(bucket.get(date, 0), seq)
        for source, cp in other.checkpoints.items():
            mine = self.checkpoints.get(source)
            if mine is None:
                self.checkpoints[source] = cp
                continue
            # A checkpoint is a cursor: its fields (pubdate, guid, …) are
            # atomic. We must never stitch the watermark of one cursor to the
            # identifier of another, or the next scan silently skips or replays
            # events. Pick the newer cursor wholesale; pull only missing keys
            # from the loser via setdefault.
            if isinstance(mine, dict) and isinstance(cp, dict):
                mine_wm = mine.get("pubdate", "")
                cp_wm = cp.get("pubdate", "")
                if not isinstance(mine_wm, str):
                    mine_wm = ""
                if not isinstance(cp_wm, str):
                    cp_wm = ""
                if cp_wm > mine_wm:
                    merged = dict(cp)
                    for k, v in mine.items():
                        merged.setdefault(k, v)
                    self.checkpoints[source] = merged
                elif cp_wm == mine_wm:
                    merged = dict(mine)
                    for k, v in cp.items():
                        merged.setdefault(k, v)
                    self.checkpoints[source] = merged
                # else: mine_wm > cp_wm — keep mine unchanged.
            elif isinstance(mine, str) and isinstance(cp, str):
                self.checkpoints[source] = max(mine, cp)
            elif isinstance(cp, dict):
                # mine is non-dict, cp is dict — prefer dict (canonical shape).
                self.checkpoints[source] = cp
            # else: mine is dict, cp is str — keep mine (canonical shape).
        existing = {(o.get("source_id"), o.get("timestamp")) for o in self.source_outages}
        for outage in other.source_outages:
            key = (outage.get("source_id"), outage.get("timestamp"))
            if key not in existing:
                self.source_outages.append(outage)
                existing.add(key)
        for source, cov in other.coverage.items():
            if source not in self.coverage or cov.get("timestamp", "") > self.coverage[source].get("timestamp", ""):
                self.coverage[source] = cov
        seen = {(m.get("alert_id"), m.get("idx"), m.get("at")) for m in self.manual_actions}
        for action in other.manual_actions:
            key = (action.get("alert_id"), action.get("idx"), action.get("at"))
            if key not in seen:
                self.manual_actions.append(action)
                seen.add(key)
        if other.last_run_utc and (not self.last_run_utc or other.last_run_utc > self.last_run_utc):
            self.last_run_utc = other.last_run_utc
        self.revision = max(self.revision, other.revision)


class StateStore:
    def load(self) -> Tuple[StateData, Optional[str]]:
        raise NotImplementedError

    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        raise NotImplementedError


class LocalStateStore(StateStore):
    def __init__(self, path: str):
        self.path = path

    def load(self) -> Tuple[StateData, Optional[str]]:
        if not os.path.exists(self.path):
            return StateData(), None
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return StateData.from_dict(json.load(f)), None
        except (json.JSONDecodeError, OSError, CorruptStateError) as exc:
            raise CorruptStateError("corrupt state at {}: {}".format(self.path, exc))

    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        if len(payload) > MAX_STATE_BYTES:
            raise StateSizeExceeded(
                "state size {} exceeds limit {}".format(len(payload), MAX_STATE_BYTES))
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        return True


class GitHubStateStore(StateStore):
    def __init__(self, repo: str, path: str, token: str, branch: str = "main"):
        self.repo = repo
        self.path = path
        self.token = token
        self.branch = branch
        self.api_url = "https://api.github.com/repos/{}/contents/{}".format(repo, path)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": "token {}".format(self.token),
            "Accept": "application/vnd.github.v3+json",
        }

    def load(self) -> Tuple[StateData, Optional[str]]:
        url = "{}?ref={}".format(self.api_url, self.branch)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            sha = data["sha"]
            content = base64.b64decode(data["content"]).decode("utf-8")
            return StateData.from_dict(json.loads(content)), sha
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return StateData(), None
            raise StateError("GitHub load failed: {}".format(exc))
        except (json.JSONDecodeError, KeyError, CorruptStateError) as exc:
            raise CorruptStateError("corrupt state from GitHub: {}".format(exc))

    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        if len(payload) > MAX_STATE_BYTES:
            raise StateSizeExceeded(
                "state size {} exceeds limit {}".format(len(payload), MAX_STATE_BYTES))
        body = {
            "message": "Update state (revision {})".format(state.revision),
            "content": base64.b64encode(payload).decode("ascii"),
            "branch": self.branch,
        }
        if expected_sha:
            body["sha"] = expected_sha
        req = urllib.request.Request(
            self.api_url, data=json.dumps(body).encode("utf-8"),
            headers=dict(self._headers(), **{"Content-Type": "application/json"}),
            method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as exc:
            if exc.code in (409, 422):
                return False
            raise StateError("GitHub save failed: {}".format(exc))


class Outbox:
    def __init__(self, store: StateStore, guard: LockGuard, dry_run: bool = False):
        require_lock(guard)
        self.store = store
        self.guard = guard
        self.dry_run = bool(dry_run)
        self.state: Optional[StateData] = None
        self.sha: Optional[str] = None

    def load(self) -> None:
        require_lock(self.guard)
        self.state, self.sha = self.store.load()

    def save(self) -> None:
        require_lock(self.guard)
        if self.state is None:
            raise StateError("outbox not loaded")
        if self.dry_run and isinstance(self.store, LocalStateStore):
            return
        for _attempt in range(MAX_RETRIES):
            self.state.revision += 1
            if self.store.save(self.state, self.sha):
                _, self.sha = self.store.load()
                return
            other_state, other_sha = self.store.load()
            self.state.merge(other_state)
            self.sha = other_sha
        raise StateError("state save failed after {} retries".format(MAX_RETRIES))

    def is_duplicate(self, event_id: str) -> bool:
        require_lock(self.guard)
        return event_id in self.state.events

    def record_event(self, event_id: str, module: str, outcome: str, detail: dict) -> None:
        require_lock(self.guard)
        self.state.events[event_id] = {
            "module": module, "outcome": outcome, "detail": detail, "at": _now_iso()}
        self.save()

    def add_review(self, event_id: str, payload: dict) -> None:
        require_lock(self.guard)
        record = dict(payload)
        record["event_id"] = event_id
        record["recorded_at"] = _now_iso()
        self.state.reviews[event_id] = record
        self.save()

    def add_rejection(self, event_id: str, reason: str) -> None:
        require_lock(self.guard)
        self.state.rejections[event_id] = {"reason": reason, "at": _now_iso()}
        self.save()

    def create_alert(self, alert_id: str, event_id: str, parts: List[str]) -> None:
        require_lock(self.guard)
        if alert_id in self.state.alerts:
            existing = self.state.alerts[alert_id]
            if [p["text"] for p in existing["parts"]] == parts:
                return
            raise AlertCollision("alert {} already exists with different content".format(alert_id))
        self.state.alerts[alert_id] = {
            "event_id": event_id,
            "status": ALERT_QUEUED,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "parts": [
                {"idx": i, "total": len(parts), "text": text, "status": PART_PENDING,
                 "message_id": None, "attempts": 0, "detail": ""}
                for i, text in enumerate(parts)
            ],
        }
        self.save()

    def mark_part(self, alert_id: str, idx: int, status: str,
                  message_id: Optional[int] = None, detail: str = "") -> None:
        require_lock(self.guard)
        alert = self.state.alerts.get(alert_id)
        if alert is None:
            raise StateError("unknown alert {}".format(alert_id))
        if idx >= len(alert["parts"]):
            raise StateError("invalid part index {}".format(idx))
        part = alert["parts"][idx]
        if part["status"] == PART_SENT and status != PART_SENT:
            raise StateError("cannot change terminal state SENT to {}".format(status))
        if part["status"] == PART_DELIVERY_FAILED and status != PART_DELIVERY_FAILED:
            raise StateError("cannot change terminal state DELIVERY_FAILED to {}".format(status))
        part["status"] = status
        if status == PART_SENDING:
            part["attempts"] += 1
        if message_id is not None:
            part["message_id"] = message_id
        part["detail"] = detail
        alert["status"] = _alert_status_from_parts(alert["parts"])
        alert["updated_at"] = _now_iso()
        self.save()

    def get_alert(self, alert_id: str) -> Optional[dict]:
        require_lock(self.guard)
        return self.state.alerts.get(alert_id)

    def unknown_parts(self) -> List[str]:
        require_lock(self.guard)
        out = []
        for aid, alert in self.state.alerts.items():
            for part in alert["parts"]:
                if part["status"] == PART_DELIVERY_UNKNOWN:
                    out.append("{}#{}".format(aid, part["idx"]))
        return out

    def reconcile_after_restart(self) -> List[str]:
        require_lock(self.guard)
        downgraded = []
        for aid, alert in self.state.alerts.items():
            changed = False
            for part in alert["parts"]:
                if part["status"] == PART_SENDING:
                    part["status"] = PART_DELIVERY_UNKNOWN
                    downgraded.append("{}#{}".format(aid, part["idx"]))
                    changed = True
            if changed:
                alert["status"] = _alert_status_from_parts(alert["parts"])
                alert["updated_at"] = _now_iso()
        if downgraded:
            self.save()
        return downgraded

    def record_manual_action(self, alert_id: str, idx: int, resolution: str,
                             actor: str, reason: str,
                             message_id: Optional[int]) -> None:
        require_lock(self.guard)
        alert = self.state.alerts.get(alert_id)
        if alert is None:
            raise StateError("unknown alert {}".format(alert_id))
        if idx >= len(alert["parts"]):
            raise StateError("invalid part index {}".format(idx))
        part = alert["parts"][idx]
        if part["status"] != PART_DELIVERY_UNKNOWN:
            raise StateError(
                "manual resolution only applies to DELIVERY_UNKNOWN parts, not {}".format(
                    part["status"]))
        if resolution == PART_SENT:
            if message_id is None:
                raise StateError("marking SENT manually requires the observed message_id")
            part["status"] = PART_SENT
            part["message_id"] = message_id
        elif resolution == PART_PENDING:
            part["status"] = PART_PENDING
            part["message_id"] = None
        else:
            raise StateError("unsupported manual resolution: {}".format(resolution))
        part["detail"] = "manual: {} by {}".format(reason, actor)
        alert["status"] = _alert_status_from_parts(alert["parts"])
        alert["updated_at"] = _now_iso()
        self.state.manual_actions.append({
            "alert_id": alert_id, "idx": idx, "resolution": resolution,
            "actor": actor, "reason": reason, "message_id": message_id,
            "at": _now_iso(),
        })
        self.save()


def deliver_alert(outbox: Outbox, alert_id: str, transport: Any) -> str:
    alert = outbox.get_alert(alert_id)
    if alert is None:
        raise StateError("unknown alert {}".format(alert_id))
    for part in alert["parts"]:
        idx = part["idx"]
        if part["status"] in (PART_SENT, PART_DELIVERY_UNKNOWN, PART_DELIVERY_FAILED):
            continue
        if part["attempts"] >= MAX_RETRIES:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_FAILED,
                             detail="attempt budget exhausted")
            continue
        outbox.mark_part(alert_id, idx, PART_SENDING)
        try:
            result = transport.send(part["text"])
        except Exception as exc:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_UNKNOWN,
                             detail="ambiguous transport: {}".format(type(exc).__name__))
            continue
        if result.outcome == OUTCOME_SENT and result.message_id is not None:
            outbox.mark_part(alert_id, idx, PART_SENT, message_id=int(result.message_id))
        elif result.outcome == OUTCOME_RETRYABLE:
            outbox.mark_part(alert_id, idx, PART_PENDING, detail=result.detail)
        elif result.outcome == OUTCOME_PERMANENT:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_FAILED, detail=result.detail)
        else:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_UNKNOWN, detail=result.detail)
    return outbox.get_alert(alert_id)["status"]


__all__ = [
    "SCHEMA_VERSION", "MAX_STATE_BYTES", "MAX_RETRIES",
    "PART_PENDING", "PART_SENDING", "PART_SENT",
    "PART_DELIVERY_UNKNOWN", "PART_DELIVERY_FAILED",
    "ALERT_QUEUED", "ALERT_IN_PROGRESS", "ALERT_PARTIAL",
    "ALERT_DELIVERY_CONFIRMED", "ALERT_FAILED", "ALERT_DELIVERY_UNKNOWN",
    "OUTCOME_SENT", "OUTCOME_RETRYABLE", "OUTCOME_PERMANENT", "OUTCOME_UNKNOWN",
    "StateError", "CorruptStateError", "AlertCollision", "StateSizeExceeded",
    "generate_alert_id", "StateData", "StateStore", "LocalStateStore",
    "GitHubStateStore", "Outbox", "deliver_alert",
]