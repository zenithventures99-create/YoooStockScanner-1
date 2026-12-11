# ---- Retrieval: drain queue within budget; leftovers persist ----
    from . import xbrl
    events: List[dict] = []
    remaining: List[dict] = []
    for item in queue:
        if item.get("src") != "nse":
            remaining.append(item)
            continue
        if time.time() - t0 > _BUDGET:
            remaining.append(item)
            m.pending_retry += 1
            continue
        ev = item["ev"]
        pub = parse_dt(ev.get("event_timestamp"))
        st, doc, err = http_get(ev["source_url"], timeout=35)
        if doc is None or len(doc) < 512:
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["last_error"] = err or "EMPTY"
            m.retrieval_failed += 1
            if item["attempts"] >= 5:
                m.unresolved += 1
                ev["retrieval_status"] = "UNRESOLVED"
                events.append(ev)
            else:
                remaining.append(item)
            continue
        m.retrieved += 1
        is_xml = ev["source_url"].lower().endswith(".xml")
        if is_xml:
            import hashlib
            ev["artefact_sha256"] = hashlib.sha256(doc).hexdigest()
            x = xbrl.extract(doc)
            ev["attachment_parsed"] = bool(x["ok"])
            ev["figures_reason"] = x.get("reason") or ""
            if x["ok"]:
                m.parsed += 1
            else:
                m.parse_failed += 1
            if x.get("period") and not ev.get("period"):
                b = x.get("basis")
                ev["period"] = dict(x["period"], basis=b)
                if x.get("prior_period"):
                    ev["prior_period"] = dict(x["prior_period"], basis=b)
                ev["accounting_basis"] = b
            for k in ("sales_current_paise", "sales_prior_paise",
                      "pat_current_paise", "pat_prior_paise",
                      "exceptional_current_paise", "exceptional_prior_paise"):
                if x.get(k) is not None:
                    ev[k] = x[k]
            if x.get("revenue_metric"):
                ev["revenue_metric"] = x["revenue_metric"]
            if ev.get("exceptional_current_paise") is None:
                ev["exceptional_current_paise"] = 0
            if ev.get("exceptional_prior_paise") is None:
                ev["exceptional_prior_paise"] = 0
            if x.get("sales_current_paise") is not None or x.get("pat_current_paise") is not None:
                m.figures += 1
        else:
            p = parser.extract_text(doc)
            ev["artefact_sha256"] = p.get("artefact_sha256")
            ev["text"] = (ev.get("text") or "") + "\n" + (p.get("text") or "")
            ev["attachment_parsed"] = bool(p.get("attachment_parsed"))
            ev["issuer_in_artefact"] = bool(ev["issuer"]) and \
                str(ev["issuer"]).lower() in (p.get("text") or "").lower()
            if not ev["attachment_parsed"]:
                m.parse_failed += 1
                ev["parse_reason"] = p.get("reason") or "NO_TEXT"
            else:
                m.parsed += 1
            if ev["module"] == "RESULTS_SURGE":
                f = parser.extract_financials(p.get("text") or "", doc)
                for k in ("sales_current_paise", "sales_prior_paise",
                          "pat_current_paise", "pat_prior_paise",
                          "exceptional_current_paise", "exceptional_prior_paise"):
                    ev[k] = f.get(k)
                ev["revenue_metric"] = f.get("revenue_metric")
                if f.get("basis") and ev.get("period"):
                    ev["period"] = dict(ev["period"], basis=f["basis"])
                if any(f.get(k) is not None for k in
                       ("sales_current_paise", "pat_current_paise")):
                    m.figures += 1
        if pub is not None:
            processed.append(pub)
            if pub in unprocessed:
                unprocessed.remove(pub)
        events.append(ev)
        del queue_key_placeholder  # noqa  (removed below)