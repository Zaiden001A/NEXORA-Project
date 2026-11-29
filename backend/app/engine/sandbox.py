"""The Safe Runner. Opens the database READ-ONLY, with a time limit, a row limit and an engine-level
authorizer that refuses anything except SELECT. This is the second lock after the Guardian."""
import re
import sqlite3
import time
from pathlib import Path



class SandboxError(Exception):
    pass


class Sandbox:
    def __init__(self, db_path, max_rows=1000, timeout=5.0, hardened=True, blocked=()):
        self.blocked = {b.lower() for b in blocked}
        self.hardened = hardened   # False exists only so the ablation study can measure what each lock is worth
        self.db_path = str(Path(db_path).resolve())
        self.max_rows = max_rows
        self.timeout = timeout

    def _connect(self, deny_columns):
        if not self.hardened:
            return sqlite3.connect(self.db_path, check_same_thread=False)
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
        con.execute("PRAGMA query_only = ON")
        deny = {c.lower() for c in deny_columns}

        def auth(action, a1, a2, db, trig):
            ok, no = sqlite3.SQLITE_OK, sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_SELECT:
                return ok
            if action == sqlite3.SQLITE_READ:
                t = (a1 or "").lower()
                if t in self.blocked or t.startswith("sqlite_"):
                    return no
                if a2 and f"{t}.{a2.lower()}" in deny:
                    return no
                return ok
            if action == sqlite3.SQLITE_FUNCTION:
                return no if (a2 or "").lower() in {"load_extension", "readfile", "writefile"} else ok
            if action == getattr(sqlite3, "SQLITE_RECURSIVE", 33):
                return ok
            return no

        con.set_authorizer(auth)
        return con

    def run(self, sql, deny_columns=(), max_rows=None):
        max_rows = max_rows or self.max_rows
        con = self._connect(deny_columns)
        t0 = time.time()
        deadline = t0 + self.timeout
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 20000)
        try:
            plan = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]  # dry run
            cur = con.execute(sql)
            cols = [c[0] for c in (cur.description or [])]
            rows = cur.fetchmany(max_rows + 1) if cur.description else []
            if not self.hardened:
                con.commit()   # an unprotected system would keep the change; only used by the ablation study
        except sqlite3.OperationalError as e:
            raise SandboxError("The query took too long or failed: " + str(e))
        except sqlite3.DatabaseError as e:
            raise SandboxError("The database refused the query: " + str(e))
        finally:
            con.close()
        truncated = len(rows) > max_rows
        rows = [list(r) for r in rows[:max_rows]]
        return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated,
                "ms": round((time.time() - t0) * 1000, 1), "plan": plan,
                "scans": sum(1 for p in plan if re.match(r"SCAN", p))}
