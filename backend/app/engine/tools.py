"""Small helpers that let other parts of the platform run governed queries through an organization's engine."""
from . import builder
from .orchestrator import Run

SYSTEM_USER = {"id": "u0", "role": "admin", "row_scope": None}


def run_query(engine, user, metrics, dims=(), filters=(), period=None, label="query", limit=None, order_desc=True):
    dom = engine.sem.metrics[metrics[0]]["domain"]
    run = Run(engine, user, "sys", label)
    sql = builder.build(engine.sem, dom, metrics, list(dims), list(filters), period, order_desc, limit, parts=True, min_group=engine.k)
    return run.q(label, sql), run


def col(rec, name):
    return rec["columns"].index(name)


def explain(engine, user, metric, filters=(), period=None, prior=None):
    """Runs the full 'why did it change' analysis for a structured request (used by investigations and monitoring)."""
    from . import periods as P
    from .intent import Intent
    from .orchestrator import QueryError, Refused
    sem = engine.sem
    dom = sem.metrics[metric]["domain"]
    as_of = engine.catalog.domain_as_of.get(dom, engine.catalog.as_of)
    period = period or P.last_complete("month", as_of)
    prior = prior or P.prior(period)
    it = Intent(question=f"Why did {metric.replace('_', ' ')} change in {period['label']}?", kind="why", domain=dom, metrics=[metric], filters=list(filters), period=period, prior=prior)
    run = Run(engine, user, "inv", it.question)
    try:
        return engine._why(run, it)
    except Refused as r:
        return {"status": "refused", "text": r.reason, "lines": [r.reason], "checks": [], "findings": [], "recommendations": [], "queries": [], "confidence": {"score": None}}
    except QueryError as e:
        return {"status": "error", "text": str(e), "lines": [str(e)], "checks": [], "findings": [], "recommendations": [], "queries": [], "confidence": {"score": None}}
