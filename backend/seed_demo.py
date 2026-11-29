"""Creates a ready-to-use demo account with synthetic data:  python run.py --demo   (email demo@example.com, password demo12345)"""
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
EMAIL, PASSWORD = "demo@example.com", "demo12345"

PLAN = [("orders.csv", {"amount_meaning": "revenue", "currency": "INR", "excluded_statuses": ["cancelled", "returned"]}), ("order_items.csv", {}), ("products.csv", {}),
        ("customers.csv", {}), ("inventory.csv", {}), ("expenses.csv", {"amount_meaning": "expense", "currency": "INR", "excluded_statuses": []}), ("marketing_campaigns.csv", {})]


def seed():
    sys.path.insert(0, str(ROOT))
    if not (SAMPLES / "orders.csv").exists():
        subprocess.run([sys.executable, str(SAMPLES / "make_samples.py")], check=True)
    from backend.app import audit, monitoring, workspace
    from backend.app.db import MonitoringRule, Membership, Organization, Relationship, User, init_db, session
    from backend.app.ingest import pipeline as P
    from backend.app.security import hash_password
    init_db()
    db = session()
    if db.query(User).filter_by(email=EMAIL).first():
        print(f"Demo account already exists ({EMAIL} / {PASSWORD}).")
        return
    u = User(email=EMAIL, name="Demo Owner", password_hash=hash_password(PASSWORD), email_verified=True)
    db.add(u); db.commit()
    org = Organization(name="Demo Company (synthetic data)", industry="Retail", onboarded=True, storage_key=f"tenant-{uuid.uuid4().hex}")
    db.add(org); db.commit()
    db.add(Membership(user_id=u.id, org_id=org.id, role="owner")); db.commit()
    for fn, settings in PLAN:
        up, drafts = P.inspect_upload(db, org, u, fn, (SAMPLES / fn).read_bytes())
        for d in drafts:
            cols = [{"name": c["name"], "role": c["role"], "include": True} for c in d.suggestions_json["columns"]]
            P.activate_dataset(db, org, u, d.id, {"name": d.name, "columns": cols, "settings": settings})
    for r in P.propose_relationships(db, org):
        P.approve_relationship(db, org, r)
    P.rebuild_workspace(db, org, u)
    workspace.invalidate(org.id)
    db.refresh(org)
    eng = workspace.get_engine(org)
    workspace.set_org_format(org)
    db.add(MonitoringRule(org_id=org.id, name="Revenue below its recent average", metric="revenue", threshold_pct=10, direction="drop", comparison="baseline", severity="medium"))
    db.add(MonitoringRule(org_id=org.id, name="Expenses above their recent average", metric="total_expenses", threshold_pct=15, direction="rise", comparison="baseline", severity="medium"))
    db.commit()
    res = monitoring.run_all(db, org, eng, force=True)
    print(f"Demo workspace ready: {len(org.semantic_json['metrics'])} measures, {res['new_alerts']} alert(s). Sign in with {EMAIL} / {PASSWORD}")
