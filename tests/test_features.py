from concurrent.futures import ThreadPoolExecutor
import ssl

import pandas as pd
import pytest
from sqlalchemy import create_engine

from backend.app.db import _database_connection_options, create_database_engine
from backend.app.engine.insights import linear_forecast, monthly_season_offset, whatif_scenarios
from conftest import SAMPLES
from helpers import H, activate, mapping_from, onboard, register


def test_postgres_sqlalchemy_dialect_loads_pg8000_driver():
    engine = create_engine("postgresql+pg8000://test:test@localhost/test")
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "pg8000"
    finally:
        engine.dispose()


def test_neon_database_url_uses_pg8000_and_ssl():
    url, connect_args = _database_connection_options(
        "postgresql://test:test@ep-example.neon.tech/app?sslmode=require&channel_binding=require"
    )
    engine = create_database_engine(str(url))
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "pg8000"
        assert isinstance(connect_args["ssl_context"], ssl.SSLContext)
        assert "sslmode" not in url.query
        assert "channel_binding" not in url.query
    finally:
        engine.dispose()


def test_neon_url_rejects_unsupported_channel_binding_mode():
    with pytest.raises(ValueError, match="only channel_binding=require"):
        _database_connection_options(
            "postgresql://test:test@ep-example.neon.tech/app?sslmode=require&channel_binding=prefer"
        )


def test_neon_url_rejects_channel_binding_without_tls():
    with pytest.raises(ValueError, match="cannot be used with sslmode=disable"):
        _database_connection_options(
            "postgresql://test:test@ep-example.neon.tech/app?sslmode=disable&channel_binding=require"
        )


def test_seasonal_forecast_learns_repeating_monthly_pattern():
    seasonal = [12, 4, -5, -12, -8, 1, 10, 15, 7, -2, -11, -10]
    values = [100 + 20 * (i // 12) + seasonal[i % 12] for i in range(36)]
    forecast = linear_forecast(values, 2)

    assert forecast["model"] == "seasonal trend"
    assert forecast["points_used"] == 36
    assert forecast["forecast"][0]["mid"] > forecast["forecast"][1]["mid"]
    assert forecast["forecast"][0]["low"] <= forecast["forecast"][0]["mid"] <= forecast["forecast"][0]["high"]


def test_seasonal_forecast_falls_back_when_history_is_too_short():
    forecast = linear_forecast(list(range(12)), 2)
    assert forecast["model"] == "straight-line trend"


def test_seasonal_model_requires_contiguous_months_and_tracks_calendar_phase():
    assert monthly_season_offset(["2025-06", "2025-07", "2025-08"]) == 5
    assert monthly_season_offset(["2025-06", "2025-08"]) is None


def test_whatif_supports_volume_and_discount_scenarios():
    volume = whatif_scenarios(900, 600, "volume", 10, base_units=100)
    discount = whatif_scenarios(900, 600, "discount", -10, base_gross=1000, base_discount=100)

    assert volume["scenarios"][0]["units_sold"] == pytest.approx(110)
    assert volume["scenarios"][0]["profit"] == pytest.approx(330)
    assert discount["scenarios"][0]["net_revenue"] == 910
    assert discount["scenarios"][0]["profit"] == 310


def test_specialist_routes_preferences_and_whatif(client):
    token, email = register(client, "Specialist Co")
    onboard(client, token)

    sales = client.post("/chat", headers=H(token), json={"question": "Revenue in Q3 2026"}).json()
    finance = client.post("/chat", headers=H(token), json={"question": "Total expenses last quarter"}).json()
    assert (sales["route"], sales["specialist"]) == ("sales", "sales")
    assert any(step["agent"] == "Sales specialist" for step in sales["trace"])
    assert (finance["route"], finance["specialist"]) == ("finance", "finance")
    assert any(step["agent"] == "Finance specialist" for step in finance["trace"])

    before = client.get("/preferences", headers=H(token)).json()
    assert before["answer_style"] == "detailed"
    assert client.put("/preferences", headers=H(token), json={"answer_style": "concise"}).json()["answer_style"] == "concise"
    concise = client.post("/chat", headers=H(token), json={"question": "What if units sold increase by 10%?"}).json()
    assert concise["status"] == "ok" and "assumes other variables" in concise["text"].lower()
    assert concise["specialist"] == "sales"
    renewed = client.post("/auth/login", json={"email": email, "password": "password123"}).json()["token"]
    assert client.get("/preferences", headers=H(renewed)).json()["answer_style"] == "concise"


def test_material_row_count_change_is_reported_and_alerted(client):
    token, _ = register(client, "Volume Co")
    onboard(client, token)
    original = pd.read_csv(SAMPLES / "orders.csv")
    reduced = original.head(20).to_csv(index=False).encode("utf-8")
    uploaded = client.post("/data-sources/uploads", headers=H(token), files={"file": ("orders.csv", reduced)})
    assert uploaded.status_code == 200, uploaded.text
    detail = client.get(f"/data-sources/datasets/{uploaded.json()['datasets'][0]['id']}", headers=H(token)).json()
    activated = client.post(f"/data-sources/{detail['id']}/activate", headers=H(token), json=mapping_from(
        detail, settings={"amount_meaning": "revenue", "currency": "INR", "excluded_statuses": ["cancelled", "returned"]}))
    assert activated.status_code == 200, activated.text
    assert activated.json()["checks"] is not None, activated.json()

    quality = client.get("/quality", headers=H(token)).json()
    volume = next(d["lineage"]["row_volume_change"] for d in quality["datasets"] if d["dataset"] == "orders")
    assert volume["previous_rows"] == len(original) and volume["current_rows"] == 20
    alerts = client.get("/alerts?status=all", headers=H(token)).json()
    assert any(a["title"].startswith("Row volume decrease: orders") for a in alerts)


def test_recommendations_have_transparent_priority_order(client):
    token, _ = register(client, "Priorities Co")
    hypothesis = client.post("/recommendations", headers=H(token), json={
        "title": "Explore a broad idea", "effort": "high", "risk": "High risk", "kind": "hypothesis"}).json()
    measured = client.post("/recommendations", headers=H(token), json={
        "title": "Investigate measured decline", "effort": "low", "risk": "Low risk", "kind": "measured"}).json()

    items = client.get("/recommendations", headers=H(token)).json()["items"]
    assert items[0]["id"] == measured["id"]
    assert items[0]["priority"]["score"] > hypothesis["priority"]["score"]
    assert {factor["factor"] for factor in items[0]["priority"]["reasons"]} == {"evidence type", "effort", "risk", "evidence"}


def test_concurrent_users_can_query_without_crossing_answers(client):
    owner, _ = register(client, "Concurrent Co")
    onboard(client, owner)
    tokens = []
    for i in range(6):
        email = f"concurrent{i}@example.com"
        added = client.post("/members", headers=H(owner), json={"email": email, "password": "password123", "role": "viewer"})
        assert added.status_code == 200, added.text
        tokens.append(client.post("/auth/login", json={"email": email, "password": "password123"}).json()["token"])

    def ask(token):
        return client.post("/chat", headers=H(token), json={"question": "Revenue in Q3 2026"})

    with ThreadPoolExecutor(max_workers=len(tokens)) as pool:
        responses = list(pool.map(ask, tokens))
    assert all(r.status_code == 200 and r.json()["status"] == "ok" for r in responses)
    assert len({r.json()["answer_id"] for r in responses}) == len(tokens)

