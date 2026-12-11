"""Dump the REAL XBRL taxonomy from live NSE integrated filings.
Plain urllib. No impersonation. Confirms element names before mapping.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from artha.acquire import xbrl

UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)"}
FEED = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"


def get(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def main() -> int:
    try:
        feed = get(FEED)
    except Exception as exc:
        print("FEED FETCH FAILED:", type(exc).__name__, str(exc)[:150])
        return 1
    root = ET.fromstring(feed)
    urls = []
    for it in root.iter("item"):
        el = it.find("link")
        if el is not None and el.text and el.text.strip().endswith(".xml"):
            urls.append(el.text.strip())
    print("XBRL candidates:", len(urls))
    if not urls:
        print("No .xml links in feed. Nothing to discover.")
        return 1
    for u in urls[:3]:
        print("=" * 90)
        print(u)
        try:
            raw = get(u)
        except Exception as exc:
            print("  FETCH FAILED:", type(exc).__name__, str(exc)[:150])
            continue
        try:
            d = xbrl.describe(raw)
        except Exception as exc:
            print("  DESCRIBE FAILED:", type(exc).__name__, str(exc)[:150])
            continue
        print("UNITS:", json.dumps(d["units"]))
        print("FACT_NAMES:", json.dumps(d["fact_names"], indent=1))
        print("CONTEXTS:", json.dumps(d["contexts"], indent=1))
        print("SAMPLE:", json.dumps(d["sample_facts"][:20], indent=1))
        print("EXTRACT:", json.dumps(xbrl.extract(raw), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())