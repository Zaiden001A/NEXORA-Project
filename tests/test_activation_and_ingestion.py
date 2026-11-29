import io
import pandas as pd
from fastapi.testclient import TestClient

from backend.app import storage
from backend.app.db import init_db
from backend.app.main import app


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def test_sync_analytics_db_no_reentrant_deadlock(monkeypatch, tmp_path):
    """Ensure sync_analytics_db -> push_artifact does not deadlock on _lock_for."""
    init_db()
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "CLOUD_PERSISTENCE", True)
    p = storage.analytics_db(991, "tenant-reentrant-test")
    import sqlite3
    con = sqlite3.connect(str(p))
    con.execute("CREATE TABLE t1 (id INTEGER PRIMARY KEY, val REAL)")
    con.execute("INSERT INTO t1 VALUES (1, 42.5)")
    con.commit()
    con.close()
    res = storage.sync_analytics_db(991, "tenant-reentrant-test")
    assert res is not None
    assert res["version"] >= 1
    assert res["changed"] is True


def test_business_sales_csv_activation_and_numeric_accuracy():
    """Reproduce Business Sales CSV with Profit, Shipping_Cost, Total_Sales, Payment_Method."""
    init_db()
    client = TestClient(app)
    reg = client.post("/auth/register", json={
        "email": "biz_repro_test@example.com",
        "password": "TestPassword!123",
        "name": "Biz Owner",
        "company_name": "Biz Repro Co",
    })
    assert reg.status_code == 200
    tok = reg.json()["token"]

    csv_text = (
        "Order_ID,Order_Date,Product,Category,Region,Quantity,Unit_Price,Discount_Percent,Total_Sales,Shipping_Cost,Profit,Payment_Method\n"
        "1,2026-10-01,Laptop,Electronics,North,2,50000,10,90000,500,18000,UPI\n"
        "2,2026-10-02,Mouse,Accessories,South,5,1000,0,5000,100,1500,Card\n"
        "3,2026-10-03,Monitor,Electronics,East,1,20000,5,19000,300,4000,NetBanking\n"
        "4,2026-10-04,Chair,Furniture,West,3,8000,0,24000,400,6000,UPI\n"
        "5,2026-10-05,Desk,Furniture,North,1,15000,10,13500,350,3500,Card\n"
    )
    up = client.post(
        "/data-sources/uploads",
        headers=_headers(tok),
        files={"file": ("global_ecommerce_sales.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert up.status_code == 200
    did = up.json()["datasets"][0]["id"]
    det = client.get(f"/data-sources/datasets/{did}", headers=_headers(tok)).json()
    cols = det["suggestions"]["columns"]
    # Verify Profit is preserved as measure (not revenue/amount)
    by_name = {c["name"]: c for c in cols}
    assert by_name["Profit"]["role"] == "measure"
    assert by_name["Shipping_Cost"]["role"] == "expense_amount"

    # Missing amount_meaning should return structured 400 error
    bad_cols = [{
        "name": c["name"],
        "role": "ignore" if c["name"] == "Payment_Method" else c["role"],
        "include": True,
        "pii": c.get("pii", False),
        "date_format": None,
    } for c in cols]
    bad_act = client.post(
        f"/data-sources/{did}/activate",
        headers=_headers(tok),
        json={"name": det["name"], "category": "sales", "columns": bad_cols, "settings": {"currency": "INR"}, "header_confirmed": True},
    )
    assert bad_act.status_code == 400
    assert "detail" in bad_act.json()

    # Valid activation with amount_meaning=revenue & currency=INR
    act = client.post(
        f"/data-sources/{did}/activate",
        headers=_headers(tok),
        json={
            "name": det["name"],
            "category": "sales",
            "columns": bad_cols,
            "settings": {"excluded_statuses": [], "amount_meaning": "revenue", "currency": "INR"},
            "header_confirmed": True,
        },
    )
    assert act.status_code == 200, act.text
    assert act.json()["dataset"]["status"] == "active"

    # Verify Dashboard & AI Analyst calculations
    dash = client.get("/dashboard?period=30D", headers=_headers(tok))
    assert dash.status_code == 200
    chat = client.post("/chat", headers=_headers(tok), json={"question": "What is the total net revenue?"})
    assert chat.status_code == 200
    assert chat.json()["status"] == "ok"
    # Ground truth net revenue = 2*50000*0.9 + 5*1000 + 1*20000*0.95 + 3*8000 + 1*15000*0.9 = 90000+5000+19000+24000+13500 = 151500
    assert float(chat.json()["data"]["rows"][0][0]) == 151500.0
