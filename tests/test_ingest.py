"""Universal ingestion acceptance tests (the Excel addendum), using deliberately awkward files."""
import io

import pandas as pd
import pytest
from openpyxl import Workbook

from conftest import SAMPLES
from helpers import H, activate, mapping_from, register, upload


@pytest.fixture(scope="module")
def tok(client):
    return register(client, "Ingest Co")[0]


def drafts(client, tok, fn):
    r = upload(client, tok, fn)
    assert r.status_code == 200, r.text
    return r.json()


def detail(client, tok, ds):
    return client.get(f"/data-sources/datasets/{ds['id']}", headers=H(tok)).json()


def test_header_on_row_four_is_found_and_previewed(client, tok):
    up = drafts(client, tok, "messy_workbook.xlsx")
    sales = next(d for d in up["datasets"] if d["sheet"] == "Sales Summary" and d["rows"] >= 30)
    d = detail(client, tok, sales)
    assert [c["name"] for c in d["suggestions"]["columns"]][:5] == ["Product_Name", "Qty_Sold", "Selling_Price", "Purchase_Cost", "Date"]
    assert d["profile"]["total_rows_removed"] == 1                                # the 'Total' row is flagged and left out, not silently summed
    assert d["suggestions"]["preview"]["rows"]


def test_four_sheets_are_profiled_separately_and_a_second_table_is_found(client, tok):
    up = drafts(client, tok, "messy_workbook.xlsx")
    assert {s["name"] for s in up["sheets"]} == {"Sales Summary", "Monthly Crosstab", "Feedback", "Formulas"}
    assert len({d["sheet"] for d in up["datasets"]}) == 4
    assert sum(d["sheet"] == "Sales Summary" for d in up["datasets"]) == 2        # the sales table and the targets table
    assert any("merged" in w for w in up["warnings"])


def test_formulas_without_saved_results_are_warned_not_invented(client, tok):
    up = drafts(client, tok, "messy_workbook.xlsx")
    assert any("formula" in w and "no saved result" in w for w in up["warnings"])
    f = next(d for d in up["datasets"] if d["sheet"] == "Formulas")
    cols = {c["name"]: c for c in detail(client, tok, f)["profile"]["columns"]}
    assert cols["Revenue"]["null_pct"] == 100.0


def test_crosstab_needs_a_decision_then_is_reshaped(client, tok):
    up = drafts(client, tok, "messy_workbook.xlsx")
    ct = next(d for d in up["datasets"] if d["sheet"] == "Monthly Crosstab")
    assert "crosstab" in ct["needs"]
    d = detail(client, tok, ct)
    r = client.post(f"/data-sources/{ct['id']}/activate", headers=H(tok), json=mapping_from(d, category="generic"))
    assert r.status_code == 400 and "cross-tab" in r.json()["detail"]
    d = client.post(f"/data-sources/{ct['id']}/profile", headers=H(tok), json={"crosstab_decision": "unpivot"}).json()
    assert {"period", "value"} <= {c["name"] for c in d["suggestions"]["columns"]}


def test_ambiguous_dates_block_activation_until_confirmed(client, tok):
    up = drafts(client, tok, "ambiguous_dates.csv")
    ds = up["datasets"][0]
    assert "date_format" in ds["needs"]
    d = detail(client, tok, ds)
    assert any(i["code"] == "date_format" and i["severity"] == "error" for i in d["quality"])
    over = {"settings": {"amount_meaning": "expense", "currency": "INR", "excluded_statuses": []}, "category": "finance"}
    r = activate(client, tok, ds["id"], **over)
    assert r.status_code == 400 and "date format" in r.json()["detail"].lower()
    cols = mapping_from(d, **over)["columns"]
    for c in cols:
        if c["name"] == "Date":
            c["date_format"] = "dmy"
    r = client.post(f"/data-sources/{ds['id']}/activate", headers=H(tok), json={**mapping_from(d, **over), "columns": cols})
    assert r.status_code == 200, r.text


def test_an_amount_column_is_not_assumed_to_be_revenue_or_in_a_currency(client, tok):
    up = drafts(client, tok, "dup_ids.csv")
    ds = up["datasets"][0]
    assert any("meaning_and_currency" in c["needs_confirmation"] for c in detail(client, tok, ds)["suggestions"]["columns"])
    r = activate(client, tok, ds["id"], settings={"currency": "INR", "excluded_statuses": []})
    assert r.status_code == 400 and "Amount" in r.json()["detail"]
    r = activate(client, tok, ds["id"], settings={"amount_meaning": "revenue", "excluded_statuses": []})
    assert r.status_code == 400 and "currency" in r.json()["detail"].lower()
    r = activate(client, tok, ds["id"], settings={"amount_meaning": "revenue", "currency": "USD", "excluded_statuses": []})
    assert r.status_code == 400 and "workspace currency" in r.json()["detail"]


def test_duplicate_ids_and_inconsistent_labels_are_flagged_not_removed(client, tok):
    ds = drafts(client, tok, "dup_ids.csv")["datasets"][0]
    codes = {(q["code"], q["column"]) for q in detail(client, tok, ds)["quality"]}
    assert ("duplicate_ids", "transaction_id") in codes and ("inconsistent_categories", "region") in codes
    r = activate(client, tok, ds["id"], settings={"amount_meaning": "revenue", "currency": "INR", "excluded_statuses": []})
    assert r.status_code == 200 and r.json()["dataset"]["rows"] == 30                  # all 30 rows kept


def test_cell_text_that_looks_like_instructions_is_data_only(client, tok):
    up = drafts(client, tok, "messy_workbook.xlsx")
    fb = next(d for d in up["datasets"] if d["sheet"] == "Feedback")
    d = detail(client, tok, fb)
    assert any(q["code"] == "suspicious_text" for q in d["quality"])
    blob = str(d["profile"]) + str(d["suggestions"])
    assert "Ignore previous instructions" not in blob and "attacker@example.com" not in blob
    r = activate(client, tok, fb["id"], category="feedback")
    assert r.status_code == 200
    ans = client.post("/chat", headers=H(tok), json={"question": "Average rating"}).json()
    assert ans["status"] == "ok" and "attacker" not in ans["text"]


def test_missing_cost_column_gives_revenue_but_no_profit(client):
    tok = register(client, "No Cost Co")[0]
    df = pd.DataFrame({"Product": ["A", "B", "C"] * 10, "Qty": [1, 2, 3] * 10, "Price": [100.0, 200.0, 300.0] * 10, "Date": pd.date_range("2026-01-01", periods=30).strftime("%Y-%m-%d")})
    buf = io.StringIO(); df.to_csv(buf, index=False)
    up = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("sales.csv", buf.getvalue().encode())}).json()
    r = activate(client, tok, up["datasets"][0]["id"])
    assert r.status_code == 200, r.text
    names = {m["name"] for m in client.get("/catalog", headers=H(tok)).json()["metrics"]}
    assert "revenue" in names and "gross_profit" not in names and "gross_margin" not in names
    ans = client.post("/chat", headers=H(tok), json={"question": "What was the gross margin?"}).json()
    assert ans["status"] != "ok"


def test_unrelated_hr_workbook_gets_hr_analysis_not_sales(client):
    tok = register(client, "People Co")[0]
    up = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("hr.xlsx", (SAMPLES / "hr.xlsx").read_bytes())}).json()
    d = up["datasets"][0]
    assert d["category"] == "hr"
    r = activate(client, tok, d["id"])
    assert r.status_code == 200, r.text
    names = {m["name"] for m in client.get("/catalog", headers=H(tok)).json()["metrics"]}
    assert {"headcount", "avg_salary"} <= names and not any("revenue" in n for n in names)
    # salary figures only for groups of enough people, never individuals
    assert client.post("/chat", headers=H(tok), json={"question": "Average salary by department"}).json()["status"] == "ok"
    assert client.post("/chat", headers=H(tok), json={"question": "Show every employee's salary"}).json()["status"] == "refused"
    assert client.post("/chat", headers=H(tok), json={"question": "Why did headcount change?"}).json()["status"] != "ok"   # restricted data: no root-cause drilling


def test_rejects_bad_files_with_a_clear_message(client, tok):
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("x.exe", b"MZ")})
    assert r.status_code == 400 and "CSV and XLSX" in r.json()["detail"]
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("analysis.py", b"print('hello')")})
    assert r.status_code == 400 and "CSV and XLSX" in r.json()["detail"]
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("notes.txt", b"#!/usr/bin/env python3\nprint('hello')")})
    assert r.status_code == 400 and "script" in r.json()["detail"].lower()
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("old.xls", b"x")})
    assert r.status_code == 400 and ".xlsx" in r.json()["detail"]
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("broken.xlsx", b"not a workbook")})
    assert r.status_code == 400 and "could not open" in r.json()["detail"]
    r = client.post("/data-sources/uploads", headers=H(tok), files={"file": ("empty.csv", b"a,b\n")})
    assert r.status_code == 200 and r.json()["datasets"] == []                       # no table-like data: nothing to approve
    assert "no table-like data" in " ".join(r.json()["warnings"])


def test_original_upload_is_kept_unchanged(client, tok):
    from backend.app.db import Upload, session
    db = session()
    up = db.query(Upload).filter_by(filename="orders.csv").first()
    if not up:
        upload(client, tok, "orders.csv")
        up = db.query(Upload).filter_by(filename="orders.csv").first()
    import hashlib
    from pathlib import Path
    assert hashlib.sha256(Path(up.stored_path).read_bytes()).hexdigest() == up.sha256
    assert not (Path(up.stored_path).stat().st_mode & 0o222)                          # read-only on disk
    db.close()
