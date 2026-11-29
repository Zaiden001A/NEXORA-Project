"""The Number Checker. Recomputes numbers a second way and runs sanity checks."""
import sqlglot
from sqlglot import exp

from . import builder
from .guardian import lit


def _norm(sql_text):
    try:
        return sqlglot.parse_one(sql_text, read="sqlite").sql(dialect="sqlite")
    except Exception:
        return sql_text


def rowcount_sql(sql_text):
    """The query that actually ran, with its select list replaced by COUNT(*): how many joined rows did it really use?"""
    tree = sqlglot.parse_one(sql_text, read="sqlite")
    if not isinstance(tree, exp.Select):
        return None
    tree.set("expressions", [exp.Count(this=exp.Star())])
    for k in ("group", "having", "order", "limit", "distinct"):
        tree.set(k, None)
    return tree.sql(dialect="sqlite")


def _close(a, b):
    return abs(a - b) <= max(0.01, 1e-6 * max(abs(a), abs(b)))


def alt_total(run, sem, domain, metric, filters, period):
    """Total of a metric by an independent route. Returns number or None."""
    mi = sem.metrics[metric]
    if mi.get("alt_diff"):
        a, b = mi["alt_diff"]
        x, y = alt_total(run, sem, domain, a, filters, period), alt_total(run, sem, domain, b, filters, period)
        return None if x is None or y is None else x - y
    sql = builder.alt_total_sql(sem, domain, metric, filters, period)
    if not sql:
        return None
    rec = run.q(f"independent total of {metric}", sql, internal=True)
    v = rec["rows"][0][0] if rec["rows"] else None
    return v or 0.0


def verify(run, sem, catalog, spec):
    """spec: domain, metrics, dims, filters, period, main (query record), generated (bool), top_limited (bool)"""
    checks = []
    add = lambda name, status, detail: checks.append({"name": name, "status": status, "detail": detail})
    main, domain = spec["main"], spec["domain"]
    cols, rows = main["columns"], main["rows"]

    # 1. definition check
    if spec.get("generated"):
        final = _norm(main["sql"])
        missing = []
        for m in spec["metrics"]:
            for comp in sem.components(m):
                expr = sem.metrics[comp]["expr"]
                if _norm("SELECT " + expr)[7:] not in final:
                    missing.append(comp)
        add("Metric definition", "failed" if missing else "passed",
            ("The SQL does not match the official formula for: " + ", ".join(missing)) if missing else
            "The SQL uses the official formula and version of each metric.")
    else:
        add("Metric definition", "skipped", "This is your own SQL, so no official formula applies.")

    # 2. add-up check (independent route)
    if spec.get("top_limited") or main["truncated"]:
        add("Add-up check", "skipped", "Only the top rows are shown, so the parts cannot be added to a total.")
    elif sem.domains[domain].get("group_guard"):
        add("Add-up check", "skipped", "Small groups are hidden on purpose, so parts will not add to the total.")
    elif not spec.get("generated"):
        add("Add-up check", "skipped", "Not available for your own SQL.")
    else:
        for m in spec["metrics"]:
            mi = sem.metrics[m]
            try:
                if mi["kind"] == "sum":
                    got = sum(r[cols.index(m)] or 0 for r in rows)
                    ref = alt_total(run, sem, domain, m, spec["filters"], spec["period"])
                    pairs = [(m, got, ref)]
                elif mi["kind"] == "ratio":
                    a, b = mi["ratio_of"]
                    if f"{m}__num" not in cols:
                        pairs = []
                    else:
                        pairs = [(a, sum(r[cols.index(f"{m}__num")] or 0 for r in rows),
                                  alt_total(run, sem, domain, a, spec["filters"], spec["period"])),
                                 (b, sum(r[cols.index(f"{m}__den")] or 0 for r in rows),
                                  alt_total(run, sem, domain, b, spec["filters"], spec["period"]))]
                else:
                    pairs = []
                pairs = [p for p in pairs if p[2] is not None]
                if not pairs:
                    add(f"Add-up check ({m})", "skipped", "Counts of different items cannot be added across groups, and no second route exists.")
                    continue
                bad = [f"{n}: result {g:,.2f} vs recomputed {r:,.2f}" for n, g, r in pairs if not _close(g, r)]
                add(f"Add-up check ({m})", "failed" if bad else "passed",
                    "; ".join(bad) if bad else "The result matches a separate recalculation by a different query route.")
            except Exception as e:
                add(f"Add-up check ({m})", "skipped", f"Could not run the second route: {str(e)[:80]}")

    # 3. double-count (join fan-out) check
    if spec.get("generated"):
        try:
            sql_a, sql_b = builder.fanout_sql(sem, domain, spec["filters"], spec["period"])
            ran = rowcount_sql(main["sql"]) or sql_a            # what the query that RAN really joined
            a = run.q("row count of the query that ran", ran, internal=True)["rows"][0][0]
            b = run.q("row count of the plain filtered rows", sql_b, internal=True)["rows"][0][0]
            add("Double-count check", "passed" if a == b else "failed",
                f"The query that ran used {a:,} joined rows and the plain list has {b:,} rows." + ("" if a == b else " A join is repeating or dropping rows, or the filters differ from what was asked."))
        except Exception as e:
            add("Double-count check", "skipped", f"Could not run: {str(e)[:80]}")

    # 4. empty values / sign / missing keys / small groups
    metric_cols = [m for m in spec["metrics"] if m in cols]
    nulls = sum(1 for r in rows for m in metric_cols if r[cols.index(m)] is None)
    add("Empty values", "warning" if nulls else "passed",
        f"{nulls} result cell(s) are empty (for example a ratio with a zero denominator)." if nulls else "No unexpected empty values.")
    neg = [m for m in metric_cols if sem.metrics[m]["format"] != "pct" and not sem.metrics[m].get("can_be_negative")
           and any((r[cols.index(m)] or 0) < 0 for r in rows)]
    add("Sign check", "warning" if neg else "passed", f"Negative values found for {', '.join(neg)}." if neg else "No impossible negative values.")
    if "_n" in cols and spec["dims"]:
        di = cols.index(spec["dims"][0]); ni = cols.index("_n"); tot = sum(r[ni] for r in rows) or 1
        miss = sum(r[ni] for r in rows if str(r[di]).startswith("("))
        if miss:
            add("Missing labels", "warning", f"{miss/tot*100:.1f}% of the underlying rows have no {spec['dims'][0]} and are shown as (missing).")
    if "_n" in cols:
        ni = cols.index("_n")
        small = [r for r in rows if r[ni] < 30]
        if small and spec["dims"]:
            add("Sample size", "warning", f"{len(small)} group(s) are built from fewer than 30 rows, so treat them as rough.")
    if main["truncated"]:
        add("Row limit", "warning", f"The result hit the {main['row_count']:,}-row limit and was cut short.")

    # 5. period and data freshness
    dom_end = catalog.domain_as_of.get(domain, catalog.as_of)
    if spec["period"] and spec["period"]["end"] > dom_end.isoformat():
        add("Period complete", "warning", f"The period runs past the latest data in this dataset ({dom_end}), so it is only partly filled.")
    dt = catalog.domain_trust(domain)
    wt = dt["tables"][dt["weakest_table"]]
    if wt["freshness_days"] and wt["freshness_days"] > 30:
        add("Data freshness", "warning", f"The table {dt['weakest_table']} ends {wt['freshness_days']} days before the newest data in this workspace, so recent periods may be empty or partial.")
    return checks


def confidence(checks, findings, domain_trust):
    """Starts at 100%. Failed checks, warnings, Red Team findings and weak data each subtract. Reasons are listed."""
    score, reasons = 1.0, []
    for c in checks:
        if c["status"] == "failed":
            score -= 0.25; reasons.append(f"-25: {c['name']} failed")
        elif c["status"] == "warning":
            score -= 0.06; reasons.append(f"-6: {c['name']} warning")
    for f in findings:
        d = {"major": 0.15, "minor": 0.04}.get(f["severity"], 0)
        if d:
            score -= d; reasons.append(f"-{int(d*100)}: Red Team ({f['severity']}) {f['text'][:50]}")
    t = domain_trust["score"]
    if t < 0.95:
        mult = 0.7 + 0.3 * t
        score *= mult; reasons.append(f"data trust score {t:.2f} lowers confidence")
    score = max(0.05, min(1.0, score))
    passed = sum(1 for c in checks if c["status"] == "passed")
    return {"score": round(score, 2), "reasons": reasons or ["All checks passed and the data is in good shape."], "passed": passed}
