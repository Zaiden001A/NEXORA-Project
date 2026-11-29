import uuid
import pytest
from datetime import datetime, timezone
from backend.app.db import init_db, Organization, User, Membership, session, Recommendation, Competitor, CompetitorPrice
from backend.app import decisions, competitors, security


@pytest.fixture
def test_setup():
    init_db()
    db = session()
    uid = uuid.uuid4().hex[:8]
    user = User(email=f"analyst_{uid}@example.com", name="Lead Analyst", password_hash=security.hash_password("Pass123!"))
    db.add(user)
    db.flush()
    org = Organization(name=f"Retail Global Corp {uid}", currency="USD")
    db.add(org)
    db.flush()
    mem = Membership(org_id=org.id, user_id=user.id, role="owner")
    db.add(mem)
    db.commit()
    yield db, org, user
    db.close()


def test_competitor_lifecycle(test_setup):
    db, org, user = test_setup
    
    # 1. Add competitor
    comp = competitors.add_competitor(db, org, user, name="Competitor Alpha", domain="alpha.example.com", description="Direct rival")
    assert comp.id is not None
    assert comp.name == "Competitor Alpha"
    assert comp.is_active is True

    # 2. Update competitor
    comp = competitors.update_competitor(db, org, user, comp.id, name="Alpha Corp Inc")
    assert comp.name == "Alpha Corp Inc"

    # 3. Log prices
    p1 = competitors.record_price(
        db, org, user, competitor_id=comp.id,
        product_name="Ultra Desk Ergonomic",
        price=320.00,
        currency="USD",
        source_type="manual"
    )
    assert p1.id is not None
    assert p1.price == 320.00

    # 4. History check
    history = competitors.get_price_history(db, org, product_name="Ultra Desk")
    assert len(history) == 1
    assert history[0]["price"] == 320.00
    assert history[0]["competitor_name"] == "Alpha Corp Inc"

    # 5. Log price change and verify detection
    p2 = competitors.record_price(
        db, org, user, competitor_id=comp.id,
        product_name="Ultra Desk Ergonomic",
        price=299.00,
        currency="USD",
        source_type="feed"
    )
    changes = competitors.find_price_changes(db, org)
    assert len(changes) == 1
    assert changes[0]["product_name"] == "Ultra Desk Ergonomic"
    assert changes[0]["old_price"] == 320.00
    assert changes[0]["new_price"] == 299.00
    assert changes[0]["difference"] == -21.00
    assert changes[0]["difference_pct"] == round((-21.00 / 320.00) * 100, 2)


def test_recommendation_outcome_tracking(test_setup):
    db, org, user = test_setup

    rec = decisions.add(
        db, org,
        title="Renegotiate Tier-1 Packaging Vendor Terms",
        rationale="Packaging costs rose 14% over Q3 without volume increase.",
        benefit="Projected 3-5% margin improvement.",
        effort="medium",
        kind="measured"
    )
    assert rec.status == "proposed"

    # 1. Decision -> Accepted
    decisions.decide(db, org, user, rec, "accepted")
    assert rec.status == "accepted"

    # 2. Transition to in_progress
    decisions.mark_in_progress(db, org, user, rec)
    assert rec.status == "in_progress"

    # 3. Mark implemented with target KPI
    decisions.mark_implemented(
        db, org, user, rec,
        target_metric="gross_margin",
        expected_outcome="Improve gross margin by 300 basis points"
    )
    assert rec.status == "implemented"
    assert rec.target_metric == "gross_margin"
    assert rec.implemented_at is not None

    # 4. Evaluate outcome with pre/post metrics
    decisions.evaluate_outcome(
        db, org, user, rec,
        text="Successfully renegotiated contract lowering unit packaging by $0.40.",
        rating="helpful",
        metric_before=0.28,
        metric_after=0.31,
        notes="Verified in October accounting statements."
    )

    assert rec.outcome_rating == "helpful"
    assert rec.metric_before == 0.28
    assert rec.metric_after == 0.31
    assert rec.metric_change_pct == 10.71  # (0.31 - 0.28)/0.28 * 100
    assert decisions.MANDATORY_CORRELATION_CAUSATION_NOTE in rec.outcome_notes

    st = decisions.stats(db, org)
    assert st["implemented"] == 1
    assert st["helpful"] == 1
    assert st["outcomes_recorded"] == 1
