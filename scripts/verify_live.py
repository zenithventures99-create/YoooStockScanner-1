"""Decisive source probes + live acquisition. Plain urllib, no impersonation.
Answers: (A) does NSE results JSON accept date ranges? (B) why is PAT null in
XBRL and is a prior-year quarter context present? (C) does the BSE XML item
carry the announcement subject in <description>?
"""
from __future__ import annotations

import json
import sys
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
FIN = ("https://www.nseindia.com/api/corporates-financial-results"
       "?index=equities&period=Quarterly")
RES_RSS = "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml"
BSE = "https://www.bseindia.com/data/xml/announcements.xml"


def get(url, timeout=40):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:
        return "ERR:" + type(e).__name__, b""


def local(tag):
    return tag.split("}")[-1]


def probe_a():
    print("=" * 90)
    print("A) NSE results JSON: date-range support")
    variants = [
        ("baseline", FIN),
        ("dec2026", FIN + "&from_date=01-12-2026&to_date=12-12-2026"),
        ("dec2025", FIN + "&from_date=01-12-2025&to_date=12-12-2025"),
        ("camel", FIN + "&fromDate=01-12-2025&toDate=12-12-2025"),
    ]
    for label, u in variants:
        st, body = get(u)
        if not body:
            print("  {:<8} HTTP {}  no body".format(label, st))
            continue
        try:
            d = json.loads(body)
            rows = d if isinstance(d, list) else d.get("data", [])
        except Exception:
            print("  {:<8} HTTP {}  unparseable".format(label, st))
            continue
        dates = sorted(str(r.get("broadCastDate") or "") for r in rows
                       if isinstance(r, dict))
        print("  {:<8} HTTP {} rows={:<5} oldest={} newest={}".format(
            label, st, len(rows),
            dates[0][:20] if dates else "-", dates[-1][:20] if dates else "-"))


def probe_b():
    print("=" * 90)
    print("B) XBRL: full contexts + every profit/revenue/exceptional fact")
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
            if local(el.tag) != "context":
                continue
            s = e2 = i2 = None
            dims = []
            for sub in el.iter():
                ln = local(sub.tag)
                if ln == "startDate":
                    s = (sub.text or "").strip()
                elif ln == "endDate":
                    e2 = (sub.text or "").strip()
                elif ln == "instant":
                    i2 = (sub.text or "").strip()
                elif ln in ("explicitMember", "typedMember"):
                    dims.append((sub.text or "").strip())
            print("     {:<26} {} -> {} inst={} dims={}".format(
                el.get("id") or "?", s or "-", e2 or "-", i2 or "-",
                ",".join(x for x in dims if x) or "none"))
        print("   PROFIT / REVENUE / EXCEPTIONAL FACTS (all contexts):")
        n = 0
        for el in r.iter():
            ln = local(el.tag)
            low = ln.lower()
            if not ("profit" in low or "revenuefromoperations" in low
                    or "exceptional" in low):
                continue
            txt = (el.text or "").strip()
            if not txt or not el.get("contextRef"):
                continue
            print("     {:<52} ctx={:<22} unit={:<12} val={}".format(
                ln[:52], el.get("contextRef"), el.get("unitRef") or "-", txt[:28]))
            n += 1
            if n >= 40:
                break
        print("   unit defs:", {el.get("id"): [m.text for m in el.iter()
                                               if local(m.tag) == "measure"]
                                for el in r.iter() if local(el.tag) == "unit"})


def probe_c():
    print("=" * 90)
    print("C) BSE XML raw items (is <description> the subject?)")
    st, body = get(BSE)
    if not body:
        print("  HTTP", st)
        return
    root = ET.fromstring(body)
    n = 0
    for it in root.iter("item"):
        print("-" * 90)
        print(ET.tostring(it, encoding="unicode")[:800])
        n += 1
        if n >= 3:
            break


def live():
    print("=" * 90)
    print("LIVE ACQUISITION SUMMARY")
    try:
        sys.path.insert(0, ".")
        from artha.acquire import nse, bse
        from artha.state import StateData
    except Exception:
        print("IMPORT FAILED:")
        print(traceback.format_exc())
        return
    now = datetime.now(IST)
    st = StateData()
    st.checkpoints["acq_v2"] = {
        s: {"watermark": (now - timedelta(hours=72)).isoformat()}
        for s in ("nse", "bse")}
    for name, fn in (("nse", nse.fetch_announcements), ("bse", bse.fetch_announcements)):
        try:
            r = fn(now, st)
            print("{} ok={} complete={} seen={} fetched={} parsed={} figures={} "
                  "pead={} bo={}".format(
                      name, r.get("ok"), r.get("complete"), r.get("seen"),
                      r.get("fetched"), r.get("parsed"), r.get("figures"),
                      r.get("pead"), r.get("bo")))
        except Exception:
            print("{} RAISED:".format(name))
            print(traceback.format_exc())


if __name__ == "__main__":
    probe_a()
    probe_b()
    probe_c()
    live()
    print("Done. 403s are reported, never bypassed.") 