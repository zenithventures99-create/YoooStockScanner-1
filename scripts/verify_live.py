"""Permitted-HTTP source validation + live acquisition + XBRL schema discovery.
No impersonation. 403 is reported, never bypassed. Prints disambiguation so one
log reveals which bytes are actually on disk.
"""
from __future__ import annotations

import collections
import hashlib
import os
import sys
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research)", "Accept": "*/*"}
IST = timezone(timedelta(hours=5, minutes=30))


def sha(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:12]
    except OSError:
        return "MISSING"


def disambiguate():
    print("=" * 100)
    print("DISAMBIGUATION (which bytes are live on disk)")
    print("=" * 100)
    for f in ("artha/acquire/nse.py", "artha/acquire/bse.py",
              "artha/acquire/__init__.py", "artha/acquire/parser.py",
              "artha/engines/__init__.py", "requirements.txt"):
        p = os.path.join(ROOT, f)
        exists = os.path.isfile(p)
        print("{:<34} sha={} exists={}".format(f, sha(p), exists))
    nse = os.path.join(ROOT, "artha/acquire/nse.py")
    if os.path.isfile(nse):
        txt = open(nse, encoding="utf-8").read()
        print("nse.py uses JSON API:", "_ANN_API" in txt or "api/corporate-announcements" in txt)
        print("nse.py has results RSS fallback:", "Integrated_Filing_Financials" in txt)
        print("nse.py returns 'truncated':", '"truncated"' in txt)
    par = os.path.join(ROOT, "artha/acquire/parser.py")
    if os.path.isfile(par):
        ptxt = open(par, encoding="utf-8").read()
        print("parser.py has extract_text:", "def extract_text" in ptxt)
        print("parser.py has parse_period:", "def parse_period" in ptxt)


def get(url, timeout=30):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:
        return "ERR", str(e)[:120].encode()


def items(body):
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        def tx(t):
            el = it.find(t)
            return (el.text or "").strip() if el is not None and el.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            link = enc.get("url", "") if enc is not None else ""
        out.append({"title": tx("title"), "link": link, "pub": tx("pubDate"),
                    "guid": tx("guid"), "desc": tx("description")})
    return out


def schema_probe(label, url, n=2):
    st, body = get(url)
    print("\n--- {} --- {} -> HTTP {} ({} bytes)".format(label, url[:78], st, len(body)))
    if not body:
        return
    its = items(body)
    print("items:", len(its))
    for it in its[:n]:
        print("  title:", it["title"][:90])
        print("  link :", it["link"][:110])
        print("  pub  :", it["pub"], "| guid:", it["guid"][:40])


def xbrl_tags(url):
    st, body = get(url, timeout=40)
    print("\n--- XBRL {} -> HTTP {} ({} bytes)".format(url[:78], st, len(body)))
    if not body:
        return
    try:
        root = ET.fromstring(body)
    except Exception as e:
        print("  parse error:", type(e).__name__, str(e)[:80])
        return
    c = collections.Counter(el.tag.split("}")[-1] for el in root.iter() if el.get("contextRef"))
    print("  FACT TAGS:", c.most_common(30))
    shown = 0
    for el in root.iter():
        if el.get("contextRef") and el.text and el.text.strip()[:1].isdigit():
            print("  FACT", el.tag.split("}")[-1], "| ctx=", el.get("contextRef"),
                  "| unit=", el.get("unitRef"), "| dec=", el.get("decimals"),
                  "| val=", el.text.strip())
            shown += 1
            if shown >= 12:
                break
    ctxs = collections.Counter(el.get("contextRef") for el in root.iter() if el.get("contextRef"))
    print("  CONTEXTS:", ctxs.most_common(12))


def live():
    print("\n" + "=" * 100)
    print("LIVE ACQUISITION (plain urllib)")
    print("=" * 100)
    try:
        from artha.acquire import nse, bse
        from artha.state import StateData
    except Exception:
        print("IMPORT FAILED:\n" + traceback.format_exc())
        return
    now = datetime.now(IST)
    st = StateData()
    st.checkpoints["acquire_cursor"] = {
        "nse": (now - timedelta(hours=72)).isoformat(),
        "bse": (now - timedelta(hours=72)).isoformat()}
    for name, fn in (("nse", nse.fetch_announcements), ("bse", bse.fetch_announcements)):
        try:
            r = fn(now, st)
            print("{} ok={} complete={} seen={} fetched={} detail={}".format(
                name, r.get("ok"), r.get("complete"), r.get("seen"),
                r.get("fetched"), str(r.get("detail"))[:120]))
            for e in (r.get("events") or [])[:8]:
                print("   ", e.get("module"), e.get("nse_symbol"),
                      str(e.get("event_timestamp"))[:19], str(e.get("source_url"))[:80])
            xb = [e["source_url"] for e in (r.get("events") or [])
                  if str(e.get("source_url", "")).endswith(".xml")]
            if xb:
                xbrl_tags(xb[0])
        except Exception:
            print("{} RAISED:\n{}".format(name, traceback.format_exc()))


def main():
    disambiguate()
    schema_probe("NSE Integrated_Filing_Financials (RESULTS source)",
                 "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml")
    schema_probe("NSE Online_announcements (ORDERS source)",
                 "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml")
    schema_probe("BSE announcements",
                 "https://www.bseindia.com/data/xml/announcements.xml")
    live()
    print("\nDone. Any HTTP 403 above is a real access limit; it is reported, not bypassed.")


if __name__ == "__main__":
    main()