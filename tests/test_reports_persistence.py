import csv
import io
import openpyxl
from fastapi.testclient import TestClient

from backend.app import storage
from backend.app.db import init_db
from backend.app.main import app


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _setup_workspace(client, email, company):
    reg = client.post("/auth/register", json={
        "email": email,
        "password": "TestPassword!123",
        "name": "Report Tester",
        "company_name": company,
    })
    assert reg.status_code == 200
    tok = reg.json()["token"]
    org_id = reg.json()["organizations"][0]["id"]
    csv_text = (
        "Order_ID,Order_Date,Product,Category,Region,Quantity,Unit_Price,Discount_Percent,Total_Sales\n"
        "1,2026-10-01,Laptop,Electronics,North,2,50000,0,100000\n"
        "2,2026-10-02,Mouse,Accessories,South,5,1000,0,5000\n"
    )
    up = client.post(
        "/data-sources/uploads",
        headers=_headers(tok),
        files={"file": ("sales_rep.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert up.status_code == 200
    did = up.json()["datasets"][0]["id"]
    det = client.get(f"/data-sources/datasets/{did}", headers=_headers(tok)).json()
    cols = [{
        "name": c["name"], "role": c["role"], "include": True,
        "pii": c.get("pii", False), "date_format": None,
    } for c in det["suggestions"]["columns"]]
    act = client.post(
        f"/data-sources/{did}/activate",
        headers=_headers(tok),
        json={
            "name": det["name"],
            "category": "sales",
            "columns": cols,
            "settings": {"excluded_statuses": [], "amount_meaning": "revenue", "currency": "INR"},
            "header_confirmed": True,
        },
    )
    assert act.status_code == 200
    return tok, org_id


def test_report_generation_cloud_persistence_cache_recovery_and_isolation(monkeypatch, tmp_path):
    init_db()
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "CLOUD_PERSISTENCE", True)
    client = TestClient(app)

    tok1, org1 = _setup_workspace(client, "rep_ws1@example.com", "Report WS1")
    tok2, org2 = _setup_workspace(client, "rep_ws2@example.com", "Report WS2")

    # Generate report in WS1
    r_make = client.post("/reports", headers=_headers(tok1), json={"title": "Q4 Report"})
    assert r_make.status_code == 200, r_make.text
    rid = r_make.json()["id"]
    files = r_make.json()["files"]
    assert set(files.keys()) == {"html", "csv", "xlsx"}

    # Delete local /tmp cache files to simulate serverless cold start / different container
    for fname in files.values():
        p = storage.report_path(org1, fname)
        if p.exists():
            p.unlink()
        ver_p = p.with_suffix(p.suffix + ".ver")
        if ver_p.exists():
            ver_p.unlink()

    # Listing must still show available=True because artifacts exist in TenantArtifact
    r_list = client.get("/reports", headers=_headers(tok1))
    assert r_list.status_code == 200
    item = next(x for x in r_list.json() if x["id"] == rid)
    assert item["available"] is True

    # Download HTML after cache wipe -> must restore and return 200
    r_html = client.get(f"/reports/{rid}/download?format=html", headers=_headers(tok1))
    assert r_html.status_code == 200
    assert "NEXORA" in r_html.text and "Q4 Report" in r_html.text

    # Download CSV after cache wipe -> must restore and return valid CSV
    r_csv = client.get(f"/reports/{rid}/download?format=csv", headers=_headers(tok1))
    assert r_csv.status_code == 200
    rows = list(csv.reader(io.StringIO(r_csv.text)))
    assert rows[0] == ["measure", "latest", "previous", "change", "comparison", "definition", "data_through"]
    assert len(rows) >= 2

    # Download XLSX after cache wipe -> must restore and open cleanly in openpyxl
    r_xlsx = client.get(f"/reports/{rid}/download?format=xlsx", headers=_headers(tok1))
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    assert set(["Key figures", "Alerts", "Recommendations"]).issubset(set(wb.sheetnames))
    assert wb["Key figures"].max_row >= 2

    # Cross-tenant isolation: WS2 cannot download WS1's report
    r_cross = client.get(f"/reports/{rid}/download?format=html", headers=_headers(tok2))
    assert r_cross.status_code == 404

    # Historical missing report (no TenantArtifact and no local file) -> available=False and clear 404
    monkeypatch.setattr(storage, "CLOUD_PERSISTENCE", False)
    for fname in files.values():
        p = storage.report_path(org1, fname)
        if p.exists():
            p.unlink()
    r_list_missing = client.get("/reports", headers=_headers(tok1))
    item_missing = next(x for x in r_list_missing.json() if x["id"] == rid)
    assert item_missing["available"] is False
    r_dl_missing = client.get(f"/reports/{rid}/download?format=html", headers=_headers(tok1))
    assert r_dl_missing.status_code == 404
    assert "no longer available" in r_dl_missing.json()["detail"].lower()
