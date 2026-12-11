"""Three decisive probes: NSE date params, full XBRL contexts, BSE item schema.
Read-only. Plain urllib. 403 is reported, never bypassed.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
FIN = "https://www.nseindia.com/api/corporates-financial-results?index=equities&period=Quarterly"
RES_RSS = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"
BSE = "https://www.bseindia.com/data/xml/announcements.xml"


def get(u, t=40):
    try:
        r = urllib.request.Request(u, headers=UA)
        with urllib.request.urlopen(r, timeout=t) as x:
            return x.status, x.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:
        return "ERR:" + type(e).__name__, b""


def probe_a():
    print("=" * 90)
    print("A) NSE results JSON: does it accept date ranges?")
    variants = [
        ("baseline", FIN),
        ("from_to_dec2026", FIN + "&from_date=01-12-2026&to_date=12-12-2026"),
        ("from_to_dec2025", FIN + "&from_date=01-12-2025&to_date=12-12-2025"),
        ("csv_name_style", FIN + "&fromDate=01-12-2025&toDate=12-12-2025"),
    ]
    for label, u in variants:
        st, body = get(u)
        if not body:
            print("  {:<18} HTTP {}  no body".format(label, st))
            continue
        try:
            d = json.loads(body)
            rows = d if isinstance(d, list) else d.get("data", [])
        except Exception:
            print("  {:<18} HTTP {}  unparseable".format(label, st))
            continue
        dates = sorted(str(r.get("broadCastDate") or "") for r in rows
                       if isinstance(r, dict))
        print("  {:<18} HTTP {}  rows={:<5} oldest={}  newest={}".format(
            label, st, len(rows), dates[0][:20] if dates else "-",
            dates[-1][:20] if dates else "-"))


def probe_b():
    print("=" * 90)
    print("B) FULL XBRL contexts + revenue/PAT facts (no 20-item cut)")
    st, body = get(RES_RSS)
    if not body:
        print("  RSS HTTP", st)
        return
    root = ET.fromstring(body)
    urls = []
    for it in root.iter("item"):
        el = it.find("link")
        if el is not None and el.text and el.text.strip().endswith(".xml"):
            urls.append(el.text.strip())
    print("  candidates:", len(urls))
    for u in urls[:2]:
        print("-" * 90)
        print(" ", u[:110])
        st, raw = get(u)
        if not raw:
            print("   HTTP", st)
            continue
        try:
            r = ET.fromstring(raw)
        except Exception as e:
            print("   parse error", type(e).__name__)
            continue
        print("   ALL CONTEXTS:")
        for el in r.iter():
            if el.tag.split("}")[-1] != "context":
                continue
            s = e2 = i2 = None
            dims = []
            for sub in el.iter():
                ln = sub.tag.split("}")[-1]
                if ln == "startDate":
                    s = (sub.text or "").strip()
                elif ln == "endDate":
                    e2 = (sub.text or "").strip()
                elif ln == "instant":
                    i2 = (sub.text or "").strip()
                elif ln in ("explicitMember", "typedMember"):
                    dims.append((sub.text or "").strip())
            print("     id={:<28} {} -> {}  inst={}  dims={}".format(
                el.get("id") or "?", s or "-", e2 or "-", i2 or "-",
                ",".join(d for d in dims if d) or "none"))
        print("   REVENUE / PROFIT / EXCEPTIONAL FACTS:")
        for el in r.iter():
            ln = el.tag.split("}")[-1]
            if not any(k in ln for k in ("Revenue", "ProfitLoss", "Exceptional",
                                         "NatureOfReport", "TypeOfReportingPeriod")):
                continue
            txt = (el.text or "").strip()
            if not txt:
                continue
            print("     {:<52} ctx={:<24} unit={} val={}".format(
                ln[:52], el.get("contextRef") or "-", el.get("unitRef") or "-", txt[:40]))


def probe_c():
    print("=" * 90)
    print("C) BSE raw item schema (is <description> the subject?)")
    st, body = get(BSE)
    if not body:
        print("  HTTP", st)
        return
    root = ET.fromstring(body)
    n = 0
    for it in root.iter("item"):
        print("-" * 90)
        print(ET.tostring(it, encoding="unicode")[:900])
        n += 1
        if n >= 4:
            break


if __name__ == "__main__":
    probe_a()
    probe_b()
    probe_c()