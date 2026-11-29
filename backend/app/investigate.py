"""Autonomous, BOUNDED investigations. A LangGraph workflow (with a plain sequential fallback) runs a fixed plan:
verify the metric -> compare periods and break down -> inspect related measures -> verify the result -> summarise.
It uses only governed tools, never free SQL, and states plainly that contributors are not proven causes."""
import time
from datetime import datetime, timezone

from . import audit
from .db import Anomaly, Investigation, Recommendation
from .engine import periods as P
from .engine.tools import SYSTEM_USER, col, explain, run_query

PLAN = ["Verify the metric and data freshness", "Compare the periods and break the change down by each dimension", "Inspect related measures in the biggest driver",
        "Verify the result (independent recalculation, challenge checks)", "Summarise with evidence, caveats and recommendations"]


def _step(state, name, status, detail, queries=()):
    state.setdefault("steps", []).append({"name": name, "status": status, "detail": detail, "queries": list(queries), "at": datetime.now(timezone.utc).isoformat()})


def build_nodes(engine, user):
    def verify_metric(state):
        t0, m = time.time(), state["metric"]
        try:
            rec, _ = run_query(engine, user, [m], [], state["filters"], state["period"], label="verify current period")
            prev, _ = run_query(engine, user, [m], [], state["filters"], state["prior"], label="verify previous period")
        except Exception as e:
            _step(state, PLAN[0], "failed", str(e)[:150])
            return {"stop": True}
        n1, n2 = rec["rows"][0][col(rec, "_n")], prev["rows"][0][col(prev, "_n")]
        dom = engine.sem.metrics[m]["domain"]
        data_through = engine.catalog.domain_as_of.get(dom, engine.catalog.as_of)
        if not n1 or not n2:
            _step(state, PLAN[0], "failed", f"There is no data for {state['period']['label'] if not n1 else state['prior']['label']}, so there is nothing to compare.", [rec["id"], prev["id"]])
            return {"stop": True}
        _step(state, PLAN[0], "ok", f"Both periods have data. Data runs through {data_through}.", [rec["id"], prev["id"]])
        return {"stop": False}

    def analyse(state):
        resp = explain(engine, user, state["metric"], state["filters"], state["period"], state["prior"])
        qids = [q["id"] for q in resp.get("queries", [])]
        _step(state, PLAN[1], "ok" if resp.get("status") == "ok" else "failed", f"Ran {len(qids)} governed queries.", qids[:12])
        rel = [q for q in resp.get("queries", []) if "related" in q.get("label", "")]
        _step(state, PLAN[2], "ok" if rel else "skipped", "Compared related measures inside the biggest driver." if rel else "No related measures were available.", [q["id"] for q in rel])
        return {"response": resp}

    def verify_result(state):
        r = state.get("response", {})
        failed = [c for c in r.get("checks", []) if c["status"] == "failed"]
        score = (r.get("confidence") or {}).get("score")
        ok = r.get("status") == "ok" and not failed and (score or 0) >= 0.5
        _step(state, PLAN[3], "ok" if ok else "failed", f"Confidence {int((score or 0) * 100)}%. " + ("All checks passed or warned." if not failed else "Failed: " + ", ".join(c["name"] for c in failed)))
        return {"verified": ok}

    def summarize(state):
        r = state.get("response") or {}
        concl = {"verified": state.get("verified", False), "headline": (r.get("lines") or ["The investigation could not be completed."])[0], "lines": r.get("lines", []),
                 "recommendations": r.get("recommendations", []), "confidence": (r.get("confidence") or {}).get("score"), "caveats": [f["text"] for f in r.get("findings", [])][:6],
                 "answer_id": r.get("answer_id", ""), "charts": r.get("charts", []),
                 "note": "These are the groups where the change happened, measured from your data. They are contributors, not proven causes: correlation is not causation."}
        if state.get("stop"):
            concl.update(headline=state["steps"][-1]["detail"], verified=False)
        _step(state, PLAN[4], "ok", "Saved the finding with its evidence.")
        return {"conclusion": concl}

    return verify_metric, analyse, verify_result, summarize


def run_plan(engine, user, state):
    vm, an, vr, su = build_nodes(engine, user)
    try:
        from langgraph.graph import END, StateGraph
        from typing import TypedDict

        class S(TypedDict, total=False):
            objective: str; metric: str; filters: list; period: dict; prior: dict; steps: list; stop: bool; response: dict; verified: bool; conclusion: dict

        g = StateGraph(S)
        g.add_node("verify_metric", vm); g.add_node("analyse", an); g.add_node("verify_result", vr); g.add_node("summarize", su)
        g.set_entry_point("verify_metric")
        g.add_conditional_edges("verify_metric", lambda s: "summarize" if s.get("stop") else "analyse", {"summarize": "summarize", "analyse": "analyse"})
        g.add_edge("analyse", "verify_result"); g.add_edge("verify_result", "summarize"); g.add_edge("summarize", END)
        out = g.compile().invoke(state)
        out["engine_graph"] = "langgraph"
        return out
    except ImportError:
        s = dict(state)
        for fn in (vm,):
            s.update(fn(s))
        if not s.get("stop"):
            s.update(an(s)); s.update(vr(s))
        s.update(su(s))
        s["engine_graph"] = "sequential"
        return s


def start(db, org, user_obj, engine, metric, filters=(), period=None, objective=None, trigger="question", anomaly=None, engine_user=None):
    mi = engine.sem.metrics[metric]
    dom = mi["domain"]
    as_of = engine.catalog.domain_as_of.get(dom, engine.catalog.as_of)
    period = period or P.last_complete("month", as_of)
    prior = P.prior(period)
    label = metric.replace("__", " ").replace("_", " ")
    inv = Investigation(org_id=org.id, user_id=user_obj.id if user_obj else None, trigger=trigger, objective=objective or f"Why did {label} change in {period['label']}?",
                        status="running", plan_json=PLAN, anomaly_id=anomaly.id if anomaly else None)
    db.add(inv)
    db.commit()
    user = engine_user if engine_user else (SYSTEM_USER if not user_obj else {"id": f"u{user_obj.id}", "role": "admin", "row_scope": None})
    state = run_plan(engine, user, {"objective": inv.objective, "metric": metric, "filters": list(filters), "period": period, "prior": prior, "steps": []})
    concl = state.get("conclusion", {})
    inv.steps_json, inv.conclusion_json, inv.answer_id = state.get("steps", []), {**concl, "graph": state.get("engine_graph")}, concl.get("answer_id", "")
    inv.status = "complete" if concl.get("verified") else ("unverified" if concl.get("answer_id") else "no_result")
    db.commit()
    if anomaly:
        anomaly.investigation_id = inv.id
        db.commit()
    rank = 0
    for r in concl.get("recommendations", []):
        rank += 1
        db.add(Recommendation(org_id=org.id, source="investigation", source_ref=str(inv.id), title=r["title"], rationale=r["why"], benefit=r["impact"], risk=r["risk"],
                              evidence_json=r.get("evidence", []), kind="hypothesis", effort="medium"))
    db.commit()
    audit.log(db, org.id, user_obj.id if user_obj else None, "investigation", {"id": inv.id, "metric": metric, "status": inv.status, "trigger": trigger})
    return inv


def investigate_anomaly(db, org, engine, anomaly):
    metric = anomaly.metric
    if metric not in engine.sem.metrics:
        return None
    key = (anomaly.detail_json or {}).get("period")
    period = None
    if key and len(key) == 7:
        period = P.make("month", int(key[:4]), int(key[5:]))
    elif key and "-Q" in key:
        period = P.make("quarter", int(key[:4]), int(key[-1]))
    return start(db, org, None, engine, metric, [], period, f"Investigate: {anomaly.title}", "anomaly", anomaly)
