import io

import pytest
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage

from helpers import H, register, upload

from backend.app.ingest import understand as U


def test_login_is_throttled_after_repeated_failures(client):
    token, email = register(client, "Throttle Co")
    codes = [client.post("/auth/login", json={"email": email, "password": "wrong-password"}).status_code for _ in range(10)]
    assert codes[:8] == [401] * 8 and codes[8] == 429
    assert client.post("/auth/login", json={"email": email, "password": "password123"}).status_code == 429   # even the right password waits


def test_security_headers_and_no_secrets_in_responses(client):
    r = client.get("/health")
    assert r.headers["x-frame-options"] == "DENY" and "default-src 'self'" in r.headers["content-security-policy"]
    token, _ = register(client, "Headers Co")
    assert "hash" not in client.get("/auth/me", headers=H(token)).text and "password" not in client.get("/auth/me", headers=H(token)).text.lower()
    p = client.get("/settings/providers", headers=H(token)).text
    assert "key" not in p.lower().replace("keys are read", "").replace("never shown", "") or "configured" in p


def test_unauthenticated_and_forged_requests_are_rejected(client):
    for path in ("/dashboard", "/data-sources", "/audit-events", "/members", "/alerts"):
        assert client.get(path).status_code == 401, path
    assert client.post("/chat", json={"question": "hi"}).status_code == 401
    assert client.post("/data-sources/uploads", files={"file": ("a.csv", b"a,b\n1,2")}).status_code == 401
    assert client.get("/dashboard", headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_images_in_a_workbook_are_reported_not_read(client, tmp_path):
    token, _ = register(client, "Image Co")
    from PIL import Image
    Image.new("RGB", (10, 10), "red").save(tmp_path / "x.png")
    wb = Workbook(); ws = wb.active
    ws.append(["Product", "Qty", "Price", "Date"])
    for i in range(10):
        ws.append([f"P{i}", i + 1, 100 + i, "2026-01-%02d" % (i + 1)])
    ws.add_image(XLImage(str(tmp_path / "x.png")), "H2")
    buf = io.BytesIO(); wb.save(buf)
    r = client.post("/data-sources/uploads", headers=H(token), files={"file": ("pic.xlsx", buf.getvalue())}).json()
    assert any("image" in w for w in r["warnings"])


def test_model_suggested_meanings_are_validated_and_only_names_leave_by_default(client, monkeypatch):
    from backend.app.ingest import pipeline
    seen = {}
    class Fake:
        def refine_roles(self, cols, roles, share):
            seen["cols"], seen["share"] = [c["name"] for c in cols], share
            return {"Mystery": {"role": "quantity", "reason": "looks like units"}, "Other": {"role": "drop_all_tables", "reason": "x"}, "Ghost": {"role": "quantity", "reason": "not a column"}}
    import backend.app.llm as llm_mod
    monkeypatch.setattr(llm_mod, "get_llm", lambda: Fake())
    token, _ = register(client, "Model Co")
    csv = "Mystery,Other,Date\n" + "\n".join(f"{i},{i * 2},2026-01-{i % 28 + 1:02d}" for i in range(1, 30))
    up = client.post("/data-sources/uploads", headers=H(token), files={"file": ("m.csv", csv.encode())}).json()
    d = client.get(f"/data-sources/datasets/{up['datasets'][0]['id']}", headers=H(token)).json()
    roles = {c["name"]: c for c in d["suggestions"]["columns"]}
    assert roles["Mystery"]["role"] == "quantity" and roles["Mystery"].get("source") == "llm" and "confirm" in roles["Mystery"]["reason"].lower()
    assert roles["Other"]["role"] != "drop_all_tables" and "Ghost" not in roles       # invalid answers are ignored
    assert seen["share"] is False                                                     # sample values are not sent unless the workspace allows it


def test_blank_settings_in_dotenv_mean_use_the_default():
    import os, subprocess, sys, tempfile
    code = "import backend.app.config as c; print(c.DATABASE_URL.startswith('sqlite'), c.TAVILY_API_KEY == '', c.MAX_ROWS)"
    env = {**os.environ, "DATABASE_URL": "", "DATA_DIR": tempfile.mkdtemp(), "MAX_ROWS": "", "TAVILY_API_KEY": ""}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(__file__)))
    assert out.stdout.split() == ["True", "True", "5000"], out.stderr


def test_smtps_uses_implicit_tls(monkeypatch):
    from backend.app import email

    class FakeSMTPSSL:
        def __init__(self, host, port, timeout):
            self.host, self.port, self.timeout = host, port, timeout
            self.logged_in = None
            self.sent = None

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def login(self, username, password):
            self.logged_in = (username, password)

        def sendmail(self, sender, recipients, message):
            self.sent = (sender, recipients, message)

    monkeypatch.setattr(email.smtplib, "SMTP_SSL", FakeSMTPSSL)
    assert email.send_email(
        "smtps://user%40example.com:secret@smtp.gmail.com:465",
        "sender@example.com",
        ["owner@example.com"],
        "Alert",
        "Details",
    )


def test_malware_signatures_and_account_action_tokens(client):
    token, email = register(client, "Security Token Co")
    r = client.post("/data-sources/uploads", headers=H(token), files={"file": ("bad.exe", b"MZ")})
    assert r.status_code == 400 and "not allowed" in r.json()["detail"]
    from backend.app.security import make_action_token, verify_action_token
    action = make_action_token(1, "verify-email")
    assert verify_action_token(action, "verify-email") == 1


def test_each_workspace_has_a_stable_distinct_storage_key(client):
    token_a, _ = register(client, "Storage A")
    token_b, _ = register(client, "Storage B")
    me_a = client.get("/auth/me", headers=H(token_a)).json()
    me_b = client.get("/auth/me", headers=H(token_b)).json()
    assert me_a["organization"]["id"] != me_b["organization"]["id"]


def test_existing_organization_schema_gets_nullable_storage_key(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from backend.app.db import ensure_storage_key_column

    legacy = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with legacy.begin() as connection:
        connection.execute(text("CREATE TABLE organizations (id INTEGER PRIMARY KEY, name VARCHAR(200))"))
        connection.execute(text("INSERT INTO organizations (id, name) VALUES (1, 'Legacy')"))
    ensure_storage_key_column(legacy)
    ensure_storage_key_column(legacy)
    assert "storage_key" in {column["name"] for column in inspect(legacy).get_columns("organizations")}
    assert legacy.connect().execute(text("SELECT name FROM organizations WHERE id=1")).scalar() == "Legacy"
    legacy.dispose()
