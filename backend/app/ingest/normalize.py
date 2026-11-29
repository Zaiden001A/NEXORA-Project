"""Turns a reviewed table into typed, analysis-ready rows and writes it to the organization's own database file."""
import re
import sqlite3

import pandas as pd

from .inspect import NA_TOKENS, ERR_TOKENS, IngestError, _blank, parse_number

RESERVED = {"order", "group", "select", "from", "where", "table", "index", "key", "desc", "asc", "limit", "values", "by", "to", "in", "is", "as", "on", "and",
            "or", "not", "null", "case", "when", "then", "else", "end", "join", "left", "right", "all", "any", "with", "date", "time", "timestamp", "year", "month",
            "day", "hour", "quarter", "default", "check", "primary", "references", "union", "having", "like", "between", "exists", "set", "update", "insert", "delete",
            "drop", "create", "alter", "rowid", "region_", "type", "count", "sum", "avg", "min", "max", "text", "real", "integer", "level", "row", "rows", "value"}


def snake(name, taken=()):
    s = re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_") or "col"
    if s[0].isdigit():
        s = "c_" + s
    if s in RESERVED:
        s += "_"
    base, k = s, 2
    while s in taken:
        s, k = f"{base}_{k}", k + 1
    return s


def to_number(v):
    if _blank(v):
        return None
    if isinstance(v, str) and (v.strip().lower() in NA_TOKENS or v.strip().lower() in ERR_TOKENS):
        return None
    return parse_number(v)[0]


def to_date(series, fmt):
    vals = series.tolist()
    out = []
    for v in vals:
        if _blank(v) or (isinstance(v, str) and (v.strip().lower() in NA_TOKENS or v.strip().lower() in ERR_TOKENS)):
            out.append(None)
            continue
        try:
            if fmt in ("dmy", "mdy"):
                out.append(pd.to_datetime(v, dayfirst=(fmt == "dmy"), errors="raise").date().isoformat())
            elif fmt == "iso":
                out.append(pd.to_datetime(v, errors="raise").date().isoformat())
            else:
                out.append(pd.to_datetime(v, errors="raise").date().isoformat())
        except Exception:
            out.append(None)
    return out


def normalize_frame(df, columns):
    """columns: [{name, role, type, raw_type, date_format, include, pii, sensitive}]. Returns (typed_df, colmap, notes).
    Refuses to guess day/month order or mixed formats."""
    notes, colmap, taken, out = [], {}, set(), {}
    for c in columns:
        if c.get("include") is False or c["role"] == "ignore":
            continue
        name = c["name"]
        clean = snake(name, taken)
        taken.add(clean)
        colmap[name] = clean
        s = df[name]
        rt = c["raw_type"]
        if rt in ("date", "datetime") or c["role"] in ("date", "other_date", "start_date", "end_date", "due_date", "hire_date"):
            fmt = c.get("date_format_confirmed") or c.get("date_format")
            if fmt in ("ambiguous", "mixed", None) and rt not in ("date", "datetime"):
                raise IngestError(f"The dates in '{name}' need a confirmed format (day-first or month-first) before they can be used.")
            if fmt in ("ambiguous", "mixed"):
                raise IngestError(f"The dates in '{name}' need a confirmed format (day-first or month-first) before they can be used.")
            if fmt == "native":
                vals = [None if _blank(v) else pd.to_datetime(v).date().isoformat() for v in s.tolist()]
            else:
                vals = to_date(s, fmt)
            bad = sum(1 for a, b in zip(s.tolist(), vals) if not _blank(a) and b is None)
            if bad:
                notes.append(f"{bad} values in '{name}' could not be read as dates and were stored as empty.")
            out[clean] = vals
        elif rt in ("integer", "decimal", "currency", "percent"):
            out[clean] = [to_number(v) for v in s.tolist()]
        elif rt == "boolean":
            out[clean] = [None if _blank(v) else (1 if str(v).strip().lower() in ("true", "yes", "y", "1") else 0) for v in s.tolist()]
        else:
            vals = []
            for v in s.tolist():
                if _blank(v) or (isinstance(v, str) and (v.strip().lower() in NA_TOKENS or v.strip().lower() in ERR_TOKENS)):
                    vals.append(None)
                else:
                    vals.append(re.sub(r"\s+", " ", str(v)).strip())
            out[clean] = vals
    out["_src_row"] = df["_src_row"].tolist()
    return pd.DataFrame(out), colmap, notes


def write_table(db_path, table, df, key=None, date_col=None):
    con = sqlite3.connect(db_path)
    try:
        chunk = max(1, 900 // max(1, len(df.columns)))
        df.to_sql(table, con, if_exists="replace", index=False, method="multi", chunksize=chunk)
        for col in {c for c in (key, date_col) if c and c in df.columns}:
            con.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_{col} ON [{table}]([{col}])")
        con.commit()
    finally:
        con.close()


def build_fact(db_path, name, grain, joins):
    """joins: [{child_column, parent_table, parent_column}] (many-to-one, approved by a person).
    Left-joins parent attributes onto the grain table. Refuses if any join changes the number of rows."""
    con = sqlite3.connect(db_path)
    try:
        cols = lambda t: [r[1] for r in con.execute(f"PRAGMA table_info([{t}])")]
        base = cols(grain)
        select, joins_sql, taken, origin = [f"g.[{c}] AS [{c}]" for c in base], [], set(base), {c: (grain, c) for c in base}
        n0 = con.execute(f"SELECT COUNT(*) FROM [{grain}]").fetchone()[0]
        for k, j in enumerate(joins):
            p, al = j["parent_table"], f"p{k}"
            joins_sql.append(f"LEFT JOIN [{p}] {al} ON g.[{j['child_column']}] = {al}.[{j['parent_column']}]")
            for c in cols(p):
                if c in ("_src_row", j["parent_column"]):
                    continue
                nm = c if c not in taken else f"{j.get('alias', p)}_{c}"
                taken.add(nm)
                select.append(f"{al}.[{c}] AS [{nm}]")
                origin[nm] = (p, c)
        con.execute(f"DROP TABLE IF EXISTS [{name}]")
        con.execute(f"CREATE TABLE [{name}] AS SELECT {', '.join(select)} FROM [{grain}] g " + " ".join(joins_sql))
        n1 = con.execute(f"SELECT COUNT(*) FROM [{name}]").fetchone()[0]
        if n1 != n0:
            con.execute(f"DROP TABLE [{name}]")
            con.commit()
            raise IngestError(f"Joining would change the row count from {n0:,} to {n1:,}, which means a parent key is not unique and rows would be double counted. Nothing was built.")
        con.commit()
        return {"rows": n1, "origin": origin}
    finally:
        con.close()
