#!/usr/bin/env python3
"""Re-parse quarantined artefacts with today's parser logic."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha.ledger import LedgerStore  # noqa: E402
from artha import quarantine  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Reprocess Artha quarantine rows")
    parser.add_argument("--db", default=None, help="ledger sqlite path")
    parser.add_argument("--quarantine-dir", default=None, help="quarantine directory")
    parser.add_argument("--limit", type=int, default=None, help="max rows to attempt")
    parser.add_argument("--force", action="store_true", help="retry non-PENDING rows too")
    args = parser.parse_args(argv)

    db = args.db or str(os.environ.get("ARTHA_LEDGER_DB") or
                        (str(os.environ.get("STATE_PATH", "state.json")) + ".sqlite3"))
    root = args.quarantine_dir or os.environ.get("ARTHA_QUARANTINE_DIR", "quarantine")
    ledger = LedgerStore(db)
    try:
        result = quarantine.reprocess_pending(ledger, root=root,
                                              limit=args.limit, force=args.force)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["missing"] == 0 else 1
    finally:
        ledger.close()


if __name__ == "__main__":
    sys.exit(main())
