"""Plain-HTTP source validation + official fixture harvest.
No impersonation, no anti-bot bypass. 403 is reported, never circumvented.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

UA = {"User-Agent": "ProjectArtha/1.0 (official-filing research; contact via repo)",
      "Accept": "*/*"}
OUT = "fixtures_download"
TIMEOUT = 25


def get(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers=UA)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return {"url": url, "status": r.status,
                    "ctype": r.headers.get("Content-Type", ""),
                    "bytes": len(body), "secs": round(time.time() - t0, 2),
                    "body": body, "error": ""}
    except urllib.error.HTTPError as e:
        return {"url": url, "status": e.code, "ctype": "", "bytes": 0,
                "secs": round(time.time() - t0, 2), "body": b"",
                "error": "HTTP {}".format(e.code)}
    except Exception as e:
        return {"url": url, "status": "-", "ctype": "", "bytes": 0,
                "secs": round(time.time() - t0, 2), "body": b"",
                "error": "{}: {}".format(type(e).__name__, str(e)[:120])}


def row(r, items="-", note=""):
    print("{:<62} {:<6} {:>8} {:>6} {:>5}  {}".format(
        r["url"][:62], str(r["status"]), r["bytes"], r["secs"], str(items),
        note or r["error"]))


def rss_items(body):
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        def tx(tag):
            el = it.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        link = tx("link")
        if not link:
            enc = it.find("enclosure")
            if enc is not None:
                link = enc.get("url", "")
        out.append({"title": tx("title"), "link": link,
                    "pub": tx("pubDate"), "guid": tx("guid"),
                    "desc": tx("description")})
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    print("=" * 118)
    print("SOURCE VALIDATION (plain urllib, no impersonation)  UTC",
          datetime.now(timezone.utc).isoformat(timespec="seconds"))
    print("=" * 118)
    print("{:<62} {:<6} {:>8} {:>6} {:>5}  {}".format(
        "URL", "HTTP", "BYTES", "SECS", "ITEMS", "NOTE"))

    # 1. Discover the REAL feed URLs from NSE's own index. No guessing.
    idx = get("https://www.nseindia.com/static/rss-feed")
    row(idx)
    feeds = []
    if idx["body"]:
        html = idx["body"].decode("utf-8", "replace")
        feeds = sorted(set(re.findall(r'https?://[^"\'\s>]+\.xml', html)))
    print("\n--- FEED URLS DISCOVERED ON NSE INDEX ({}) ---".format(len(feeds)))
    for f in feeds:
        print("  ", f)

    candidates = list(feeds)
    for extra in ("https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
                  "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml",
                  "https://www.bseindia.com/data/xml/announcements.xml"):
        if extra not in candidates:
            candidates.append(extra)

    print("\n--- FEED CONTENT / COVERAGE ---")
    harvest_results, harvest_orders = [], []
    coverage = {}
    for url in candidates:
        r = get(url)
        items = rss_items(r["body"]) if r["body"] else []
        pubs = [i["pub"] for i in items if i["pub"]]
        note = ""
        if items:
            note = "oldest={} newest={}".format(pubs[-1][:31] if pubs else "?",
                                                pubs[0][:31] if pubs else "?")
        row(r, len(items), note)
        coverage[url] = {"status": r["status"], "items": len(items),
                         "with_link": sum(1 for i in items if i["link"]),
                         "with_pub": len(pubs),
                         "with_guid": sum(1 for i in items if i["guid"]),
                         "error": r["error"]}
        for i in items:
            low = (i["title"] + " " + i["desc"]).lower()
            link = i["link"]
            if not link.lower().endswith((".pdf", ".xml")):
                continue
            rec = {"feed": url, "title": i["title"][:160],
                   "pub": i["pub"], "url": link}
            if any(k in low for k in ("financial result", "integrated filing",
                                      "unaudited", "audited", "quarter")):
                harvest_results.append(rec)
            elif any(k in low for k in ("order", "award", "contract", "bagged",
                                        "procurement", "work order")):
                harvest_orders.append(rec)
        time.sleep(1.0)

    print("\n--- DOCUMENT RETRIEVAL VIA PLAIN HTTP (proof, not assumption) ---")
    seen, got_r, got_o = set(), 0, 0
    manifest = []
    for bucket, want, tag in ((harvest_results, 10, "result"),
                              (harvest_orders, 5, "order")):
        for rec in bucket:
            if got_r + got_o >= 15:
                break
            if tag == "result" and got_r >= want:
                break
            if tag == "order" and got_o >= want:
                break
            u = rec["url"]
            if u in seen:
                continue
            seen.add(u)
            d = get(u, timeout=35)
            ok = d["status"] == 200 and d["bytes"] > 1000
            row(d, "-", "SAVED" if ok else "NOT USABLE")
            if ok:
                ext = ".xml" if u.lower().endswith(".xml") else ".pdf"
                n = (got_r + 1) if tag == "result" else (got_o + 1)
                name = "{}_{:02d}{}".format(tag, n, ext)
                with open(os.path.join(OUT, name), "wb") as fh:
                    fh.write(d["body"])
                rec2 = dict(rec, file=name, bytes=d["bytes"])
                manifest.append(rec2)
                if tag == "result":
                    got_r += 1
                else:
                    got_o += 1
            time.sleep(1.0)

    with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({"harvested_utc": datetime.now(timezone.utc).isoformat(),
                   "coverage": coverage, "files": manifest}, fh, indent=2)

    print("\n--- SUMMARY ---")
    print("results documents saved :", got_r, "/ 10 target")
    print("order documents saved   :", got_o, "/ 5 target")
    print("Feed coverage JSON written to fixtures_download/manifest.json")
    print("Any HTTP 403 above is a REAL access limitation. It is reported, not bypassed.")
    print("=" * 118)


if __name__ == "__main__":
    main()