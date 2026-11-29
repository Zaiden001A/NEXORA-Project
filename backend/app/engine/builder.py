"""Builds governed SQL from the organization's metric catalog. Every dataset domain is ONE flat table, so
the second (independent) route for a total is a different query shape over the same rows."""


def lit(v):
    return "'" + str(v).replace("'", "''") + "'"


def filter_sql(sem, domain, f):
    expr = sem.domains[domain]["dimensions"][f["dim"]]["expr"]
    return f"{expr} {'<>' if f.get('op') == '!=' else '='} {lit(f['value'])}"


def period_sql(sem, domain, period):
    col = sem.domains[domain].get("date_column")
    if not period or not col:
        return None
    return f"{col} BETWEEN {lit(period['start'])} AND {lit(period['end'])}"


def where_parts(sem, domain, filters, period):
    parts = [filter_sql(sem, domain, f) for f in filters]
    p = period_sql(sem, domain, period)
    if p:
        parts.append(p)
    return parts


def build(sem, domain, metrics, dims=(), filters=(), period=None, order_desc=True, limit=None, parts=False, min_group=5):
    d = sem.domains[domain]
    cols = [f"{d['dimensions'][x]['expr']} AS {x}" for x in dims]
    for m in metrics:
        mi = sem.metrics[m]
        if mi["kind"] == "ratio":
            num, den = sem.ratio_exprs(m)
            cols.append(f"CAST({num} AS REAL) / NULLIF({den}, 0) AS {m}")
            if parts:
                cols += [f"{num} AS {m}__num", f"{den} AS {m}__den"]
        else:
            cols.append(f"{mi['expr']} AS {m}")
    cols.append(f"{d['count_expr']} AS _n")
    sql = f"SELECT {', '.join(cols)}\nFROM {d['from']}"
    w = where_parts(sem, domain, filters, period)
    if w:
        sql += "\nWHERE " + " AND ".join(w)
    if dims:
        sql += "\nGROUP BY " + ", ".join(str(i + 1) for i in range(len(dims)))
        if d.get("group_guard"):
            sql += f"\nHAVING COUNT(*) >= {min_group}"
        time_dims = [x for x in dims if d["dimensions"][x].get("time")]
        if time_dims:
            sql += f"\nORDER BY {dims.index(time_dims[0]) + 1} ASC"
        else:
            sql += f"\nORDER BY {metrics[0]} {'DESC' if order_desc else 'ASC'}"
    if limit:
        sql += f"\nLIMIT {int(limit)}"
    return sql


def _table_alias(sem, domain):
    d = sem.domains[domain]
    parts = d["from"].split()
    return parts[0], (parts[1] if len(parts) > 1 else parts[0])


def alt_total_sql(sem, domain, metric, filters, period):
    """A second route to the same total: sum the value over the row ids picked by a separate sub-query."""
    mi = sem.metrics[metric]
    alt = mi.get("alt")
    if not alt:
        return None
    tbl, al = _table_alias(sem, domain)
    w = where_parts(sem, domain, filters, period)
    if alt.get("cond"):
        w.append(alt["cond"])
    inner = f"SELECT {al}.rowid FROM {tbl} {al}" + (" WHERE " + " AND ".join(w) if w else "")
    return f"SELECT SUM({alt['expr']}) FROM {tbl} {al} WHERE {al}.rowid IN ({inner})"


def fanout_sql(sem, domain, filters, period):
    """Row counts: what the executed query joined versus the plain filtered rows of the table."""
    tbl, al = _table_alias(sem, domain)
    w = where_parts(sem, domain, filters, period)
    plain = f"SELECT COUNT(*) FROM {tbl} {al}" + (" WHERE " + " AND ".join(w) if w else "")
    return plain, plain
