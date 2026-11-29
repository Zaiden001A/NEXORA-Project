"""The Table Finder for one organization: tables, columns, data trust scores, and the snapshot fingerprint."""
import hashlib
import sqlite3
from datetime import date


class Catalog:
    def __init__(self, db_path, sem, meta=None):
        """meta: {table: {"key": id column or None, "date": date column or None, "version": int, "description": str}}"""
        self.db_path, self.sem, self.meta = str(db_path), sem, meta or {}
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        self.columns = {}
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            self.columns[t.lower()] = [r[1].lower() for r in con.execute(f"PRAGMA table_info([{t}])")]
        self.domain_as_of, starts = {}, []
        for dom, d in sem.domains.items():
            col = d.get("date_column")
            if col:
                mn, mx = con.execute(f"SELECT MIN({col}), MAX({col}) FROM {d['from']}").fetchone()
                if mx:
                    self.domain_as_of[dom] = date.fromisoformat(mx[:10])
                    starts.append(date.fromisoformat(mn[:10]))
        self.as_of = max(self.domain_as_of.values()) if self.domain_as_of else date.today()
        self.data_start = min(starts) if starts else self.as_of
        self.trust = self._trust(con)
        self.snapshot_id = self._snapshot(con)
        sem.load_values(con)
        con.close()

    def _snapshot(self, con):
        h = hashlib.sha256()
        for t in sorted(self.columns):
            n, mx = con.execute(f"SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM [{t}]").fetchone()
            h.update(f"{t}:{n}:{mx}:{self.meta.get(t, {}).get('version', 0)};".encode())
        return "snap-" + h.hexdigest()[:12]

    def _trust(self, con):
        out = {}
        for t, cols in self.columns.items():
            n = con.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0]
            if n == 0:
                out[t] = {"rows": 0, "completeness": 0, "uniqueness": 0, "freshness_days": None, "score": 0, "deprecated": False, "description": ""}
                continue
            nulls = sum(con.execute(f"SELECT COUNT(*) - COUNT([{c}]) FROM [{t}]").fetchone()[0] for c in cols)
            completeness = 1 - nulls / max(1, n * len(cols))
            m = self.meta.get(t, {})
            key = m.get("key")
            uniqueness = (con.execute(f"SELECT COUNT(DISTINCT [{key}]) FROM [{t}]").fetchone()[0] / n) if key and key in cols else 1.0
            fresh_days, fresh = None, 1.0
            dc = m.get("date")
            if dc and dc in cols:
                mx = con.execute(f"SELECT MAX([{dc}]) FROM [{t}]").fetchone()[0]
                if mx:
                    fresh_days = (self.as_of - date.fromisoformat(mx[:10])).days
                    fresh = max(0.0, 1 - max(0, fresh_days) / 180)
            out[t] = {"rows": n, "completeness": round(completeness, 4), "uniqueness": round(uniqueness, 4), "freshness_days": fresh_days,
                      "score": round(0.4 * completeness + 0.3 * fresh + 0.3 * uniqueness, 3), "deprecated": bool(m.get("deprecated")),
                      "description": m.get("description", "")}
        return out

    def domain_trust(self, domain):
        tabs = [t for t in self.sem.domains[domain]["tables"] if t in self.trust] or list(self.trust)
        worst = min(tabs, key=lambda t: self.trust[t]["score"])
        return {"score": self.trust[worst]["score"], "weakest_table": worst, "tables": {t: self.trust[t] for t in tabs}}

    def tables_for(self, domain):
        return list(self.sem.domains[domain]["tables"])

    def describe(self):
        return "\n".join(f"{t}({', '.join(cols)})" for t, cols in self.columns.items() if not self.trust[t]["deprecated"])
