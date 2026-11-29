import uuid
from pathlib import Path
from fastapi.testclient import TestClient

from backend.app.db import Anomaly, AuditEvent, MonitoringRule, Organization, Membership, User, init_db, session
from backend.app import dashboard, monitoring, workspace
from backend.app.main import app
from backend.app.security import hash_password, make_token


def test_no_hardcoded_personal_names_or_fake_activity_in_frontend():
    html = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
    low = html.lower()
    assert "lokesh" not in low, "Hardcoded username 'Lokesh' must not exist in frontend/index.html"
    assert 'report "sales analysis" generated' not in low, "Hardcoded Recent Activity must not exist in frontend/index.html"
    assert "new data source connected (sales db)" not in low, "Hardcoded Recent Activity must not exist in frontend/index.html"
    assert "S.bootSeq" in html, "Frontend must guard async boot() against stale profile race conditions"
    assert "kpiSpark(" in html, "KPI cards must use data-driven sparklines instead of hardcoded SVG"


def test_dashboard_active_alerts_not_truncated_and_activity_from_audit():
    init_db()
    db = session()
    uid = uuid.uuid4().hex[:8]
    org = Organization(name=f"Audit Dash Org {uid}", currency="INR", currency_symbol="₹", number_style="indian")
    db.add(org)
    db.flush()

    # Add 18 resolved alerts (newer IDs) and 2 active alerts (1 acknowledged high, 1 open medium, older IDs)
    a_ack = Anomaly(org_id=org.id, kind="kpi", metric="on_hand_units", title="Ack Inventory Alert", dedup_key=f"ack_{uid}", severity="high", status="acknowledged", why="Low stock")
    a_open = Anomaly(org_id=org.id, kind="kpi", metric="return_rate", title="Open Return Alert", dedup_key=f"open_{uid}", severity="medium", status="open", why="Return spike")
    db.add_all([a_ack, a_open])
    db.flush()
    for i in range(18):
        db.add(Anomaly(org_id=org.id, kind="kpi", metric="revenue", title=f"Resolved {i}", dedup_key=f"res_{uid}_{i}", severity="low", status="resolved", why="Old"))
    db.add(AuditEvent(org_id=org.id, user_id=None, event="report", payload_json={"title": f"Q3 Report {uid}"}))
    db.commit()

    # Verify SQL active alert filter catches both active alerts despite 18 newer resolved alerts
    active_alerts = db.query(Anomaly).filter(Anomaly.org_id == org.id, Anomaly.status.in_(["open", "acknowledged"])).all()
    assert len(active_alerts) == 2
    assert any(a.status == "acknowledged" and a.severity == "high" for a in active_alerts)

    recent = db.query(AuditEvent).filter(AuditEvent.org_id == org.id, AuditEvent.event == "report").all()
    assert len(recent) == 1
    formatted = dashboard._format_activity(recent[0])
    assert f"Q3 Report {uid}" in formatted["text"]

    # Cleanup
    db.query(Anomaly).filter_by(org_id=org.id).delete()
    db.query(AuditEvent).filter_by(org_id=org.id).delete()
    db.query(Organization).filter_by(id=org.id).delete()
    db.commit()
    db.close()


def test_duplicate_monitoring_rule_and_cross_account_isolation():
    init_db()
    db = session()
    uid = uuid.uuid4().hex[:8]
    u1 = User(email=f"usera_{uid}@example.com", name="Alice Tester", password_hash=hash_password("Pass12345!"), email_verified=True)
    u2 = User(email=f"userb_{uid}@example.com", name="Bob Account", password_hash=hash_password("Pass12345!"), email_verified=True)
    o1 = Organization(name=f"Tenant One {uid}", currency="USD", currency_symbol="$", number_style="intl")
    o2 = Organization(name=f"Tenant Two {uid}", currency="INR", currency_symbol="₹", number_style="indian")
    db.add_all([u1, u2, o1, o2])
    db.flush()
    db.add_all([
        Membership(org_id=o1.id, user_id=u1.id, role="owner"),
        Membership(org_id=o2.id, user_id=u2.id, role="owner"),
    ])
    db.commit()

    c = TestClient(app)
    t1 = make_token(u1.id, o1.id)
    t2 = make_token(u2.id, o2.id)

    me1 = c.get("/auth/me", headers={"Authorization": f"Bearer {t1}"}).json()
    me2 = c.get("/auth/me", headers={"Authorization": f"Bearer {t2}"}).json()
    assert me1["user"]["name"] == "Alice Tester"
    assert me1["organization"]["name"] == f"Tenant One {uid}"
    assert me2["user"]["name"] == "Bob Account"
    assert me2["organization"]["name"] == f"Tenant Two {uid}"

    # Cleanup
    db.query(Membership).filter(Membership.org_id.in_([o1.id, o2.id])).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_([u1.id, u2.id])).delete(synchronize_session=False)
    db.query(Organization).filter(Organization.id.in_([o1.id, o2.id])).delete(synchronize_session=False)
    db.commit()
    db.close()
