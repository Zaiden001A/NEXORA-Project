"""Builds and caches the per-organization chat engine, its rules, and its storage hooks."""
import contextlib
import contextvars
import hashlib
import json
import sqlite3
import threading

from . import audit as audit_mod
from . import storage
from .config import MAX_ROWS, QUERY_TIMEOUT_S
from .db import Proof, session
from .engine import fmt
from .engine.orchestrator import ChatEngine
from .security import ROLES

STYLE = {"owner": "executive", "admin": "analyst", "analyst": "analyst", "viewer": "manager"}
_cache, _lock = {}, threading.Lock()
_req_db: contextvars.ContextVar = contextvars.ContextVar("nexora_req_db", default=None)


@contextlib.contextmanager
def use_db(db):
    tok = _req_db.set(db)
    try:
        yield
    finally:
        _req_db.reset(tok)


def current_db():
    return _req_db.get()


class Store:
    """The engine's way to save proofs and audit events. Opens its own short session so cached engines never hold a stale one."""

    def __init__(self, org_id):
        self.org_id = org_id

    @staticmethod
    def _uid(user):
        try:
            return int(str(user["id"]).lstrip("u"))
        except Exception:
            return None

    def save_proof(self, answer_id, user, proof):
        db = session()
        try:
            db.merge(Proof(answer_id=answer_id, org_id=self.org_id, user_id=self._uid(user), body_json=json.loads(json.dumps(proof, default=str))))
            db.commit()
        finally:
            db.close()

    def save_proof_and_audit(self, answer_id, user, proof, event, payload):
        shared = _req_db.get()
        if shared is not None:
            shared.add(Proof(answer_id=answer_id, org_id=self.org_id, user_id=self._uid(user), body_json=json.loads(json.dumps(proof, default=str))))
            audit_mod.log(shared, self.org_id, self._uid(user), event, payload, commit=False)
            return
        db = session()
        try:
            db.add(Proof(answer_id=answer_id, org_id=self.org_id, user_id=self._uid(user), body_json=json.loads(json.dumps(proof, default=str))))
            audit_mod.log(db, self.org_id, self._uid(user), event, payload, commit=False)
            db.commit()
        finally:
            db.close()

    def get_proof(self, answer_id):
        db = session()
        try:
            p = db.get(Proof, answer_id)
            return p.body_json if p and p.org_id == self.org_id else None
        finally:
            db.close()

    def audit(self, user, event, payload):
        db = session()
        try:
            audit_mod.log(db, self.org_id, self._uid(user), event, payload)
        finally:
            db.close()


def build_policies(org, dbp=None):
    mj, st = org.meta_json or {}, org.settings_json or {}
    dbp = dbp or str(storage.ensure_analytics_db(org.id, org.storage_key))
    con = sqlite3.connect(dbp)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    con.close()
    allowed = mj.get("allowed_tables", [])
    denied = st.get("role_denied", {})
    roles = {r: {"style": STYLE[r], "denied_columns": denied.get(r, []), "raw_sql": False, "privacy_budget": 6 if r in ("owner", "admin") else 0, "row_filter": None} for r in ROLES}
    return {"global": {"max_rows": 1000, "min_group_size": 5, "max_joins": 6, "allowed_tables": allowed,
                       "blocked_tables": [t for t in tables if t not in allowed] + ["sqlite_master"],
                       "pii_columns": mj.get("pii", []), "aggregate_only_columns": mj.get("aggregate_only", [])}, "roles": roles}


def has_data(org):
    return bool((org.semantic_json or {}).get("domains"))


def get_engine(org, llm=None):
    if not has_data(org):
        return None
    key = hashlib.sha256(json.dumps([org.semantic_json, org.meta_json, org.settings_json], sort_keys=True, default=str).encode()).hexdigest()
    with _lock:
        hit = _cache.get(org.id)
        if hit and hit[0] == key:
            return hit[1]
        dbp = str(storage.ensure_analytics_db(org.id, org.storage_key))
        eng = ChatEngine(org.id, dbp, org.semantic_json, (org.meta_json or {}).get("meta", {}), build_policies(org, dbp=dbp), Store(org.id), llm,
                         MAX_ROWS, QUERY_TIMEOUT_S)
        _cache[org.id] = (key, eng)
        return eng


def invalidate(org_id):
    with _lock:
        _cache.pop(org_id, None)


def set_org_format(org):
    return fmt.set_currency(org.currency_symbol, org.number_style)
