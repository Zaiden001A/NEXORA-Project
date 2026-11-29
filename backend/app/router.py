"""Decides which tool answers a question: your own data, an inventory check, public research, or a combination.
A LangGraph router (with a plain fallback) coordinates the specialist steps. Internal numbers and external facts are never blended."""
import re

from . import inventory, research as R

INV = re.compile(r"\b(stock|inventory|run out|running out|reorder|out of stock|stock cover|stockout|stock-out)\b", re.I)
EXT = re.compile(r"\b(competitors?|rivals?|market share|industry|market trends?|news|announced?|announcements?|regulations?|regulatory|macro|economy|economic|peers?|public company|"
                 r"customer trends?|technology trends?)\b", re.I)


def classify(engine, question):
    inv, ext = bool(INV.search(question)), bool(EXT.search(question))
    matches = engine.sem.find_terms(question)
    internal = bool(matches)
    if inv and not ext:
        return "inventory"
    if ext and internal:
        return "combined"
    if ext:
        return "research"
    categories = {engine.sem.metrics[m]["domain"] for _, candidates in matches for m in candidates if m in engine.sem.metrics}
    domain_categories = {engine.sem.domains[d].get("category") for d in categories}
    if len(domain_categories) == 1:
        category = next(iter(domain_categories))
        if category in ("finance", "sales"):
            return category
    return "internal"


def _inventory_response(engine, user, question):
    res = inventory.stock_cover(engine, user)
    if not res["available"]:
        return {"status": "needs_clarification", "text": res["reason"], "lines": [res["reason"]], "tables": [], "charts": [], "checks": [], "findings": [], "confidence": {"score": None, "reasons": []},
                "recommendations": [], "choices": [], "trace": [{"agent": "Inventory specialist", "status": "needs_clarification", "detail": res["reason"], "t": 0}],
                "queries": [], "followups": []}
    rows = res["rows"]
    hi = [r for r in rows if r["risk"] == "high"]
    me = [r for r in rows if r["risk"] == "medium"]
    below_rp = [r for r in rows if r.get("reorder_level") is not None and r["on_hand"] <= r["reorder_level"]]
    if below_rp:
        first_line = f"{len(below_rp)} product(s) are currently at or below their reorder level ({len(hi)} high risk, {len(me)} medium risk)."
    elif rows:
        first_line = f"{len(hi)} product(s) have less stock than their supplier lead time, and {len(me)} more are close to it."
    else:
        first_line = "No inventory rows were found."
    lines = [first_line, res["method"], res["caveat"]]
    if below_rp:
        lines.insert(1, "Below reorder level: " + "; ".join(f"{r['product']} (Stock: {r['on_hand']:,.0f}, Reorder: {r['reorder_level']:,.0f})" for r in below_rp[:5]) + ".")
    elif hi:
        lines.insert(1, "Highest risk: " + "; ".join(f"{r['product']} ({'; '.join(r['below_reorder']) if r['below_reorder'] else str(r['cover_days']) + ' days of cover'})" for r in hi[:3]) + ".")
    table_cols = ["product", "on hand", "reorder level", "daily demand", "cover days", "risk"]
    table_rows = [[r["product"], f"{r['on_hand']:,.0f}", f"{r['reorder_level']:,.0f}" if r.get("reorder_level") is not None else "n/a",
                   f"{r['daily_demand']:,.1f}", "n/a" if r["cover_days"] is None else f"{r['cover_days']:,.1f}", r["risk"]] for r in rows[:25]]
    table = {"title": "Stock cover and reorder status by product", "columns": table_cols, "rows": table_rows}
    recs = [{"title": f"Review the reorder for {r['product']}", "why": ("Below reorder point: " + "; ".join(r["below_reorder"])) if r["below_reorder"] else f"Cover is {r['cover_days']} days against a lead time of {r['lead_days']} days.", "impact": "Avoids a stock-out if demand continues at the recent rate.",
             "risk": "Low. This is a review request, not a purchase.", "evidence": res["queries"]} for r in hi[:3]]
    return {"status": "ok", "text": "\n".join(lines), "lines": lines, "tables": [table], "charts": [], "checks": [{"name": "Method", "status": "passed", "detail": res["method"]}], "findings": [],
            "confidence": {"score": None, "reasons": []}, "recommendations": recs, "choices": [], "trace": [{"agent": "Inventory specialist", "status": "ok", "detail": f"{len(rows)} products, demand through {res['demand_through']}", "t": 0}],
            "queries": [], "followups": ["Which products sell fastest?"], "data": {"columns": list(rows[0].keys()) if rows else [], "rows": [list(r.values()) for r in rows]}}


def _research_block(question, llm, search_fn=None):
    try:
        return R.research(question, llm, 5, search_fn)
    except R.ResearchError as e:
        return {"error": str(e)}


def _analytics_specialist(engine, user, question, route, context, choices, session):
    base = engine.ask(question, user, session, choices, context)
    if route in ("finance", "sales"):
        label = "Finance" if route == "finance" else "Sales"
        detail = f"Used the {label.lower()} workspace metrics with the governed analytics workflow."
        base.setdefault("trace", []).insert(0, {"agent": f"{label} specialist", "status": "ok" if base.get("status") == "ok" else base.get("status", "completed"),
                                               "detail": detail, "t": 0})
        base["specialist"] = route
    return base


def _research_response(question, llm, search_fn=None):
    ext = _research_block(question, llm, search_fn)
    if "error" in ext:
        base = {"status": "needs_setup", "text": ext["error"], "lines": [ext["error"]], "tables": [], "charts": [], "checks": [], "findings": [],
                "confidence": {"score": None, "reasons": []}, "recommendations": [], "choices": [],
                "trace": [{"agent": "Research specialist", "status": "needs_setup", "detail": ext["error"], "t": 0}], "queries": [], "followups": []}
    else:
        lines = ([ext["summary"]] if ext["summary"] else ["I found these public sources but could not write a checked summary."]) + [ext["note"]]
        base = {"status": "ok", "text": "\n".join(lines), "lines": lines, "tables": [], "charts": [], "checks": [], "findings": [],
                "confidence": {"score": None, "reasons": []}, "recommendations": [], "choices": [], "trace": [{"agent": "Research specialist", "status": "ok",
                "detail": f"Retrieved and source-checked {len(ext['sources'])} public sources", "t": 0}], "queries": [], "followups": []}
    base["external"] = ext
    base["specialist"] = "research"
    return base


def _workflow(engine, user, question, context, choices, llm, session, search_fn):
    def analytics_node(route):
        def node(_):
            result = _analytics_specialist(engine, user, question, route, context, choices, session)
            result["route"] = route
            return {"response": result}
        return node

    def inventory_node(_):
        result = _inventory_response(engine, user, question)
        result["specialist"] = "inventory"
        return {"response": result}

    def research_node(_):
        return {"response": _research_response(question, llm, search_fn)}

    def combined_node(_):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_ext = pool.submit(_research_block, question, llm, search_fn)
            internal = _analytics_specialist(engine, user, question, "internal", context, choices, session)
            external = fut_ext.result()
        internal["external"] = external
        internal["specialist"] = "research"
        internal.setdefault("lines", []).append("External context (public sources, kept separate from your company data):")
        internal["lines"].append(external.get("summary") or external.get("error") or "No checked summary was available. See the sources.")
        internal["text"] = "\n".join(internal["lines"])
        internal.setdefault("trace", []).append({"agent": "Research specialist", "status": "ok" if not external.get("error") else "needs_setup",
                                                 "detail": f"Retrieved {len(external.get('sources', []))} public sources, kept separate from internal metrics.", "t": 0})
        return {"response": internal}

    def sequential(route):
        nodes = {"internal": analytics_node("internal"), "finance": analytics_node("finance"), "sales": analytics_node("sales"),
                 "inventory": inventory_node, "research": research_node, "combined": combined_node}
        return nodes[route]({})

    try:
        from langgraph.graph import END, StateGraph
        from typing import TypedDict
    except ImportError:
        route = classify(engine, question)
        response = sequential(route)["response"]
        response["route"] = route
        return response

    class S(TypedDict, total=False):
        route: str
        response: dict

    graph = StateGraph(S)
    graph.add_node("classify", lambda state: {"route": classify(engine, question)})
    nodes = {"internal": analytics_node("internal"), "finance": analytics_node("finance"), "sales": analytics_node("sales"),
             "inventory": inventory_node, "research": research_node, "combined": combined_node}
    for node_name, node in nodes.items():
        graph.add_node(node_name, node)
        graph.add_edge(node_name, END)
    graph.set_entry_point("classify")
    graph.add_conditional_edges("classify", lambda state: state["route"], {name: name for name in nodes})
    result = graph.compile().invoke({"route": ""})
    response = result["response"]
    response["route"] = result["route"]
    return response


def handle(engine, user, question, context=None, choices=None, llm=None, session="default", search_fn=None):
    return _workflow(engine, user, question, context, choices, llm, session, search_fn)
