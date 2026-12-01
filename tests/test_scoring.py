from src.metrics import (
    classify_opportunity_level,
    score_dividend_bond_spread,
    score_dividend_yield,
    score_pb,
    total_score,
)


def test_absolute_valuation_boundaries():
    assert score_dividend_yield(2.99) == 0
    assert score_dividend_yield(3.0) == 4
    assert score_dividend_yield(4.0) == 12
    assert score_dividend_yield(5.0) == 20
    assert score_dividend_bond_spread(1.19) == 0
    assert score_dividend_bond_spread(1.2) == 3
    assert score_dividend_bond_spread(3.5) == 15
    assert score_dividend_bond_spread(1.5, ratio=3.1) == 15
    assert score_pb(0.80) == 10
    assert score_pb(1.60) == 0


def test_percentile_scores_keep_fixed_maxima():
    assert score_dividend_yield(5, 0.9) == 18
    assert score_dividend_bond_spread(3, ratio=2.0, spread_percentile=0.8) == 12
    assert score_pb(1.0, 0.2) == 8
    assert total_score(20, 15, 10, 25, 20, 10) == 100


def test_valuation_gate_caps_missing_or_weak_valuation_at_watch():
    assert classify_opportunity_level(100, valuation_available=False) == "WATCH"
    assert classify_opportunity_level(100, valuation_available=True, valuation_score=17.99) == "WATCH"
    assert classify_opportunity_level(100, valuation_available=True, valuation_score=18) == "RARE"
    assert classify_opportunity_level(100, valuation_available=True, stale_valuation=True) == "WATCH"


def test_rare_requires_mature_percentile_and_normal_crowding():
    assert classify_opportunity_level(95, scoring_mode="ABSOLUTE_FALLBACK") == "STRONG"
    assert classify_opportunity_level(95, scoring_mode="MIXED") == "STRONG"
    assert classify_opportunity_level(95, scoring_mode="PERCENTILE") == "RARE"
    assert classify_opportunity_level(95, scoring_mode="PERCENTILE", crowding_ratio=1.60) == "MODERATE"
    assert classify_opportunity_level(95, scoring_mode="NONE") == "WATCH"
