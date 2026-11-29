"""The Manager (Orchestrator). Runs the whole chain for one question:
read -> find data -> pick metric meaning -> write SQL -> Guardian -> Safe Runner -> Number Checker ->
Red Team -> insights -> charts -> explanation -> proof + record."""
import hashlib
import json
import re
import time
import uuid

from dataclasses import asdict

from . import builder, charts, fmt, insights, intent as intent_mod, narrator, red_team, verifier
from .catalog import Catalog
from .guardian import Guardian
from .narrator import Facts
from .privacy import PrivacyManager
from .sandbox import Sandbox, SandboxError
from .semantic import Semantic

__version__ = "1.0"


class Refused(Exception):
    def __init__(self, rule, reason):
        super().__init__(reason)
        self.rule, self.reason = rule, reason


class QueryError(Exception):
    pass


HELP_SUGGEST = {
    "individual_listing": "Try a group question instead, for example: Average salary by department.",
    "individual_level": "Try a group question instead, for example: Average salary by department.",
    "re_identification": "Try a larger group, for example: Average salary by department.",
    "write_attempt": "I can read and explain data. Try: What was net revenue last quarter?",
    "prompt_injection": "Ask a normal business question, for example: Net revenue by region.",
}


class Run:
    def __init__(self, agent, user, session_id, question):
        self.agent, self.user, self.session_id, self.question = agent, user, session_id, question
        self.answer_id = "a-" + uuid.uuid4().hex[:10]
        self.queries, self.trace = [], []
        self.F = Facts()
        self.F.allow(agent.k, 30)
        self.t0 = time.time()

    def step(self, name, status, detail):
        self.trace.append({"agent": name, "status": status, "detail": detail, "t": round((time.time() - self.t0) * 1000)})

    def q(self, label, sql, internal=False, raw=False):
        a = self.agent
        v = a.guardian.check(sql, self.user, raw=raw)
        if not v.approved:
            self.step("Guardian", "refused", f"{v.rule}: {v.reason}")
            raise Refused(v.rule, v.reason)
        try:
            res = a.sandbox.run(v.sql, deny_columns=v.deny_columns)
        except SandboxError as e:
            self.step("Safe Runner", "error", str(e))
            raise QueryError(str(e))
        rec = {"id": f"q{len(self.queries) + 1}", "label": label, "purpose": "check" if internal else "answer",
               "sql_original": sql, "sql": v.sql, "sql_hash": hashlib.sha256(v.sql.encode()).hexdigest()[:16],
               "rows_hash": hashlib.sha256(json.dumps(res["rows"], default=str).encode()).hexdigest()[:16],
               "columns": res["columns"], "rows": res["rows"], "row_count": res["row_count"], "truncated": res["truncated"],
               "ms": res["ms"], "rewrites": v.rewrites, "deny_columns": v.deny_columns, "scans": res["scans"]}
        self.queries.append(rec)
        return rec

    def qmap(self):
        return {r["id"]: r for r in self.queries}


class ChatEngine:
    """Answers questions for ONE organization, using only that organization's data file, catalog and rules."""

    def __init__(self, org_id, db_path, semantic_raw, meta, policies, store, llm=None, max_rows=1000, timeout=5.0):
        self.org_id, self.store, self.llm, self.policies = org_id, store, llm, policies
        self.sem = Semantic(semantic_raw)
        self.catalog = Catalog(db_path, self.sem, meta)
        self.k = policies["global"]["min_group_size"]
        self.guardian = Guardian(policies, self.catalog)
        self.sandbox = Sandbox(str(db_path), max_rows, timeout, blocked=policies["global"]["blocked_tables"])
        self.privacy = PrivacyManager(self.sandbox, self.sem, policies)
        self.known_values = sorted({v for d in self.sem.values.values() for dd in d.values() for v in dd.values()})

    # ------------------------------------------------------------------ entry
    def ask(self, question, user, session_key="default", choices=None, context=None):
        run = Run(self, user, session_key, question)
        prev = None
        if context:
            try:
                prev = intent_mod.Intent(**context)
            except Exception:
                prev = None
        it = None
        try:
            it = intent_mod.parse(question, self.sem, self.catalog, choices, prev=prev)
            run.step("Question Reader", "ok", it.summary())
            resp = self._dispatch(run, it)
            if resp.get("status") in ("ok", "conflict") and it.kind in ("lookup", "why", "forecast", "compare", "cross"):
                resp["context"] = asdict(it)
        except Refused as r:
            resp = self._refused(run, r.rule, r.reason)
        except QueryError as e:
            resp = self._plain(run, "error", f"The query could not finish. {e}", None)
        resp["privacy"] = self.privacy.status(user, session_key)
        return resp

    def _dispatch(self, run, it):
        if it.kind == "refused":
            run.step("Policy check", "refused", it.refusal["rule"])
            raise Refused(it.refusal["rule"], it.refusal["reason"])
        if it.kind == "help":
            return self._help(run, it)
        if it.kind == "unsupported":
            run.step("Policy check", "unsupported", it.refusal["rule"])
            return self._plain(run, "needs_clarification", it.refusal["reason"], it)
        if it.kind == "raw_sql":
            run.step("Policy check", "refused", "governed_plans_only")
            raise Refused("governed_plans_only", "I run governed query plans built from your approved definitions, not arbitrary SQL. Ask your question in words and I will build the query.")
        if it.kind == "unknown":
            return self._unknown(run, it)
        if it.conflicts:
            return self._conflict(run, it)
        return {"lookup": self._lookup, "why": self._why, "forecast": self._forecast, "whatif": self._whatif,
                "compare": self._compare, "cross": self._cross}[it.kind](run, it)

    # ------------------------------------------------------------------ helpers
    def _scope(self, it):
        bits = []
        for f in it.filters:
            bits.append(("excluding " if f["op"] == "!=" else "in ") + f["value"])
        s = (" " + " ".join(bits)) if bits else ""
        if it.period and it.kind != "why":
            s += f" for {it.period['label']}"
        return s

    def _definitions(self, metrics):
        out = []
        for m in metrics:
            mi = self.sem.metrics[m]
            for c in self.sem.components(m):
                ci = self.sem.metrics[c]
                if not any(d["name"] == c for d in out):
                    out.append({"name": c, "version": ci["version"], "owner": ci["owner"],
                                "formula": ci.get("expr") or " / ".join(ci["ratio_of"]), "description": ci["description"]})
            if mi["kind"] == "ratio" and not any(d["name"] == m for d in out):
                out.append({"name": m, "version": mi["version"], "owner": mi["owner"],
                            "formula": " / ".join(mi["ratio_of"]), "description": mi["description"]})
        return out

    def _table(self, rec, metrics, dims, title):
        cols = [c for c in rec["columns"] if c != "_n" and "__" not in c]
        fm = {m: self.sem.metrics[m]["format"] for m in metrics}
        rows = []
        for r in rec["rows"]:
            rows.append([fmt.by_format(fm[c], v) if c in fm and v is not None else ("" if v is None else str(v))
                         for c, v in ((c, r[rec["columns"].index(c)]) for c in cols)])
        return {"title": title, "columns": [c.replace("_", " ") for c in cols], "rows": rows}

    def _checks_and_findings(self, run, spec, insight=None, llm_extra=None):
        checks = verifier.verify(run, self.sem, self.catalog, spec)
        run.step("Number Checker", "ok" if not any(c["status"] == "failed" for c in checks) else "failed",
                 f"{sum(c['status'] == 'passed' for c in checks)} passed, {sum(c['status'] == 'warning' for c in checks)} warnings, "
                 f"{sum(c['status'] == 'failed' for c in checks)} failed")
        findings = red_team.challenge(run, self.sem, self.catalog, {**spec, "intent": spec["intent"]}, insight, llm_extra)
        run.step("Red Team", "ok", f"{len(findings)} challenge(s) raised")
        return checks, findings

    def _finish(self, run, it, status, lines, tables=(), chart_list=(), checks=(), findings=(), recs=(), choices=None,
                metrics=(), domain=None, extra=None, check_numbers=True):
        answer_style = (run.user.get("preferences") or {}).get("answer_style")
        if answer_style == "concise":
            summary = narrator.apply_style(lines, "executive")
            critical = [line for line in lines if line.lower().startswith("caution:") or "not a forecast" in line.lower()
                        or "not measured" in line.lower() or "not a proven cause" in line.lower()
                        or "not proven causes" in line.lower() or "not a promise" in line.lower()]
            lines = list(dict.fromkeys(summary + critical))
        text = "\n".join(lines)
        checks, findings = list(checks), list(findings)
        if check_numbers:
            bad = run.F.unbound(text, self.known_values)
            checks.append({"name": "Numbers bound to results", "status": "failed" if bad else "passed",
                           "detail": ("These numbers in the text are not tied to a result: " + ", ".join(bad)) if bad
                           else "Every number in the explanation comes from a query result or a stated calculation."})
        trust = self.catalog.domain_trust(domain) if domain else {"score": 1.0}
        conf = verifier.confidence(checks, findings, trust) if checks else {"score": None, "reasons": [], "passed": 0}
        run.step("Explainer", "ok", "Wrote the answer in the style for the " + run.user["role"] + " role")
        queries = [{k: v for k, v in q.items() if k != "rows"} for q in run.queries]
        proof = {"org_id": self.org_id, "answer_id": run.answer_id, "created_at": time.time(), "agent_version": __version__,
                 "user": {"id": run.user["id"], "role": run.user["role"]}, "question": run.question,
                 "interpretation": it.summary() if it else "", "notes": it.notes if it else [],
                 "snapshot_id": self.catalog.snapshot_id, "metric_definitions": self._definitions(list(metrics)),
                 "queries": queries, "checks": checks, "red_team": findings, "confidence": conf,
                 "facts": run.F.items, "charts": list(chart_list), "status": status}
        ev_name = "answer" if status == "ok" else status
        ev_payload = {"answer_id": run.answer_id, "question": run.question, "status": status,
                      "queries": [q["sql_hash"] for q in queries], "confidence": conf["score"]}
        if queries and hasattr(self.store, "save_proof_and_audit"):
            self.store.save_proof_and_audit(run.answer_id, run.user, proof, ev_name, ev_payload)
        else:
            if queries:
                self.store.save_proof(run.answer_id, run.user, proof)
            self.store.audit(run.user, ev_name, ev_payload)
        run.step("Record Keeper", "ok", f"Saved proof {run.answer_id} to the audit log")
        out = {"answer_id": run.answer_id, "status": status, "text": text, "lines": lines, "interpretation": it.summary() if it else "",
               "notes": it.notes if it else [], "tables": list(tables), "charts": list(chart_list), "checks": checks,
               "findings": findings, "confidence": conf, "recommendations": list(recs), "choices": choices or [],
               "trace": run.trace, "queries": [{k: v for k, v in q.items() if k not in ("rows", "sql_original")} for q in run.queries],
               "snapshot_id": self.catalog.snapshot_id, "style": self.policies["roles"][run.user["role"]]["style"],
               "followups": self._followups(it, status)}
        first = next((q for q in run.queries if q["purpose"] == "answer"), None)
        out["data"] = {"columns": first["columns"], "rows": first["rows"][:200]} if first else None
        if extra:
            out.update(extra)
        return out

    def _followups(self, it, status):
        if not it or status not in ("ok",):
            return []
        sem, out = self.sem, []
        dom = sem.domains.get(it.domain) if it.domain else None
        timed = bool(dom and dom.get("date_column"))
        if it.kind == "lookup" and dom:
            if not it.dims and dom["explain_dimensions"]:
                out.append(f"Break it down by {dom['explain_dimensions'][0]}")
            elif it.dims and it.dims[0] not in ("month", "quarter", "year") and timed:
                out.append("Show it as a monthly trend")
            if timed and not dom.get("restricted"):
                out.append("Why did it change?")
                out.append("What about the previous quarter?")
        elif it.kind == "why":
            out += ["Forecast it for the next 3 months"] + (["What if we raise prices by 5%?"] if sem.whatif_domain else [])
        elif it.kind == "compare" and dom and dom["explain_dimensions"]:
            out.append(f"Break it down by {dom['explain_dimensions'][0]}")
        elif it.kind == "forecast":
            out.append("Why did it change?")
        return out[:3]

    def _plain(self, run, status, text, it):
        lines = [text]
        self.store.audit(run.user, status, {"question": run.question, "text": text})
        return {"answer_id": run.answer_id, "status": status, "text": text, "lines": lines, "tables": [], "charts": [],
                "checks": [], "findings": [], "confidence": {"score": None, "reasons": []}, "recommendations": [],
                "choices": [], "trace": run.trace, "queries": [], "interpretation": it.summary() if it else "", "notes": []}

    def _refused(self, run, rule, reason):
        run.step("Decision", "refused", f"Refused by rule: {rule}")
        lines = [f"I cannot do that. {reason}"]
        if HELP_SUGGEST.get(rule):
            lines.append(HELP_SUGGEST[rule])
        out = self._plain(run, "refused", "\n".join(lines), None)
        out["lines"] = lines
        out["refusal"] = {"rule": rule, "reason": reason}
        self.store.audit(run.user, "refused", {"question": run.question, "rule": rule, "reason": reason})
        return out

    def _help(self, run, it):
        names = ", ".join(sorted(m.replace("__", " in ").replace("_", " ") for m, x in self.sem.visible_metrics().items() if not x.get("sensitive")))
        text = ("I answer questions about the data in this workspace, explain why a number changed, forecast it, and test what-ifs when the data allows. "
                "Metrics I know: " + names + ".")
        return self._plain(run, "info", text, it)

    def _unknown(self, run, it):
        if self.llm:
            plan = self.llm.plan_intent(run.question, self.sem)
            it2 = intent_mod.from_plan(plan, self.sem, self.catalog, run.question) if plan else None
            if it2:
                run.step("Question Reader (language model)", "ok", "The model proposed a plan. It is checked against your catalog. " + it2.summary())
                return self._dispatch(run, it2)
        run.step("Metric Dictionary", "unclear", "No known metric matched")
        return self._plain(run, "needs_clarification",
                           "I could not match your question to a metric in this workspace. Ask 'what can you do' to see the metrics I know, "
                           "and add how to split them (by month, by region...).", it)

    # ------------------------------------------------------------------ lookup
    def _lookup(self, run, it):
        sem, F, k = self.sem, run.F, self.k
        dom, dims, metrics = it.domain, it.dims, it.metrics
        run.step("Table Finder", "ok", f"Area: {sem.domains[dom]['label']}. Tables: {', '.join(self.catalog.tables_for(dom))}. "
                 f"Data trust {self.catalog.domain_trust(dom)['score']:.2f}")
        run.step("Metric Dictionary", "ok", "; ".join(f"{m} v{sem.metrics[m]['version']}" for m in metrics))
        if it.top_n: F.allow(it.top_n)
        sql = builder.build(sem, dom, metrics, dims, it.filters, it.period, it.order_desc, it.top_n, parts=True, min_group=k)
        run.step("SQL Writer", "ok", "Built from the official formulas")
        v = self.guardian.check(sql, run.user)           # look first, so the role rules give the clearest reason
        if not v.approved:
            run.step("Guardian", "refused", f"{v.rule}: {v.reason}")
            raise Refused(v.rule, v.reason)
        budget = None
        if any(sem.is_sensitive(m) for m in metrics):
            ok, rule, reason, budget = self.privacy.authorize(it, run.user, run.session_id)
            run.step("Privacy Guard", "ok" if ok else "refused", reason or f"Budget used {budget['used']} of {budget['budget']}")
            if not ok:
                raise Refused(rule, reason)
        main = run.q("answer", sql)
        run.step("Guardian", "approved", "; ".join(main["rewrites"]) or "Read-only, allowed tables and columns only")
        run.step("Safe Runner", "ok", f"{main['row_count']} rows in {main['ms']} ms")
        nrow = main["rows"][0][main["columns"].index("_n")] if main["rows"] and not dims else None
        if not main["rows"] or (not dims and nrow == 0):
            return self._no_data(run, it, dom)
        spec = {"domain": dom, "metrics": metrics, "dims": dims, "filters": it.filters, "period": it.period, "main": main,
                "generated": True, "top_limited": bool(it.top_n), "intent": it}
        checks, findings = self._checks_and_findings(run, spec)
        lines = self._lookup_lines(run, it, main, metrics, dims)
        if any(sem.is_sensitive(m) for m in metrics):
            lines.append(f"Groups with fewer than {F.num(k, 'policy: minimum group size')} people are hidden to protect privacy. "
                         f"Privacy budget used: {F.num(budget['used'], 'privacy ledger')} of {F.num(budget['budget'], 'policy: budget')}.")
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        table = self._table(main, metrics, dims, "Result")
        chart_list = self._lookup_chart(run, it, main, metrics, dims)
        return self._finish(run, it, "ok", lines, [table], chart_list, checks, findings, metrics=metrics, domain=dom)

    def _no_data(self, run, it, dom):
        dt = self.catalog.domain_trust(dom)
        wt = dt["tables"][dt["weakest_table"]]
        extra = ""
        if wt["freshness_days"] and wt["freshness_days"] > 30:
            extra = f" The {dt['weakest_table']} data ends {wt['freshness_days']} days before the latest data in the workspace, which may be why."
        txt = "I found no data for that question" + self._scope(it) + "." + extra + " I will not guess a number."
        out = self._plain(run, "no_data", txt, it)
        return out

    def _lookup_lines(self, run, it, rec, metrics, dims):
        sem, F = self.sem, run.F
        cols, rows, q = rec["columns"], rec["rows"], rec["id"]
        scope = self._scope(it)
        if not dims:
            return [f"{m.replace('_', ' ').title()}{scope}: {F.by(sem.metrics[m]['format'], rows[0][cols.index(m)], f'{q}:{m}')}." for m in metrics]
        m0 = metrics[0]; fm = sem.metrics[m0]["format"]; mi, di = cols.index(m0), cols.index(dims[0])
        is_time = sem.domains[it.domain]["dimensions"][dims[0]].get("time")
        name = m0.replace("_", " ").title()
        vals = [(str(r[di]), r[mi]) for r in rows if r[mi] is not None]
        if not vals:
            return [f"{name} has no values for this split."]
        if is_time:
            first, last = vals[0], vals[-1]
            hi, lo = max(vals, key=lambda x: x[1]), min(vals, key=lambda x: x[1])
            ch = (last[1] - first[1]) if fm == "pct" else ((last[1] - first[1]) / first[1] if first[1] else None)
            chs = F.pts(ch, f"derived from {q}") if fm == "pct" else F.pct(ch, f"derived from {q}", signed=True)
            return [f"{name}{scope} by {dims[0]}: from {F.by(fm, first[1], q)} in {first[0]} to {F.by(fm, last[1], q)} in {last[0]} ({chs}).",
                    f"Highest: {hi[0]} at {F.by(fm, hi[1], q)}. Lowest: {lo[0]} at {F.by(fm, lo[1], q)}."]
        top = vals[: 3]
        lead = "Lowest" if not it.order_desc else "Highest"
        lines = [f"{name}{scope} by {dims[0]}. {lead}: " + ", ".join(f"{a} ({F.by(fm, b, q)})" for a, b in top) + "."]

        # Explicit threshold explanation if question searched for values below a certain threshold (e.g. below 20%)
        m_thresh = re.search(r"\b(?:below|under|less than|<)\s*(\d+(?:\.\d+)?)\s*(%|percent)?", run.question.lower())
        if m_thresh:
            target_val = float(m_thresh.group(1))
            if fm == "pct":
                max_v = max((x[1] for x in vals if x[1] is not None), default=0)
                target_cmp = (target_val / 100.0) if (max_v <= 1.5 and target_val > 1.0) else (target_val if target_val > 1.0 else target_val * 100.0)
                qualifying = [x for x in vals if x[1] is not None and x[1] < target_cmp]
                if not qualifying:
                    lowest_item = min(vals, key=lambda x: x[1]) if vals else None
                    lowest_str = f" The lowest is {lowest_item[0]} at {fmt.by_format(fm, lowest_item[1])}." if lowest_item else ""
                    lines.append(f"Note: 0 {dims[0]}s have {name.lower()} below {target_val:g}%.{lowest_str}")
                else:
                    items_str = ", ".join(f"{q[0]} ({fmt.by_format(fm, q[1])})" for q in qualifying)
                    lines.append(f"{len(qualifying)} {dims[0]}{'s' if len(qualifying) != 1 else ''} below {target_val:g}%: {items_str}.")
            else:
                qualifying = [x for x in vals if x[1] is not None and x[1] < target_val]
                if not qualifying:
                    lowest_item = min(vals, key=lambda x: x[1]) if vals else None
                    lowest_str = f" The lowest is {lowest_item[0]} at {fmt.by_format(fm, lowest_item[1])}." if lowest_item else ""
                    lines.append(f"Note: 0 {dims[0]}s have {name.lower()} below {target_val:g}.{lowest_str}")
                else:
                    items_str = ", ".join(f"{q[0]} ({fmt.by_format(fm, q[1])})" for q in qualifying)
                    lines.append(f"{len(qualifying)} {dims[0]}{'s' if len(qualifying) != 1 else ''} below {target_val:g}: {items_str}.")

        if sem.metrics[m0]["kind"] == "sum" and not it.top_n and len(vals) > 1:
            tot = sum(b for _, b in vals)
            if tot:
                lines.append(f"{top[0][0]} makes up {F.pct(top[0][1] / tot, f'derived from {q}')} of the total of {F.by(fm, tot, f'derived: sum of {q}')}.")
        return lines

    def _lookup_chart(self, run, it, rec, metrics, dims):
        if not dims or len(rec["rows"]) < 2:
            return []
        fm = self.sem.metrics[metrics[0]]["format"]
        is_time = self.sem.domains[it.domain]["dimensions"][dims[0]].get("time")
        src = {"type": "rows", "q": rec["id"], "x": dims[0], "y": [metrics[0]], "limit": 40}
        return [charts.make("c1", f"{metrics[0].replace('_', ' ').title()} by {dims[0]}", "line" if is_time else "bar", fm, src, run.qmap(), [rec["id"]])]

    # ------------------------------------------------------------------ conflict (two meanings)
    def _conflict(self, run, it):
        sem, F = self.sem, run.F
        c = it.conflicts[0]
        if it.kind == "compare":
            it.period = it.sides[-1]["period"] or it.period
            it.notes.append("Choose a meaning first, then I will run the comparison.")
        cands, expl = c["candidates"], c["explain"]
        dom = sem.metrics[cands[0]]["domain"]
        it.domain = dom
        it.filters = [f for f in it.filters if f["dim"] in sem.domains[dom]["dimensions"]]
        run.step("Metric Dictionary", "conflict", f"'{c['term']}' means {' or '.join(cands)}")

        # If question is a root-cause (why) inquiry, run root-cause analysis on primary candidate with clear ambiguity note
        if it.kind == "why":
            import copy
            it_why = copy.copy(it)
            it_why.conflicts = []
            it_why.metrics = [cands[0]]
            resp = self._why(run, it_why)
            pref_note = f"Note: '{c['term']}' has multiple definitions ({cands[0].replace('_', ' ')} vs {cands[1].replace('_', ' ')}). Analyzing {cands[0].replace('_', ' ')} below. You can also select {cands[1].replace('_', ' ')}."
            resp["lines"] = [pref_note] + resp.get("lines", [])
            resp["text"] = "\n".join(resp["lines"])
            resp["choices"] = [{"term": c["term"], "metric": m, "label": "Analyze " + m.replace("_", " ")} for m in cands]
            return resp

        # If question is a side-by-side period or group comparison (e.g. Compare September and October revenue)
        if it.kind == "compare" and getattr(it, "sides", None) and len(it.sides) == 2:
            metrics_to_query = [m for m in cands if m in sem.metrics]
            s_a, s_b = it.sides[0], it.sides[1]
            rec_a = run.q(s_a["label"], builder.build(sem, dom, metrics_to_query, [], s_a["filters"], s_a["period"], parts=True))
            rec_b = run.q(s_b["label"], builder.build(sem, dom, metrics_to_query, [], s_b["filters"], s_b["period"], parts=True))
            fm = {m: sem.metrics[m]["format"] for m in metrics_to_query}

            lines = [f"Comparison for '{c['term']}' ({cands[0].replace('_', ' ')} vs {cands[1].replace('_', ' ')}) between {s_a['label']} and {s_b['label']}:"]
            tbl_rows = []
            for m in metrics_to_query:
                va = rec_a["rows"][0][rec_a["columns"].index(m)] if rec_a["rows"] else None
                vb = rec_b["rows"][0][rec_b["columns"].index(m)] if rec_b["rows"] else None
                ch = (vb - va) if (va is not None and vb is not None) else None
                ch_pct = ((ch / va) * 100) if (ch is not None and va) else None
                m_label = m.replace('_', ' ').title()
                va_s = fmt.by_format(fm[m], va)
                vb_s = fmt.by_format(fm[m], vb)
                ch_s = f"{'+' if ch and ch > 0 else ''}{fmt.by_format(fm[m], ch)} ({'+' if ch_pct and ch_pct > 0 else ''}{ch_pct:.1f}%)" if ch is not None else "n/a"
                lines.append(f"- {m_label}: {va_s} in {s_a['label']} vs {vb_s} in {s_b['label']} ({ch_s}).")
                tbl_rows.append([m_label, va_s, vb_s, ch_s])

            lines.append("Choose a definition below if you would like to analyze it in deeper detail:")
            tbl = {
                "title": f"Revenue Comparison: {s_a['label']} vs {s_b['label']}",
                "columns": ["Metric", s_a["label"], s_b["label"], "Change"],
                "rows": tbl_rows
            }
            spec = {"domain": dom, "metrics": metrics_to_query, "dims": [], "filters": it.filters, "period": None, "main": rec_b,
                    "generated": True, "top_limited": False, "intent": it}
            checks, findings = self._checks_and_findings(run, spec)
            choices = [{"term": c["term"], "metric": m, "label": "Use " + m.replace("_", " ")} for m in cands]
            src = {"type": "sides", "queries": [rec_a["id"], rec_b["id"]], "labels": [s_a["label"], s_b["label"]], "metric": cands[0]}
            chart_list = [charts.make("c1", f"{c['term'].capitalize()}: {s_a['label']} vs {s_b['label']}", "bar", fm[cands[0]], src, run.qmap(), [rec_a["id"], rec_b["id"]])]
            return self._finish(run, it, "ok", lines, [tbl], chart_list, checks, findings, choices=choices, metrics=metrics_to_query, domain=dom)

        # If question requested a dimension breakdown or ranking (e.g. highest revenue region, monthly trend, sales rep ranking)
        if it.dims or it.top_n:
            dim_col = it.dims[0] if it.dims else sem.domains[dom]["explain_dimensions"][0]
            metrics_to_query = [m for m in cands if m in sem.metrics]
            sql = builder.build(sem, dom, metrics_to_query, [dim_col], it.filters, it.period, parts=True)
            rec = run.q(f"both meanings of '{c['term']}' by {dim_col}", sql)
            pi = rec["columns"].index(cands[0])
            rows = sorted(rec["rows"], key=lambda r: (r[pi] is not None, r[pi] if r[pi] is not None else -1e9), reverse=it.order_desc)
            disp_rows = rows[:it.top_n] if it.top_n else rows
            dim_idx = rec["columns"].index(dim_col)
            fm = {m: sem.metrics[m]["format"] for m in metrics_to_query}

            lines = [f"'{c['term'].capitalize()}' has multiple definitions: {cands[0].replace('_', ' ')} and {cands[1].replace('_', ' ')}."]
            if it.top_n == 1 and rows:
                top_name = rows[0][dim_idx]
                top_val = fmt.by_format(fm[cands[0]], rows[0][pi])
                lines.append(f"Top {dim_col.replace('_', ' ')}: {top_name} with {top_val} ({cands[0].replace('_', ' ')}).")
            else:
                lines.append(f"Showing results by {dim_col.replace('_', ' ')} (sorted by {cands[0].replace('_', ' ')}):")

            tbl_rows = []
            for r in disp_rows:
                tbl_rows.append([str(r[dim_idx])] + [fmt.by_format(fm[m], r[rec["columns"].index(m)]) for m in metrics_to_query])
            tbl = {
                "title": f"{c['term'].capitalize()} by {dim_col.replace('_', ' ')}",
                "columns": [dim_col.replace("_", " ")] + [m.replace("_", " ") for m in metrics_to_query],
                "rows": tbl_rows
            }
            spec = {"domain": dom, "metrics": metrics_to_query, "dims": [dim_col], "filters": it.filters, "period": it.period, "main": rec,
                    "generated": True, "top_limited": bool(it.top_n), "intent": it}
            checks, findings = self._checks_and_findings(run, spec)
            choices = [{"term": c["term"], "metric": m, "label": "Use " + m.replace("_", " ")} for m in cands]
            chart_list = []
            if dim_col in ("month", "quarter", "year"):
                src = {"type": "rows", "q": rec["id"], "x": dim_col, "y": metrics_to_query}
                chart_list.append(charts.make("c1", f"{c['term'].capitalize()} Trend by {dim_col}", "line", fm[cands[0]], src, run.qmap(), [rec["id"]]))
            elif len(disp_rows) > 1:
                src = {"type": "rows", "q": rec["id"], "x": dim_col, "y": [cands[0]], "limit": len(disp_rows)}
                chart_list.append(charts.make("c1", f"Top {dim_col.replace('_', ' ')} by {cands[0].replace('_', ' ')}", "bar", fm[cands[0]], src, run.qmap(), [rec["id"]]))
            return self._finish(run, it, "ok", lines, [tbl], chart_list, checks, findings, choices=choices, metrics=metrics_to_query, domain=dom)

        metrics = cands + [e for e in expl if e not in cands]
        for m in cands: F.allow(sem.metrics[m]["version"])
        periods = [it.period] if it.kind != "why" else [it.prior, it.period]
        recs = []
        for p in periods:
            sql = builder.build(sem, dom, metrics, [], it.filters, p, parts=True)
            recs.append(run.q(f"both meanings of '{c['term']}'" + (f", {p['label']}" if p else ""), sql))
        run.step("Guardian", "approved", "Read-only, allowed tables and columns only")
        cur = recs[-1]
        if not cur["rows"] or cur["rows"][0][cur["columns"].index("_n")] == 0:
            return self._no_data(run, it, dom)
        vals = {m: cur["rows"][0][cur["columns"].index(m)] for m in metrics}
        lines = narrator.conflict_text(F, sem, c, vals, {e: vals.get(e) for e in expl},
                                       it.period["label"] if it.period else "", cur["id"])
        if it.kind == "why" and len(recs) == 2:
            pv = {m: recs[0]["rows"][0][recs[0]["columns"].index(m)] for m in cands}
            for m in cands:
                fm = sem.metrics[m]["format"]
                ch = (vals[m] - pv[m]) if fm == "pct" else ((vals[m] - pv[m]) / pv[m] if pv[m] else None)
                chs = F.pts(ch, "derived") if fm == "pct" else F.pct(ch, "derived", signed=True)
                lines.append(f"{m.replace('_', ' ').title()} moved from {F.by(fm, pv[m], recs[0]['id'])} in {it.prior['label']} to {F.by(fm, vals[m], cur['id'])} in {it.period['label']} ({chs}).")
        lines.append("Choose a meaning below and I will continue" + (" and explain what drove the change." if it.kind == "why" else "."))
        spec = {"domain": dom, "metrics": metrics, "dims": [], "filters": it.filters, "period": it.period, "main": cur,
                "generated": True, "top_limited": False, "intent": it}
        checks, findings = self._checks_and_findings(run, spec)
        tbl = {"title": "Both definitions side by side", "columns": ["metric", "definition version", "owner", "value"] + ([f"{it.prior['label']}"] if len(recs) == 2 else []),
               "rows": []}
        for m in cands:
            mi = sem.metrics[m]
            row = [m.replace("_", " "), str(mi["version"]), mi["owner"], fmt.by_format(mi["format"], vals[m])]
            if len(recs) == 2:
                row.append(fmt.by_format(mi["format"], recs[0]["rows"][0][recs[0]["columns"].index(m)]))
            tbl["rows"].append(row)
        choices = [{"term": c["term"], "metric": m, "label": "Use " + m.replace("_", " ")} for m in cands]
        src = {"type": "rows", "q": cur["id"], "x": "_n", "y": cands}
        return self._finish(run, it, "conflict", lines, [tbl], [], checks, findings, choices=choices, metrics=metrics, domain=dom)

    # ------------------------------------------------------------------ why
    def _why(self, run, it):
        sem, F = self.sem, run.F
        m, dom = it.metrics[0], it.domain
        run.step("Table Finder", "ok", f"Area: {sem.domains[dom]['label']}. Tables: {', '.join(self.catalog.tables_for(dom))}")
        run.step("Metric Dictionary", "ok", f"{m} v{sem.metrics[m]['version']} ({sem.metrics[m]['owner']})")
        run.step("SQL Writer", "ok", "Built several comparison queries from the official formula")
        ins = insights.explain_change(run, sem, self.catalog, it, m, it.filters, it.period, it.prior)
        run.step("Insight Agent", "ok", "Compared the two periods and ranked the drivers" if not ins.get("no_data") else "No data")
        if ins.get("no_data"):
            return self._no_data(run, it, dom)
        main = run.qmap()[ins["queries"]["total_cur"]]
        spec = {"domain": dom, "metrics": [m], "dims": [], "filters": it.filters, "period": it.period, "main": main,
                "generated": True, "top_limited": False, "intent": it}
        checks, findings = self._checks_and_findings(run, spec, ins)
        scope = ""
        if it.filters:
            scope = " " + " ".join(("excluding " if f["op"] == "!=" else "in ") + f["value"] for f in it.filters)
        lines = narrator.why_text(F, sem, ins, it, self.policies["roles"][run.user["role"]]["style"], scope)
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        recs = narrator.recommendations(F, ins)
        style = self.policies["roles"][run.user["role"]]["style"]
        if style == "executive":
            lines = lines[:4] + [l for l in lines[4:] if l.startswith("Caution")]
        chart_list, tables = [], []
        h = ins.get("history")
        if h:
            src = {"type": "rows", "q": h["q"], "x": it.period["kind"], "y": [m]}
            chart_list.append(charts.make("c1", f"{m.replace('_', ' ').title()} by {it.period['kind']}", "line", sem.metrics[m]["format"], src, run.qmap(), [h["q"]]))
        pr = next((d for d in ins["dims"] if ins.get("primary") and d["dim"] == ins["primary"]["dim"]), None)
        if pr:
            src = {"type": "delta", "q_cur": pr["q_cur"], "q_prior": pr["q_prior"], "dim": pr["dim"], "metric": m,
                   "kind": sem.metrics[m]["kind"], "negative": ins["delta"] < 0, "limit": 8}
            chart_list.append(charts.make("c2", f"What moved {m.replace('_', ' ')} (by {pr['dim']})", "bar", sem.metrics[m]["format"], src, run.qmap(), [pr["q_cur"], pr["q_prior"]]))
            fmk = sem.metrics[m]["format"]
            tables.append({"title": f"Contribution to the change, by {pr['dim']}",
                           "columns": [pr["dim"], ins["prior"]["label"], ins["period"]["label"], "contribution"],
                           "rows": [[str(c["member"]), fmt.by_format(fmk, c["prior"]), fmt.by_format(fmk, c["cur"]),
                                     (fmt.pts(c["contrib"]) if fmk == "pct" else fmt.by_format(fmk, c["contrib"]))] for c in pr["all"][:6]]})
        return self._finish(run, it, "ok", lines, tables, chart_list, checks, findings, recs, metrics=[m], domain=dom)

    # ------------------------------------------------------------------ forecast
    def _forecast(self, run, it):
        sem, F = self.sem, run.F
        m, dom = it.metrics[0], it.domain
        F.allow(it.horizon)
        run.step("Metric Dictionary", "ok", f"{m} v{sem.metrics[m]['version']}")
        sql = builder.build(sem, dom, [m], ["month"], it.filters, None, parts=True)
        rec = run.q("monthly history", sql)
        run.step("Safe Runner", "ok", f"{rec['row_count']} monthly points")
        vals = [r[rec["columns"].index(m)] for r in rec["rows"]]
        keys = [r[0] for r in rec["rows"]]
        offset = insights.monthly_season_offset(keys)
        fc = insights.linear_forecast([v or 0 for v in vals], it.horizon, offset or 0, offset is not None)
        if not fc:
            return self._no_data(run, it, dom)
        spec = {"domain": dom, "metrics": [m], "dims": ["month"], "filters": it.filters, "period": None, "main": rec,
                "generated": True, "top_limited": False, "intent": it}
        checks, findings = self._checks_and_findings(run, spec)
        if fc["model"] == "seasonal trend":
            findings.append({"severity": "minor", "text": "This seasonal trend uses repeated monthly patterns from at least two years of history. It does not account for promotions or unusual events, so treat the range as a rough guide."})
        else:
            findings.append({"severity": "minor", "text": "This is a straight-line trend. It needs more history to estimate a repeating annual seasonality and ignores promotions and events, so treat the range as a rough guide."})
        fmk = sem.metrics[m]["format"]
        src = {"type": "forecast", "q": rec["id"], "metric": m, "horizon": it.horizon}
        ch = charts.make("c1", f"{m.replace('_', ' ').title()}: history and forecast", "line", fmk, src, run.qmap(), [rec["id"]])
        fl = ch["labels"][-it.horizon:]
        lines = [f"{m.replace('_', ' ').title()}{self._scope(it)}, next {F.num(it.horizon, 'your request')} month(s), {fc['model']} from the last {F.num(fc['points_used'], rec['id'])} months:"]
        for lab, f in zip(fl, fc["forecast"]):
            lines.append(f"- {lab}: about {F.by(fmk, f['mid'], 'forecast')} (likely range {F.by(fmk, f['low'], 'forecast')} to {F.by(fmk, f['high'], 'forecast')})")
        if fc["backtest_error"] is not None:
            lines.append(f"Back-test: the same method was off by about {F.pct(fc['backtest_error'], 'back-test on the last 3 months')} on average over the last 3 months.")
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        table = {"title": "Forecast", "columns": ["month", "low", "forecast", "high"],
                 "rows": [[lab, fmt.by_format(fmk, f["low"]), fmt.by_format(fmk, f["mid"]), fmt.by_format(fmk, f["high"])] for lab, f in zip(fl, fc["forecast"])]}
        return self._finish(run, it, "ok", lines, [table], [ch], checks, findings, metrics=[m], domain=dom)

    # ------------------------------------------------------------------ what-if
    def _whatif(self, run, it):
        sem, F = self.sem, run.F
        cfg = sem.raw["whatif"]
        dom, rm, cm, um = cfg["domain"], cfg["revenue_metric"], cfg["cost_metric"], cfg["units_metric"]
        w, pct = it.whatif, it.whatif["pct"]
        F.allow(abs(pct), f"{abs(pct):g}", "0.5", "1.0", "1.5")
        rl, cl = rm.replace("__", " ").replace("_", " "), cm.replace("__", " ").replace("_", " ")
        run.step("Metric Dictionary", "ok", f"{rm} and {cm} from the catalog")
        metrics = [rm, cm, um]
        for optional in (cfg.get("gross_revenue_metric"), cfg.get("discount_metric")):
            if optional and optional not in metrics:
                metrics.append(optional)
        rec = run.q("baseline", builder.build(sem, dom, metrics, [], it.filters, it.period, parts=True))
        if not rec["rows"] or not rec["rows"][0][rec["columns"].index(rm)]:
            return self._no_data(run, it, dom)
        net, cg = rec["rows"][0][rec["columns"].index(rm)], rec["rows"][0][rec["columns"].index(cm)]
        get = lambda metric: rec["rows"][0][rec["columns"].index(metric)] if metric in rec["columns"] else None
        res = insights.whatif_scenarios(net, cg, w["lever"], pct, get(um), get(cfg.get("gross_revenue_metric")), get(cfg.get("discount_metric")))
        spec = {"domain": dom, "metrics": [rm, cm, um], "dims": [], "filters": it.filters, "period": it.period, "main": rec, "generated": True, "top_limited": False, "intent": it}
        checks, findings = self._checks_and_findings(run, spec)
        assumption = ("How customers react to the price change is an assumption (three levels are shown). It is not measured from this data."
                      if w["lever"] == "price" else
                      "This scenario assumes other variables stay constant as stated; it is an estimate, not a measured causal effect.")
        findings.append({"severity": "major", "text": assumption})
        run.step("Insight Agent", "ok", "Built scenarios from the baseline")
        ch = charts.make("c1", "Profit under each assumption", "bar", "money", {"type": "whatif", "q": rec["id"], "lever": w["lever"], "pct": pct,
                          "rev": rm, "cost": cm, "units": um, "gross": cfg.get("gross_revenue_metric"), "discount": cfg.get("discount_metric")}, run.qmap(), [rec["id"]])
        verb = "raise" if pct > 0 else "cut"
        lines = [f"Starting point: {it.period['label']}. {rl.capitalize()} {F.money(net, rec['id'] + ':' + rm)}, {cl} {F.money(cg, rec['id'] + ':' + cm)}, "
                 f"profit about {F.money(res['base_profit'], 'derived: ' + rl + ' minus ' + cl)}.",
                 f"If you {verb} {w['lever']} by {F.add(f'{abs(pct):g}%', 'your request')}:"]
        for s_ in res["scenarios"]:
            d = s_["profit"] - res["base_profit"]
            lines.append(f"- {s_['label']}: {rl} {F.money(s_['net_revenue'], 'scenario')}, profit {F.money(s_['profit'], 'scenario')} "
                         f"({F.money(d, 'scenario minus start') if d < 0 else '+' + F.money(d, 'scenario minus start')} against today).")
        lines.append("These are estimates from stated assumptions, not forecasts of what will happen.")
        recs = [{"title": "Test the change on a small segment first", "why": "Real customer reaction is unknown. A small test measures it before a full rollout.",
                 "impact": "Replaces the assumed reaction with measured data.", "risk": "Low.", "evidence": [rec["id"]]}]
        table = {"title": "Scenarios", "columns": ["assumption", rl, "profit"], "rows": [[s_["label"], fmt.money(s_["net_revenue"]), fmt.money(s_["profit"])] for s_ in res["scenarios"]]}
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        return self._finish(run, it, "ok", lines, [table], [ch], checks, findings, recs, metrics=[rm, cm], domain=dom)

    # ------------------------------------------------------------------ compare / growth
    def _compare(self, run, it):
        sem, F = self.sem, run.F
        dom, metrics = it.domain, it.metrics[:3]
        run.step("Table Finder", "ok", f"Area: {sem.domains[dom]['label']}. Comparing {' with '.join(s['label'] for s in it.sides)}")
        run.step("Metric Dictionary", "ok", "; ".join(f"{m} v{sem.metrics[m]['version']}" for m in metrics))
        recs, checks, findings = [], [], []
        for s in it.sides:
            rec = run.q(s["label"], builder.build(sem, dom, metrics, [], s["filters"], s["period"], parts=True))
            recs.append(rec)
        run.step("Safe Runner", "ok", f"{len(recs)} queries")
        if any(r["rows"][0][r["columns"].index("_n")] == 0 for r in recs):
            return self._no_data(run, it, dom)
        for s, rec in zip(it.sides, recs):
            spec = {"domain": dom, "metrics": metrics, "dims": [], "filters": s["filters"], "period": s["period"], "main": rec,
                    "generated": True, "top_limited": False, "intent": it}
            c, f = self._checks_and_findings(run, spec)
            checks += [{**x, "name": f"{x['name']} [{s['label']}]"} for x in c if x["status"] != "skipped"]
            for x in f:
                if x["text"] not in [y["text"] for y in findings]:
                    findings.append(x)
        a, b = it.sides[0]["label"], it.sides[1]["label"]
        lines, rows = [], []
        for m in metrics:
            mi = sem.metrics[m]; fm = mi["format"]
            va, vb = (r["rows"][0][r["columns"].index(m)] for r in recs)
            name = m.replace("_", " ").title()
            if va is None or vb is None:
                lines.append(f"{name} cannot be compared because one side has no value.")
                continue
            ch = (vb - va) if fm == "pct" else ((vb - va) / va if va else None)
            chs = F.pts(ch, f"derived from {recs[0]['id']},{recs[1]['id']}") if fm == "pct" else F.pct(abs(ch) if ch is not None else None, f"derived from {recs[0]['id']},{recs[1]['id']}")
            word = "higher" if (vb - va) > 0 else "lower" if (vb - va) < 0 else "the same"
            ending = f" {b} is {chs} {word} than {a}." if fm != "pct" else f" The change from {a} to {b} is {chs}."
            lines.append(f"{name}: {F.by(fm, va, recs[0]['id'] + ':' + m)} in {a}, {F.by(fm, vb, recs[1]['id'] + ':' + m)} in {b}.{ending}")
            rows.append([name, fmt.by_format(fm, va), fmt.by_format(fm, vb), (fmt.pts(ch) if fm == "pct" else fmt.pct(ch, True)) if ch is not None else "n/a"])
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        table = {"title": "Side by side", "columns": ["metric", a, b, "change"], "rows": rows}
        src = {"type": "sides", "queries": [r["id"] for r in recs], "labels": [s["label"] for s in it.sides], "metric": metrics[0]}
        ch = charts.make("c1", f"{metrics[0].replace('_', ' ').title()}: {a} vs {b}", "bar", sem.metrics[metrics[0]]["format"], src, run.qmap(), [r["id"] for r in recs])
        data = {"columns": ["side"] + metrics, "rows": [[s["label"]] + [r["rows"][0][r["columns"].index(m)] for m in metrics] for s, r in zip(it.sides, recs)]}
        return self._finish(run, it, "ok", lines, [table], [ch], checks, findings, metrics=metrics, domain=dom, extra={"data": data})

    # ------------------------------------------------------------------ two areas combined
    def _cross(self, run, it):
        sem, F = self.sem, run.F
        if it.cross:
            c = sem.cross[it.cross]
            nm, dm, shared, fm = c["numerator"], c["denominator"], c["shared_dims"], c["format"]
            label = it.cross.replace("_", " ").title()
            F.allow(c["version"])
        else:
            nm, dm = it.cross_pair
            shared, fm, label, c = None, None, None, None
        if sem.is_sensitive(nm) or sem.is_sensitive(dm):
            raise Refused("privacy_mixing", "Salary figures cannot be combined with other data, because combining can reveal individuals.")
        dn, dd = sem.metrics[nm]["domain"], sem.metrics[dm]["domain"]
        if shared is None:
            shared = sem.shared_dims(dn, dd) or []
            if not shared:
                return self._plain(run, "needs_clarification", f"{sem.domains[dn]['label']} and {sem.domains[dd]['label']} share no label (such as month or region), so I cannot combine them safely.", it)
        bad = [f for f in it.filters if f["dim"] not in shared or f["dim"] not in sem.domains[dn]["dimensions"] or f["dim"] not in sem.domains[dd]["dimensions"]]
        if bad:
            return self._plain(run, "needs_clarification", "I can combine areas only by " + " or ".join(shared) +
                               ", because other labels (like city or department) do not mean the same thing in each area. Please filter by "
                               + " or ".join(shared) + " instead.", it)
        dims = [d for d in it.dims if d in shared]
        if it.dims and not dims:
            it.notes.append("I can combine areas only by " + " or ".join(shared) + ", so I split by " + shared[0] + " instead.")
            dims = [shared[0]]
        run.step("Table Finder", "ok", f"Combining {sem.domains[dn]['label']} and {sem.domains[dd]['label']} on {', '.join(dims) or 'the total'}")
        run.step("Metric Dictionary", "ok", f"{nm} v{sem.metrics[nm]['version']} and {dm} v{sem.metrics[dm]['version']}")
        qs = {}
        for tag, m, dom in (("num", nm, dn), ("den", dm, dd)):
            qs[tag + "_total"] = run.q(f"{m} total", builder.build(sem, dom, [m], [], it.filters, it.period, parts=True))
            if dims:
                qs[tag + "_dims"] = run.q(f"{m} by {dims[0]}", builder.build(sem, dom, [m], dims, it.filters, it.period, parts=True))
        run.step("Safe Runner", "ok", f"{len(qs)} queries, one per side")
        for tag in ("num", "den"):
            r = qs[tag + "_total"]
            if r["rows"][0][r["columns"].index("_n")] == 0:
                dom = dn if tag == "num" else dd
                return self._no_data(run, it, dom)
        checks, findings = [], []
        for tag, m, dom in (("num", nm, dn), ("den", dm, dd)):
            main = qs[tag + ("_dims" if dims else "_total")]
            spec = {"domain": dom, "metrics": [m], "dims": dims, "filters": it.filters, "period": it.period, "main": main,
                    "generated": True, "top_limited": False, "intent": it}
            cc, ff = self._checks_and_findings(run, spec)
            checks += [{**x, "name": f"{x['name']} [{m}]"} for x in cc if x["status"] != "skipped"]
            for x in ff:
                if x["text"] not in [y["text"] for y in findings]:
                    findings.append(x)
        nt, dt = (qs[t + "_total"]["rows"][0][qs[t + "_total"]["columns"].index(m)] for t, m in (("num", nm), ("den", dm)))
        joined = charts.join_cross(qs["num_dims"], qs["den_dims"], dims, nm, dm) if dims else []
        if dims:
            a = {tuple(r[qs["num_dims"]["columns"].index(d)] for d in dims) for r in qs["num_dims"]["rows"]}
            b = {tuple(r[qs["den_dims"]["columns"].index(d)] for d in dims) for r in qs["den_dims"]["rows"]}
            miss = sorted(str(x[0]) for x in a ^ b)
            checks.append({"name": "Labels match across areas", "status": "warning" if miss else "passed",
                           "detail": ("These labels exist in only one area and were left out: " + ", ".join(miss)) if miss else "Every label appears in both areas, so nothing was dropped in the join."})
        fnum, fden = sem.metrics[nm]["format"], sem.metrics[dm]["format"]
        scope = self._scope(it)
        lines = []
        if c:
            tot = (nt / dt) if dt else None
            lines.append(f"{label}{scope}: {F.by(fm, tot, 'derived: ' + qs['num_total']['id'] + ' divided by ' + qs['den_total']['id'])} "
                         f"({nm.replace('_', ' ')} {F.by(fnum, nt, qs['num_total']['id'] + ':' + nm)} divided by {dm.replace('_', ' ')} {F.by(fden, dt, qs['den_total']['id'] + ':' + dm)}).")
            if dims and joined:
                vals = [j for j in joined if j["value"] is not None]
                if len(vals) > 1:
                    top, low = max(vals, key=lambda j: j["value"]), min(vals, key=lambda j: j["value"])
                    lines.append(f"Highest: {top['label']} at {F.by(fm, top['value'], 'derived by ' + dims[0])}. Lowest: {low['label']} at {F.by(fm, low['value'], 'derived by ' + dims[0])}.")
            lines.append(c["description"])
        else:
            lines.append(f"{nm.replace('_', ' ').title()}{scope}: {F.by(fnum, nt, qs['num_total']['id'] + ':' + nm)}. {dm.replace('_', ' ').title()}: {F.by(fden, dt, qs['den_total']['id'] + ':' + dm)}.")
        if not it.period and (sem.domains[dn].get("date_column") or sem.domains[dd].get("date_column")):
            findings.append({"severity": "minor", "text": f"No time period was given, so all data ({self.catalog.data_start} to {self.catalog.as_of}) was used where a date exists. Name a period for a fair comparison."})
        for f in findings:
            if f["severity"] == "major":
                lines.append("Caution: " + f["text"])
        cols = [d for d in dims] + [nm.replace("_", " "), dm.replace("_", " ")] + ([label.lower()] if c else [])
        rows = [[str(x) for x in j["key"]] + [fmt.by_format(fnum, j["num"]), fmt.by_format(fden, j["den"])] +
                ([fmt.by_format(fm, j["value"])] if c else []) for j in joined]
        tables = [{"title": "Both areas side by side", "columns": cols, "rows": rows}] if rows else []
        chart_list = []
        if c and joined:
            src = {"type": "cross", "q_num": qs["num_dims"]["id"], "q_den": qs["den_dims"]["id"], "dims": dims, "num_metric": nm, "den_metric": dm, "name": label}
            chart_list.append(charts.make("c1", f"{label} by {dims[0]}", "line" if dims[0] == "month" else "bar", fm, src, run.qmap(), [qs["num_dims"]["id"], qs["den_dims"]["id"]]))
        elif joined:
            for k, (tag, m) in enumerate((("num", nm), ("den", dm))):
                chart_list.append(charts.make(f"c{k + 1}", f"{m.replace('_', ' ').title()} by {dims[0]}", "line" if dims[0] == "month" else "bar", sem.metrics[m]["format"],
                                              {"type": "rows", "q": qs[tag + "_dims"]["id"], "x": dims[0], "y": [m], "limit": 40}, run.qmap(), [qs[tag + "_dims"]["id"]]))
        worst = min((dn, dd), key=lambda d: self.catalog.domain_trust(d)["score"])
        if c:
            data = {"columns": dims + [it.cross], "rows": [list(j["key"]) + [j["value"]] for j in joined]} if dims else \
                   {"columns": [it.cross], "rows": [[(nt / dt) if dt else None]]}
        else:
            data = {"columns": dims + [nm, dm], "rows": [list(j["key"]) + [j["num"], j["den"]] for j in joined]} if dims else \
                   {"columns": [nm, dm], "rows": [[nt, dt]]}
        return self._finish(run, it, "ok", lines, tables, chart_list, checks, findings, metrics=[nm, dm], domain=worst, extra={"data": data})

    # ------------------------------------------------------------------ reproduce
    def reproduce(self, answer_id, user):
        proof = self.store.get_proof(answer_id)
        if not proof or proof.get("org_id", self.org_id) != self.org_id:
            return {"error": "Unknown answer."}
        if proof["user"]["id"] != user["id"] and user["role"] not in ("owner", "admin"):
            return {"error": "You can only replay your own answers."}
        qmap, qres = {}, []
        for q in proof["queries"]:
            try:
                res = self.sandbox.run(q["sql"], deny_columns=q["deny_columns"])
                rh = hashlib.sha256(json.dumps(res["rows"], default=str).encode()).hexdigest()[:16]
                qmap[q["id"]] = {"id": q["id"], "columns": res["columns"], "rows": res["rows"]}
                qres.append({"id": q["id"], "label": q["label"], "match": rh == q["rows_hash"]})
            except Exception as e:
                qres.append({"id": q["id"], "label": q["label"], "match": False, "error": str(e)[:100]})
        cres = []
        for c in proof["charts"]:
            try:
                new = charts.chart_from(c["source"], qmap)
                same = new["labels"] == c["labels"] and all(a["values"] == b["values"] for a, b in zip(new["series"], c["series"]))
                cres.append({"id": c["id"], "title": c["title"], "match": bool(same)})
            except Exception as e:
                cres.append({"id": c["id"], "title": c["title"], "match": False, "error": str(e)[:100]})
        same_snap = proof["snapshot_id"] == self.catalog.snapshot_id
        allm = all(x["match"] for x in qres) and all(x["match"] for x in cres)
        self.store.audit(user, "reproduce", {"answer_id": answer_id, "all_match": allm, "snapshot_same": same_snap})
        return {"answer_id": answer_id, "snapshot_same": same_snap, "queries": qres, "charts": cres, "all_match": allm,
                "note": "" if same_snap else "The data has changed since this answer was made, so values may legitimately differ."}
