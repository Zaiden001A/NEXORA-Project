"""The SQL Guardian. It reads the query as a structure (not as text), never trusts the SQL Writer,
and decides: approve, rewrite safely, or refuse with a reason."""
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

FORBIDDEN_NODES = tuple(getattr(exp, n) for n in
                        ["Insert", "Update", "Delete", "Drop", "Create", "Alter", "Command", "Pragma", "Merge",
                         "Transaction", "Commit", "Rollback", "Use", "Set", "Attach", "Detach"] if hasattr(exp, n))
FORBIDDEN_FUNCS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


@dataclass
class Verdict:
    approved: bool
    original: str
    sql: str = ""
    reason: str = ""
    rule: str = ""
    rewrites: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    deny_columns: list = field(default_factory=list)
    uses_aggregate_only: bool = False


def lit(v):
    return "'" + str(v).replace("'", "''") + "'"


class Guardian:
    def __init__(self, policies, catalog):
        self.p = policies
        self.g = policies["global"]
        self.catalog = catalog

    # ---- role helpers ---------------------------------------------------
    def role_of(self, user):
        return self.p["roles"][user["role"]]

    def denied_columns(self, user):
        role = self.role_of(user)
        return {c.lower() for c in self.g["pii_columns"] + role.get("denied_columns", [])}

    def aggregate_only(self, user):
        return {c.lower() for c in self.g["aggregate_only_columns"]} - self.denied_columns(user)

    def _reject(self, original, rule, reason):
        return Verdict(False, original, reason=reason, rule=rule)

    # ---- the check ------------------------------------------------------
    def check(self, sql, user, raw=False):
        if "--" in sql or "/*" in sql:
            return self._reject(sql, "no_comments", "SQL comments are not allowed because they can hide instructions.")
        try:
            stmts = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
        except Exception as e:
            return self._reject(sql, "parse_error", f"I could not read this SQL: {str(e)[:120]}")
        if len(stmts) != 1:
            return self._reject(sql, "single_statement", "Only one SQL statement is allowed at a time.")
        tree = stmts[0]
        if not isinstance(tree, (exp.Select, exp.Union)) or any(tree.find(n) for n in FORBIDDEN_NODES):
            return self._reject(sql, "read_only", "Only read-only SELECT queries are allowed. This system never changes data.")
        if raw and not self.role_of(user).get("raw_sql", False):
            return self._reject(sql, "raw_sql_role", f"The {user['role']} role cannot run its own SQL.")

        for fn in tree.find_all(exp.Func):
            name = (fn.sql_name() if hasattr(fn, "sql_name") else "").lower()
            if isinstance(fn, exp.Anonymous):
                name = str(fn.name).lower()
            if name in FORBIDDEN_FUNCS:
                return self._reject(sql, "forbidden_function", f"The function {name} is not allowed.")

        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        tables = {}
        for t in tree.find_all(exp.Table):
            name = t.name.lower()
            if name in ctes:
                continue
            tables[(t.alias or t.name).lower()] = name
        names = sorted(set(tables.values()))
        for n in names:
            if n in [b.lower() for b in self.g["blocked_tables"]] or n.startswith("sqlite_"):
                dep = self.catalog.trust.get(n, {}).get("deprecated")
                why = "is an old duplicate table and must not be used" if dep else "is not available"
                return self._reject(sql, "blocked_table", f"The table {n} {why}.")
            if n not in [a.lower() for a in self.g["allowed_tables"]]:
                return self._reject(sql, "unknown_table", f"The table {n} is not in the list of tables I may read.")

        joins = list(tree.find_all(exp.Join))
        if len(joins) > self.g.get("max_joins", 6):
            return self._reject(sql, "too_many_joins", "This query joins too many tables and may be too expensive.")
        for j in joins:
            if not j.args.get("on") and not j.args.get("using"):
                return self._reject(sql, "cartesian", "A join without a condition would multiply rows. Add a join condition.")

        denied, agg_only = self.denied_columns(user), self.aggregate_only(user)
        all_cols = {f"{t}.{c}" for t in names for c in self.catalog.columns.get(t, [])}
        used_agg = False
        for col in tree.find_all(exp.Column):
            cname = col.name.lower()
            if col.table and col.table.lower() in tables:
                cands = [f"{tables[col.table.lower()]}.{cname}"]
            else:
                cands = [x for x in all_cols if x.endswith("." + cname)]
            for cand in cands:
                if cand in denied:
                    return self._reject(sql, "protected_column",
                                        f"The column {cand} is protected for the {user['role']} role.")
                if cand in agg_only:
                    anc = col.find_ancestor(exp.AggFunc)
                    if not isinstance(anc, (exp.Avg, exp.Sum, exp.Count)):
                        return self._reject(sql, "aggregate_only",
                                            f"{cand} holds individual salaries. Only totals and averages (AVG, SUM) are allowed.")
                    sel = col.find_ancestor(exp.Select)
                    if sel is not None and sel.args.get("group") and not self._has_group_guard(sel):
                        return self._reject(sql, "min_group_size",
                                            f"Grouped salary queries need HAVING COUNT(*) >= {self.g['min_group_size']} "
                                            "so no group can reveal individuals.")
                    used_agg = True
        for star in tree.find_all(exp.Star):
            if isinstance(star.parent, exp.Count):
                continue
            for t in names:
                for c in self.catalog.columns.get(t, []):
                    if f"{t}.{c}" in denied or f"{t}.{c}" in agg_only:
                        return self._reject(sql, "select_star",
                                            f"SELECT * would include the protected column {t}.{c}. Please list the columns you need.")

        rewrites = []
        scope = user.get("row_scope")   # e.g. {"column": "region", "value": "South"} set on the member
        if scope:
            col, val = scope["column"].lower(), scope["value"]
            for t in list(tree.find_all(exp.Table)):
                name = t.name.lower()
                if name in ctes or col not in self.catalog.columns.get(name, []):
                    continue
                alias = t.alias or t.name
                keep = [c for c in self.catalog.columns[name]
                        if f"{name}.{c}" not in denied and (f"{name}.{c}" not in agg_only or used_agg)]
                inner = sqlglot.parse_one(f"SELECT {', '.join(keep)} FROM {name} WHERE {col} = {lit(val)}", read="sqlite")
                t.replace(exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias))))
                rewrites.append(f"Row-level security: {name} limited to {col} = {val}")

        max_rows = self.g["max_rows"]
        if isinstance(tree, exp.Union):
            tree = sqlglot.select("*").from_(tree.subquery("u")).limit(max_rows)
            rewrites.append(f"Added a row limit of {max_rows}")
        else:
            lim = tree.args.get("limit")
            if lim is None:
                tree = tree.limit(max_rows)
                rewrites.append(f"Added a row limit of {max_rows}")
            else:
                try:
                    if int(lim.expression.name) > max_rows:
                        tree = tree.limit(max_rows)
                        rewrites.append(f"Lowered the row limit to {max_rows}")
                except Exception:
                    pass
        deny_for_engine = [c for c in denied]
        if not used_agg:
            deny_for_engine += list(agg_only)
        return Verdict(True, sql, sql=tree.sql(dialect="sqlite"), rewrites=rewrites, tables=names,
                       deny_columns=sorted(set(deny_for_engine)), uses_aggregate_only=used_agg)

    def _has_group_guard(self, sel):
        k = self.g["min_group_size"]
        having = sel.args.get("having")
        if having is None:
            return False
        for cmp_ in list(having.find_all(exp.GTE)) + list(having.find_all(exp.GT)):
            left, right = cmp_.this, cmp_.expression
            if left.find(exp.Count) is not None and isinstance(right, exp.Literal) and right.is_int:
                n = int(right.name)
                if (isinstance(cmp_, exp.GTE) and n >= k) or (isinstance(cmp_, exp.GT) and n >= k - 1):
                    return True
        return False
