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

SCHEMA_VERSION: str = "1.0"
MAX_STATE_BYTES: int = 4_500_000
MAX_RETRIES: int = 3

PART_PENDING, PART_SENDING, PART_SENT = "PENDING", "SENDING", "SENT"
PART_DELIVERY_UNKNOWN, PART_DELIVERY_FAILED = "DELIVERY_UNKNOWN", "DELIVERY_FAILED"
ALERT_QUEUED, ALERT_IN_PROGRESS, ALERT_PARTIAL = "QUEUED", "IN_PROGRESS", "PARTIAL"
ALERT_DELIVERY_CONFIRMED, ALERT_FAILED, ALERT_DELIVERY_UNKNOWN = "DELIVERY_CONFIRMED", "FAILED", "DELIVERY_UNKNOWN"
OUTCOME_SENT, OUTCOME_RETRYABLE, OUTCOME_PERMANENT, OUTCOME_UNKNOWN = "SENT", "FAILED_RETRYABLE", "FAILED_PERMANENT", "DELIVERY_UNKNOWN"

class StateError(RuntimeError): pass
class CorruptStateError(StateError): pass
class AlertCollision(StateError): pass
class StateSizeExceeded(StateError): pass

def _now_iso() -> str: return datetime.now(timezone.utc).isoformat()

def _alert_status_from_parts(parts: List[dict]) -> str:
    statuses = {p["status"] for p in parts}
    if statuses == {PART_SENT}: return ALERT_DELIVERY_CONFIRMED
    if PART_DELIVERY_UNKNOWN in statuses: return ALERT_DELIVERY_UNKNOWN
    if statuses == {PART_DELIVERY_FAILED}: return ALERT_FAILED
    if PART_SENT in statuses: return ALERT_PARTIAL
    if PART_SENDING in statuses: return ALERT_IN_PROGRESS
    return ALERT_QUEUED

def generate_alert_id(module: str, event_id: str, detection_date: str) -> str:
    tag = "PEAD" if module == "RESULTS_SURGE" else "ORD"
    return f"AR-{tag}-{detection_date}-{event_id[:8]}"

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
    last_run_utc: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version, "revision": self.revision,
            "events": self.events, "reviews": self.reviews, "rejections": self.rejections,
            "alerts": self.alerts, "seq_counters": self.seq_counters,
            "checkpoints": self.checkpoints, "last_run_utc": self.last_run_utc,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StateData":
        if not isinstance(data, dict): raise CorruptStateError("state must be a dict")
        if data.get("schema_version") != SCHEMA_VERSION: raise CorruptStateError("unsupported schema version")
        return cls(
            schema_version=data["schema_version"], revision=data.get("revision", 0),
            events=data.get("events", {}), reviews=data.get("reviews", {}),
            rejections=data.get("rejections", {}), alerts=data.get("alerts", {}),
            seq_counters=data.get("seq_counters", {}), checkpoints=data.get("checkpoints", {}),
            last_run_utc=data.get("last_run_utc"),
        )

    def merge(self, other: "StateData") -> None:
        for eid, rec in other.events.items():
            if eid not in self.events or rec.get("at", "") > self.events[eid].get("at", ""): self.events[eid] = rec
        for eid, rec in other.reviews.items(): self.reviews[eid] = rec
        for eid, rec in other.rejections.items(): self.rejections[eid] = rec
        for aid, alert in other.alerts.items():
            if aid not in self.alerts: self.alerts[aid] = alert
            else:
                my_alert = self.alerts[aid]
                for i, other_part in enumerate(alert["parts"]):
                    if i < len(my_alert["parts"]):
                        if other_part["status"] in (PART_SENT, PART_DELIVERY_FAILED): my_alert["parts"][i] = other_part
                my_alert["status"] = _alert_status_from_parts(my_alert["parts"])
        self.revision = max(self.revision, other.revision)

class LocalStateStore:
    def __init__(self, path: str): self.path = path
    def load(self) -> Tuple[StateData, Optional[str]]:
        if not os.path.exists(self.path): return StateData(), None
        try:
            with open(self.path, "r", encoding="utf-8") as f: return StateData.from_dict(json.load(f)), None
        except Exception as exc: raise CorruptStateError(f"corrupt state at {self.path}: {exc}")
    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        if len(payload) > MAX_STATE_BYTES: raise StateSizeExceeded("state exceeds MAX_STATE_BYTES")
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f: f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, self.path)
        return True

class GitHubStateStore:
    def __init__(self, repo: str, path: str, token: str, branch: str = "artha-state"):
        self.repo, self.path, self.token, self.branch = repo, path, token, branch
        self.api_url = f"https://api.github.com/repos/{repo}/contents/{path}"

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

    def load(self) -> Tuple[StateData, Optional[str]]:
        url = f"{self.api_url}?ref={self.branch}"
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                sha = data["sha"]
                content = base64.b64decode(data["content"]).decode("utf-8")
                return StateData.from_dict(json.loads(content)), sha
        except urllib.error.HTTPError as exc:
            if exc.code == 404: return StateData(), None
            raise StateError(f"GitHub load failed: {exc}")
        except Exception as exc: raise CorruptStateError(f"corrupt state from GitHub: {exc}")

    def save(self, state: StateData, expected_sha: Optional[str]) -> bool:
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        if len(payload) > MAX_STATE_BYTES: raise StateSizeExceeded("state exceeds MAX_STATE_BYTES")
        body = {"message": f"Update state (rev {state.revision})", "content": base64.b64encode(payload).decode("ascii"), "branch": self.branch}
        if expected_sha: body["sha"] = expected_sha
        req = urllib.request.Request(self.api_url, data=json.dumps(body).encode("utf-8"), headers={**self._headers(), "Content-Type": "application/json"}, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=30): return True
        except urllib.error.HTTPError as exc:
            if exc.code in (409, 422): return False
            raise StateError(f"GitHub save failed: {exc}")

class Outbox:
    def __init__(self, store, guard: LockGuard):
        require_lock(guard)
        self.store, self.guard, self.state, self.sha = store, guard, None, None

    def load(self) -> None:
        require_lock(self.guard)
        self.state, self.sha = self.store.load()

    def save(self) -> None:
        require_lock(self.guard)
        if self.state is None: raise StateError("outbox not loaded")
        for attempt in range(MAX_RETRIES):
            self.state.revision += 1
            if self.store.save(self.state, self.sha):
                _, self.sha = self.store.load()
                return
            other_state, other_sha = self.store.load()
            self.state.merge(other_state)
            self.sha = other_sha
        raise StateError(f"state save failed after {MAX_RETRIES} retries")

    def is_duplicate(self, event_id: str) -> bool:
        require_lock(self.guard)
        return event_id in self.state.events

    def record_event(self, event_id: str, module: str, outcome: str, detail: dict) -> None:
        require_lock(self.guard)
        self.state.events[event_id] = {"module": module, "outcome": outcome, "detail": detail, "at": _now_iso()}
        self.save()

    def add_review(self, event_id: str, payload: dict) -> None:
        require_lock(self.guard)
        record = dict(payload); record["event_id"] = event_id; record["recorded_at"] = _now_iso()
        self.state.reviews[event_id] = record
        self.save()

    def add_rejection(self, event_id: str, reason: str) -> None:
        require_lock(self.guard)
        self.state.rejections[event_id] = {"reason": reason, "at": _now_iso()}
        self.save()

    def create_alert(self, alert_id: str, event_id: str, parts: List[str]) -> None:
        require_lock(self.guard)
        if alert_id in self.state.alerts:
            if [p["text"] for p in self.state.alerts[alert_id]["parts"]] == parts: return
            raise AlertCollision(f"alert {alert_id} already exists with different content")
        self.state.alerts[alert_id] = {
            "event_id": event_id, "status": ALERT_QUEUED, "created_at": _now_iso(), "updated_at": _now_iso(),
            "parts": [{"idx": i, "total": len(parts), "text": text, "status": PART_PENDING, "message_id": None, "attempts": 0, "detail": ""} for i, text in enumerate(parts)],
        }
        self.save()

    def mark_part(self, alert_id: str, idx: int, status: str, message_id: Optional[int] = None, detail: str = "") -> None:
        require_lock(self.guard)
        alert = self.state.alerts.get(alert_id)
        if not alert or idx >= len(alert["parts"]): raise StateError("invalid alert/part")
        part = alert["parts"][idx]
        if part["status"] == PART_SENT and status != PART_SENT: raise StateError("cannot change terminal state SENT")
        part["status"] = status
        if status == PART_SENDING: part["attempts"] += 1
        if message_id is not None: part["message_id"] = message_id
        part["detail"] = detail
        alert["status"] = _alert_status_from_parts(alert["parts"])
        alert["updated_at"] = _now_iso()
        self.save()

    def get_alert(self, alert_id: str) -> Optional[dict]:
        require_lock(self.guard)
        return self.state.alerts.get(alert_id)

    def unknown_parts(self) -> List[str]:
        require_lock(self.guard)
        return [f"{aid}#{p['idx']}" for aid, alert in self.state.alerts.items() for p in alert["parts"] if p["status"] == PART_DELIVERY_UNKNOWN]

    def reconcile_after_restart(self) -> List[str]:
        require_lock(self.guard)
        downgraded = []
        for aid, alert in self.state.alerts.items():
            changed = False
            for part in alert["parts"]:
                if part["status"] == PART_SENDING:
                    part["status"] = PART_DELIVERY_UNKNOWN
                    downgraded.append(f"{aid}#{part['idx']}")
                    changed = True
            if changed:
                alert["status"] = _alert_status_from_parts(alert["parts"])
                alert["updated_at"] = _now_iso()
        if downgraded: self.save()
        return downgraded

def deliver_alert(outbox: Outbox, alert_id: str, transport: Any) -> str:
    alert = outbox.get_alert(alert_id)
    if not alert: raise StateError(f"unknown alert {alert_id}")
    for part in alert["parts"]:
        idx = part["idx"]
        if part["status"] in (PART_SENT, PART_DELIVERY_UNKNOWN, PART_DELIVERY_FAILED): continue
        if part["attempts"] >= MAX_RETRIES:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_FAILED, detail="attempt budget exhausted"); continue
        outbox.mark_part(alert_id, idx, PART_SENDING)
        try:
            result = transport.send(part["text"])
        except Exception as exc:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_UNKNOWN, detail=f"ambiguous transport: {type(exc).__name__}"); continue
        if result.outcome == OUTCOME_SENT and result.message_id is not None:
            outbox.mark_part(alert_id, idx, PART_SENT, message_id=int(result.message_id))
        elif result.outcome == OUTCOME_RETRYABLE:
            outbox.mark_part(alert_id, idx, PART_PENDING, detail=result.detail)
        elif result.outcome == OUTCOME_PERMANENT:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_FAILED, detail=result.detail)
        else:
            outbox.mark_part(alert_id, idx, PART_DELIVERY_UNKNOWN, detail=result.detail)
    return outbox.get_alert(alert_id)["status"]