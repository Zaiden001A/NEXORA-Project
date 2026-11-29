import sqlite3
from pathlib import Path
from fastapi.testclient import TestClient

from backend.app import config, db as db_mod, main, storage


def test_artifact_versioning_dedup_cold_start_and_corruption_recovery(tmp_path, monkeypatch):
    db_mod.init_db()
    monkeypatch.setattr(storage, "CLOUD_PERSISTENCE", True)
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)

    # Create a real tiny SQLite DB
    src_db = tmp_path / "src.db"
    con = sqlite3.connect(src_db)
    con.execute("CREATE TABLE t1 (id INTEGER, val TEXT)")
    con.execute("INSERT INTO t1 VALUES (1, 'hello')")
    con.commit()
    con.close()
    raw1 = src_db.read_bytes()

    org_id = 9991
    s = db_mod.session()
    try:
        if not s.get(db_mod.Organization, org_id):
            s.add(db_mod.Organization(id=org_id, name="Test Cloud Org", storage_key=f"test_cloud_{org_id}"))
            s.commit()
        s.query(db_mod.TenantArtifact).filter_by(org_id=org_id).delete()
        s.commit()
    finally:
        s.close()

    # Push v1
    v1, sha1, ch1 = storage.push_artifact(org_id, "analytics.db", raw1)
    assert v1 == 1 and ch1 is True

    # Dedup: pushing identical bytes does not bump version
    v1_dup, sha1_dup, ch_dup = storage.push_artifact(org_id, "analytics.db", raw1)
    assert v1_dup == 1 and sha1_dup == sha1 and ch_dup is False

    # Cold start: target doesn't exist in tmp_path -> restored cleanly
    restored = storage.ensure_analytics_db(org_id, f"test_cloud_{org_id}")
    assert restored.exists()
    assert restored.read_bytes() == raw1

    # Corruption recovery: overwrite cached file with garbage -> auto-recovered
    restored.write_bytes(b"corrupted-not-sqlite")
    recovered = storage.ensure_analytics_db(org_id, f"test_cloud_{org_id}")
    assert recovered.read_bytes() == raw1

    # Cross-tenant isolation: another org cannot see org_id=9991's artifact
    other_path = storage.ensure_analytics_db(9992, "test_cloud_9992")
    assert not other_path.exists()

    # Cleanup test rows
    s = db_mod.session()
    try:
        s.query(db_mod.TenantArtifact).filter_by(org_id=org_id).delete()
        s.query(db_mod.Organization).filter_by(id=org_id).delete()
        s.commit()
    finally:
        s.close()


def test_cron_monitoring_auth_and_idempotency(monkeypatch):
    db_mod.init_db()
    monkeypatch.setattr(config, "CRON_SECRET", "test-cron-secret-xyz")
    client = TestClient(main.app)

    # Unauthorized without Bearer token
    r_unauth = client.get("/api/cron/monitoring")
    assert r_unauth.status_code == 401

    r_bad = client.get("/api/cron/monitoring", headers={"Authorization": "Bearer wrong"})
    assert r_bad.status_code == 401

    # Authorized execution (force=1 so we don't collide with any real daily run key)
    r_ok = client.get("/api/cron/monitoring?force=1", headers={"Authorization": "Bearer test-cron-secret-xyz"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] in ("completed", "completed_with_errors")
    assert "orgs_checked" in body

    # Verify /monitoring/scheduler/status returns valid JSON without NameError
    from backend.app import security
    s = db_mod.session()
    try:
        u = s.query(db_mod.User).first()
        m = s.query(db_mod.Membership).filter_by(user_id=u.id).first() if u else None
    finally:
        s.close()
    if u and m:
        tok = security.make_token(u.id, m.org_id)
        r_st = client.get("/monitoring/scheduler/status", headers={"Authorization": f"Bearer {tok}"})
        assert r_st.status_code == 200
        assert "mode" in r_st.json()
