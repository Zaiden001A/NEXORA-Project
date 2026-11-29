import pytest
from datetime import datetime, timezone
import uuid
from backend.app.db import init_db, session, Organization, User, Membership, Competitor, CompetitorPrice
from backend.app import competitors, research as R
from backend.app.security import make_token


@pytest.fixture
def test_setup():
    init_db()
    db = session()
    uid = uuid.uuid4().hex[:8]
    org = Organization(name=f"Test Comp Org {uid}", currency="INR")
    db.add(org)
    db.flush()

    user = User(email=f"comp_{uid}@example.com", name="Comp Tester", password_hash="fake", email_verified=True)
    db.add(user)
    db.flush()

    mem = Membership(org_id=org.id, user_id=user.id, role="owner")
    db.add(mem)
    db.commit()

    yield db, org, user

    # Cleanup
    db.query(CompetitorPrice).filter_by(org_id=org.id).delete()
    db.query(Competitor).filter_by(org_id=org.id).delete()
    db.query(Membership).filter_by(org_id=org.id).delete()
    db.query(User).filter_by(id=user.id).delete()
    db.query(Organization).filter_by(id=org.id).delete()
    db.commit()
    db.close()


def test_competitor_full_lifecycle(test_setup):
    db, org, user = test_setup

    # 1. Register competitor
    c = competitors.add_competitor(db, org, user, name="Apex Office Supplies", domain="apexoffice.com", description="Direct rival in B2B tech")
    assert c.id is not None
    assert c.name == "Apex Office Supplies"
    assert c.is_active is True

    # 2. List competitors
    comps = competitors.list_competitors(db, org)
    assert len(comps) == 1
    assert comps[0].id == c.id

    # 3. Update competitor
    c_up = competitors.update_competitor(db, org, user, c.id, description="Updated description", is_active=False)
    assert c_up.description == "Updated description"
    assert c_up.is_active is False

    # 4. Record multiple prices across time for trend detection
    p1 = competitors.record_price(
        db, org, user, c.id,
        product_name="Laptop Pro 14",
        price=85000.0,
        currency="INR",
        source_type="manual",
        source_url="https://apexoffice.com/laptop14",
        observed_at=datetime(2026, 10, 1, tzinfo=timezone.utc)
    )
    assert p1.id is not None
    assert p1.price == 85000.0

    p2 = competitors.record_price(
        db, org, user, c.id,
        product_name="Laptop Pro 14",
        price=89000.0,
        currency="INR",
        source_type="web_search",
        source_url="https://apexoffice.com/laptop14-price",
        observed_at=datetime(2026, 10, 15, tzinfo=timezone.utc)
    )
    assert p2.price == 89000.0

    # 5. Price history
    history = competitors.get_price_history(db, org, product_name="Laptop Pro 14")
    assert len(history) == 2
    assert history[0]["price"] == 89000.0  # latest first

    # 6. Price change trends
    trends = competitors.find_price_changes(db, org)
    assert len(trends) == 1
    assert trends[0]["product_name"] == "Laptop Pro 14"
    assert trends[0]["old_price"] == 85000.0
    assert trends[0]["new_price"] == 89000.0
    assert trends[0]["difference"] == 4000.0
    assert trends[0]["difference_pct"] == round((4000.0 / 85000.0) * 100, 2)

    # 7. Compare prices (without internal engine -> no_internal_baseline)
    comp_res = competitors.compare_prices(db, org, eng=None)
    assert comp_res["count"] == 1
    item = comp_res["items"][0]
    assert item["product_name"] == "Laptop Pro 14"
    assert item["competitor_price"] == 89000.0
    assert item["position"] == "no_internal_baseline"

    # 8. Delete competitor
    deleted = competitors.delete_competitor(db, org, user, c.id)
    assert deleted is True
    assert len(competitors.list_competitors(db, org)) == 0
    assert len(competitors.get_price_history(db, org)) == 0


def test_research_normalization_and_dates():
    # Test date extraction
    d1 = R._extract_date({}, "https://news.com/2025/10/31/apple-earnings", "Apple Q4", "snippet text")
    assert d1 == "2025-10-31"

    d2 = R._extract_date({}, "https://example.com/report", "Fiscal Results", "The report published on October 30, 2025 stated revenue.")
    assert "2025" in d2 and "Oct" in d2

    # Test normalization
    assert R._norm_label("annual revenue") == "Revenue"
    assert R._norm_label("total net sales") == "Revenue"
    assert R._norm_label("Net Profit") == "Net Income"
    assert R._norm_label("headcount") == "Employees"

    assert R._norm_unit("$ billion") == "billion USD"
    assert R._norm_unit("billion USD") == "billion USD"
    assert R._norm_unit("crore") == "crore"
    assert R._norm_unit("million USD") == "million USD"

    assert R._norm_period("FY 2025") == "FY2025"
    assert R._norm_period("Fiscal 2025") == "FY2025"
    assert R._norm_period("2025") == "FY2025"
