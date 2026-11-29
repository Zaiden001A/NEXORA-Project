"""The overview dashboard: headline KPIs with their comparison period, definition and data freshness; a trend; alerts and findings."""
import json
import threading
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_

from .db import Anomaly, AuditEvent, Investigation
from .engine import charts, fmt, periods as P
from .engine.tools import SYSTEM_USER, col, run_query

_dash_cache = {}
_dash_lock = threading.Lock()
_DASH_TTL_S = 45.0


def invalidate_cache(org_id=None):
    with _dash_lock:
        if org_id is None:
            _dash_cache.clear()
        else:
            for k in [k for k in _dash_cache if k[0] == org_id]:
                _dash_cache.pop(k, None)

HEADLINE = ["revenue", "net_revenue", "gross_revenue", "gross_profit", "gross_margin", "order_count", "avg_order_value", "units_sold", "total_expenses", "marketing_spend", "marketing_roi",
            "headcount", "on_hand_units"]


def headline_metrics(engine, limit=6):
    sem, out, seen = engine.sem, [], set()
    names = [n for n, m in sem.metrics.items() if not m.get("hidden") and not m.get("sensitive") and not n.endswith("_records")]
    for base in HEADLINE:
        for n in names:
            if n.split("__")[0] == base and n not in seen and (sem.domains[sem.metrics[n]["domain"]].get("date_column") or base in ("headcount", "on_hand_units")):
                out.append(n); seen.add(n)
                break
    return out[:limit]


def kpis(engine, user, kind="month"):
    metrics = headline_metrics(engine)
    cards_by_metric = {}

    # Group dated metrics by (domain, as_of) so we run 3 batched SQL queries instead of 18
    dated_groups = {}
    undated = []
    for m in metrics:
        mi = engine.sem.metrics[m]
        dom = mi["domain"]
        as_of = engine.catalog.domain_as_of.get(dom)
        if not as_of:
            undated.append(m)
        else:
            dated_groups.setdefault((dom, as_of), []).append(m)

    def _build_dated_card(m, mi, dom, as_of, cur, pri, va, vb, qids, sp_rows_fn):
        if va is None:
            return None
        ch = None
        if vb not in (None, 0):
            ch = (va - vb) if mi["format"] == "pct" else (va - vb) / abs(vb)
        card = {
            "metric": m, "label": m.replace("__", " ").replace("_", " ").title(),
            "format": mi["format"], "definition": mi["description"],
            "domain": engine.sem.domains[dom]["label"],
            "data_through": as_of.isoformat() if as_of else None,
            "value": va, "display": fmt.by_format(mi["format"], va),
            "prior": vb, "prior_display": fmt.by_format(mi["format"], vb) if vb is not None else "n/a",
            "change": ch, "change_display": (fmt.pts(ch) if mi["format"] == "pct" else fmt.pct(ch, True)) if ch is not None else "n/a",
            "comparison": f"{cur['label']} vs {pri['label']}", "period": cur["label"], "queries": qids,
        }
        try:
            card["sparkline"] = sp_rows_fn()
        except Exception:
            card["sparkline"] = []
        return card

    for (dom, as_of), ms in dated_groups.items():
        cur = P.last_complete(kind, as_of)
        pri = P.prior(cur)
        batch_ok = False
        try:
            a, _ = run_query(engine, user, ms, [], period=cur, label=f"kpis {cur['label']}")
            b, _ = run_query(engine, user, ms, [], period=pri, label=f"kpis {pri['label']}")
            sp_rec = None
            try:
                sp_rec, _ = run_query(engine, user, ms, ["month"], label="kpis sparkline")
            except Exception:
                sp_rec = None
            as_of_ym = as_of.isoformat()[:7]
            for m in ms:
                mi = engine.sem.metrics[m]
                va = a["rows"][0][col(a, m)]
                vb = b["rows"][0][col(b, m)]
                def _sp(metric_name=m, rec=sp_rec, ym=as_of_ym):
                    if not rec:
                        return []
                    idx = col(rec, metric_name)
                    rows = [r for r in rec["rows"] if r[0] <= ym and r[idx] is not None][-6:]
                    return [round(float(r[idx]), 4) for r in rows]
                card = _build_dated_card(m, mi, dom, as_of, cur, pri, va, vb, [a["id"], b["id"]], _sp)
                if card:
                    cards_by_metric[m] = card
            batch_ok = True
        except Exception:
            batch_ok = False

        if not batch_ok:
            for m in ms:
                mi = engine.sem.metrics[m]
                try:
                    a, _ = run_query(engine, user, [m], [], period=cur, label=f"{m} {cur['label']}")
                    b, _ = run_query(engine, user, [m], [], period=pri, label=f"{m} {pri['label']}")
                except Exception:
                    continue
                va, vb = a["rows"][0][col(a, m)], b["rows"][0][col(b, m)]
                def _sp_single(metric_name=m, ym=as_of.isoformat()[:7]):
                    sp_rec, _ = run_query(engine, user, [metric_name], ["month"], label=f"{metric_name} sparkline")
                    idx = col(sp_rec, metric_name)
                    rows = [r for r in sp_rec["rows"] if r[0] <= ym and r[idx] is not None][-6:]
                    return [round(float(r[idx]), 4) for r in rows]
                card = _build_dated_card(m, mi, dom, as_of, cur, pri, va, vb, [a["id"], b["id"]], _sp_single)
                if card:
                    cards_by_metric[m] = card

    for m in undated:
        mi = engine.sem.metrics[m]
        dom = mi["domain"]
        card = {"metric": m, "label": m.replace("__", " ").replace("_", " ").title(), "format": mi["format"], "definition": mi["description"], "domain": engine.sem.domains[dom]["label"], "data_through": None}
        try:
            rec, _ = run_query(engine, user, [m], [], label=f"{m} now")
            v = rec["rows"][0][col(rec, m)]
            card.update(value=v, display=fmt.by_format(mi["format"], v), comparison="Latest snapshot. No date column, so no comparison.")
            cards_by_metric[m] = card
        except Exception:
            continue

    return [cards_by_metric[m] for m in metrics if m in cards_by_metric]


def trend(engine, user, metric, period="1Y"):
    mi = engine.sem.metrics[metric]
    as_of = engine.catalog.domain_as_of.get(mi["domain"])
    if period == "1Y":
        dimension = "month"
        rec, _ = run_query(engine, user, [metric], [dimension], label=f"{metric} by {dimension}")
        rec["rows"] = [r for r in rec["rows"] if r[0] <= as_of.isoformat()[:7]][-12:]
    else:
        days = {"7D": 7, "30D": 30, "90D": 90}.get(period)
        if days is None:
            raise ValueError(f"Unsupported dashboard period: {period}")
        dimension = "day"
        end = as_of
        start = end - timedelta(days=days - 1)
        rec, _ = run_query(
            engine, user, [metric], [dimension], period={"start": start.isoformat(), "end": end.isoformat()},
            label=f"{metric} by {dimension}",
        )
    rec["row_count"] = len(rec["rows"])
    period_label = {"7D": "last 7 days", "30D": "last 30 days", "90D": "last 90 days", "1Y": "last 12 months"}[period]
    return charts.make(
        "trend", f"{metric.replace('_', ' ').title()} - {period_label}", "line", mi["format"],
        {"type": "rows", "q": rec["id"], "x": dimension, "y": [metric]},
        {rec["id"]: rec}, [rec["id"]],
    )


def _format_activity(ev: AuditEvent):
    p = ev.payload_json or {}
    e = ev.event
    if e == "report":
        txt = f"Report \"{p.get('title', 'Business Report')}\" generated"
        tone = "ok"
    elif e == "dataset_activated":
        txt = f"Dataset \"{p.get('name', 'Data source')}\" activated"
        tone = "info"
    elif e == "upload":
        txt = f"File \"{p.get('filename', 'upload')}\" uploaded"
        tone = "info"
    elif e == "monitoring_run":
        na = p.get("new_alerts", 0)
        txt = f"Monitoring checks run ({na} new alert{'s' if na != 1 else ''})"
        tone = "warn" if na else "ok"
    elif e == "decision":
        txt = f"Recommendation #{p.get('recommendation', '')} {p.get('decision', 'updated')}"
        tone = "ok"
    elif e == "outcome_evaluated":
        txt = f"Outcome evaluated for recommendation #{p.get('recommendation', '')}"
        tone = "ok"
    elif e == "investigation":
        txt = f"Investigation completed ({p.get('metric', 'metric')})"
        tone = "info"
    elif e == "research":
        txt = f"Market research: {str(p.get('query', ''))[:40]}"
        tone = "info"
    elif e == "competitor_added":
        txt = f"Competitor \"{p.get('name', '')}\" registered"
        tone = "info"
    else:
        txt = e.replace("_", " ").capitalize()
        tone = "info"
    return {"id": ev.id, "text": txt, "tone": tone, "ts": ev.ts.isoformat() if ev.ts else None}


def overview(engine, db, org, user, period="30D"):
    cache_key = (
        org.id,
        engine.catalog.snapshot_id,
        period,
        user.get("role", ""),
        json.dumps(user.get("row_scope"), sort_keys=True, default=str),
    )
    now_mono = time.monotonic()
    with _dash_lock:
        hit = _dash_cache.get(cache_key)
        if hit and (now_mono - hit[0]) < _DASH_TTL_S:
            return hit[1]

    # 1. Headline KPIs (up to 6)
    k = kpis(engine, user)
    t = None
    for c in k:
        if engine.sem.domains[engine.sem.metrics[c["metric"]]["domain"]].get("date_column"):
            try:
                t = trend(engine, user, c["metric"], period)
            except Exception:
                t = None
            break

    # 2. Rich Top Business Insights (up to 5 ranked, evidence-backed observations)
    generated_insights = []
    try:
        # Check KPI movements from current vs prior period
        for c in k:
            ch = c.get("change")
            if ch is not None and abs(ch) >= 0.05:
                direction = "grew" if ch > 0 else "declined"
                pct_str = f"{abs(ch)*100:.1f}%"
                impact = "positive" if (ch > 0 and "cost" not in c["metric"]) or (ch < 0 and "cost" in c["metric"]) else "negative"
                generated_insights.append({
                    "id": f"kpi_{c['metric']}",
                    "title": f"{c['label']} {direction.capitalize()} by {pct_str}",
                    "explanation": f"{c['label']} {direction} from {c['prior_display']} to {c['display']} in {c.get('period', 'the latest period')}.",
                    "metric": c["metric"],
                    "value": c["display"],
                    "change_pct": round(ch * 100, 1),
                    "impact": impact,
                    "period": c.get("period", ""),
                    "action": f"Ask AI Analyst: 'Why did {c['label'].lower()} {direction}?'"
                })

        # Check inventory reorder alerts using stock_cover (unique products, not raw transaction rows)
        try:
            from . import inventory as inv_mod
            cov = inv_mod.stock_cover(engine, user)
            if cov.get("available"):
                high_risk = [r for r in cov.get("rows", []) if r.get("risk") == "high"]
                if high_risk:
                    names = ", ".join(r["product"] for r in high_risk[:3])
                    more = f" (+{len(high_risk) - 3} more)" if len(high_risk) > 3 else ""
                    generated_insights.append({
                        "id": "inventory_risk",
                        "title": f"{len(high_risk)} Product(s) at High Stock Risk",
                        "explanation": f"{names}{more} at or below reorder level or safety stock cover.",
                        "metric": "on_hand_units",
                        "value": str(len(high_risk)),
                        "impact": "warning",
                        "period": "current",
                        "action": "Which products have low inventory?"
                    })
        except Exception:
            pass

        # Check top driver or top region
        rev_metric = next((m for m in ("gross_revenue", "net_revenue", "revenue") if m in engine.sem.metrics), None)
        if rev_metric and "region" in engine.sem.domains.get(engine.sem.metrics[rev_metric]["domain"], {}).get("dimensions", {}):
            rec_reg, _ = run_query(engine, user, [rev_metric], ["region"], label="regional revenue check")
            if rec_reg and len(rec_reg["rows"]) > 1:
                top_r = sorted(rec_reg["rows"], key=lambda r: r[col(rec_reg, rev_metric)] or 0, reverse=True)[0]
                tot_rev = sum(r[col(rec_reg, rev_metric)] or 0 for r in rec_reg["rows"])
                share = (top_r[col(rec_reg, rev_metric)] / tot_rev * 100) if tot_rev else 0
                generated_insights.append({
                    "id": "top_region",
                    "title": f"{top_r[0]} Drives Regional Revenue",
                    "explanation": f"{top_r[0]} accounts for {share:.1f}% of total {rev_metric.replace('_', ' ')} across all operating territories.",
                    "metric": rev_metric,
                    "value": fmt.by_format("money", top_r[col(rec_reg, rev_metric)]),
                    "impact": "positive",
                    "period": "total",
                    "action": f"Show {rev_metric.replace('_', ' ')} in {top_r[0]} by product."
                })
    except Exception as e:
        print("[Dashboard Insights Generator Error]:", e)

    # 3. Active & Recent Alerts Summary (single combined SQL query)
    now_utc = datetime.now(timezone.utc)
    active_alerts = (
        db.query(Anomaly)
        .filter(
            Anomaly.org_id == org.id,
            or_(
                Anomaly.status.in_(["open", "acknowledged"]),
                (Anomaly.status == "snoozed") & (Anomaly.snoozed_until <= now_utc),
            ),
        )
        .order_by(Anomaly.id.desc())
        .all()
    )
    critical_count = sum(1 for a in active_alerts if a.severity == "high")
    warning_count = sum(1 for a in active_alerts if a.severity in ("medium", "low"))

    alert_summary = {
        "total_active": len(active_alerts),
        "critical_count": critical_count,
        "warning_count": warning_count,
        "recent": [
            {
                "id": a.id,
                "title": a.title,
                "severity": a.severity,
                "why": a.why,
                "status": a.status,
                "kind": a.kind,
                "occurrences": a.occurrences,
                "created_at": a.first_seen.isoformat() if a.first_seen else None
            }
            for a in active_alerts[:5]
        ]
    }

    # 4. Recent Activity from real AuditEvents
    recent_events = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.org_id == org.id,
            AuditEvent.event.in_(["report", "dataset_activated", "upload", "monitoring_run", "decision", "outcome_evaluated", "investigation", "research", "competitor_added"])
        )
        .order_by(AuditEvent.id.desc())
        .limit(5)
        .all()
    )
    recent_activity = [_format_activity(ev) for ev in recent_events]

    fresh = [{"dataset": engine.sem.domains[d]["label"], "data_through": a.isoformat(), "trust": engine.catalog.domain_trust(d)["score"]} for d, a in engine.catalog.domain_as_of.items()]
    result = {
        "kpis": k,
        "trend": t,
        "freshness": fresh,
        "snapshot_id": engine.catalog.snapshot_id,
        "top_insights": generated_insights[:5],
        "alert_summary": alert_summary,
        "recent_activity": recent_activity,
        "alerts": [{"id": a.id, "title": a.title, "severity": a.severity, "why": a.why, "status": a.status, "kind": a.kind, "occurrences": a.occurrences} for a in active_alerts[:8]],
        "insights": [{"id": i.get("id"), "objective": i.get("title"), "headline": i.get("explanation"), "status": "active"} for i in generated_insights[:5]]
    }
    with _dash_lock:
        if len(_dash_cache) > 64:
            _dash_cache.clear()
        _dash_cache[cache_key] = (time.monotonic(), result)
    return result
