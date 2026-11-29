"""Authoritative single-writer lock for Project Artha.
POSIX flock-based. Fails closed when unavailable.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Dict, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]


class LockUnavailable(RuntimeError):
    """The lock cannot be established. Fail closed."""


class LockHeld(LockUnavailable):
    """Another writer holds the lock. Retry later or fail the run."""


@dataclass
class LockGuard:
    path: str
    fd: int
    held: bool = True


_HELD: Dict[str, LockGuard] = {}


def held_paths() -> tuple:
    return tuple(sorted(_HELD))


def require_lock(guard: Optional[LockGuard]) -> None:
    if guard is None or not isinstance(guard, LockGuard) or not guard.held:
        raise LockUnavailable("state mutation attempted without a held lock guard")
    if _HELD.get(guard.path) is not guard:
        raise LockUnavailable("lock guard is not the authoritative holder for " + guard.path)


def _diagnostics() -> dict:
    info: dict = {
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "acquired_at": time.time(),
        "boot_id": None,
        "process_start_ticks": None,
    }
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as fh:
            info["boot_id"] = fh.read().strip()
    except OSError:
        pass
    try:
        with open("/proc/self/stat", "r", encoding="ascii") as fh:
            fields = fh.read().rsplit(")", 1)[-1].split()
            if len(fields) >= 20:
                info["process_start_ticks"] = fields[19]
    except (OSError, IndexError):
        pass
    return info


class StateLock:
    def __init__(self, path: str) -> None:
        if not isinstance(path, str) or not path:
            raise LockUnavailable("lock path must be a non-empty string")
        self.path = path
        self._guard: Optional[LockGuard] = None

    def __enter__(self) -> LockGuard:
        if fcntl is None:
            raise LockUnavailable(
                "POSIX fcntl unavailable on this platform; single-writer "
                "enforcement cannot be guaranteed. Failing closed."
            )
        if self.path in _HELD:
            raise LockUnavailable("re-entrant acquisition refused; the run must hold one guard")
        parent = os.path.dirname(os.path.abspath(self.path))
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise LockUnavailable("cannot create lock directory: {}".format(exc))
        flags = os.O_CREAT | os.O_RDWR
        flags |= getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except PermissionError as exc:
            raise LockUnavailable("permission denied opening lock: {}".format(exc))
        except OSError as exc:
            raise LockUnavailable("cannot open lock file: {}".format(exc))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LockHeld("state lock held by another writer: " + self.path)
        except PermissionError as exc:
            os.close(fd)
            raise LockUnavailable("permission denied acquiring lock: {}".format(exc))
        except OSError as exc:
            os.close(fd)
            raise LockUnavailable("cannot acquire advisory lock: {}".format(exc))
        try:
            payload = json.dumps(_diagnostics(), sort_keys=True).encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.fsync(fd)
        except OSError:
            pass
        guard = LockGuard(self.path, fd, True)
        _HELD[self.path] = guard
        self._guard = guard
        return guard

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        guard = self._guard
        if guard is None:
            return
        guard.held = False
        _HELD.pop(self.path, None)
        if fcntl is not None:
            try:
                fcntl.flock(guard.fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(guard.fd)
        except OSError:
            pass
        self._guard = None


__all__ = [
    "LockUnavailable",
    "LockHeld",
    "LockGuard",
    "held_paths",
    "require_lock",
    "StateLock",
]