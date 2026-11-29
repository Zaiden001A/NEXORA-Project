import sqlite3
import tempfile
from pathlib import Path

from backend.app.engine import intent as intent_mod
from backend.app.engine.orchestrator import ChatEngine
from backend.app.inventory import stock_cover


class _MemStore:
    def save_proof(self, *a, **kw): pass
    def record_audit(self, *a, **kw): pass
    def audit(self, *a, **kw): pass
    def privacy_used(self, *a, **kw): return 0.0
    def record_privacy(self, *a, **kw): pass


def _policies():
    return {
        "global": {"min_group_size": 5, "blocked_tables": ["sqlite_master", "sqlite_schema"], "allowed_tables": ["t_sales_inv"], "pii_columns": [], "aggregate_only_columns": [], "max_rows": 1000, "max_privacy_budget": 100.0},
        "roles": {"owner": {"allow_all": True, "denied_columns": []}},
    }


def _make_mixed_db(db_path: Path):
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE t_sales_inv (order_id TEXT, order_date TEXT, region TEXT, product TEXT, "
        "units_sold REAL, unit_price REAL, unit_cost REAL, discount_pct REAL, inventory_on_hand REAL, reorder_level REAL, order_status TEXT)"
    )
    rows = [
        ("O1", "2026-09-01", "North", "Widget A", 2, 100.0, 50.0, 0.0, 100.0, 20.0, "Delivered"),
        ("O2", "2026-10-15", "North", "Widget A", 3, 100.0, 50.0, 0.0, 5.0, 20.0, "Delivered"),
        ("O3", "2026-09-05", "South", "Widget B", 1, 200.0, 100.0, 0.0, 50.0, 10.0, "Delivered"),
        ("O4", "2026-10-20", "South", "Widget B", 1, 200.0, 100.0, 0.0, 40.0, 10.0, "Delivered"),
    ]
    con.executemany("INSERT INTO t_sales_inv VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _mixed_config():
    return {
        "domains": {
            "sales": {
                "label": "Sales & Inventory",
                "from": "t_sales_inv s",
                "table": "t_sales_inv",
                "tables": ["t_sales_inv"],
                "count_expr": "COUNT(*)",
                "date_column": "order_date",
                "joins": [],
                "dimensions": {
                    "region": {"expr": "s.region", "synonyms": ["region", "regions"]},
                    "product": {"expr": "s.product", "synonyms": ["product", "products"]},
                    "month": {"expr": "strftime('%Y-%m', s.order_date)", "time": True},
                },
            }
        },
        "metrics": {
            "gross_revenue": {
                "domain": "sales", "kind": "sum", "expr": "s.units_sold * s.unit_price",
                "format": "currency", "version": 1, "owner": "admin", "description": "Gross revenue",
                "synonyms": ["gross revenue"],
            },
            "net_revenue": {
                "domain": "sales", "kind": "sum", "expr": "s.units_sold * s.unit_price * (1 - s.discount_pct / 100.0)",
                "format": "currency", "version": 1, "owner": "admin", "description": "Net revenue",
                "synonyms": ["net revenue"],
            },
            "units_sold": {
                "domain": "sales", "kind": "sum", "expr": "s.units_sold",
                "format": "int", "version": 1, "owner": "admin", "description": "Units sold",
                "synonyms": ["units sold"],
            },
            "on_hand_units": {
                "domain": "sales", "kind": "sum", "expr": "s.inventory_on_hand",
                "format": "int", "version": 1, "owner": "admin", "description": "On hand",
                "synonyms": ["on hand", "stock"],
            },
            "reorder_point_units": {
                "domain": "sales", "kind": "sum", "expr": "s.reorder_level",
                "format": "int", "version": 1, "owner": "admin", "description": "Reorder level",
                "synonyms": ["reorder level"],
            },
        },
        "term_conflicts": {
            "sales": {"candidates": ["gross_revenue", "net_revenue"], "explain": ["Gross", "Net"], "note": ""},
            "revenue": {"candidates": ["gross_revenue", "net_revenue"], "explain": ["Gross", "Net"], "note": ""},
        },
        "values": {
            "sales": {
                "region": {"north": "North", "south": "South"},
                "product": {"widget a": "Widget A", "widget b": "Widget B"},
            }
        },
        "tables": {"sales": ["t_sales_inv"]},
        "as_of": "2026-10-31",
        "domain_as_of": {"sales": "2026-10-31"},
    }


def _make_engine(dbp):
    return ChatEngine(1, dbp, _mixed_config(), {"currency_symbol": "₹", "number_style": "indian"}, _policies(), _MemStore())


def test_explicit_metric_resolves_sales_conflict(tmp_path):
    dbp = tmp_path / "a.db"
    _make_mixed_db(dbp)
    eng = _make_engine(dbp)
    it = intent_mod.parse("Show total sales gross revenue", eng.sem, eng.catalog)
    assert it.conflicts == []
    assert "gross_revenue" in it.metrics

    it_ambig = intent_mod.parse("What is our total revenue?", eng.sem, eng.catalog)
    assert len(it_ambig.conflicts) == 1


def test_unknown_dimension_value_applies_filter_and_returns_no_data(tmp_path):
    dbp = tmp_path / "a.db"
    _make_mixed_db(dbp)
    eng = _make_engine(dbp)
    resp = eng.ask("Gross revenue in region Atlantis", {"id": "u1", "role": "owner", "row_scope": None})
    assert resp["status"] == "no_data"


def test_mixed_inventory_cover_uses_latest_snapshot_not_sum(tmp_path):
    dbp = tmp_path / "a.db"
    _make_mixed_db(dbp)
    eng = _make_engine(dbp)
    cov = stock_cover(eng, {"id": "u1", "role": "owner", "row_scope": None})
    assert cov["available"] is True
    by_prod = {r["product"]: r for r in cov["rows"]}
    assert by_prod["Widget A"]["on_hand"] == 5.0
    assert by_prod["Widget A"]["reorder_level"] == 20.0
    assert by_prod["Widget A"]["risk"] == "high"
    assert by_prod["Widget B"]["on_hand"] == 40.0
