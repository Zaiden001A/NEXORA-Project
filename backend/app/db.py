"""Platform database (users, workspaces, saved work). SQLite by default; set DATABASE_URL for PostgreSQL (Neon, Supabase).
Company DATA lives in a separate file per organization (see storage.py), which is what keeps tenants apart."""
import json
import ssl
import socket
from datetime import datetime, timezone

import requests

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint, create_engine, event, inspect as sa_inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import DATABASE_URL

now = lambda: datetime.now(timezone.utc)


def _database_connection_options(database_url):
    url = make_url(database_url)
    connect_args = {}

    if url.get_backend_name() == "sqlite":
        connect_args["check_same_thread"] = False
    elif url.get_backend_name() == "postgresql":
        if url.drivername == "postgresql":
            url = url.set(drivername="postgresql+pg8000")
        if url.drivername == "postgresql+pg8000":
            query = dict(url.query)
            original_host = url.host
            try:
                socket.getaddrinfo(original_host, 5432)
            except socket.gaierror:
                try:
                    response = requests.get(
                        "https://cloudflare-dns.com/dns-query",
                        params={"name": original_host, "type": "A"},
                        headers={"Accept": "application/dns-json"},
                        timeout=5,
                    )
                    response.raise_for_status()
                    answers = response.json().get("Answer", [])
                    fallback_ip = next((a["data"] for a in answers if a.get("type") == 1), None)
                    if fallback_ip:
                        url = url.set(host=fallback_ip)
                        endpoint = original_host.split(".", 1)[0]
                        connect_args["startup_params"] = {"options": f"endpoint={endpoint}"}
                        ctx = ssl.create_default_context()
                        ctx.check_hostname = False
                        connect_args["ssl_context"] = ctx
                except (requests.RequestException, json.JSONDecodeError, KeyError, OSError):
                    pass
            sslmode = query.pop("sslmode", None)
            if sslmode:
                sslmode = str(sslmode).lower()
                if sslmode in ("require", "verify-ca", "verify-full"):
                    connect_args.setdefault("ssl_context", ssl.create_default_context())
                elif sslmode == "disable":
                    connect_args["ssl_context"] = False
                else:
                    raise ValueError("Unsupported PostgreSQL sslmode for pg8000.")
            channel_binding = query.pop("channel_binding", None)
            if channel_binding:
                if str(channel_binding).lower() != "require":
                    raise ValueError("pg8000 supports only channel_binding=require.")
                if sslmode == "disable":
                    raise ValueError("channel_binding=require cannot be used with sslmode=disable.")
                connect_args.setdefault("ssl_context", ssl.create_default_context())
            url = url.set(query=query)

    return url, connect_args


def create_database_engine(database_url, **engine_options):
    url, connect_args = _database_connection_options(database_url)
    if url.get_backend_name() == "postgresql":
        engine_options.setdefault("pool_size", 5)
        engine_options.setdefault("max_overflow", 5)
        engine_options.setdefault("pool_recycle", 180)
        engine_options.setdefault("pool_timeout", 15)
    return create_engine(url, future=True, connect_args=connect_args, **engine_options)


engine = create_database_engine(DATABASE_URL, pool_pre_ping=True)
if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _fk(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(300))
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    industry: Mapped[str] = mapped_column(String(100), default="")
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    currency_symbol: Mapped[str] = mapped_column(String(4), default="\u20b9")
    number_style: Mapped[str] = mapped_column(String(10), default="indian")
    timezone: Mapped[str] = mapped_column(String(60), default="Asia/Kolkata")
    fiscal_year_start: Mapped[int] = mapped_column(Integer, default=4)
    onboarded: Mapped[bool] = mapped_column(Boolean, default=False)
    semantic_json: Mapped[dict] = mapped_column(JSON, default=dict)
    meta_json: Mapped[dict] = mapped_column(JSON, default=dict)
    settings_json: Mapped[dict] = mapped_column(JSON, default=dict)
    storage_key: Mapped[str] = mapped_column(String(80), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Membership(Base):
    __tablename__ = "memberships"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="viewer")           # owner | admin | analyst | viewer
    status: Mapped[str] = mapped_column(String(20), default="active")
    row_scope_column: Mapped[str] = mapped_column(String(100), default="")
    row_scope_value: Mapped[str] = mapped_column(String(200), default="")
    prefs_json: Mapped[dict] = mapped_column(JSON, default=dict)
    user = relationship("User")


class Upload(Base):
    __tablename__ = "uploads"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(String(300))
    stored_path: Mapped[str] = mapped_column(String(500))
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(20), default="inspected")
    inspection_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Dataset(Base):
    __tablename__ = "datasets"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    upload_id: Mapped[int] = mapped_column(ForeignKey("uploads.id"))
    name: Mapped[str] = mapped_column(String(200))
    sheet: Mapped[str] = mapped_column(String(200), default="")
    region_json: Mapped[dict] = mapped_column(JSON, default=dict)
    header_index: Mapped[int] = mapped_column(Integer, default=0)
    crosstab_json: Mapped[dict] = mapped_column(JSON, default=dict)
    category: Mapped[str] = mapped_column(String(40), default="generic")
    status: Mapped[str] = mapped_column(String(20), default="draft")          # draft | active | archived
    version: Mapped[int] = mapped_column(Integer, default=0)
    table_name: Mapped[str] = mapped_column(String(200), default="")
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    use_as: Mapped[str] = mapped_column(String(20), default="analysis")       # analysis | lookup
    mapping_json: Mapped[dict] = mapped_column(JSON, default=dict)
    profile_json: Mapped[dict] = mapped_column(JSON, default=dict)
    quality_json: Mapped[list] = mapped_column(JSON, default=list)
    suggestions_json: Mapped[dict] = mapped_column(JSON, default=dict)
    lineage_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)


class Relationship(Base):
    __tablename__ = "relationships"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    child_name: Mapped[str] = mapped_column(String(200))
    child_column: Mapped[str] = mapped_column(String(200))
    parent_name: Mapped[str] = mapped_column(String(200))
    parent_column: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="proposed")       # proposed | approved | rejected
    coverage: Mapped[float] = mapped_column(Float, default=0)
    orphans: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")


class MetricDefinition(Base):
    __tablename__ = "metric_definitions"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str] = mapped_column(String(100))
    definition_json: Mapped[dict] = mapped_column(JSON, default=dict)
    approved_by: Mapped[int] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class MonitoringRule(Base):
    __tablename__ = "monitoring_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(200))
    filters_json: Mapped[list] = mapped_column(JSON, default=list)
    period_kind: Mapped[str] = mapped_column(String(20), default="month")      # month | quarter
    comparison: Mapped[str] = mapped_column(String(20), default="baseline")    # baseline | prior | target
    threshold_pct: Mapped[float] = mapped_column(Float, default=10.0)
    direction: Mapped[str] = mapped_column(String(10), default="drop")         # drop | rise | either
    target_value: Mapped[float] = mapped_column(Float, nullable=True)
    severity: Mapped[str] = mapped_column(String(10), default="medium")
    cadence: Mapped[str] = mapped_column(String(20), default="daily")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class MonitoringRun(Base):
    __tablename__ = "monitoring_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    rule_id: Mapped[int] = mapped_column(ForeignKey("monitoring_rules.id"), index=True)
    ran_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    status: Mapped[str] = mapped_column(String(20), default="ok")
    rule_version: Mapped[int] = mapped_column(Integer, default=1)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    data_through: Mapped[str] = mapped_column(String(20), default="")


class Anomaly(Base):
    __tablename__ = "anomalies"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    rule_id: Mapped[int] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(30), default="kpi")               # kpi | statistical | quality | inventory
    metric: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(300), default="")
    dedup_key: Mapped[str] = mapped_column(String(300), index=True)
    severity: Mapped[str] = mapped_column(String(10), default="medium")
    magnitude: Mapped[float] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    why: Mapped[str] = mapped_column(Text, default="")
    detail_json: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="open")            # open | acknowledged | snoozed | resolved
    snoozed_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    investigation_id: Mapped[int] = mapped_column(Integer, nullable=True)


class Investigation(Base):
    __tablename__ = "investigations"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=True)
    trigger: Mapped[str] = mapped_column(String(20), default="question")       # question | anomaly
    objective: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="running")
    plan_json: Mapped[list] = mapped_column(JSON, default=list)
    steps_json: Mapped[list] = mapped_column(JSON, default=list)
    conclusion_json: Mapped[dict] = mapped_column(JSON, default=dict)
    answer_id: Mapped[str] = mapped_column(String(40), default="")
    anomaly_id: Mapped[int] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(300), default="New conversation")
    context_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(30), default="summary")
    storage_path: Mapped[str] = mapped_column(String(500), default="")
    params_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Recommendation(Base):
    __tablename__ = "recommendations"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    source: Mapped[str] = mapped_column(String(40), default="")
    source_ref: Mapped[str] = mapped_column(String(60), default="")
    title: Mapped[str] = mapped_column(String(300))
    rationale: Mapped[str] = mapped_column(Text, default="")
    benefit: Mapped[str] = mapped_column(Text, default="")
    effort: Mapped[str] = mapped_column(String(20), default="medium")
    risk: Mapped[str] = mapped_column(Text, default="")
    evidence_json: Mapped[list] = mapped_column(JSON, default=list)
    kind: Mapped[str] = mapped_column(String(20), default="hypothesis")        # measured | estimate | hypothesis
    status: Mapped[str] = mapped_column(String(20), default="proposed")        # proposed | accepted | rejected | deferred
    approval: Mapped[str] = mapped_column(String(20), default="none")          # none | requested | approved | denied
    decided_by: Mapped[int] = mapped_column(Integer, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(Text, default="")
    outcome_rating: Mapped[str] = mapped_column(String(20), default="")
    implemented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    target_metric: Mapped[str] = mapped_column(String(100), default="")
    expected_outcome: Mapped[str] = mapped_column(Text, default="")
    metric_before: Mapped[float] = mapped_column(Float, nullable=True)
    metric_after: Mapped[float] = mapped_column(Float, nullable=True)
    metric_change_pct: Mapped[float] = mapped_column(Float, nullable=True)
    outcome_notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Competitor(Base):
    __tablename__ = "competitors"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CompetitorPrice(Base):
    __tablename__ = "competitor_prices"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    competitor_id: Mapped[int] = mapped_column(ForeignKey("competitors.id"), index=True)
    product_name: Mapped[str] = mapped_column(String(255), index=True)
    sku: Mapped[str] = mapped_column(String(100), default="")
    price: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(10), default="INR")
    unit: Mapped[str] = mapped_column(String(50), default="unit")
    source_type: Mapped[str] = mapped_column(String(50), default="manual")  # manual | external_search | feed
    source_url: Mapped[str] = mapped_column(String(500), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=True)
    event: Mapped[str] = mapped_column(String(80))
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64), default="")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Proof(Base):
    __tablename__ = "proofs"
    answer_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    org_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=True)
    body_json: Mapped[dict] = mapped_column(JSON, default=dict)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class TenantArtifact(Base):
    """Persistent, versioned tenant binary artifacts (analytics.db and uploaded files) stored in Neon PostgreSQL."""
    __tablename__ = "tenant_artifacts"
    __table_args__ = (UniqueConstraint("org_id", "artifact_key", name="uq_tenant_artifact"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    artifact_key: Mapped[str] = mapped_column(String(240))
    version: Mapped[int] = mapped_column(Integer, default=1)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    compressed: Mapped[bool] = mapped_column(Boolean, default=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SchedulerRun(Base):
    """Persistent execution log and idempotency/concurrency lock for serverless cron and manual monitoring runs."""
    __tablename__ = "scheduler_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_key: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    trigger: Mapped[str] = mapped_column(String(32), default="vercel_cron")
    status: Mapped[str] = mapped_column(String(24), default="running")  # running | completed | failed
    orgs_checked: Mapped[int] = mapped_column(Integer, default=0)
    rules_run: Mapped[int] = mapped_column(Integer, default=0)
    new_alerts: Mapped[int] = mapped_column(Integer, default=0)
    detail_json: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)


def ensure_storage_key_column(bind):
    inspector = sa_inspect(bind)
    tables = inspector.get_table_names()
    with bind.begin() as connection:
        if "organizations" in tables:
            columns = {column["name"] for column in inspector.get_columns("organizations")}
            unique_constraints = inspector.get_unique_constraints("organizations")
            unique_indexes = inspector.get_indexes("organizations")
            has_unique_key = any(set(item.get("column_names") or []) == {"storage_key"} for item in unique_constraints)
            has_unique_key = has_unique_key or any(
                item.get("unique") and set(item.get("column_names") or []) == {"storage_key"} for item in unique_indexes
            )
            if "storage_key" not in columns:
                connection.execute(text("ALTER TABLE organizations ADD COLUMN storage_key VARCHAR(80)"))
            if not has_unique_key:
                connection.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_organizations_storage_key ON organizations (storage_key)"
                ))

        if "recommendations" in tables:
            rec_cols = {c["name"] for c in inspector.get_columns("recommendations")}
            cols_to_add = [
                ("implemented_at", "TIMESTAMP WITH TIME ZONE"),
                ("target_metric", "VARCHAR(100) DEFAULT ''"),
                ("expected_outcome", "TEXT DEFAULT ''"),
                ("metric_before", "FLOAT"),
                ("metric_after", "FLOAT"),
                ("metric_change_pct", "FLOAT"),
                ("outcome_notes", "TEXT DEFAULT ''"),
            ]
            for col_name, col_type in cols_to_add:
                if col_name not in rec_cols:
                    try:
                        connection.execute(text(f"ALTER TABLE recommendations ADD COLUMN {col_name} {col_type}"))
                    except Exception as e:
                        print(f"Column {col_name} migration note:", e)


_db_initialized = False


def init_db():
    global _db_initialized
    if _db_initialized and engine.dialect.name == "postgresql":
        return
    if engine.dialect.name == "postgresql":
        try:
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name IN ('organizations', 'recommendations', 'tenant_artifacts', 'scheduler_runs')"
                )).fetchall()
            cols_by_tbl = {}
            for tbl, col_name in rows:
                cols_by_tbl.setdefault(tbl, set()).add(col_name)
            if (
                "storage_key" in cols_by_tbl.get("organizations", set())
                and "outcome_notes" in cols_by_tbl.get("recommendations", set())
                and "tenant_artifacts" in cols_by_tbl
                and "scheduler_runs" in cols_by_tbl
            ):
                _db_initialized = True
                return
        except Exception:
            pass
    Base.metadata.create_all(engine)
    ensure_storage_key_column(engine)
    if engine.dialect.name == "postgresql":
        _db_initialized = True


def session():
    return SessionLocal()
