"""The Red Team Agent. Its only job is to try to show that the answer is wrong or misleading."""


def challenge(run, sem, catalog, spec, insight=None, llm_findings=None):
    f = []
    add = lambda sev, text: f.append({"severity": sev, "text": text})
    intent, period = spec["intent"], spec["period"]
    domain = spec["domain"]
    if not period and spec.get("generated") and intent.kind == "lookup" and sem.domains[domain].get("date_column") and not any(
            sem.domains[domain]["dimensions"][d].get("time") for d in spec["dims"] if d in sem.domains[domain]["dimensions"]):
        add("minor", f"No time period was given, so the answer uses all data ({catalog.data_start} to {catalog.as_of}). "
                     "If you meant a recent period, name it.")
    if period and period["end"] > catalog.domain_as_of.get(domain, catalog.as_of).isoformat():
        add("major", "The period you asked about extends beyond the latest data, so the number covers only part of it.")
    dt = catalog.domain_trust(domain)
    wt = dt["tables"][dt["weakest_table"]]
    if wt["freshness_days"] and wt["freshness_days"] > 30:
        run.F.allow(wt["freshness_days"])  # a real value from the data trust table
        add("major", f"The {dt['weakest_table']} table is {wt['freshness_days']} days behind the newest data in this workspace. "
                     "Comparing it with newer figures from other datasets would be misleading.")
    if any(sem.metrics[m]["kind"] == "count" for m in spec["metrics"]) and spec["dims"] \
            and spec["dims"][0] in ("category", "product"):
        add("minor", "One order can contain several categories or products, so counts by category overlap and will add up to more than the total.")
    main = spec.get("main")
    if main and "_n" in main["columns"] and spec["dims"]:
        ni = main["columns"].index("_n")
        if any(r[ni] < 30 for r in main["rows"]):
            add("minor", "Some groups are small (fewer than 30 rows), so their percentages can swing a lot.")
    if spec.get("top_limited"):
        add("minor", "Only the top rows are shown, so the rest of the picture is not on screen.")
    if insight and not insight.get("no_data"):
        h = insight.get("history") or {}
        if h.get("within_noise"):
            add("major", "This change is smaller than the usual period-to-period movement in the history, so it may just be normal variation.")
        if h.get("seasonal"):
            add("minor", f"The same period a year earlier ({h['year_ago_key']}) moved the same way, so part of this may be seasonal.")
        if insight.get("prev") and abs(insight["prev"]) < 1e-9:
            add("major", "The earlier period was zero, so a percentage change is meaningless.")
        pr = insight.get("primary")
        if pr and abs(pr["share"]) < 0.4:
            add("minor", "No single group explains most of the change, so the cause is spread out and the story is weaker.")
    for t in (llm_findings or []):
        add(t.get("severity", "minor"), "(AI review) " + t.get("text", ""))
    return f
