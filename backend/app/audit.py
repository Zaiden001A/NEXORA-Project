"""Tamper-evident audit log per organization (each row's hash covers the row before it). Secrets are never logged."""
import hashlib
import json
from datetime import datetime, timezone

from .db import AuditEvent

SECRET_KEYS = {"password", "token", "api_key", "authorization", "secret"}


def _clean(p):
    if isinstance(p, dict):
        return {k: ("[hidden]" if k.lower() in SECRET_KEYS else _clean(v)) for k, v in p.items()}
    if isinstance(p, list):
        return [_clean(x) for x in p[:50]]
    return p if not isinstance(p, str) else p[:500]


def log(db, org_id, user_id, event, payload=None, commit=True):
    prev = db.query(AuditEvent.hash).filter_by(org_id=org_id).order_by(AuditEvent.id.desc()).limit(1).scalar() or "GENESIS"
    ts = datetime.now(timezone.utc)
    body = json.dumps(_clean(payload or {}), sort_keys=True, default=str)
    h = hashlib.sha256((prev + ts.isoformat() + str(user_id) + event + body).encode()).hexdigest()
    ev = AuditEvent(org_id=org_id, user_id=user_id, event=event, payload_json=json.loads(body), prev_hash=prev, hash=h, ts=ts)
    db.add(ev)
    if commit:
        db.commit()
    return ev


def verify(db, org_id):
    rows = db.query(AuditEvent).filter_by(org_id=org_id).order_by(AuditEvent.id).all()
    prev = "GENESIS"
    for r in rows:
        body = json.dumps(r.payload_json, sort_keys=True, default=str)
        ts = r.ts if r.ts.tzinfo else r.ts.replace(tzinfo=timezone.utc)
        if r.prev_hash != prev or hashlib.sha256((prev + ts.isoformat() + str(r.user_id) + r.event + body).encode()).hexdigest() != r.hash:
            return {"ok": False, "broken_at": r.id, "rows": len(rows)}
        prev = r.hash
    return {"ok": True, "rows": len(rows)}
