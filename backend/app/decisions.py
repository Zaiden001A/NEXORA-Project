"""Recommendations, human approval and outcome tracking. Recommendations are separated into measured findings, estimates and hypotheses."""
from datetime import datetime, timezone

import re

from . import audit
from .db import Recommendation


def priority(rec):
    """Transparent 0-100 triage score; it ranks evidence and delivery trade-offs, not promised business value."""
    score = {"measured": 50, "estimate": 38, "hypothesis": 25}.get(rec.kind, 25)
    reasons = [{"factor": "evidence type", "detail": f"{rec.kind}: {score} points"}]
    effort = {"low": 15, "medium": 8, "high": 0}.get((rec.effort or "medium").lower(), 8)
    score += effort
    reasons.append({"factor": "effort", "detail": f"{rec.effort or 'medium'} effort: +{effort}"})
    risk_text = (rec.risk or "").lower()
    risk = -20 if re.search(r"\b(high|significant)\b", risk_text) else -10 if "medium" in risk_text else 8 if "low" in risk_text else 0
    score += risk
    reasons.append({"factor": "risk", "detail": f"{risk:+d} points"})
    evidence = min(3, len(rec.evidence_json or [])) * 5
    score += evidence
    reasons.append({"factor": "evidence", "detail": f"{min(3, len(rec.evidence_json or []))} evidence reference(s): +{evidence}"})
    return {"score": max(0, min(100, score)), "reasons": reasons}


def add(db, org, title, rationale, benefit="", effort="medium", risk="", kind="hypothesis", source="manual", source_ref="", evidence=()):
    r = Recommendation(org_id=org.id, source=source, source_ref=source_ref, title=title, rationale=rationale, benefit=benefit, effort=effort, risk=risk, kind=kind, evidence_json=list(evidence))
    db.add(r)
    db.commit()
    return r


def request_approval(db, org, user, rec):
    rec.approval = "requested"
    db.commit()
    audit.log(db, org.id, user.id, "approval_requested", {"recommendation": rec.id, "title": rec.title})


def decide(db, org, user, rec, decision, approval=None):
    """decision: accepted | rejected | deferred | in_progress | implemented. approval (optional): approved | denied. Only owners and admins reach this."""
    valid_decisions = ("accepted", "rejected", "deferred", "in_progress", "implemented")
    if decision not in valid_decisions:
        raise ValueError(f"decision must be one of: {', '.join(valid_decisions)}")
    rec.status, rec.decided_by, rec.decided_at = decision, user.id, datetime.now(timezone.utc)
    if decision == "implemented" and not rec.implemented_at:
        rec.implemented_at = datetime.now(timezone.utc)
    if approval in ("approved", "denied"):
        rec.approval = approval
    db.commit()
    audit.log(db, org.id, user.id, "decision", {"recommendation": rec.id, "decision": decision, "approval": rec.approval})


def mark_in_progress(db, org, user, rec):
    if rec.status not in ("accepted", "deferred"):
        raise ValueError("Recommendation must be accepted or deferred before starting implementation.")
    rec.status = "in_progress"
    db.commit()
    audit.log(db, org.id, user.id, "recommendation_in_progress", {"recommendation": rec.id, "title": rec.title})
    return rec


def mark_implemented(db, org, user, rec, implemented_at=None, target_metric="", expected_outcome=""):
    if rec.status not in ("accepted", "in_progress"):
        raise ValueError("Recommendation must be accepted or in progress before marking implemented.")
    rec.status = "implemented"
    rec.implemented_at = implemented_at or datetime.now(timezone.utc)
    if target_metric:
        rec.target_metric = target_metric
    if expected_outcome:
        rec.expected_outcome = expected_outcome
    db.commit()
    audit.log(db, org.id, user.id, "recommendation_implemented", {
        "recommendation": rec.id,
        "title": rec.title,
        "target_metric": rec.target_metric,
        "implemented_at": rec.implemented_at.isoformat() if rec.implemented_at else None,
    })
    return rec


MANDATORY_CORRELATION_CAUSATION_NOTE = (
    "Correlation observed. Changes in performance may also be influenced by broader market conditions, "
    "seasonal variations, or unrelated internal changes. Direct causation cannot be inferred from timing alone."
)


def evaluate_outcome(db, org, user, rec, text="", rating="neutral", metric_before=None, metric_after=None, target_metric=None, notes=""):
    if rec.status not in ("accepted", "in_progress", "implemented"):
        raise ValueError("Outcomes can only be evaluated for accepted, in-progress, or implemented recommendations.")

    rec.outcome = (text or rec.outcome or "")[:2000]
    rec.outcome_rating = rating if rating in ("helpful", "neutral", "not_helpful") else "neutral"

    if target_metric:
        rec.target_metric = target_metric

    change_pct = None
    if metric_before is not None and metric_after is not None:
        rec.metric_before = float(metric_before)
        rec.metric_after = float(metric_after)
        if rec.metric_before != 0:
            change_pct = round(((rec.metric_after - rec.metric_before) / abs(rec.metric_before)) * 100, 2)
        else:
            change_pct = 100.0 if rec.metric_after > 0 else 0.0
        rec.metric_change_pct = change_pct

    eval_notes = [notes.strip()] if notes and notes.strip() else []
    if rec.expected_outcome:
        eval_notes.append(f"Expected outcome: {rec.expected_outcome}")
    if change_pct is not None:
        direction = "improved" if change_pct > 0 else "declined" if change_pct < 0 else "remained flat"
        eval_notes.append(f"Target metric ({rec.target_metric or 'KPI'}) observed change: {change_pct:+.2f}% ({direction}).")
    eval_notes.append(MANDATORY_CORRELATION_CAUSATION_NOTE)

    rec.outcome_notes = "\n\n".join(eval_notes)
    if not rec.implemented_at:
        rec.implemented_at = datetime.now(timezone.utc)
    rec.status = "implemented"

    db.commit()
    audit.log(db, org.id, user.id, "outcome_evaluated", {
        "recommendation": rec.id,
        "rating": rec.outcome_rating,
        "target_metric": rec.target_metric,
        "metric_before": rec.metric_before,
        "metric_after": rec.metric_after,
        "change_pct": rec.metric_change_pct,
    })
    return rec


def record_outcome(db, org, user, rec, text, rating):
    if rec.status not in ("accepted", "in_progress", "implemented"):
        raise ValueError("Outcomes are recorded for accepted or implemented recommendations.")
    return evaluate_outcome(db, org, user, rec, text=text, rating=rating)


def stats(db, org):
    rows = db.query(Recommendation).filter_by(org_id=org.id).all()
    n = len(rows)
    acc = [r for r in rows if r.status in ("accepted", "in_progress", "implemented")]
    out = [r for r in acc if r.outcome_rating]
    return {
        "total": n,
        "accepted": sum(r.status == "accepted" for r in rows),
        "in_progress": sum(r.status == "in_progress" for r in rows),
        "implemented": sum(r.status == "implemented" for r in rows),
        "rejected": sum(r.status == "rejected" for r in rows),
        "deferred": sum(r.status == "deferred" for r in rows),
        "outcomes_recorded": len(out),
        "helpful": sum(r.outcome_rating == "helpful" for r in out),
        "not_helpful": sum(r.outcome_rating == "not_helpful" for r in out),
        "acceptance_rate": round(len(acc) / n, 2) if n else None,
        "helpful_rate": round(sum(r.outcome_rating == "helpful" for r in out) / len(out), 2) if out else None,
    }
