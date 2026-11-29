"""Competitor price monitoring, product comparison, historical trends, and market extraction adapter."""
from datetime import datetime, timezone
import re
from typing import List, Dict, Any, Optional

from sqlalchemy import desc
from .db import Competitor, CompetitorPrice, Organization
from . import audit, research


def list_competitors(db, org: Organization, active_only: bool = False) -> List[Competitor]:
    q = db.query(Competitor).filter_by(org_id=org.id)
    if active_only:
        q = q.filter_by(is_active=True)
    return q.order_by(Competitor.name.asc()).all()


def add_competitor(db, org: Organization, user, name: str, domain: str = "", description: str = "") -> Competitor:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Competitor name cannot be empty.")
    c = Competitor(
        org_id=org.id,
        name=clean_name,
        domain=domain.strip().lower(),
        description=description.strip(),
        is_active=True,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    audit.log(db, org.id, user.id, "competitor_created", {"competitor_id": c.id, "name": c.name})
    return c


def update_competitor(db, org: Organization, user, competitor_id: int, name: Optional[str] = None,
                      domain: Optional[str] = None, description: Optional[str] = None,
                      is_active: Optional[bool] = None) -> Competitor:
    c = db.query(Competitor).filter_by(id=competitor_id, org_id=org.id).first()
    if not c:
        raise ValueError("Competitor not found.")
    if name is not None and name.strip():
        c.name = name.strip()
    if domain is not None:
        c.domain = domain.strip().lower()
    if description is not None:
        c.description = description.strip()
    if is_active is not None:
        c.is_active = bool(is_active)
    db.commit()
    db.refresh(c)
    audit.log(db, org.id, user.id, "competitor_updated", {"competitor_id": c.id, "name": c.name})
    return c


def delete_competitor(db, org: Organization, user, competitor_id: int) -> bool:
    c = db.query(Competitor).filter_by(id=competitor_id, org_id=org.id).first()
    if not c:
        raise ValueError("Competitor not found.")
    db.query(CompetitorPrice).filter_by(competitor_id=c.id, org_id=org.id).delete()
    db.delete(c)
    db.commit()
    audit.log(db, org.id, user.id, "competitor_deleted", {"competitor_id": competitor_id, "name": c.name})
    return True


def record_price(db, org: Organization, user, competitor_id: int, product_name: str, price: float,
                 currency: str = "INR", sku: str = "", unit: str = "unit",
                 source_type: str = "manual", source_url: str = "", notes: str = "",
                 observed_at: Optional[datetime] = None) -> CompetitorPrice:
    c = db.query(Competitor).filter_by(id=competitor_id, org_id=org.id).first()
    if not c:
        raise ValueError("Competitor not found.")
    clean_product = product_name.strip()
    if not clean_product:
        raise ValueError("Product name cannot be empty.")
    if price < 0:
        raise ValueError("Price cannot be negative.")

    cp = CompetitorPrice(
        org_id=org.id,
        competitor_id=c.id,
        product_name=clean_product,
        sku=sku.strip(),
        price=float(price),
        currency=currency.strip().upper() or (org.currency or "INR"),
        unit=unit.strip().lower() or "unit",
        source_type=source_type if source_type in ("manual", "external_search", "feed") else "manual",
        source_url=source_url.strip(),
        notes=notes.strip(),
        observed_at=observed_at or datetime.now(timezone.utc),
    )
    db.add(cp)
    db.commit()
    db.refresh(cp)
    audit.log(db, org.id, user.id, "competitor_price_recorded", {
        "price_id": cp.id,
        "competitor": c.name,
        "product": cp.product_name,
        "price": cp.price,
        "currency": cp.currency,
    })
    return cp


def get_price_history(db, org: Organization, product_name: Optional[str] = None, competitor_id: Optional[int] = None, limit: int = 100):
    q = db.query(CompetitorPrice).filter_by(org_id=org.id)
    if product_name:
        q = q.filter(CompetitorPrice.product_name.ilike(f"%{product_name.strip()}%"))
    if competitor_id:
        q = q.filter_by(competitor_id=competitor_id)
    rows = q.order_by(desc(CompetitorPrice.observed_at)).limit(min(limit, 500)).all()
    
    # Enrich with competitor names
    comp_map = {c.id: c.name for c in db.query(Competitor).filter_by(org_id=org.id).all()}
    result = []
    for r in rows:
        result.append({
            "id": r.id,
            "competitor_id": r.competitor_id,
            "competitor_name": comp_map.get(r.competitor_id, "Unknown"),
            "product_name": r.product_name,
            "sku": r.sku,
            "price": r.price,
            "currency": r.currency,
            "unit": r.unit,
            "source_type": r.source_type,
            "source_url": r.source_url,
            "notes": r.notes,
            "observed_at": r.observed_at.isoformat() if r.observed_at else None,
        })
    return result


def compare_prices(db, org: Organization, eng=None) -> Dict[str, Any]:
    """
    Compares the latest logged competitor prices with our internal product catalog / recent transaction prices.
    Computes price gap, relative percentage, and price index.
    """
    prices = db.query(CompetitorPrice).filter_by(org_id=org.id).order_by(desc(CompetitorPrice.observed_at)).all()
    comp_map = {c.id: c.name for c in db.query(Competitor).filter_by(org_id=org.id).all()}
    
    # Deduplicate to latest price per (product, competitor)
    latest_by_prod_comp: Dict[tuple, CompetitorPrice] = {}
    for p in prices:
        key = (p.product_name.strip().lower(), p.competitor_id)
        if key not in latest_by_prod_comp:
            latest_by_prod_comp[key] = p

    # Pull internal average or last selling price from active datasets if engine provided
    internal_prices: Dict[str, float] = {}
    if eng:
        try:
            # 1. First attempt: check eng.catalog.columns dictionary
            if hasattr(eng, "catalog") and hasattr(eng.catalog, "columns") and isinstance(eng.catalog.columns, dict):
                for tbl_name, cols in eng.catalog.columns.items():
                    prod_col = next((c for c in cols if c.lower() in ("product", "product_name", "item", "sku", "product_title")), None)
                    price_col = next((c for c in cols if c.lower() in ("unit_price", "price", "selling_price", "unitprice")), None)
                    rev_col = next((c for c in cols if c.lower() in ("revenue", "gross_revenue", "sales", "total_revenue")), None)
                    qty_col = next((c for c in cols if c.lower() in ("units_sold", "quantity", "qty", "volume", "units")), None)

                    if prod_col and hasattr(eng, "sandbox") and hasattr(eng.sandbox, "run"):
                        if price_col:
                            q = f'SELECT "{prod_col}" as p, AVG("{price_col}") as avg_p FROM "{tbl_name}" WHERE "{prod_col}" IS NOT NULL GROUP BY "{prod_col}"'
                            res = eng.sandbox.run(q)
                            for row in res.get("rows", []):
                                if row and row[0] and row[1] is not None:
                                    internal_prices[str(row[0]).strip().lower()] = float(row[1])
                        elif rev_col and qty_col:
                            q = f'SELECT "{prod_col}" as p, SUM("{rev_col}") * 1.0 / NULLIF(SUM("{qty_col}"), 0) as avg_p FROM "{tbl_name}" WHERE "{prod_col}" IS NOT NULL GROUP BY "{prod_col}"'
                            res = eng.sandbox.run(q)
                            for row in res.get("rows", []):
                                if row and row[0] and row[1] is not None:
                                    internal_prices[str(row[0]).strip().lower()] = float(row[1])

            # 2. Fallback: check eng.catalog.tables object if available
            if not internal_prices and hasattr(eng, "catalog") and hasattr(eng.catalog, "tables"):
                for tbl in getattr(eng.catalog, "tables", []):
                    prod_col = next((c.name for c in tbl.columns if getattr(c, "role", "") == "product"), None)
                    rev_col = next((c.name for c in tbl.columns if getattr(c, "role", "") == "gross_revenue" or c.name in ("revenue", "sales")), None)
                    qty_col = next((c.name for c in tbl.columns if getattr(c, "role", "") == "units_sold" or c.name in ("quantity", "units")), None)
                    price_col = next((c.name for c in tbl.columns if getattr(c, "role", "") == "unit_price" or c.name in ("unit_price", "price")), None)

                    if prod_col:
                        if price_col and hasattr(eng, "run_sql"):
                            q = f'SELECT "{prod_col}" as p, AVG("{price_col}") as avg_p FROM "{tbl.name}" GROUP BY "{prod_col}"'
                            rows = eng.run_sql(q)
                            for r in rows:
                                if r["p"] and r["avg_p"] is not None:
                                    internal_prices[str(r["p"]).strip().lower()] = float(r["avg_p"])
                        elif rev_col and qty_col and hasattr(eng, "run_sql"):
                            q = f'SELECT "{prod_col}" as p, SUM("{rev_col}") / NULLIF(SUM("{qty_col}"), 0) as avg_p FROM "{tbl.name}" GROUP BY "{prod_col}"'
                            rows = eng.run_sql(q)
                            for r in rows:
                                if r["p"] and r["avg_p"] is not None:
                                    internal_prices[str(r["p"]).strip().lower()] = float(r["avg_p"])
        except Exception:
            pass

    comparisons = []
    for (p_lower, comp_id), cp in latest_by_prod_comp.items():
        comp_name = comp_map.get(comp_id, "Unknown")
        internal_p = internal_prices.get(p_lower)
        diff = None
        diff_pct = None
        position = "no_internal_baseline"
        if internal_p is not None and internal_p > 0:
            diff = round(cp.price - internal_p, 2)
            diff_pct = round(((cp.price - internal_p) / internal_p) * 100, 2)
            if diff > 0.05 * internal_p:
                position = "competitor_higher"
            elif diff < -0.05 * internal_p:
                position = "competitor_lower"
            else:
                position = "par"

        comparisons.append({
            "product_name": cp.product_name,
            "competitor_id": comp_id,
            "competitor_name": comp_name,
            "competitor_price": cp.price,
            "internal_price": round(internal_p, 2) if internal_p is not None else None,
            "difference": diff,
            "difference_pct": diff_pct,
            "position": position,
            "currency": cp.currency,
            "observed_at": cp.observed_at.isoformat() if cp.observed_at else None,
        })

    comparisons.sort(key=lambda x: (x["product_name"], x["competitor_name"]))
    return {
        "items": comparisons,
        "count": len(comparisons),
        "competitor_count": len(comp_map),
        "note": "Internal prices reflect calculated average unit selling prices from internal transaction datasets where available."
    }


def find_price_changes(db, org: Organization) -> List[Dict[str, Any]]:
    """
    Identifies price movements for each product and competitor over time.
    """
    comp_map = {c.id: c.name for c in db.query(Competitor).filter_by(org_id=org.id).all()}
    prices = db.query(CompetitorPrice).filter_by(org_id=org.id).order_by(CompetitorPrice.observed_at.asc()).all()

    by_pair: Dict[tuple, List[CompetitorPrice]] = {}
    for p in prices:
        key = (p.product_name.strip().lower(), p.competitor_id)
        by_pair.setdefault(key, []).append(p)

    changes = []
    for (p_lower, comp_id), history in by_pair.items():
        if len(history) >= 2:
            prev = history[-2]
            curr = history[-1]
            if prev.price != curr.price:
                diff = round(curr.price - prev.price, 2)
                diff_pct = round((diff / prev.price) * 100, 2) if prev.price else None
                changes.append({
                    "product_name": curr.product_name,
                    "competitor_id": comp_id,
                    "competitor_name": comp_map.get(comp_id, "Unknown"),
                    "old_price": prev.price,
                    "new_price": curr.price,
                    "difference": diff,
                    "difference_pct": diff_pct,
                    "currency": curr.currency,
                    "changed_at": curr.observed_at.isoformat() if curr.observed_at else None,
                    "previous_observed_at": prev.observed_at.isoformat() if prev.observed_at else None,
                })

    changes.sort(key=lambda x: x["changed_at"] or "", reverse=True)
    return changes
