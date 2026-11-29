"""Scheduled KPI checks, statistical anomaly scans, data-quality checks and alert de-duplication.
Free hosts may sleep, so checks also run on demand ('Run checks now') and after every upload."""
import math
import statistics
from datetime import date, datetime, timedelta, timezone
from .email import send_email

from . import audit, config
from .db import Anomaly, Dataset, Membership, MonitoringRule, MonitoringRun, User
from .engine import fmt
from .engine.tools import SYSTEM_USER, col, run_query

PRIORITY = ["revenue", "net_revenue", "gross_revenue", "order_count", "units_sold", "total_expenses", "marketing_spend"]
CADENCE_HOURS = {"hourly": 1, "daily": 24, "weekly": 168}
ROW_VOLUME_CHANGE_THRESHOLD = 0.20
ROW_VOLUME_MIN_DELTA = 10


def _period_end(key):
    y = int(key[:4])
    if "-Q" in key:
        q = int(key[-1]); m = q * 3
    elif len(key) == 7:
        m = int(key[5:])
    else:
        return date(y, 12, 31)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return nxt - timedelta(days=1)


def series(engine, metric, filters, kind):
    dom = engine.sem.metrics[metric]["domain"]
    rec, _ = run_query(engine, SYSTEM_USER, [metric], [kind], filters, label=f"{metric} by {kind}")
    as_of = engine.catalog.domain_as_of.get(dom, engine.catalog.as_of)
    out = [(r[0], r[col(rec, metric)]) for r in rec["rows"] if r[col(rec, metric)] is not None]
    out.sort()
    if out and _period_end(out[-1][0]) > as_of:      # the newest period is only partly filled, so it is not compared
        out = out[:-1]
    return out, rec, as_of


def evaluate_rule(engine, rule):
    mi = engine.sem.metrics.get(rule.metric)
    if not mi:
        return {"status": "error", "message": f"The metric '{rule.metric}' no longer exists in this workspace."}
    kind = rule.period_kind if rule.period_kind in engine.sem.domains[mi["domain"]]["dimensions"] else "month"
    try:
        ser, rec, as_of = series(engine, rule.metric, rule.filters_json or [], kind)
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}
    if len(ser) < 3:
        return {"status": "insufficient", "message": f"Only {len(ser)} complete {kind}(s) of history, so there is no baseline yet.", "data_through": as_of.isoformat()}
    key, cur = ser[-1]
    hist = [v for _, v in ser[:-1][-6:]]
    mean = statistics.mean(hist)
    std = statistics.pstdev(hist) if len(hist) > 1 else 0.0
    z = (cur - mean) / std if std > 0 else 0.0
    prior = ser[-2][1]
    f = mi["format"]
    if rule.comparison == "prior":
        ref, ref_name = prior, f"the previous {kind}"
    elif rule.comparison == "target" and rule.target_value:
        ref, ref_name = rule.target_value, "the target"
    else:
        ref, ref_name = mean, f"its average of the previous {len(hist)} {kind}s"
    delta = (cur - ref) / abs(ref) if ref else None
    if f == "pct" and rule.comparison != "target":
        delta = cur - ref
    thr = rule.threshold_pct / 100.0
    trig = delta is not None and ((rule.direction == "drop" and delta <= -thr) or (rule.direction == "rise" and delta >= thr) or (rule.direction == "either" and abs(delta) >= thr))
    sev = "high" if (trig and abs(z) >= 3) else rule.severity
    conf = round(min(0.95, 0.35 + 0.08 * len(hist)) * (1.0 if abs(z) >= 2 else 0.8), 2)
    label = rule.metric.replace("__", " ").replace("_", " ")
    word = "below" if (delta or 0) < 0 else "above"
    amount = f"{abs(delta) * 100:.1f}{'%' if f != 'pct' else ' points'}" if delta is not None else "n/a"
    why = (f"{label.capitalize()} for {key} was {fmt.by_format(f, cur)}, {amount} {word} {ref_name} ({fmt.by_format(f, ref)}). "
           f"Compared with its own history that is {abs(z):.1f} standard deviations {'below' if z < 0 else 'above'} normal." if std > 0 else
           f"{label.capitalize()} for {key} was {fmt.by_format(f, cur)}, {amount} {word} {ref_name} ({fmt.by_format(f, ref)}).")
    return {"status": "triggered" if trig else "ok", "period": key, "value": cur, "reference": ref, "reference_name": ref_name, "delta": delta, "z": round(z, 2),
            "severity": sev, "confidence": conf, "why": why, "data_through": as_of.isoformat(), "history_points": len(hist), "query_id": rec["id"], "format": f}


def upsert(db, org_id, *, kind, rule_id, metric, title, dedup_key, severity, magnitude, confidence, why, detail):
    now = datetime.now(timezone.utc)
    a = db.query(Anomaly).filter_by(org_id=org_id, dedup_key=dedup_key).first()
    if a:
        a.last_seen, a.occurrences = now, a.occurrences + 1
        db.commit()
        return a, False
    a = Anomaly(org_id=org_id, rule_id=rule_id, kind=kind, metric=metric, title=title, dedup_key=dedup_key, severity=severity, magnitude=magnitude,
                confidence=confidence, why=why, detail_json=detail)
    db.add(a)
    db.commit()
    return a, True


def notify(db, org, anomaly):
    """Optional email to owners and admins. Needs SMTP_URL. Failure never blocks monitoring."""
    if not config.SMTP_URL:
        return False
    try:
        mails = [x.email for x in db.query(User).join(Membership, Membership.user_id == User.id).filter(Membership.org_id == org.id, Membership.role.in_(["owner", "admin"])).all()]
        if not mails:
            return False
        send_email(config.SMTP_URL, config.ALERT_EMAIL_FROM, mails,
                   f"[{anomaly.severity}] {anomaly.title}", anomaly.why)
        audit.log(db, org.id, None, "alert_email", {"anomaly": anomaly.id, "to": len(mails)})
        return True
    except Exception:
        return False


def _auto_candidates(engine):
    out = []
    for dom, spec in engine.sem.domains.items():
        if spec.get("restricted") or not spec.get("date_column"):
            continue
        ms = [n for n, m in engine.sem.metrics.items() if m["domain"] == dom and not m.get("hidden") and not m.get("sensitive") and m["kind"] in ("sum", "count")
              and not n.endswith("_records") and not m.get("can_be_negative")]
        ms.sort(key=lambda n: (PRIORITY.index(n.split("__")[0]) if n.split("__")[0] in PRIORITY else 99))
        out += ms[:2]
    return out


def statistical_scan(db, org, engine, z_limit=2.5):
    found = []
    for metric in _auto_candidates(engine):
        try:
            ser, rec, as_of = series(engine, metric, [], "month")
        except Exception:
            continue
        if len(ser) < 8:
            continue
        key, cur = ser[-1]
        hist = [v for _, v in ser[:-1][-8:]]
        std = statistics.pstdev(hist)
        if std <= 0:
            continue
        z = (cur - statistics.mean(hist)) / std
        if abs(z) < z_limit:
            continue
        f = engine.sem.metrics[metric]["format"]
        label = metric.replace("__", " ").replace("_", " ")
        a, new = upsert(db, org.id, kind="statistical", rule_id=None, metric=metric, title=f"Unusual {'drop' if z < 0 else 'spike'} in {label} ({key})",
                        dedup_key=f"auto:{metric}:{key}:{'down' if z < 0 else 'up'}", severity="high" if abs(z) >= 3.5 else "medium",
                        magnitude=(cur - statistics.mean(hist)) / abs(statistics.mean(hist)) if statistics.mean(hist) else None, confidence=round(min(0.9, 0.4 + 0.05 * len(hist)), 2),
                        why=f"{label.capitalize()} for {key} was {fmt.by_format(f, cur)}, {abs(z):.1f} standard deviations {'below' if z < 0 else 'above'} the usual level ({fmt.by_format(f, statistics.mean(hist))}).",
                        detail={"period": key, "z": round(z, 2), "history": len(hist), "data_through": as_of.isoformat()})
        if new:
            found.append(a)
            notify(db, org, a)
    return found


def quality_scan(db, org, engine, today=None):
    today = today or date.today()
    found = 0
    for ds in db.query(Dataset).filter_by(org_id=org.id, status="active").all():
        for q in (ds.quality_json or []):
            if q["severity"] in ("error", "warning") and q["code"] in ("duplicate_ids", "many_missing", "inconsistent_categories", "negative_values", "formula_errors"):
                a, new = upsert(db, org.id, kind="quality", rule_id=None, metric=ds.name, title=f"Data quality: {ds.name}: {q['code'].replace('_', ' ')}",
                                dedup_key=f"quality:{ds.id}:{q['code']}:{q.get('column')}", severity="low" if q["severity"] == "warning" else "medium", magnitude=q.get("count"),
                                confidence=0.9, why=q["message"], detail={"dataset": ds.name, "column": q.get("column"), "examples": q.get("examples", [])})
                found += new
        volume = (ds.lineage_json or {}).get("row_volume_change") or {}
        pct, delta = volume.get("percent"), volume.get("delta")
        if pct is not None and abs(pct) >= ROW_VOLUME_CHANGE_THRESHOLD and abs(delta or 0) >= ROW_VOLUME_MIN_DELTA:
            direction = "increase" if delta > 0 else "decrease"
            previous, current = volume.get("previous_rows", 0), volume.get("current_rows", ds.row_count)
            a, new = upsert(db, org.id, kind="quality", rule_id=None, metric=ds.name,
                            title=f"Row volume {direction}: {ds.name} v{ds.version}",
                            dedup_key=f"row_volume:{ds.id}:v{ds.version}", severity="high" if abs(pct) >= 0.5 else "medium",
                            magnitude=pct, confidence=0.95,
                            why=f"{ds.name} changed from {previous:,} to {current:,} rows ({pct:+.1%}) between active versions.",
                            detail={"dataset": ds.name, "version": ds.version, **volume})
            found += new
    for dom, asof in engine.catalog.domain_as_of.items():
        age = (today - asof).days
        if age > 45:
            a, new = upsert(db, org.id, kind="quality", rule_id=None, metric=dom, title=f"Stale data: {engine.sem.domains[dom]['label']} ends {asof}",
                            dedup_key=f"stale:{dom}:{asof}", severity="medium" if age < 120 else "high", magnitude=age, confidence=0.95,
                            why=f"The newest record in {engine.sem.domains[dom]['label']} is {age} days old. Answers about recent periods may be empty or partial.", detail={"data_through": asof.isoformat()})
            found += new
    return found


def run_all(db, org, engine, force=True, today=None, auto_investigate=True):
    """Runs every due rule plus the automatic scans. Returns a summary. Safe to call repeatedly (alerts are de-duplicated)."""
    now = datetime.now(timezone.utc)
    summary = {"rules_run": 0, "triggered": 0, "new_alerts": 0, "skipped_not_due": 0, "errors": []}
    new_alerts = []
    for rule in db.query(MonitoringRule).filter_by(org_id=org.id, enabled=True).all():
        last = db.query(MonitoringRun).filter_by(rule_id=rule.id).order_by(MonitoringRun.id.desc()).first()
        if not force and last:
            lr = last.ran_at if last.ran_at.tzinfo else last.ran_at.replace(tzinfo=timezone.utc)
            if now - lr < timedelta(hours=CADENCE_HOURS.get(rule.cadence, 24)):
                summary["skipped_not_due"] += 1
                continue
        res = evaluate_rule(engine, rule)
        db.add(MonitoringRun(org_id=org.id, rule_id=rule.id, status=res["status"], rule_version=rule.version, result_json=res, data_through=res.get("data_through", "")))
        db.commit()
        summary["rules_run"] += 1
        if res["status"] == "error":
            summary["errors"].append(res["message"])
        if res["status"] == "triggered":
            summary["triggered"] += 1
            a, new = upsert(db, org.id, kind="kpi", rule_id=rule.id, metric=rule.metric, title=f"{rule.name}: {res['period']}",
                            dedup_key=f"rule:{rule.id}:v{rule.version}:{res['period']}", severity=res["severity"], magnitude=res["delta"], confidence=res["confidence"],
                            why=res["why"], detail={k: res[k] for k in ("period", "value", "reference", "z", "data_through", "query_id")})
            summary["new_alerts"] += new
            if new:
                new_alerts.append(a)
                notify(db, org, a)
    stat_new = statistical_scan(db, org, engine)
    summary["new_alerts"] += len(stat_new) + quality_scan(db, org, engine, today)
    summary["auto_investigations"] = 0
    if auto_investigate:   # bounded: serious new findings are looked into without waiting for a question, at most two per run
        from .investigate import investigate_anomaly
        for a in new_alerts + stat_new:
            if summary["auto_investigations"] >= 2:
                break
            if a.severity == "high" and a.kind in ("kpi", "statistical") and not a.investigation_id:
                try:
                    if investigate_anomaly(db, org, engine, a):
                        summary["auto_investigations"] += 1
                except Exception as e:
                    summary["errors"].append(f"Investigation of '{a.title}' failed: {str(e)[:100]}")
    audit.log(db, org.id, None, "monitoring_run", summary)
    return summary
