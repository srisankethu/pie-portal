"""Management pricing engine + margin guardrails."""
from __future__ import annotations

import pytest

from app import pricing
from app.commercial.config import CommercialThresholds
from app.commercial.money import rate


def test_recommend_hits_target_margin():
    rec = pricing.recommend_price(cost=760, family="turning_insert")
    # default target 0.24 -> 760 / 0.76 = 1000
    assert rec == 1000
    assert abs(pricing.margin_pct(rec, 760) - 0.24) < 0.01


def test_family_target_overrides_default():
    # drills target 0.28 -> 720 / 0.72 = 1000
    assert pricing.recommend_price(cost=720, family="solid_carbide_drill") == 1000


def test_below_floor_flag():
    econ = pricing.compute_economics(cost=95, list_price=100, quoted=100, family=None)
    # margin 5% < 15% floor
    assert econ.below_floor is True
    econ2 = pricing.compute_economics(cost=70, list_price=100, quoted=100, family=None)
    assert econ2.below_floor is False


def test_within_authority_band():
    assert pricing.within_authority(requested=97, recommended=100) is True   # -3%
    assert pricing.within_authority(requested=90, recommended=100) is False  # -10%
    assert pricing.within_authority(requested=None, recommended=100) is False


def test_unpriceable_line():
    assert pricing.recommend_price(None, None) is None
    econ = pricing.compute_economics(cost=None, list_price=None, quoted=None, family=None)
    assert econ.below_floor is False


# ── cheap items, where a rupee is most of the price ─────────────────────────
def test_the_recommended_rate_is_never_one_the_policy_would_refuse():
    """The nearest ₹5 to ₹12.49 is ₹10, which made 5% on a cost of ₹9.49 — and
    the screen offered it as the fix for a thin line."""
    th = CommercialThresholds()
    for paise in range(5, 20_000, 7):
        cost = paise / 100
        rec = pricing.recommend_price(cost, None, th)
        econ = pricing.compute_economics(cost, None, rec, None, th)
        assert rec > 0, cost
        assert not econ.below_floor, (cost, rec, econ.margin)


def test_a_cheap_item_is_recommended_at_its_target_not_at_the_next_five():
    # 1.50 / 0.76 = 1.9737. Not 0, and not ₹5 for a ₹1.97 screw.
    assert pricing.recommend_price(1.50, None) == 1.98
    assert pricing.recommend_price(9.49, None) == 12.49
    # Where the increment does no harm, it still applies.
    assert pricing.recommend_price(46.2, None) == 60


def test_a_family_target_under_the_review_floor_is_still_recommended():
    th = CommercialThresholds(target_margin_by_family=(("clearance", 0.13),),
                              min_margin=0.12, margin_floor=0.15)
    assert pricing.recommend_price(870, "clearance", th) == 1000


def test_a_multiple_of_the_increment_carries_no_binary_residue():
    th = CommercialThresholds(price_rounding_increment=0.05)
    assert pricing.recommend_price(9.0, None, th) == 11.85


@pytest.mark.parametrize("price, pct, expect", [
    (12.40, 10, 11.16), (1.40, 3, 1.36), (0.40, 10, 0.36), (0.45, 10, 0.41),
    (46.5, 10, 41.85), (300, 10, 270), (12.40, 0, 12.40), (12.40, 100, 0),
])
def test_a_discount_is_taken_to_the_paisa(price, pct, expect):
    assert pricing.discounted(price, pct) == expect


def test_a_unit_price_in_a_sentence_keeps_its_paise():
    assert rate(12.4, "INR") == "₹12.40"
    assert rate(5480, "INR") == "₹5,480"
    assert rate(123456.5, "INR") == "₹1,23,456.50"
    assert rate(0.45, "USD") == "$0.45"
    assert rate(None, "INR") == "unknown"
