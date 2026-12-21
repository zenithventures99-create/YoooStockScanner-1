#!/usr/bin/env python3
"""Walk the ledger audit chain and exit non-zero on any break."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha.ledger import GENESIS_HASH  # noqa: E402


def default_db() -> str:
    return str(os.environ.get("ARTHA_LEDGER_DB") or
               (str(os.environ.get("STATE_PATH", "state.json")) + ".sqlite3"))


def verify(db_path: str) -> tuple:
    """Return ``(ok, issues)`` for the chain stored in ``db_path``."""
    path = Path(db_path)
    if not path.is_file():
        return True, []
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT seq, prev_hash, action, entity_id, ts, hash "
            "FROM audit_log ORDER BY seq").fetchall()
    except sqlite3.OperationalError as exc:
        return False, ["audit_log unreadable: {}".format(exc)]
    finally:
        conn.close()
    expected_prev = GENESIS_HASH
    issues = []
    for seq, prev_hash, action, entity_id, ts, digest in rows:
        if prev_hash != expected_prev:
            issues.append("seq {}: prev_hash does not match chain".format(seq))
        recomputed = hashlib.sha256(
            (str(prev_hash) + str(action) + str(entity_id) + str(ts)).encode("utf-8")
        ).hexdigest()
        if recomputed != digest:
            issues.append("seq {}: hash mismatch".format(seq))
        expected_prev = digest
    return not issues, issues


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    db_path = args[0] if args else default_db()
    ok, issues = verify(db_path)
    print(json.dumps({"ok": ok, "db": db_path, "rows_checked": len(issues) if not ok else "all",
                      "issues": issues}, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
