"""Builds an organization's metric catalog (the 'business dictionary') from CONFIRMED column meanings.
Nothing is invented: every metric names the columns it uses, and settings a person chose (which statuses to exclude,
what an 'Amount' column means) are written into the description."""
import re

from .builder import lit

DIM_WORDS = {
    "region": ["region", "regions", "area", "areas", "zone", "zones", "location", "locations", "territory", "territories", "country", "countries", "city", "cities", "state", "states", "branch", "branches"],
    "product": ["product", "products", "item", "items", "sku", "skus", "goods", "merchandise"],
    "category": ["category", "categories", "segment", "segments", "type", "types", "class", "classes", "family", "families", "line", "lines", "group", "groups"],
    "channel": ["channel", "channels", "sales channel", "sales channels", "medium", "platform", "platforms"],
    "status": ["status", "statuses", "order status", "state", "states", "stage", "stages"],
    "department": ["department", "departments", "team", "teams", "function", "division", "divisions"],
    "campaign": ["campaign", "campaigns"],
    "customer": ["customer", "customers", "client", "clients", "buyer", "buyers", "account", "accounts"],
    "sales_rep": ["sales rep", "sales reps", "sales representative", "sales representatives", "rep", "reps", "salesperson", "salespersons", "sales agent", "sales agents", "seller", "sellers", "sales people"],
    "payment_method": ["payment method", "payment methods", "payment", "payments", "payment type", "payment types"],
    "company": ["company", "companies", "subsidiary", "subsidiaries", "entity", "entities", "firm", "firms"]
}
ROLE_DIM = {
    "product": "product", "category": "category", "region": "region", "channel": "channel", "status": "status",
    "department": "department", "campaign": "campaign", "sales_rep": "sales_rep", "dimension": None
}
BIG = 200


def _humanize(n):
    return re.sub(r"[_\s]+", " ", str(n)).strip().lower()


def build_semantic(sources):
    """sources: [{key, label, category, table, columns:[{name,role,raw_type,pii,sensitive,unique,label}], settings:{}, version}]"""
    domains, metrics, conflicts, tables, meta, examples, whatif = {}, {}, {}, {}, {}, [], None
    per_domain = {}
    for src in sources:
        d, ms, extra = _domain(src)
        domains[src["key"]] = d
        per_domain[src["key"]] = ms
        tables[src["table"]] = {"description": src["label"], "certified": True}
        dcol = next((c["name"] for c in src["columns"] if c["role"] == "date"), None)
        idc = next((c["name"] for c in src["columns"] if c["role"] in ("order_id", "employee_id", "id")), None)
        meta[src["table"]] = {"key": None, "date": dcol, "version": src.get("version", 1), "description": src["label"]}
        if extra.get("whatif") and not whatif:
            whatif = {"domain": src["key"], **extra["whatif"]}
        for k, v in extra.get("conflicts", {}).items():
            conflicts[k] = v
    # metric names must be unique across the workspace; clashes get the dataset name added, and the bare word becomes an 'unclear word'
    counts = {}
    for dk, ms in per_domain.items():
        for n in ms:
            counts[n] = counts.get(n, 0) + 1
    final = {}
    for dk, ms in per_domain.items():
        ren = {n: (f"{n}__{dk}" if counts[n] > 1 else n) for n in ms}
        for n, m in ms.items():
            m = dict(m)
            if ren[n] != n:
                label = domains[dk]["label"].lower()
                m["synonyms"] = list(dict.fromkeys([f"{label} {s}" for s in m["synonyms"]] + [s for s in m["synonyms"]]))
                m["description"] += f" (from {domains[dk]['label']})"
            for k in ("ratio_of", "related"):
                if m.get(k):
                    m[k] = [ren.get(x, x) for x in m[k]]
            if m.get("alt_diff"):
                m["alt_diff"] = [ren.get(x, x) for x in m["alt_diff"]]
            final[ren[n]] = m
    for dk, ms in per_domain.items():
        for n in ms:
            if counts[n] > 1:
                pass
    for k, c in list(conflicts.items()):
        c["candidates"] = [x for x in c["candidates"] if x in final]
        c["explain"] = [x for x in c.get("explain", []) if x in final]
        if len(c["candidates"]) < 2:
            del conflicts[k]
    # example questions
    vis = [n for n, m in final.items() if not m.get("hidden") and not m.get("sensitive")]
    for n in vis[:3]:
        dom = final[n]["domain"]
        dims = [x for x in domains[dom]["explain_dimensions"]]
        label = n.replace("__", " in ").replace("_", " ")
        if dims:
            examples.append(f"{label.capitalize()} by {dims[0]}")
        if domains[dom].get("date_column") and not domains[dom].get("restricted"):
            examples += [f"Show the monthly trend of {label}", f"Why did {label} change last quarter?"]
    if whatif:
        examples.append("What if we raise prices by 5%?")
    raw = {"version": 1, "domains": domains, "metrics": final, "tables": tables, "term_conflicts": conflicts, "examples": list(dict.fromkeys(examples))[:8],
           "whatif_domain": whatif["domain"] if whatif else None, "whatif": whatif, "cross_metrics": {}}
    return raw, meta


def _domain(src):
    key, cols, st = src["key"], src["columns"], src.get("settings", {})
    R = {}
    for c in cols:
        R.setdefault(c["role"], []).append(c["name"])
    col = lambda role: (R.get(role) or [None])[0]
    date = col("date")
    dims, used = {}, set()
    idlike = lambda n: bool(re.search(r"(^|_)(id|code|no|sku|number)$", n))
    own_name = lambda c: ROLE_DIM.get(c["role"]) == c["name"]
    for c in sorted(cols, key=lambda c: (idlike(c["name"]), not own_name(c))):
        r, nm = c["role"], c["name"]
        if c["raw_type"] in ("integer", "decimal", "currency", "percent") and r not in ("category", "region", "channel", "status", "department", "product", "campaign"):
            continue
        if r in ("date", "other_date", "start_date", "end_date", "due_date", "hire_date", "text", "feedback_text", "ignore") or c.get("pii"):
            continue
        if r in ("order_id", "customer_id", "employee_id", "id"):
            continue
        base = ROLE_DIM.get(r) or (nm if r in ("dimension", "category") else None)
        if r == "region" and not re.search(r"region|zone|territory|area|country|state|city", nm):
            base = "location" if re.search(r"location|store|branch|warehouse", nm) else nm
        if base is None:
            continue
        name = base if base not in used else nm
        if name in used:
            continue
        used.add(name)
        label = c.get("label") or _humanize(nm)
        words = list(dict.fromkeys(DIM_WORDS.get(name, []) + [_humanize(nm), _humanize(nm) + "s", label.lower()]))
        dims[name] = {"expr": f"s.{nm}", "words": words, "values": c.get("unique", 0) <= BIG, "_role": r}
    if date:
        dims["month"] = {"expr": f"substr(s.{date}, 1, 7)", "words": ["month", "monthly", "months"], "time": True}
        dims["quarter"] = {"expr": f"substr(s.{date}, 1, 4) || '-Q' || ((CAST(substr(s.{date}, 6, 2) AS INTEGER) + 2) / 3)", "words": ["quarter", "quarterly", "quarters"], "time": True}
        dims["year"] = {"expr": f"substr(s.{date}, 1, 4)", "words": ["year", "yearly", "years", "annual"], "time": True}
    explain, seen_roles = [], set()
    for n, d_ in dims.items():
        if d_.get("time") or n == "status" or not d_.get("values"):
            continue
        r_ = d_.get("_role", n)
        if r_ in seen_roles:      # a second field with the same meaning (for example another 'region') would only repeat the first
            continue
        seen_roles.add(r_)
        explain.append(n)
    explain = explain[:4]
    restricted = src["category"] == "hr" or any(c.get("sensitive") for c in cols)
    idc = col("employee_id") or col("order_id") or next((c["name"] for c in cols if c["role"] == "id"), None)
    d = {"label": src["label"], "from": f"{src['table']} s", "tables": [src["table"]], "date_column": f"s.{date}" if date else None, "date_granularity": "day",
         "count_expr": "COUNT(*)", "explain_dimensions": explain, "dimensions": dims, "restricted": bool(restricted), "group_guard": bool(restricted),
         "id_column": f"s.{idc}" if idc else "s.rowid", "category": src["category"]}

    status = col("status")
    excl = [x for x in st.get("excluded_statuses", []) if status]
    cond = f"(s.{status} IS NULL OR s.{status} NOT IN ({', '.join(lit(x) for x in excl)}))" if excl and status else None
    note = f" Rows whose {status} is {', '.join(excl)} are left out (you confirmed this)." if cond else ""
    M, extra = {}, {}

    def add(name, kind, fmt, desc, expr=None, ratio_of=None, alt=None, syn=(), hidden=False, sensitive=False, neg=False, related=()):
        M[name] = {"domain": key, "version": src.get("version", 1), "owner": "workspace", "kind": kind, "format": fmt, "description": desc,
                   "synonyms": list(syn), "hidden": hidden, "sensitive": sensitive, "can_be_negative": neg, "related": list(related)}
        if expr: M[name]["expr"] = expr
        if ratio_of: M[name]["ratio_of"] = ratio_of
        if alt: M[name]["alt"] = alt

    def total(name, val, fmt, desc, syn=(), **kw):
        expr = f"SUM(CASE WHEN {cond} THEN {val} ELSE 0 END)" if cond else f"SUM({val})"
        add(name, "sum", fmt, desc + note, expr=expr, alt={"expr": val, "cond": cond}, syn=syn, **kw)

    def average(name, colname, fmt, desc, syn=(), sensitive=False):
        total(f"{name}_total", f"s.{colname}", fmt, f"Sum of {colname} (used for the average).", hidden=True, sensitive=sensitive)
        add(f"{name}_n", "sum", "int", f"Number of rows with a value in {colname}.", expr=f"SUM(CASE WHEN s.{colname} IS NOT NULL THEN 1 ELSE 0 END)",
            alt={"expr": f"CASE WHEN s.{colname} IS NOT NULL THEN 1 ELSE 0 END", "cond": None}, hidden=True)
        add(name, "ratio", fmt, desc, ratio_of=[f"{name}_total", f"{name}_n"], syn=syn, sensitive=sensitive)

    def count_rows(name, desc, syn):
        total(name, "1", "int", desc, syn=syn)

    cat = src["category"]
    q, p, c, disc, amt = col("quantity"), col("unit_price"), col("unit_cost"), col("discount"), col("amount")
    meaning = st.get("amount_meaning")
    if cat == "sales" or (q and p):
        if q and p:
            val = f"s.{q} * s.{p}"
            how = f"{q} x {p}"
        elif amt and meaning == "revenue":
            val, how = f"s.{amt}", amt
        else:
            val = how = None
        if val:
            rev = "revenue"
            if disc:
                total("gross_revenue", val, "money", f"Money before discounts: {how}.", syn=["gross revenue", "gross sales"])
                disc_col = next((c for c in cols if c["name"] == disc), None)
                is_pct = disc_col and (disc_col.get("raw_type") == "percent" or re.search(r"pct|percent|percentage|_p$", disc.lower()))
                if is_pct:
                    disc_val = f"(({val}) * (COALESCE(s.{disc}, 0) / 100.0))"
                    netv = f"(({val}) * (1.0 - COALESCE(s.{disc}, 0) / 100.0))"
                else:
                    disc_val = f"COALESCE(s.{disc}, 0)"
                    netv = f"({val} - COALESCE(s.{disc}, 0))"
                total("discount_total", disc_val, "money", f"Total of {disc}.", syn=["discounts", "discount", "total discount"])
                total("net_revenue", netv, "money", f"Money after discounts: {how} minus discounts.", syn=["net revenue", "net sales"])
                add("discount_rate", "ratio", "pct", "Discounts as a share of gross revenue.", ratio_of=["discount_total", "gross_revenue"], syn=["discount rate"])
                conflicts = {"revenue": {"candidates": ["gross_revenue", "net_revenue"], "explain": ["discount_total"], "note": "Gross revenue is before discounts. Net revenue is after discounts."}}
                conflicts["sales"] = dict(conflicts["revenue"])
                extra["conflicts"] = conflicts
                rev, revval = "net_revenue", netv
            else:
                total("revenue", val, "money", f"Money from sales: {how}.", syn=["revenue", "sales", "net revenue", "turnover"])
                revval = val
            if q and c:
                total("cogs", f"s.{q} * s.{c}", "money", f"Cost of goods: {q} x {c}.", syn=["cost of goods", "cogs", "cost of goods sold"])
                total("gross_profit", f"({revval} - s.{q} * s.{c})", "money", f"{rev.replace('_', ' ').capitalize()} minus cost of goods.", syn=["gross profit", "profit", "profitability"], neg=True)
                add("gross_margin", "ratio", "pct", "Gross profit divided by revenue (blank when revenue is zero).", ratio_of=["gross_profit", rev], syn=["gross margin", "margin", "profit margin", "profitability"])
            if q:
                total("units_sold", f"s.{q}", "int", f"Total of {q}.", syn=["units", "units sold", "quantity sold", "volume"])
            oid = col("order_id")
            if oid:
                add("order_count", "count", "int", f"Number of different {oid} values." + note, expr=(f"COUNT(DISTINCT CASE WHEN {cond} THEN s.{oid} END)" if cond else f"COUNT(DISTINCT s.{oid})"),
                    syn=["orders", "order count", "number of orders", "order volume"])
            else:
                count_rows("order_count", "Number of rows (no order ID column was identified).", ["orders", "order count", "number of orders", "transactions"])
            add("avg_order_value", "ratio", "money", "Revenue divided by number of orders.", ratio_of=[rev, "order_count"], syn=["average order value", "aov", "avg order value", "basket size"])
            cid = col("customer_id")
            if cid:
                add("active_customers", "count", "int", f"Number of different {cid} values." + note, expr=(f"COUNT(DISTINCT CASE WHEN {cond} THEN s.{cid} END)" if cond else f"COUNT(DISTINCT s.{cid})"),
                    syn=["customers", "active customers", "buyers"])
            for m in M.values():
                m["related"] = [x for x in ("units_sold", "discount_rate", "order_count", "cogs") if x in M and m.get("related") == []][:3] or m["related"]
            if q and p and c:
                extra["whatif"] = {"revenue_metric": rev, "cost_metric": "cogs", "units_metric": "units_sold",
                                   "gross_revenue_metric": "gross_revenue" if disc else None,
                                   "discount_metric": "discount_total" if disc else None}
    if cat == "marketing" or col("spend"):
        sp, ar, camp = col("spend"), col("attributed_revenue"), col("campaign")
        if sp:
            total("marketing_spend", f"s.{sp}", "money", f"Total of {sp}.", syn=["marketing spend", "ad spend", "marketing cost", "marketing budget", "spend"])
        if ar:
            total("attributed_revenue", f"s.{ar}", "money", f"Total of {ar}, the revenue the data credits to campaigns.", syn=["attributed revenue", "campaign revenue"])
        if sp and ar:
            add("marketing_roi", "ratio", "times", "Attributed revenue divided by spend. Only as good as the attribution in the data.", ratio_of=["attributed_revenue", "marketing_spend"], syn=["roi", "return on marketing", "marketing return", "roas", "marketing roi"])
        if camp:
            add("campaign_count", "count", "int", f"Number of different {camp} values.", expr=f"COUNT(DISTINCT s.{camp})", syn=["campaigns", "campaign count"])
    if cat == "finance" or col("expense_amount") or (amt and meaning == "expense"):
        ex = col("expense_amount") or (amt if meaning == "expense" else None)
        if ex:
            total("total_expenses", f"s.{ex}", "money", f"Total of {ex}.", syn=["expenses", "total expenses", "costs", "expense total"])
    if cat == "inventory" or col("on_hand"):
        oh, rp, ld = col("on_hand"), col("reorder_point"), col("lead_days")
        if oh:
            total("on_hand_units", f"s.{oh}", "int", f"Total of {oh}.", syn=["stock", "on hand", "inventory", "stock on hand", "units on hand", "inventory on hand"])
        if rp:
            total("reorder_point_units", f"s.{rp}", "int", f"Total of {rp}.", syn=["reorder point", "reorder level", "safety stock", "min stock"])
        if oh and rp:
            total("lines_at_or_below_reorder", f"CASE WHEN s.{oh} <= s.{rp} THEN 1 ELSE 0 END", "int", f"Rows where {oh} is at or below {rp}.", syn=["products at reorder", "below reorder", "reorder risk", "inventory below reorder", "stock below reorder"])
            total("inventory_shortage", f"CASE WHEN s.{oh} < s.{rp} THEN (s.{rp} - s.{oh}) ELSE 0 END", "int", f"Units below reorder level.", syn=["inventory shortage", "stock shortage", "shortage units", "reorder shortage", "shortage"])
        if ld:
            average("avg_lead_days", ld, "num", f"Average of {ld}.", syn=["lead time", "average lead time", "avg lead days"])

    ret = col("returns") or next((c["name"] for c in cols if c["name"].lower() in ("returned", "is_returned", "returns", "refunded")), None)
    if ret:
        ret_expr = f"CASE WHEN s.{ret} IN (1, '1', 'True', 'true', 'Yes', 'yes', 'Returned', 'returned') THEN 1 ELSE 0 END"
        oid = col("order_id")
        if oid:
            add("return_count", "count", "int", f"Number of returned orders.",
                expr=f"COUNT(DISTINCT CASE WHEN {ret_expr} = 1 THEN s.{oid} END)",
                syn=["returns", "return count", "returned orders", "number of returns", "total returns", "returned transactions"])
        else:
            add("return_count", "sum", "int", f"Total returned records.",
                expr=f"SUM({ret_expr})",
                syn=["returns", "return count", "returned orders", "number of returns", "total returns", "returned transactions"])
        den = "order_count" if "order_count" in M else f"{key}_records"
        add("return_rate", "ratio", "pct", "Returned orders as a share of total orders.",
            ratio_of=["return_count", den],
            syn=["return rate", "returns rate", "rate of returns", "return percentage", "return ratio", "pct returned"])

    if cat == "hr" or col("salary") or col("employee_id"):
        eid, sal = col("employee_id"), col("salary")
        if eid:
            add("headcount", "count", "int", f"Number of different {eid} values.", expr=f"COUNT(DISTINCT s.{eid})", syn=["headcount", "employee count", "number of employees", "how many employees", "employees", "staff"])
        else:
            count_rows("headcount", "Number of rows.", ["headcount", "employee count", "employees", "staff"])
        if sal:
            total("total_salary", f"s.{sal}", "money", f"Total of {sal}. Sensitive: shown only for groups of at least 5 people.", syn=["total salary", "payroll", "salary cost"], sensitive=True)
            add("avg_salary", "ratio", "money", f"Average of {sal}. Sensitive.", ratio_of=["total_salary", "headcount"], syn=["average salary", "avg salary", "salary", "salaries", "average pay"], sensitive=True)
    rt = col("rating") or next((c["name"] for c in cols if "satisfaction" in c["name"].lower() or "rating" in c["name"].lower()), None)
    if rt:
        average("avg_rating", rt, "num", f"Average of {rt}.", syn=["average rating", "rating", "ratings", "satisfaction", "customer satisfaction", "csat", "nps", "score"])
    if cat == "feedback":
        count_rows("feedback_count", "Number of feedback rows.", ["feedback", "feedback count", "responses", "reviews"])
    for role, nm_, syn in (("duration", "avg_duration", ["duration", "average duration", "cycle time"]), ("delay", "avg_delay", ["delay", "average delay", "delays"]),
                           ("progress", "avg_progress", ["progress", "average progress", "completion"])):
        if col(role):
            average(nm_, col(role), "pct" if role == "progress" else "num", f"Average of {col(role)}.", syn=syn)
    if col("defects"):
        total("total_defects", f"s.{col('defects')}", "int", f"Total of {col('defects')}.", syn=["defects", "total defects", "rejects"])
    if amt and meaning in ("tax", "balance", "other"):
        total(f"total_{amt}", f"s.{amt}", "money", f"Total of the {amt} column, which you confirmed means '{meaning}'. It is not treated as revenue.", syn=[f"total {_humanize(amt)}", _humanize(amt)])
    # Skip creating duplicate generic measures for columns that are already represented as official metrics
    already_represented = set()
    if "gross_profit" in M or "profit" in M:
        already_represented.add("profit")
    if "return_count" in M:
        already_represented.update(["returned", "is_returned", "returns", "refunded"])
    if "on_hand_units" in M:
        already_represented.update(["on_hand", "inventory_on_hand", "stock"])
    if "reorder_point_units" in M:
        already_represented.update(["reorder_level", "reorder_point"])
    for c_ in cols:
        if c_["role"] == "measure" and c_["name"].lower() not in already_represented:
            nm = c_["name"]
            if c_["raw_type"] == "percent":
                average(f"avg_{nm}", nm, "pct", f"Average of {nm}.", syn=[f"average {_humanize(nm)}"])
            else:
                total(f"total_{nm}", f"s.{nm}", "num", f"Total of {nm}.", syn=[f"total {_humanize(nm)}", _humanize(nm)])
                average(f"avg_{nm}", nm, "num", f"Average of {nm}.", syn=[f"average {_humanize(nm)}"])
    count_rows(f"{key}_records", f"Number of rows in {src['label']}.", ["records", "rows", f"{src['label'].lower()} records"])
    if not any(not m.get("hidden") and n != f"{key}_records" for n, m in M.items()):
        pass
    return d, M, extra
