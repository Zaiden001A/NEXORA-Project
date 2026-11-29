"""Inventory intelligence: stock cover from on-hand stock and recent demand. It recommends REVIEW, never an automatic purchase."""
from datetime import timedelta

from .engine.tools import col, run_query


def find(engine):
    sem = engine.sem
    # First check dedicated inventory dataset
    inv = next((d for d, s in sem.domains.items() if s.get("category") == "inventory"), None)
    # If not present, check if any active domain has on_hand metrics (e.g. combined sales+inventory)
    if not inv:
        inv = next((d for d, s in sem.domains.items() if any("on_hand" in n for n, m in sem.metrics.items() if m["domain"] == d)), None)
    if not inv:
        return None, None, "No inventory dataset or inventory columns are active."

    on_hand = next((n for n, m in sem.metrics.items() if m["domain"] == inv and "on_hand" in n), None)
    if not on_hand:
        return None, None, "The dataset has no column marked as stock on hand."

    # Look for sales dataset: either another dataset or the same dataset if it has dates and units_sold
    sales = next((d for d, s in sem.domains.items() if d != inv and s.get("date_column") and any(n.split("__")[0] == "units_sold" and m["domain"] == d for n, m in sem.metrics.items())), None)
    if not sales and sem.domains[inv].get("date_column") and any(n.split("__")[0] == "units_sold" and m["domain"] == inv for n, m in sem.metrics.items()):
        sales = inv

    if not sales:
        return inv, None, "Stock cover needs a sales dataset with quantities and dates."

    if inv == sales:
        dim = next((d for d in ("product", "product_id") if d in sem.domains[inv]["dimensions"]), None)
        if not dim:
            dim = next((d for d in sem.domains[inv]["dimensions"] if not sem.domains[inv]["dimensions"][d].get("time")), None)
    else:
        shared = sem.shared_dims(inv, sales)
        dim = next((d for d in ("product", "product_id") if d in shared), shared[0] if shared else None)

    if not dim:
        return inv, sales, "The inventory and sales data share no product label to analyze."
    return inv, sales, dim


def stock_cover(engine, user, window_days=30, safety_days=7):
    inv, sales, dim = find(engine)
    if not sales or not inv or not dim or (isinstance(dim, str) and " " in dim and not dim.isalnum()):
        reason = dim if isinstance(dim, str) else "Inventory data is not available."
        return {"available": False, "reason": reason}

    sem = engine.sem
    on_hand = next(n for n, m in sem.metrics.items() if m["domain"] == inv and "on_hand" in n)
    lead = next((n for n, m in sem.metrics.items() if m["domain"] == inv and n.startswith("avg_lead_days") and not m.get("hidden")), None)
    rp = next((n for n, m in sem.metrics.items() if m["domain"] == inv and n.startswith("reorder_point_units")), None)
    units = next(n for n, m in sem.metrics.items() if m["domain"] == sales and n.split("__")[0] == "units_sold")

    as_of = engine.catalog.domain_as_of.get(sales, engine.catalog.as_of)
    period = {"start": (as_of - timedelta(days=window_days - 1)).isoformat(), "end": as_of.isoformat(), "label": f"last {window_days} days"}

    query_metrics = [on_hand]
    if rp: query_metrics.append(rp)
    if lead: query_metrics.append(lead)

    # For mixed sales+inventory tables with a date column, use the latest snapshot per product
    # instead of summing repeated inventory balances across historical order rows.
    inv_dom = sem.domains[inv]
    if inv == sales and inv_dom.get("date_column") and inv_dom.get("from"):
        import re as _re
        def _raw_col(mname):
            ex = sem.metrics[mname]["expr"]
            cols = _re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*\b", ex)
            return cols[-1] if cols else ex
        from_clause = inv_dom["from"]
        alias = from_clause.split()[-1] if len(from_clause.split()) > 1 else ""
        rowid_expr = f"{alias}.rowid" if alias else "rowid"
        date_expr = inv_dom["date_column"]
        dim_expr = inv_dom["dimensions"][dim]["expr"]
        oh_expr = _raw_col(on_hand)
        rp_expr = _raw_col(rp) if rp else None
        ld_expr = _raw_col(lead) if lead else None
        inner_cols = [f"{dim_expr} AS _dim", f"{oh_expr} AS _oh"]
        outer_cols = ["_dim", "_oh"]
        if rp_expr:
            inner_cols.append(f"{rp_expr} AS _rp")
            outer_cols.append("_rp")
        if ld_expr:
            inner_cols.append(f"{ld_expr} AS _ld")
            outer_cols.append("_ld")
        snap_sql = (
            f"SELECT {', '.join(outer_cols)} FROM ("
            f"SELECT {', '.join(inner_cols)}, ROW_NUMBER() OVER (PARTITION BY {dim_expr} ORDER BY {date_expr} DESC, {rowid_expr} DESC) AS _rn "
            f"FROM {from_clause} WHERE {dim_expr} IS NOT NULL"
            f") WHERE _rn = 1"
        )
        inv_rec = engine.sandbox.run(snap_sql)
        inv_rec["id"] = "latest_snapshot"
        inv_rec["columns"] = [dim, on_hand] + ([rp] if rp else []) + ([lead] if lead else [])
    else:
        inv_rec, _ = run_query(engine, user, query_metrics, [dim], label="stock on hand by product")
    s_rec, _ = run_query(engine, user, [units], [dim], period=period, label=f"units sold, last {window_days} days")

    loc_dim = next((d for d in sem.domains[inv]["dimensions"] if d in ("location", "warehouse") or "location" in d), None)
    flags = {}
    if rp:
        if loc_dim:
            l_rec, _ = run_query(engine, user, [on_hand, rp], [dim, loc_dim], label="stock vs reorder point by product and location")
            for r in l_rec["rows"]:
                oh_, rp_ = r[col(l_rec, on_hand)] or 0, r[col(l_rec, rp)] or 0
                if rp_ and oh_ <= rp_:
                    flags.setdefault(r[col(l_rec, dim)], []).append((r[col(l_rec, loc_dim)], oh_, rp_))
        else:
            for r in inv_rec["rows"]:
                oh_ = r[col(inv_rec, on_hand)] or 0
                rp_ = r[col(inv_rec, rp)] if rp and col(inv_rec, rp) is not None else 0
                if rp_ and oh_ <= rp_:
                    flags.setdefault(r[col(inv_rec, dim)], []).append(("Current Stock", oh_, rp_))

    demand = {r[col(s_rec, dim)]: r[col(s_rec, units)] or 0 for r in s_rec["rows"]}
    rows = []
    for r in inv_rec["rows"]:
        name, oh = r[col(inv_rec, dim)], r[col(inv_rec, on_hand)] or 0
        rp_val = r[col(inv_rec, rp)] if rp and col(inv_rec, rp) is not None else None
        ld = r[col(inv_rec, lead)] if lead else None
        daily = demand.get(name, 0) / window_days
        cover = (oh / daily) if daily > 0 else None

        if cover is None:
            risk = "high" if (rp_val and oh <= rp_val) else "no recent demand"
        elif ld is not None and cover < ld:
            risk = "high"
        elif rp_val is not None and oh <= rp_val:
            risk = "high"
        elif ld is not None and cover < ld + safety_days:
            risk = "medium"
        elif ld is None and cover < 14:
            risk = "medium"
        else:
            risk = "ok"

        notes = []
        for loc, o_, r_ in flags.get(name, []):
            notes.append(f"{loc}: {o_:,.0f} on hand, reorder level {r_:,.0f}")
            if o_ <= 0.25 * r_:
                risk = "high"
            elif risk in ("ok", "no recent demand"):
                risk = "medium"

        rows.append({
            "product": name,
            "on_hand": oh,
            "reorder_level": rp_val,
            "daily_demand": round(daily, 2),
            "cover_days": round(cover, 1) if cover is not None else None,
            "lead_days": round(ld, 1) if ld is not None else None,
            "risk": risk,
            "below_reorder": notes
        })

    order = {"high": 0, "medium": 1, "ok": 2, "no recent demand": 3}
    rows.sort(key=lambda x: (order[x["risk"]], x["cover_days"] if x["cover_days"] is not None else 1e9))
    return {
        "available": True,
        "rows": rows,
        "window_days": window_days,
        "safety_days": safety_days,
        "demand_through": as_of.isoformat(),
        "queries": ["inventory:" + inv_rec["id"], "sales:" + s_rec["id"]],
        "method": f"Stock cover = units on hand / average daily units sold over the last {window_days} days. High risk means stock is at or below reorder level, shorter than lead time, or critical deficit.",
        "caveat": "Demand is based on recorded operational data. This lists products requiring inventory review."
    }
