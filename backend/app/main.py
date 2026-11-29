"""The web API. Every tenant route goes through security.ctx: signed token -> user -> membership in the signed organization."""
import io
import json
import os
import csv as csvmod
import uuid
import time
from .email import send_email
import jwt
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func

from . import audit, competitors, config, dashboard as dashboard_mod, decisions, inventory, monitoring, reports, research as R, router as chat_router, storage, workspace
from .db import (Anomaly, Competitor, CompetitorPrice, Conversation, Dataset, Investigation, Membership, Message, MetricDefinition, MonitoringRule, MonitoringRun, Organization, Proof,
                 Recommendation, Relationship, Report, Upload, User, init_db, session as db_session)
from .ingest import inspect as I


class _LazyPipeline:
    def __getattr__(self, name):
        from .ingest import pipeline as _p
        return getattr(_p, name)


P = _LazyPipeline()
from .investigate import investigate_anomaly, start as start_investigation
from .llm import get_llm
from .security import (ROLES, Ctx, ctx, get_db, hash_password, make_action_token,
                       make_token, scan_upload, user_only, verify_action_token, verify_password)
from .dashboard import overview

_scheduler = None

@asynccontextmanager
async def lifespan(_: FastAPI):
    global _scheduler
    if config.APP_ENV == "production" and config.AUTH_SECRET.startswith("dev-only"):
        raise RuntimeError("Set AUTH_SECRET to a long random value before running in production.")
    init_db()
    db = db_session()
    try:
        orgs = db.query(Organization).filter((Organization.storage_key == None) | (Organization.storage_key == "")).all()
        if orgs:
            for org in orgs:
                legacy = storage.DATA_DIR / "tenants" / "org_1"
                if config.DATABASE_URL.startswith("sqlite") and org.id == 1 and legacy.exists():
                    org.storage_key = "org_1"
                else:
                    org.storage_key = f"tenant-{org.id}-{uuid.uuid4().hex}"
            db.commit()
    finally:
        db.close()
    if config.RUN_SCHEDULER:
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            from .db import session
            def tick():
                db = session()
                try:
                    for org in db.query(Organization).all():
                        try:
                            eng = workspace.get_engine(org)
                            if eng:
                                workspace.set_org_format(org)
                                monitoring.run_all(db, org, eng, force=False)
                        except Exception as e_org:
                            print(f"[Monitoring Scheduler] Error ticking org {org.id}: {e_org}")
                finally:
                    db.close()
            sch = BackgroundScheduler()
            sch.add_job(tick, "interval", minutes=config.MONITOR_INTERVAL_MINUTES, id="monitoring_tick", replace_existing=True)
            sch.start()
            _scheduler = sch
        except Exception as e:   # the scheduler is optional; checks also run on upload and on demand
            print("Scheduler not started:", e)
    try:
        yield
    finally:
        if _scheduler and _scheduler.running:
            try:
                _scheduler.shutdown(wait=False)
            except Exception:
                pass


app = FastAPI(title="Enterprise Intelligence Agent", lifespan=lifespan)
_fails = {}
_api_hits = {}


@app.middleware("http")
async def security_headers(request, call_next):
    t_req = time.perf_counter()
    if config.APP_ENV != "test":
        ip = (request.client.host if request.client else "unknown")
        now = time.monotonic()
        bucket = [t for t in _api_hits.get(ip, []) if now - t < 60]
        bucket.append(now)
        _api_hits[ip] = bucket[-config.API_RATE_LIMIT_RPM:]
        if len(bucket) > config.API_RATE_LIMIT_RPM:
            return JSONResponse(status_code=429, content={"detail": "Too many requests. Retry in a minute."}, headers={"Retry-After": "60"})
    resp = await call_next(request)
    dur_ms = round((time.perf_counter() - t_req) * 1000.0, 1)
    resp.headers["X-Process-Time-Ms"] = str(dur_ms)
    resp.headers["Server-Timing"] = f"app;dur={dur_ms}"
    resp.headers["X-Vercel-Region"] = os.getenv("VERCEL_REGION", "local")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://images.unsplash.com; connect-src 'self'; frame-ancestors 'none'"
    return resp
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


@app.exception_handler(I.IngestError)
def _ingest_err(_, exc):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def engine_for(c: Ctx):
    workspace.set_org_format(c.org)
    with workspace.use_db(c.db):
        eng = workspace.get_engine(c.org, get_llm())
    if not eng:
        raise HTTPException(409, "No data is active yet. Upload and approve a dataset first.")
    return eng


def _iso(d):
    return d.isoformat() if d else None


# ================================================================== auth
class RegisterIn(BaseModel):
    email: str
    password: str
    name: str = ""
    company_name: str


class LoginIn(BaseModel):
    email: str
    password: str


class EmailIn(BaseModel):
    email: str


class ActionTokenIn(BaseModel):
    token: str


class PasswordResetIn(BaseModel):
    token: str
    password: str


class SwitchIn(BaseModel):
    org_id: int


def _session_payload(db, user, org_id=None):
    mems = db.query(Membership).filter_by(user_id=user.id, status="active").all()
    orgs = [{"id": m.org_id, "name": db.get(Organization, m.org_id).name, "role": m.role} for m in mems]
    if not orgs:
        raise HTTPException(403, "This account has no workspace.")
    org_id = org_id or orgs[0]["id"]
    return {"token": make_token(user.id, org_id), "user": {"id": user.id, "email": user.email, "name": user.name}, "organizations": orgs, "org_id": org_id}


def _send_action_email(to_email, subject, action_url):
    if not config.SMTP_URL:
        return False
    return send_email(config.SMTP_URL, config.ALERT_EMAIL_FROM, [to_email], subject, action_url)


@app.post("/auth/register")
def register(b: RegisterIn, db=Depends(get_db)):
    email = b.email.strip().lower()
    if "@" not in email or len(b.password) < 8:
        raise HTTPException(400, "Use a valid email and a password of at least 8 characters.")
    if db.query(User).filter_by(email=email).first():
        raise HTTPException(409, "An account with this email already exists.")
    u = User(email=email, name=b.name or email.split("@")[0], password_hash=hash_password(b.password), email_verified=(config.APP_ENV != "production"))
    db.add(u)
    db.commit()
    org = Organization(name=b.company_name.strip() or "My company", storage_key=f"tenant-{uuid.uuid4().hex}")
    db.add(org)
    db.commit()
    db.add(Membership(user_id=u.id, org_id=org.id, role="owner"))
    db.commit()
    storage.tenant_dir(org.id, org.storage_key)
    audit.log(db, org.id, u.id, "register", {"email": email})
    out = _session_payload(db, u, org.id)
    out["note"] = "Verify this email before production sign-in." if config.APP_ENV == "production" else "Development accounts are active immediately."
    return out


@app.post("/auth/login")
def login(b: LoginIn, db=Depends(get_db)):
    key = b.email.strip().lower()
    now_ = datetime.now(timezone.utc)
    recent = [t for t in _fails.get(key, []) if now_ - t < timedelta(minutes=10)]
    if len(recent) >= 8:
        raise HTTPException(429, "Too many failed sign-in attempts. Wait ten minutes and try again.")
    u = db.query(User).filter_by(email=key).first()
    if not u or not verify_password(b.password, u.password_hash):
        _fails[key] = recent + [now_]
        raise HTTPException(401, "Wrong email or password.")
    if config.APP_ENV == "production" and not u.email_verified:
        raise HTTPException(403, "Email verification required.")
    _fails.pop(key, None)
    out = _session_payload(db, u)
    audit.log(db, out["org_id"], u.id, "login", {})
    return out


@app.post("/auth/switch-org")
def switch(b: SwitchIn, us=Depends(user_only), db=Depends(get_db)):
    user, _ = us
    if not db.query(Membership).filter_by(user_id=user.id, org_id=b.org_id, status="active").first():
        raise HTTPException(403, "You are not a member of that workspace.")
    return _session_payload(db, user, b.org_id)


@app.post("/auth/verify/request")
def request_verification(b: EmailIn, db=Depends(get_db)):
    u = db.query(User).filter_by(email=b.email.strip().lower()).first()
    if u and not u.email_verified:
        token = make_action_token(u.id, "verify-email", 24)
        _send_action_email(u.email, "Verify your Enterprise Intelligence Agent account",
                           f"{config.FRONTEND_ORIGIN}/?verify={token}")
    return {"ok": True}


@app.post("/auth/verify")
def verify_email(b: ActionTokenIn, db=Depends(get_db)):
    try:
        uid = verify_action_token(b.token, "verify-email")
    except jwt.InvalidTokenError:
        raise HTTPException(400, "The verification link is invalid or expired.")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "Account not found.")
    u.email_verified = True
    db.commit()
    return {"ok": True}


@app.post("/auth/password-reset/request")
def request_password_reset(b: EmailIn, db=Depends(get_db)):
    u = db.query(User).filter_by(email=b.email.strip().lower()).first()
    if u:
        token = make_action_token(u.id, "password-reset", 1)
        _send_action_email(u.email, "Reset your Enterprise Intelligence Agent password",
                           f"{config.FRONTEND_ORIGIN}/?reset={token}")
    return {"ok": True}


@app.post("/auth/password-reset")
def reset_password(b: PasswordResetIn, db=Depends(get_db)):
    if len(b.password) < 8:
        raise HTTPException(400, "Use a password of at least 8 characters.")
    try:
        uid = verify_action_token(b.token, "password-reset")
    except jwt.InvalidTokenError:
        raise HTTPException(400, "The reset link is invalid or expired.")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "Account not found.")
    u.password_hash = hash_password(b.password)
    db.commit()
    return {"ok": True}


@app.get("/auth/me")
def me(c: Ctx = Depends(ctx)):
    from .security import PERMS
    return {"user": {"id": c.user.id, "email": c.user.email, "name": c.user.name}, "organization": _org(c.org), "role": c.role, "permissions": sorted(PERMS[c.role]),
            "row_scope": {"column": c.member.row_scope_column, "value": c.member.row_scope_value} if c.member.row_scope_column else None}


def _org(o):
    return {"id": o.id, "name": o.name, "industry": o.industry, "currency": o.currency, "currency_symbol": o.currency_symbol, "number_style": o.number_style, "timezone": o.timezone,
            "fiscal_year_start": o.fiscal_year_start, "onboarded": o.onboarded, "has_data": workspace.has_data(o)}


# ================================================================== organization, members, policy
class OrgIn(BaseModel):
    name: Optional[str] = None
    industry: Optional[str] = None
    currency: Optional[str] = None
    currency_symbol: Optional[str] = None
    number_style: Optional[str] = None
    timezone: Optional[str] = None
    fiscal_year_start: Optional[int] = None
    onboarded: Optional[bool] = None


@app.get("/organizations/current")
def org_current(c: Ctx = Depends(ctx)):
    return {**_org(c.org), "role": c.role}


@app.put("/organizations/current")
def org_update(b: OrgIn, c: Ctx = Depends(ctx)):
    c.need("workspace:edit")
    for k, v in b.model_dump(exclude_none=True).items():
        setattr(c.org, k, v)
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "workspace_updated", b.model_dump(exclude_none=True))
    return _org(c.org)


class MemberIn(BaseModel):
    email: str
    name: str = ""
    password: str
    role: str = "viewer"
    row_scope_column: str = ""
    row_scope_value: str = ""


class MemberPatch(BaseModel):
    role: Optional[str] = None
    status: Optional[str] = None
    row_scope_column: Optional[str] = None
    row_scope_value: Optional[str] = None


@app.get("/members")
def members(c: Ctx = Depends(ctx)):
    c.need("users:manage")
    return [{"id": m.id, "email": m.user.email, "name": m.user.name, "role": m.role, "status": m.status, "row_scope_column": m.row_scope_column, "row_scope_value": m.row_scope_value}
            for m in c.db.query(Membership).filter_by(org_id=c.org.id).all()]


@app.post("/members")
def add_member(b: MemberIn, c: Ctx = Depends(ctx)):
    c.need("users:manage")
    if b.role not in ROLES or (b.role == "owner" and c.role != "owner"):
        raise HTTPException(400, "Invalid role.")
    email = b.email.strip().lower()
    u = c.db.query(User).filter_by(email=email).first()
    if not u:
        if len(b.password) < 8:
            raise HTTPException(400, "Give the new user a temporary password of at least 8 characters.")
        u = User(email=email, name=b.name or email.split("@")[0], password_hash=hash_password(b.password), email_verified=True)
        c.db.add(u)
        c.db.commit()
    if c.db.query(Membership).filter_by(user_id=u.id, org_id=c.org.id).first():
        raise HTTPException(409, "That person is already a member.")
    m = Membership(user_id=u.id, org_id=c.org.id, role=b.role, row_scope_column=b.row_scope_column, row_scope_value=b.row_scope_value)
    c.db.add(m)
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "member_added", {"email": email, "role": b.role})
    return {"id": m.id}


@app.patch("/members/{mid}")
def patch_member(mid: int, b: MemberPatch, c: Ctx = Depends(ctx)):
    c.need("users:manage")
    m = c.db.get(Membership, mid)
    if not m or m.org_id != c.org.id:
        raise HTTPException(404, "Member not found.")
    if m.role == "owner" and c.role != "owner":
        raise HTTPException(403, "Only an owner can change an owner.")
    if b.role is not None:
        if b.role not in ROLES or (b.role == "owner" and c.role != "owner"):
            raise HTTPException(400, "Invalid role.")
        if m.role == "owner" and b.role != "owner" and c.db.query(Membership).filter_by(org_id=c.org.id, role="owner", status="active").count() <= 1:
            raise HTTPException(400, "A workspace needs at least one owner.")
        m.role = b.role
    for k in ("status", "row_scope_column", "row_scope_value"):
        if getattr(b, k) is not None:
            setattr(m, k, getattr(b, k))
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "member_changed", {"member": mid, **b.model_dump(exclude_none=True)})
    return {"ok": True}


class PolicyIn(BaseModel):
    role_denied: dict


@app.get("/policy")
def get_policy(c: Ctx = Depends(ctx)):
    c.need("policy:edit")
    mj = c.org.meta_json or {}
    cols = sorted({f"{t}.{x}" for t, xs in _columns(c.org).items() for x in xs})
    return {"role_denied": (c.org.settings_json or {}).get("role_denied", {}), "pii_columns": mj.get("pii", []), "aggregate_only": mj.get("aggregate_only", []), "all_columns": cols}


def _columns(org):
    import sqlite3
    con = sqlite3.connect(str(storage.ensure_analytics_db(org.id, org.storage_key)))
    out = {t: [r[1] for r in con.execute(f"PRAGMA table_info([{t}])")] for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    return {t: v for t, v in out.items() if t in (org.meta_json or {}).get("allowed_tables", [])}


@app.put("/policy")
def put_policy(b: PolicyIn, c: Ctx = Depends(ctx)):
    c.need("policy:edit")
    clean = {r: [x.lower() for x in v] for r, v in b.role_denied.items() if r in ROLES}
    c.org.settings_json = {**(c.org.settings_json or {}), "role_denied": clean}
    c.db.commit()
    workspace.invalidate(c.org.id)
    audit.log(c.db, c.org.id, c.user.id, "policy_changed", {"role_denied": clean})
    return {"ok": True, "role_denied": clean}


# ================================================================== data sources
@app.post("/data-sources/uploads")
async def upload(file: UploadFile = File(...), c: Ctx = Depends(ctx)):
    c.need("data:upload")
    data = await file.read()
    if len(data) > I.MAX_FILE_MB * 1024 * 1024:
        raise HTTPException(413, f"The file is larger than {I.MAX_FILE_MB} MB.")
    scan_upload(file.filename or "upload", data)
    up, drafts = P.inspect_upload(c.db, c.org, c.user, file.filename or "upload", data)
    return {"upload_id": up.id, "filename": up.filename, "warnings": up.inspection_json.get("warnings", []), "sheets": up.inspection_json.get("sheets", []), "datasets": [_ds(d, brief=True) for d in drafts]}


def _ds(d, brief=False):
    out = {"id": d.id, "name": d.name, "sheet": d.sheet, "category": d.category, "status": d.status, "version": d.version, "rows": (d.profile_json or {}).get("rows", d.row_count), "use_as": d.use_as,
           "quality_issues": len(d.quality_json or []), "needs": _needs(d), "activated_at": _iso(d.activated_at), "upload_id": d.upload_id}
    if not brief:
        out.update(profile=d.profile_json, quality=d.quality_json, suggestions=d.suggestions_json, crosstab=d.crosstab_json, lineage=d.lineage_json, mapping=d.mapping_json, header_index=d.header_index,
                   region=d.region_json)
    return out


def _needs(d):
    if d.status != "draft":
        return []
    n = []
    if (d.crosstab_json or {}).get("is_crosstab"):
        n.append("crosstab")
    if ((d.profile_json or {}).get("header") or {}).get("ambiguous"):
        n.append("header")
    cols = (d.suggestions_json or {}).get("columns", [])
    for c in cols:
        for x in c.get("needs_confirmation", []):
            if x not in n:
                n.append(x)
    if ((d.suggestions_json or {}).get("category") or {}).get("needs_confirmation"):
        n.append("category")
    return n


@app.get("/data-sources")
def data_sources(c: Ctx = Depends(ctx)):
    c.need("view")
    ups = c.db.query(Upload).filter_by(org_id=c.org.id).order_by(Upload.id.desc()).all()
    ds = c.db.query(Dataset).filter_by(org_id=c.org.id).order_by(Dataset.id.desc()).all()
    return {"uploads": [{"id": u.id, "filename": u.filename, "size": u.size, "status": u.status, "created_at": _iso(u.created_at), "warnings": (u.inspection_json or {}).get("warnings", [])} for u in ups],
            "datasets": [_ds(d, brief=True) for d in ds], "notes": (c.org.meta_json or {}).get("notes", [])}


@app.get("/data-sources/datasets/{did}")
def dataset_detail(did: int, c: Ctx = Depends(ctx)):
    c.need("view")
    d = c.db.get(Dataset, did)
    if not d or d.org_id != c.org.id:
        raise HTTPException(404, "Dataset not found.")
    return _ds(d)


class ProfileIn(BaseModel):
    header_index: Optional[int] = None
    crosstab_decision: Optional[str] = None


@app.post("/data-sources/{did}/profile")
def reprofile(did: int, b: ProfileIn, c: Ctx = Depends(ctx)):
    """Re-reads the table with a different header row, or with a cross-tab reshape decision, and profiles it again."""
    c.need("data:upload")
    d = c.db.get(Dataset, did)
    if not d or d.org_id != c.org.id or d.status != "draft":
        raise HTTPException(404, "Draft dataset not found.")
    if b.header_index is not None:
        d.header_index = b.header_index
    ct = dict(d.crosstab_json or {})
    if b.crosstab_decision in ("unpivot", "keep"):
        ct["decision"] = b.crosstab_decision
        d.crosstab_json = ct
    df, info = P._load_frame(c.db, d)
    prof = I.profile_frame(df)
    from .ingest import understand as U
    sug = U.suggest_columns(prof, df)
    d.profile_json = {**prof, "header": {**info["header"], "ambiguous": False}, "preamble": info["preamble"], "total_rows_removed": info["total_rows_removed"], "total_row_numbers": info["total_row_numbers"]}
    d.quality_json = I.quality_checks(df, prof)
    d.suggestions_json = {"columns": sug, "category": U.detect_category(sug), "preview": P._preview(df)}
    c.db.commit()
    return _ds(d)


class MappingIn(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    use_as: Optional[str] = None
    columns: list
    settings: dict = {}
    crosstab_decision: Optional[str] = None
    header_confirmed: bool = False


@app.post("/data-sources/{did}/activate")
def activate(did: int, b: MappingIn, c: Ctx = Depends(ctx)):
    c.need("data:approve")
    try:
        d = P.activate_dataset(c.db, c.org, c.user, did, b.model_dump())
        summary = P.rebuild_workspace(c.db, c.org, c.user)
    except I.IngestError:
        raise
    except storage.ArtifactConflictError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        c.db.rollback()
        print(f"[Activate Error] org={c.org.id} did={did}: {type(exc).__name__}: {exc}")
        raise HTTPException(500, f"Dataset activation failed ({type(exc).__name__}). Please verify your column mappings and try again.")
    workspace.invalidate(c.org.id)
    dashboard_mod.invalidate_cache(c.org.id)
    checks = None
    try:
        eng = engine_for(c)
        checks = monitoring.run_all(c.db, c.org, eng, force=True, auto_investigate=False)
    except Exception as exc:
        print(f"[Post-Activate Monitoring Warning] org={c.org.id} did={did}: {exc}")
    return {"dataset": _ds(d), "workspace": summary, "checks": checks}


@app.get("/relationships")
def rels(c: Ctx = Depends(ctx)):
    c.need("view")
    return [{"id": r.id, "child": r.child_name, "child_column": r.child_column, "parent": r.parent_name, "parent_column": r.parent_column, "status": r.status, "coverage": r.coverage, "orphans": r.orphans,
             "reason": r.reason} for r in c.db.query(Relationship).filter_by(org_id=c.org.id).all()]


@app.post("/relationships/propose")
def propose_rels(c: Ctx = Depends(ctx)):
    c.need("data:approve")
    P.propose_relationships(c.db, c.org)
    return rels(c)


class RelIn(BaseModel):
    status: str


@app.post("/relationships/{rid}")
def set_rel(rid: int, b: RelIn, c: Ctx = Depends(ctx)):
    c.need("data:approve")
    r = c.db.get(Relationship, rid)
    if not r or r.org_id != c.org.id or b.status not in ("approved", "rejected", "proposed"):
        raise HTTPException(404, "Relationship not found.")
    P.approve_relationship(c.db, c.org, r, b.status)
    audit.log(c.db, c.org.id, c.user.id, "relationship_" + b.status, {"child": r.child_name, "parent": r.parent_name})
    return {"ok": True}


@app.post("/workspace/rebuild")
def rebuild(c: Ctx = Depends(ctx)):
    c.need("data:approve")
    out = P.rebuild_workspace(c.db, c.org, c.user)
    workspace.invalidate(c.org.id)
    try:
        monitoring.run_all(c.db, c.org, engine_for(c), force=True)
    except Exception:
        pass
    return out


# ================================================================== metrics and catalog
@app.get("/catalog")
def catalog(c: Ctx = Depends(ctx)):
    c.need("view")
    sem = c.org.semantic_json or {}
    if not sem.get("domains"):
        return {"metrics": [], "domains": [], "examples": [], "has_data": False}
    return {"has_data": True, "examples": sem.get("examples", []), "notes": (c.org.meta_json or {}).get("notes", []), "conflicts": sem.get("term_conflicts", {}),
            "domains": [{"key": k, "label": v["label"], "category": v.get("category"), "restricted": v.get("restricted", False), "dimensions": [d for d, s in v["dimensions"].items()]} for k, v in sem["domains"].items()],
            "metrics": [{"name": n, "domain": m["domain"], "kind": m["kind"], "format": m["format"], "description": m["description"], "synonyms": m.get("synonyms", []), "sensitive": m.get("sensitive", False),
                         "version": m.get("version", 1), "owner": m.get("owner", "workspace")} for n, m in sem["metrics"].items() if not m.get("hidden")]}


class MetricIn(BaseModel):
    description: Optional[str] = None
    synonyms: Optional[list] = None


@app.put("/metrics/{name}")
def edit_metric(name: str, b: MetricIn, c: Ctx = Depends(ctx)):
    c.need("metrics:edit")
    sem = json.loads(json.dumps(c.org.semantic_json))
    if name not in sem.get("metrics", {}):
        raise HTTPException(404, "Metric not found.")
    m = sem["metrics"][name]
    if b.description is not None:
        m["description"] = b.description[:500]
    if b.synonyms is not None:
        m["synonyms"] = [s.strip().lower() for s in b.synonyms if s.strip()][:20]
    m["version"] = m.get("version", 1) + 1
    c.org.semantic_json = sem
    c.db.commit()
    workspace.invalidate(c.org.id)
    audit.log(c.db, c.org.id, c.user.id, "metric_edited", {"metric": name, "version": m["version"]})
    return {"ok": True, "version": m["version"]}


# ================================================================== dashboard, chat, proofs
@app.get("/dashboard")
def dashboard(period: Literal["7D", "30D", "90D", "1Y"] = "30D", c: Ctx = Depends(ctx)):
    c.need("view")
    eng = engine_for(c)
    return overview(eng, c.db, c.org, c.engine_user(), period)


class ChatIn(BaseModel):
    question: str
    conversation_id: Optional[int] = None
    choices: Optional[dict] = None


class PreferencesIn(BaseModel):
    answer_style: str


@app.get("/preferences")
def preferences(c: Ctx = Depends(ctx)):
    c.need("chat")
    return {"answer_style": (c.member.prefs_json or {}).get("answer_style", "detailed")}


@app.put("/preferences")
def save_preferences(b: PreferencesIn, c: Ctx = Depends(ctx)):
    c.need("chat")
    if b.answer_style not in ("concise", "detailed"):
        raise HTTPException(400, "answer_style must be 'concise' or 'detailed'.")
    c.member.prefs_json = {**(c.member.prefs_json or {}), "answer_style": b.answer_style}
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "preferences_updated", {"answer_style": b.answer_style})
    return {"answer_style": b.answer_style}


@app.post("/chat")
def chat(b: ChatIn, c: Ctx = Depends(ctx)):
    c.need("chat")
    if len(b.question) > 1000:
        raise HTTPException(400, "Please keep the question under 1,000 characters.")
    eng = engine_for(c)
    conv = c.db.get(Conversation, b.conversation_id) if b.conversation_id else None
    if conv and (conv.org_id != c.org.id or conv.user_id != c.user.id):
        raise HTTPException(404, "Conversation not found.")
    if not conv:
        conv = Conversation(org_id=c.org.id, user_id=c.user.id, title=b.question[:80])
        c.db.add(conv)
        c.db.commit()
    c.db.add(Message(conversation_id=conv.id, role="user", content=b.question))
    user = c.engine_user()
    with workspace.use_db(c.db):
        resp = chat_router.handle(eng, user, b.question, conv.context_json or None, b.choices, get_llm(), session=f"c{conv.id}")
    resp = json.loads(json.dumps(resp, default=str))
    ctxd = resp.pop("context", None)
    if ctxd:
        conv.context_json = ctxd
    conv.updated_at = datetime.now(timezone.utc)
    c.db.add(Message(conversation_id=conv.id, role="assistant", content=resp.get("text", ""), payload_json={k: resp.get(k) for k in ("answer_id", "status", "route", "specialist", "tables", "charts", "confidence", "choices", "findings", "recommendations", "checks")}))
    audit.log(c.db, c.org.id, c.user.id, "chat", {"question": b.question[:200], "status": resp.get("status"), "route": resp.get("route"), "answer_id": resp.get("answer_id")}, commit=False)
    c.db.commit()
    resp["conversation_id"] = conv.id
    return resp


@app.get("/conversations")
def conversations(c: Ctx = Depends(ctx)):
    c.need("chat")
    return [{"id": x.id, "title": x.title, "updated_at": _iso(x.updated_at)} for x in c.db.query(Conversation).filter_by(org_id=c.org.id, user_id=c.user.id).order_by(Conversation.updated_at.desc()).limit(50).all()]


@app.get("/conversations/{cid}")
def conversation(cid: int, c: Ctx = Depends(ctx)):
    c.need("chat")
    x = c.db.get(Conversation, cid)
    if not x or x.org_id != c.org.id or x.user_id != c.user.id:
        raise HTTPException(404, "Conversation not found.")
    return {"id": x.id, "title": x.title, "messages": [{"role": m.role, "content": m.content, "payload": m.payload_json, "at": _iso(m.created_at)} for m in c.db.query(Message).filter_by(conversation_id=x.id).order_by(Message.id).all()]}


@app.post("/answers/{answer_id}/reproduce")
def reproduce(answer_id: str, c: Ctx = Depends(ctx)):
    c.need("view")
    out = engine_for(c).reproduce(answer_id, c.engine_user())
    if out.get("error"):
        raise HTTPException(404, out["error"])
    return out


@app.get("/answers/{answer_id}/proof")
def proof(answer_id: str, c: Ctx = Depends(ctx)):
    c.need("view")
    p = c.db.get(Proof, answer_id)
    if not p or p.org_id != c.org.id:
        raise HTTPException(404, "No proof with that ID in this workspace.")
    if p.user_id != c.user.id and c.role not in ("owner", "admin", "analyst"):
        raise HTTPException(403, "You can only open your own proofs.")
    body = dict(p.body_json)
    body["queries"] = [{k: v for k, v in q.items() if k != "sql_original"} for q in body.get("queries", [])]
    return body


@app.get("/answers/{answer_id}/export.csv")
def export_answer(answer_id: str, c: Ctx = Depends(ctx)):
    c.need("export")
    eng = engine_for(c)
    p = c.db.get(Proof, answer_id)
    if not p or p.org_id != c.org.id:
        raise HTTPException(404, "No proof with that ID in this workspace.")
    q = next((x for x in p.body_json.get("queries", []) if x.get("purpose") == "answer"), None)
    if not q:
        raise HTTPException(400, "This answer has no table to export.")
    res = eng.sandbox.run(q["sql"], deny_columns=q["deny_columns"])
    cols = [i for i, n in enumerate(res["columns"]) if n != "_n" and "__" not in n]
    buf = io.StringIO()
    w = csvmod.writer(buf)
    w.writerow([res["columns"][i] for i in cols])
    for r in res["rows"]:
        w.writerow([r[i] for i in cols])
    audit.log(c.db, c.org.id, c.user.id, "export", {"answer_id": answer_id, "rows": res["row_count"]})
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=answer_{answer_id}.csv"})


# ================================================================== investigations
class InvIn(BaseModel):
    metric: str
    filters: list = []
    period_year: Optional[int] = None
    period_month: Optional[int] = None


@app.post("/investigations")
def new_investigation(b: InvIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    eng = engine_for(c)
    if b.metric not in eng.sem.metrics:
        raise HTTPException(400, "Unknown metric.")
    from .engine import periods as PE
    period = PE.make("month", b.period_year, b.period_month) if b.period_year and b.period_month else None
    inv = start_investigation(c.db, c.org, c.user, eng, b.metric, b.filters, period, engine_user=c.engine_user())
    return _inv(inv)


def _inv(i, full=True):
    out = {"id": i.id, "objective": i.objective, "status": i.status, "trigger": i.trigger, "created_at": _iso(i.created_at), "answer_id": i.answer_id, "anomaly_id": i.anomaly_id,
           "headline": (i.conclusion_json or {}).get("headline", "")}
    if full:
        out.update(plan=i.plan_json, steps=i.steps_json, conclusion=i.conclusion_json)
    return out


@app.get("/investigations")
def investigations(c: Ctx = Depends(ctx)):
    c.need("view")
    q = c.db.query(Investigation).filter_by(org_id=c.org.id)
    scope = c.engine_user()["row_scope"]
    if scope:
        q = q.filter(Investigation.user_id == c.user.id)
    return [_inv(i, False) for i in q.order_by(Investigation.id.desc()).limit(100).all()]


@app.get("/investigations/{iid}")
def investigation(iid: int, c: Ctx = Depends(ctx)):
    c.need("view")
    i = c.db.get(Investigation, iid)
    if not i or i.org_id != c.org.id:
        raise HTTPException(404, "Investigation not found.")
    if c.engine_user()["row_scope"] and i.user_id != c.user.id:
        raise HTTPException(404, "Investigation not found.")
    return _inv(i)


@app.post("/investigations/{iid}/replay")
def replay(iid: int, c: Ctx = Depends(ctx)):
    c.need("view")
    i = c.db.get(Investigation, iid)
    if not i or i.org_id != c.org.id or not i.answer_id:
        raise HTTPException(404, "Nothing to replay.")
    if c.engine_user()["row_scope"] and i.user_id != c.user.id:
        raise HTTPException(404, "Nothing to replay.")
    out = engine_for(c).reproduce(i.answer_id, c.engine_user())
    return out


# ================================================================== monitoring and alerts
class RuleIn(BaseModel):
    name: str
    metric: str
    filters: list = []
    period_kind: str = "month"
    comparison: str = "baseline"
    threshold_pct: float = 10.0
    direction: str = "drop"
    target_value: Optional[float] = None
    severity: str = "medium"
    cadence: str = "daily"
    enabled: bool = True


def _rule(r):
    return {"id": r.id, "name": r.name, "metric": r.metric, "filters": r.filters_json, "period_kind": r.period_kind, "comparison": r.comparison, "threshold_pct": r.threshold_pct,
            "direction": r.direction, "target_value": r.target_value, "severity": r.severity, "cadence": r.cadence, "enabled": r.enabled, "version": r.version}


@app.get("/monitoring/rules")
def get_rules(c: Ctx = Depends(ctx)):
    c.need("view")
    rules = c.db.query(MonitoringRule).filter_by(org_id=c.org.id).all()
    if not rules:
        return []
    rule_ids = [r.id for r in rules]
    subq = (
        c.db.query(MonitoringRun.rule_id, func.max(MonitoringRun.id).label("max_id"))
        .filter(MonitoringRun.rule_id.in_(rule_ids))
        .group_by(MonitoringRun.rule_id)
        .subquery()
    )
    latest_runs = (
        c.db.query(MonitoringRun)
        .join(subq, (MonitoringRun.rule_id == subq.c.rule_id) & (MonitoringRun.id == subq.c.max_id))
        .all()
    )
    run_by_rule = {run.rule_id: run for run in latest_runs}
    out = []
    for r in rules:
        last = run_by_rule.get(r.id)
        out.append({**_rule(r), "last_run": _iso(last.ran_at) if last else None, "last_status": last.status if last else None, "last_result": last.result_json if last else None})
    return out


@app.post("/monitoring/rules")
def add_rule(b: RuleIn, c: Ctx = Depends(ctx)):
    c.need("rules:manage")
    eng = engine_for(c)
    if b.metric not in eng.sem.metrics:
        raise HTTPException(400, "Unknown metric.")
    if b.direction not in ("drop", "rise", "either") or b.comparison not in ("baseline", "prior", "target") or b.severity not in ("low", "medium", "high"):
        raise HTTPException(400, "Invalid rule settings.")
    dup = (
        c.db.query(MonitoringRule)
        .filter_by(
            org_id=c.org.id,
            metric=b.metric,
            direction=b.direction,
            comparison=b.comparison,
            period_kind=b.period_kind,
            threshold_pct=b.threshold_pct,
            enabled=True,
        )
        .first()
    )
    if dup:
        raise HTTPException(400, f"A monitoring rule for '{b.metric}' with these exact settings already exists (Rule #{dup.id}: {dup.name}).")
    r = MonitoringRule(org_id=c.org.id, name=b.name[:200], metric=b.metric, filters_json=b.filters, period_kind=b.period_kind, comparison=b.comparison, threshold_pct=b.threshold_pct,
                       direction=b.direction, target_value=b.target_value, severity=b.severity, cadence=b.cadence, enabled=b.enabled)
    c.db.add(r)
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "rule_created", {"rule": r.id, "metric": b.metric})
    return _rule(r)


@app.patch("/monitoring/rules/{rid}")
def patch_rule(rid: int, b: dict, c: Ctx = Depends(ctx)):
    c.need("rules:manage")
    r = c.db.get(MonitoringRule, rid)
    if not r or r.org_id != c.org.id:
        raise HTTPException(404, "Rule not found.")
    changed = False
    for k in ("name", "threshold_pct", "direction", "comparison", "severity", "cadence", "enabled", "target_value", "period_kind"):
        if k in b:
            setattr(r, k, b[k]); changed = True
    if changed:
        r.version += 1
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "rule_changed", {"rule": rid, **{k: v for k, v in b.items() if k != "filters"}})
    return _rule(r)


@app.delete("/monitoring/rules/{rid}")
def del_rule(rid: int, c: Ctx = Depends(ctx)):
    c.need("rules:manage")
    r = c.db.get(MonitoringRule, rid)
    if not r or r.org_id != c.org.id:
        raise HTTPException(404, "Rule not found.")
    c.db.query(MonitoringRun).filter_by(rule_id=rid).delete()
    c.db.delete(r)
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "rule_deleted", {"rule": rid})
    return {"ok": True}


@app.post("/monitoring/run")
def run_checks(c: Ctx = Depends(ctx)):
    c.need("view")
    res = monitoring.run_all(c.db, c.org, engine_for(c), force=True)
    dashboard_mod.invalidate_cache(c.org.id)
    return res


def _alert(a):
    return {"id": a.id, "kind": a.kind, "metric": a.metric, "title": a.title, "severity": a.severity, "magnitude": a.magnitude, "confidence": a.confidence, "why": a.why, "status": a.status,
            "snoozed_until": _iso(a.snoozed_until), "occurrences": a.occurrences, "first_seen": _iso(a.first_seen), "last_seen": _iso(a.last_seen), "investigation_id": a.investigation_id, "detail": a.detail_json}


@app.get("/alerts")
def alerts(status: str = "active", c: Ctx = Depends(ctx)):
    c.need("view")
    q = c.db.query(Anomaly).filter_by(org_id=c.org.id)
    rows = q.order_by(Anomaly.id.desc()).limit(200).all()
    now = datetime.now(timezone.utc)
    for a in rows:   # a snooze that has expired reopens the alert
        if a.status == "snoozed" and a.snoozed_until:
            su = a.snoozed_until if a.snoozed_until.tzinfo else a.snoozed_until.replace(tzinfo=timezone.utc)
            if su <= now:
                a.status, a.snoozed_until = "open", None
    c.db.commit()
    if status == "active":
        rows = [a for a in rows if a.status in ("open", "acknowledged")]
    elif status != "all":
        rows = [a for a in rows if a.status == status]
    return [_alert(a) for a in rows]


class SnoozeIn(BaseModel):
    hours: int = 24


@app.post("/alerts/{aid}/{action}")
def alert_action(aid: int, action: str, b: Optional[SnoozeIn] = None, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    a = c.db.get(Anomaly, aid)
    if not a or a.org_id != c.org.id:
        raise HTTPException(404, "Alert not found.")
    if action == "acknowledge":
        a.status = "acknowledged"
    elif action == "resolve":
        a.status = "resolved"
    elif action == "snooze":
        a.status, a.snoozed_until = "snoozed", datetime.now(timezone.utc) + timedelta(hours=(b.hours if b else 24))
    elif action == "reopen":
        a.status, a.snoozed_until = "open", None
    elif action == "investigate":
        inv = investigate_anomaly(c.db, c.org, engine_for(c), a)
        if not inv:
            raise HTTPException(400, "This kind of alert cannot be investigated automatically.")
        return _inv(inv)
    else:
        raise HTTPException(400, "Unknown action.")
    c.db.commit()
    audit.log(c.db, c.org.id, c.user.id, "alert_" + action, {"alert": aid})
    return _alert(a)


# ================================================================== inventory, research, reports, decisions
@app.get("/inventory/cover")
def inv_cover(c: Ctx = Depends(ctx)):
    c.need("view")
    return inventory.stock_cover(engine_for(c), c.engine_user())


class ResearchIn(BaseModel):
    question: str


class CompareIn(BaseModel):
    company_a: str
    company_b: str
    aspects: str = "revenue, products, markets"


@app.post("/research")
def do_research(b: ResearchIn, c: Ctx = Depends(ctx)):
    c.need("research")
    try:
        out = R.research(b.question, get_llm())
    except R.ResearchError as e:
        raise HTTPException(503, str(e))
    audit.log(c.db, c.org.id, c.user.id, "research", {"query": b.question[:200], "sources": len(out["sources"])})
    return out


@app.post("/research/compare")
def do_compare(b: CompareIn, c: Ctx = Depends(ctx)):
    c.need("research")
    try:
        out = R.compare(b.company_a, b.company_b, b.aspects, get_llm())
    except R.ResearchError as e:
        raise HTTPException(503, str(e))
    audit.log(c.db, c.org.id, c.user.id, "research_compare", {"a": b.company_a, "b": b.company_b})
    return out


class ReportIn(BaseModel):
    title: str = "Business performance report"
    investigation_ids: Optional[list] = None


@app.post("/reports")
def make_report(b: ReportIn, c: Ctx = Depends(ctx)):
    c.need("reports:create")
    try:
        rep = reports.build(c.db, c.org, engine_for(c), c.user, b.title, b.investigation_ids, engine_user=c.engine_user())
    except HTTPException:
        raise
    except Exception as exc:
        c.db.rollback()
        print(f"[Report Build Error] org={c.org.id}: {type(exc).__name__}: {exc}")
        raise HTTPException(500, "Could not generate and persist the report. Please try again.")
    return {"id": rep.id, "title": rep.title, "files": rep.params_json["files"], "available": True}


@app.get("/reports")
def list_reports(c: Ctx = Depends(ctx)):
    c.need("view")
    rows = c.db.query(Report).filter_by(org_id=c.org.id).order_by(Report.id.desc()).all()
    cloud_keys = None
    if storage.CLOUD_PERSISTENCE and rows:
        from .db import TenantArtifact
        cloud_keys = {
            k for (k,) in c.db.query(TenantArtifact.artifact_key)
            .filter(TenantArtifact.org_id == c.org.id, TenantArtifact.artifact_key.like("reports/%"))
            .all()
        }
    out = []
    for r in rows:
        files = (r.params_json or {}).get("files", {})
        if cloud_keys is not None:
            avail = bool(files) and all(f"reports/{fname}" in cloud_keys for fname in files.values())
        else:
            avail = bool(files) and all(storage.report_path(c.org.id, fname, c.org.storage_key).exists() for fname in files.values())
        out.append({"id": r.id, "title": r.title, "created_at": _iso(r.created_at), "files": files, "available": avail})
    return out


@app.get("/reports/{rid}/download")
def download(rid: int, format: str = "html", c: Ctx = Depends(ctx)):
    c.need("export" if format != "html" else "view")
    if format not in ("html", "csv", "xlsx"):
        raise HTTPException(400, "Unsupported report format. Choose html, csv, or xlsx.")
    r = c.db.get(Report, rid)
    if not r or r.org_id != c.org.id:
        raise HTTPException(404, "Report not found.")
    name = (r.params_json or {}).get("files", {}).get(format)
    if not name:
        raise HTTPException(404, "That format is not available for this report.")
    with workspace.use_db(c.db):
        path = storage.ensure_report_file(c.org.id, name, c.org.storage_key)
    if not storage.inside_tenant(c.org.id, path, c.org.storage_key) or not path.exists():
        raise HTTPException(404, "The original report file is no longer available in storage. Generate a new report to download HTML, CSV, and XLSX.")
    audit.log(c.db, c.org.id, c.user.id, "report_download", {"report": rid, "format": format})
    media = {
        "html": "text/html; charset=utf-8",
        "csv": "text/csv; charset=utf-8",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }[format]
    return FileResponse(path, filename=name, media_type=media)


class RecIn(BaseModel):
    title: str
    rationale: str = ""
    benefit: str = ""
    effort: str = "medium"
    risk: str = ""
    kind: str = "hypothesis"


def _rec(r):
    return {
        "id": r.id,
        "source": r.source,
        "source_ref": r.source_ref,
        "title": r.title,
        "rationale": r.rationale,
        "benefit": r.benefit,
        "effort": r.effort,
        "risk": r.risk,
        "kind": r.kind,
        "status": r.status,
        "approval": r.approval,
        "outcome": r.outcome,
        "outcome_rating": r.outcome_rating,
        "implemented_at": _iso(r.implemented_at) if r.implemented_at else None,
        "target_metric": r.target_metric,
        "expected_outcome": r.expected_outcome,
        "metric_before": r.metric_before,
        "metric_after": r.metric_after,
        "metric_change_pct": r.metric_change_pct,
        "outcome_notes": r.outcome_notes,
        "evidence": r.evidence_json,
        "priority": decisions.priority(r),
        "created_at": _iso(r.created_at)
    }


@app.get("/recommendations")
def recs(c: Ctx = Depends(ctx)):
    c.need("view")
    items = [_rec(r) for r in c.db.query(Recommendation).filter_by(org_id=c.org.id).all()]
    items.sort(key=lambda item: (-item["priority"]["score"], -item["id"]))
    return {"items": items, "stats": decisions.stats(c.db, c.org)}


@app.post("/recommendations")
def add_rec(b: RecIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    return _rec(decisions.add(c.db, c.org, b.title, b.rationale, b.benefit, b.effort, b.risk, b.kind if b.kind in ("measured", "estimate", "hypothesis") else "hypothesis"))


class DecideIn(BaseModel):
    decision: str
    approval: Optional[str] = None


class OutcomeIn(BaseModel):
    text: str = ""
    rating: str = "neutral"
    metric_before: Optional[float] = None
    metric_after: Optional[float] = None
    target_metric: Optional[str] = None
    notes: Optional[str] = None


class ImplementIn(BaseModel):
    target_metric: Optional[str] = None
    expected_outcome: Optional[str] = None
    implemented_at: Optional[str] = None


def _get_rec(c, rid):
    r = c.db.get(Recommendation, rid)
    if not r or r.org_id != c.org.id:
        raise HTTPException(404, "Recommendation not found.")
    return r


@app.post("/recommendations/{rid}/request-approval")
def req_approval(rid: int, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    r = _get_rec(c, rid)
    decisions.request_approval(c.db, c.org, c.user, r)
    return _rec(r)


@app.post("/recommendations/{rid}/decide")
def decide(rid: int, b: DecideIn, c: Ctx = Depends(ctx)):
    c.need("decisions:decide")
    r = _get_rec(c, rid)
    try:
        decisions.decide(c.db, c.org, c.user, r, b.decision, b.approval)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _rec(r)


@app.post("/recommendations/{rid}/in-progress")
def mark_rec_in_progress(rid: int, c: Ctx = Depends(ctx)):
    c.need("decisions:decide")
    r = _get_rec(c, rid)
    try:
        decisions.mark_in_progress(c.db, c.org, c.user, r)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _rec(r)


@app.post("/recommendations/{rid}/implement")
def mark_rec_implemented(rid: int, b: ImplementIn, c: Ctx = Depends(ctx)):
    c.need("decisions:decide")
    r = _get_rec(c, rid)
    impl_dt = None
    if b.implemented_at:
        try:
            impl_dt = datetime.fromisoformat(b.implemented_at)
        except Exception:
            pass
    try:
        decisions.mark_implemented(c.db, c.org, c.user, r, implemented_at=impl_dt,
                                  target_metric=b.target_metric or "", expected_outcome=b.expected_outcome or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _rec(r)


@app.post("/recommendations/{rid}/outcome")
def outcome(rid: int, b: OutcomeIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    r = _get_rec(c, rid)
    try:
        decisions.evaluate_outcome(
            c.db, c.org, c.user, r,
            text=b.text,
            rating=b.rating,
            metric_before=b.metric_before,
            metric_after=b.metric_after,
            target_metric=b.target_metric,
            notes=b.notes or ""
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _rec(r)


# ================================================================== Competitor Price Monitoring
class CompetitorIn(BaseModel):
    name: str
    domain: Optional[str] = ""
    description: Optional[str] = ""
    is_active: Optional[bool] = True


class CompetitorPriceIn(BaseModel):
    competitor_id: int
    product_name: str
    price: float
    currency: Optional[str] = "INR"
    sku: Optional[str] = ""
    unit: Optional[str] = "unit"
    source_type: Optional[str] = "manual"
    source_url: Optional[str] = ""
    notes: Optional[str] = ""
    observed_at: Optional[str] = None


@app.get("/competitors")
def get_competitors(active_only: bool = False, c: Ctx = Depends(ctx)):
    c.need("view")
    comps = competitors.list_competitors(c.db, c.org, active_only=active_only)
    return {
        "competitors": [
            {
                "id": comp.id,
                "name": comp.name,
                "domain": comp.domain,
                "description": comp.description,
                "is_active": comp.is_active,
                "created_at": _iso(comp.created_at)
            }
            for comp in comps
        ]
    }


@app.post("/competitors")
def create_competitor(b: CompetitorIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    try:
        comp = competitors.add_competitor(c.db, c.org, c.user, name=b.name, domain=b.domain or "", description=b.description or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {
        "id": comp.id,
        "name": comp.name,
        "domain": comp.domain,
        "description": comp.description,
        "is_active": comp.is_active,
        "created_at": _iso(comp.created_at)
    }


@app.put("/competitors/{cid}")
def update_competitor_endpoint(cid: int, b: CompetitorIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    try:
        comp = competitors.update_competitor(c.db, c.org, c.user, competitor_id=cid, name=b.name, domain=b.domain, description=b.description, is_active=b.is_active)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {
        "id": comp.id,
        "name": comp.name,
        "domain": comp.domain,
        "description": comp.description,
        "is_active": comp.is_active,
        "created_at": _iso(comp.created_at)
    }


@app.delete("/competitors/{cid}")
def delete_competitor_endpoint(cid: int, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    try:
        competitors.delete_competitor(c.db, c.org, c.user, competitor_id=cid)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, "deleted_id": cid}


@app.get("/competitors/prices")
def get_competitor_prices(product: Optional[str] = None, competitor_id: Optional[int] = None, limit: int = 100, c: Ctx = Depends(ctx)):
    c.need("view")
    prices = competitors.get_price_history(c.db, c.org, product_name=product, competitor_id=competitor_id, limit=limit)
    return {"prices": prices, "count": len(prices)}


@app.post("/competitors/prices")
def record_competitor_price(b: CompetitorPriceIn, c: Ctx = Depends(ctx)):
    c.need("decisions:propose")
    obs_dt = None
    if b.observed_at:
        try:
            obs_dt = datetime.fromisoformat(b.observed_at)
        except Exception:
            pass
    try:
        cp = competitors.record_price(
            c.db, c.org, c.user,
            competitor_id=b.competitor_id,
            product_name=b.product_name,
            price=b.price,
            currency=b.currency or "INR",
            sku=b.sku or "",
            unit=b.unit or "unit",
            source_type=b.source_type or "manual",
            source_url=b.source_url or "",
            notes=b.notes or "",
            observed_at=obs_dt
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {
        "id": cp.id,
        "competitor_id": cp.competitor_id,
        "product_name": cp.product_name,
        "sku": cp.sku,
        "price": cp.price,
        "currency": cp.currency,
        "unit": cp.unit,
        "source_type": cp.source_type,
        "source_url": cp.source_url,
        "notes": cp.notes,
        "observed_at": _iso(cp.observed_at),
    }


@app.get("/competitors/compare")
def compare_competitors(c: Ctx = Depends(ctx)):
    c.need("view")
    eng = workspace.get_engine(c.org)
    return competitors.compare_prices(c.db, c.org, eng=eng)


@app.get("/competitors/trends")
def competitor_trends(c: Ctx = Depends(ctx)):
    c.need("view")
    return {"changes": competitors.find_price_changes(c.db, c.org)}


@app.get("/monitoring/scheduler/status")
def scheduler_status(c: Ctx = Depends(ctx)):
    c.need("view")
    global _scheduler
    running = bool(_scheduler and _scheduler.running)
    next_run = None
    if running:
        job = _scheduler.get_job("monitoring_tick")
        if job and job.next_run_time:
            next_run = job.next_run_time.isoformat()
    from .db import SchedulerRun
    last_cron = c.db.query(SchedulerRun).order_by(SchedulerRun.id.desc()).first()
    is_vercel = bool(os.getenv("VERCEL"))
    return {
        "running": running,
        "mode": "vercel_cron" if is_vercel else "local_apscheduler",
        "schedule": "0 8 * * *" if is_vercel else None,
        "frequency_note": "Daily at 08:00 UTC via Vercel Cron (Hobby plan limit; hourly scheduling is not available on Hobby)." if is_vercel else f"Local interval: every {config.MONITOR_INTERVAL_MINUTES} minutes when RUN_SCHEDULER=1.",
        "interval_minutes": config.MONITOR_INTERVAL_MINUTES,
        "next_run": next_run,
        "configured": bool(config.CRON_SECRET) if is_vercel else config.RUN_SCHEDULER,
        "last_cron_run": {
            "run_key": last_cron.run_key,
            "status": last_cron.status,
            "orgs_checked": last_cron.orgs_checked,
            "rules_run": last_cron.rules_run,
            "new_alerts": last_cron.new_alerts,
            "started_at": last_cron.started_at.isoformat() if last_cron.started_at else None,
            "finished_at": last_cron.finished_at.isoformat() if last_cron.finished_at else None,
        } if last_cron else None,
    }


@app.api_route("/api/cron/monitoring", methods=["GET", "POST"])
def cron_monitoring(request: Request, force: int = 0):
    """Serverless-compatible scheduled monitoring endpoint secured by CRON_SECRET with idempotency & concurrency locking."""
    import hmac as _hmac
    import uuid as _uuid
    from datetime import timedelta
    from .db import SchedulerRun, session

    secret = config.CRON_SECRET
    if not secret:
        raise HTTPException(503, "CRON_SECRET is not configured on the server.")
    auth_hdr = request.headers.get("authorization", "")
    expected = f"Bearer {secret}"
    if not _hmac.compare_digest(auth_hdr, expected):
        raise HTTPException(401, "Unauthorized cron invocation.")

    now_dt = datetime.now(timezone.utc)
    run_key = f"cron:force:{_uuid.uuid4().hex[:10]}" if force else f"cron:{now_dt.strftime('%Y-%m-%d')}"
    s = session()
    try:
        existing = s.query(SchedulerRun).filter_by(run_key=run_key).first()
        if existing:
            if existing.status == "completed":
                return {"status": "skipped_idempotent", "run_key": run_key, "rules_run": existing.rules_run, "new_alerts": existing.new_alerts}
            if existing.status == "running" and existing.started_at and (now_dt - existing.started_at) < timedelta(minutes=5):
                return {"status": "skipped_concurrent", "run_key": run_key}

        run_row = SchedulerRun(run_key=run_key, trigger="vercel_cron", status="running", started_at=now_dt)
        s.add(run_row)
        try:
            s.commit()
        except Exception:
            s.rollback()
            return {"status": "skipped_concurrent", "run_key": run_key}

        orgs_checked, total_rules, total_alerts = 0, 0, 0
        errors = []
        orgs = s.query(Organization).all()
        for org in orgs:
            if not workspace.has_data(org):
                continue
            try:
                storage.ensure_analytics_db(org.id, org.storage_key)
                eng = workspace.get_engine(org, llm_client())
                if eng:
                    res = monitoring.run_due(s, org, eng)
                    orgs_checked += 1
                    total_rules += int(res.get("rules_run", 0))
                    total_alerts += int(res.get("new_alerts", 0))
            except Exception as exc:
                errors.append({"org_id": org.id, "error": str(exc)[:180]})

        run_row.status = "completed" if not errors else "completed_with_errors"
        run_row.orgs_checked = orgs_checked
        run_row.rules_run = total_rules
        run_row.new_alerts = total_alerts
        run_row.detail_json = {"errors": errors}
        run_row.finished_at = datetime.now(timezone.utc)
        s.commit()
        return {
            "status": run_row.status,
            "run_key": run_key,
            "orgs_checked": orgs_checked,
            "rules_run": total_rules,
            "new_alerts": total_alerts,
            "errors": errors,
        }
    finally:
        s.close()


@app.get("/catalog/registry")
def catalog_registry(c: Ctx = Depends(ctx)):
    c.need("view")
    from .engine.registry import list_registry_metrics
    return {"metrics": list_registry_metrics()}


# ================================================================== audit, quality, settings, health
@app.get("/audit-events")
def audit_events(limit: int = 100, c: Ctx = Depends(ctx)):
    c.need("audit:read")
    from .db import AuditEvent
    rows = c.db.query(AuditEvent).filter_by(org_id=c.org.id).order_by(AuditEvent.id.desc()).limit(min(limit, 500)).all()
    return {"chain": audit.verify(c.db, c.org.id), "events": [{"id": e.id, "ts": _iso(e.ts), "user_id": e.user_id, "event": e.event, "payload": e.payload_json} for e in rows]}


@app.get("/quality")
def quality(c: Ctx = Depends(ctx)):
    c.need("view")
    out = []
    for d in c.db.query(Dataset).filter_by(org_id=c.org.id, status="active").all():
        out.append({"dataset": d.name, "version": d.version, "rows": d.row_count, "issues": d.quality_json, "lineage": d.lineage_json})
    trust = {}
    if workspace.has_data(c.org):
        eng = engine_for(c)
        trust = {"tables": eng.catalog.trust, "snapshot_id": eng.catalog.snapshot_id}
    return {"datasets": out, **trust}


@app.get("/settings/providers")
def providers(c: Ctx = Depends(ctx)):
    c.need("view")
    return {"language_model": {"configured": bool(get_llm()), "provider": config.LLM_PROVIDER if get_llm() else None}, "web_research": {"configured": bool(config.TAVILY_API_KEY)},
            "email_alerts": {"configured": bool(config.SMTP_URL)}, "database": "postgresql" if not config.DATABASE_URL.startswith("sqlite") else "sqlite",
            "note": "Keys are read from server environment variables and are never shown or sent to the browser."}


@app.post("/settings/providers/test")
def test_providers(c: Ctx = Depends(ctx)):
    """One tiny call to each connected service, so you can see whether the keys work. Keys are never returned."""
    c.need("policy:edit")
    out = {}
    llm = get_llm()
    if not llm:
        out["language_model"] = {"ok": False, "error": "Not configured. Set LLM_PROVIDER and the matching API key in .env, then restart."}
    else:
        try:
            llm.generate("Reply with the single word OK.", "ping", 20)
            out["language_model"] = {"ok": True, "provider": llm.provider, "model": llm.model}
        except Exception as e:
            out["language_model"] = {"ok": False, "provider": llm.provider, "model": llm.model, "error": str(e)[:200]}
    try:
        R.search("connection test", 1)
        out["web_research"] = {"ok": True}
    except Exception as e:
        out["web_research"] = {"ok": False, "error": str(e)[:200]}
    audit.log(c.db, c.org.id, c.user.id, "provider_test", {k: v["ok"] for k, v in out.items()})
    return out


BUILD_VERSION = "2026.11.28-final"

@app.get("/health")
def health():
    return {"ok": True, "version": BUILD_VERSION, "region": os.getenv("VERCEL_REGION", "local")}


if FRONTEND.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")
