"""Leak prevention across a whole session.

* Minimum group size: no group smaller than the limit may be summarised.
* Differencing attack detector: two answers whose groups differ by fewer than the limit people would
  let someone subtract one from the other and reveal a few people's values. Blocked.
* Privacy budget: every sensitive (salary) answer spends budget. When it is used up, more needs approval.
"""
import re
import threading


class PrivacyManager:
    def __init__(self, sandbox, sem, policies):
        self.sb, self.sem, self.p = sandbox, sem, policies
        self.k = policies["global"]["min_group_size"]
        self.sessions = {}
        self.lock = threading.Lock()

    def _state(self, key, budget):
        return self.sessions.setdefault(key, {"used": 0, "budget": budget, "populations": []})

    def status(self, user, session_id):
        budget = self.p["roles"][user["role"]].get("privacy_budget", 0)
        st = self._state(f"{user['id']}:{session_id}", budget)
        return {"used": st["used"], "budget": st["budget"], "remaining": max(0, st["budget"] - st["used"])}

    def _populations(self, intent, user, filters):
        """The sets of employee IDs that each result group is made of (looked up internally)."""
        from .builder import filter_sql, lit
        dom = intent.domain
        d = self.sem.domains[dom]
        w = [filter_sql(self.sem, dom, f) for f in filters]
        where = (" WHERE " + " AND ".join(w)) if w else ""
        if intent.dims:
            dexpr = d["dimensions"][intent.dims[0]]["expr"]
            sql = f"SELECT {dexpr} AS g, {d['id_column']} FROM {d['from']}{where}"
        else:
            sql = f"SELECT 'all' AS g, {d['id_column']} FROM {d['from']}{where}"
        rows = self.sb.run(sql, deny_columns=[], max_rows=100000)["rows"]
        groups = {}
        for g, eid in rows:
            groups.setdefault(g, set()).add(eid)
        return {g: s for g, s in groups.items() if len(s) >= self.k}

    def authorize(self, intent, user, session_id):
        """Returns (ok, rule, reason, budget_status). Call once per sensitive answer, before running it."""
        role = self.p["roles"][user["role"]]
        budget = role.get("privacy_budget", 0)
        key = f"{user['id']}:{session_id}"
        with self.lock:
            st = self._state(key, budget)
            if budget <= 0:
                return False, "privacy_budget", "Your role has no privacy budget for sensitive figures such as pay.", self.status(user, session_id)
            pops = self._populations(intent, user, intent.filters)
            if not pops:
                return False, "min_group_size", f"Every matching group has fewer than {self.k} people, so I cannot show it without revealing individuals.", self.status(user, session_id)
            new_sets = list(pops.values())
            for old_label, old in st["populations"]:
                for a in new_sets:
                    diff = len(a ^ old)
                    if 0 < diff < self.k:
                        return False, "inference_attack", (f"Blocked: this answer, combined with your earlier question ({old_label}), "
                                       f"would let someone work out the figures for only {diff} "
                                       f"{'person' if diff == 1 else 'people'}. Groups must differ by at least {self.k}."), self.status(user, session_id)
            cost = 1 + (1 if min(len(a) for a in new_sets) < 3 * self.k else 0)
            if st["used"] + cost > st["budget"]:
                return False, "privacy_budget", "Your privacy budget for this session is used up. A data owner must approve more sensitive questions.", self.status(user, session_id)
            st["used"] += cost
            label = intent.question[:60]
            st["populations"].extend((label, a) for a in new_sets)
            return True, "", "", self.status(user, session_id)
