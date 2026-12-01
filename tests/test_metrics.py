import pandas as pd
import pytest

from src.metrics import (
    calculate_52w_drawdown,
    calculate_52w_high,
    calculate_ma200,
    calculate_ma200_deviation,
    calculate_percentile,
    score_drawdown,
    score_ma200,
    score_rsi,
)


def test_ma200_requires_200_valid_closes():
    assert calculate_ma200([1] * 199) is None
    assert calculate_ma200([1] * 200) == 1


def test_ma200_and_deviation_boundaries():
    assert calculate_ma200([10] * 200) == 10
    assert calculate_ma200_deviation(10, 10) == 0
    assert score_ma200(0.10) == 2
    assert score_ma200(0.05) == 2
    assert score_ma200(0) == 5
    assert score_ma200(-0.05) == 10
    assert score_ma200(-0.10) == 20


def test_52_week_requires_252_valid_closes():
    assert calculate_52w_high([1] * 251) is None
    assert calculate_52w_high([1] * 252) == 1
    assert calculate_52w_drawdown(80, 100) == pytest.approx(0.2)


def test_drawdown_boundaries():
    assert score_drawdown(0.0499) == 0
    assert score_drawdown(0.05) == 2
    assert score_drawdown(0.10) == 4
    assert score_drawdown(0.15) == 6
    assert score_drawdown(0.20) == 8
    assert score_drawdown(0.25) == 10


def test_rsi_30_belongs_to_30_40_bucket():
    assert score_rsi(70) == 0
    assert score_rsi(60) == 2
    assert score_rsi(50) == 4
    assert score_rsi(40) == 8
    assert score_rsi(30) == 12
    assert score_rsi(20) == 16
    assert score_rsi(19.99) == 20


def test_percentile_direction_and_ties():
    assert calculate_percentile(6, [3, 4, 5, 6]) == 1
    assert calculate_percentile(3, [3, 4, 5, 6]) == 0.25
    assert calculate_percentile(5, [3, 4, 5, 5, 6]) == 0.7


def test_nan_closes_are_not_valid_observations():
    closes = pd.Series([1] * 199 + [float("nan"), 1])
    assert calculate_ma200(closes) == 1


def test_v2_enhanced_metrics_and_no_lookahead():
    from src.metrics import (
        calculate_crowding_ratio,
        calculate_dividend_bond_ratio,
        calculate_ma60_deviation,
        calculate_relative_strength_60d,
        classify_crowding_level,
    )

    assert calculate_dividend_bond_ratio(4.5, 1.5) == pytest.approx(3.0)
    assert calculate_dividend_bond_ratio(4.5, 0) is None
    assert calculate_dividend_bond_ratio(4.5, -1.0) is None

    closes60 = [100.0] * 59 + [100.0]
    assert calculate_ma60_deviation(90.0, closes60) == pytest.approx(-0.1)
    assert calculate_ma60_deviation(90.0, [100.0] * 59) is None

    # 100 baseline days at 100.0, then 20 recent days at 180.0 => ratio = 1.80
    amounts = [100.0] * 100 + [180.0] * 20
    ratio = calculate_crowding_ratio(amounts)
    assert ratio == pytest.approx(1.80)
    assert classify_crowding_level(ratio) == "OVERHEATED"
    assert classify_crowding_level(1.30) == "ELEVATED"
    assert classify_crowding_level(1.0) == "NORMAL"
    assert classify_crowding_level(0.80) == "LOW"
    assert calculate_crowding_ratio([100.0] * 59) is None

    dates_asset = pd.bdate_range("2026-01-01", periods=65)
    dates_mkt = pd.bdate_range("2026-01-01", periods=90)
    asset_s = pd.Series([1.0] * 64 + [1.1], index=dates_asset)
    # Market rises sharply only AFTER asset's last date; must be ignored!
    mkt_vals = [100.0] * 64 + [120.0] + [9999.0] * 25
    mkt_s = pd.Series(mkt_vals, index=dates_mkt)
    rs = calculate_relative_strength_60d(asset_s, mkt_s, window=60)
    assert rs == pytest.approx(0.10 - 0.20)


def test_v2_scoring_buckets_and_overheated_crowding_gate():
    from src.metrics import (
        classify_opportunity_level_v2,
        score_crowding_v2,
        score_dividend_yield_v2,
        score_ma200_v2,
        score_pb_v2,
        score_rsi14_v2,
        score_spread_or_ratio_v2,
    )

    assert score_dividend_yield_v2(5.2) == 20.0
    assert score_dividend_yield_v2(4.6, percentile=0.8) == 16.0
    assert score_spread_or_ratio_v2(1.5, ratio=3.1) == 15.0
    assert score_pb_v2(0.80) == 10.0
    assert score_pb_v2(1.60) == 0.0
    assert score_pb_v2(1.0, pb_percentile=0.2) == 8.0
    assert score_ma200_v2(-0.12) == 25.0
    assert score_ma200_v2(0.02) == 7.0
    assert score_rsi14_v2(27.0) == 20.0
    assert score_rsi14_v2(50.0) == 8.0
    assert score_crowding_v2(0.70) == 10.0
    assert score_crowding_v2(1.50) == 0.0

    # Normal crowding permits STRONG/RARE; OVERHEATED caps at MODERATE
    assert classify_opportunity_level_v2(90, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=0.9) == "RARE"
    assert classify_opportunity_level_v2(90, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=1.60) == "MODERATE"
    assert classify_opportunity_level_v2(78, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=1.75) == "MODERATE"
    assert classify_opportunity_level_v2(80, valuation_score=15, scoring_mode="PERCENTILE", crowding_ratio=0.9) == "WATCH"


def test_high_risk_warning_and_dca_recommendation():
    from src.metrics import assess_high_risk_warning, recommend_dca_action

    # High valuation + overheated crowding => OVERHEATED_HIGH
    risk1 = assess_high_risk_warning(
        valuation_score=8.0,
        dividend_yield_percentile=0.10,
        ma200_deviation=0.14,
        crowding_ratio=1.65,
        total_score=16.0,
    )
    assert risk1 == "OVERHEATED_HIGH"
    assert recommend_dca_action("NEUTRAL", risk_warning=risk1) == "暂停定投/评估止盈"

    # Low valuation + high MA200 stretch + low total score without overheat => OVERVALUED_HIGH
    risk2 = assess_high_risk_warning(
        valuation_score=8.0,
        dividend_yield_percentile=0.12,
        ma200_deviation=0.12,
        crowding_ratio=1.20,
        total_score=18.0,
    )
    assert risk2 == "OVERVALUED_HIGH"
    assert recommend_dca_action("NEUTRAL", risk_warning=risk2) == "暂停定投/注意回撤"

    # Panic-crash high volume (price below MA200, good valuation) MUST NOT trigger take-profit warning
    assert (
        assess_high_risk_warning(
            valuation_score=38.0,
            dividend_yield_percentile=0.80,
            ma200_deviation=-0.12,
            crowding_ratio=1.80,
            total_score=80.0,
        )
        is None
    )

    # Degraded/NONE mode never fires take-profit warning and reports degraded DCA action
    assert (
        assess_high_risk_warning(
            scoring_mode="NONE",
            valuation_score=0.0,
            ma200_deviation=0.20,
            crowding_ratio=2.0,
            total_score=0.0,
        )
        is None
    )
    assert recommend_dca_action("MODERATE", scoring_mode="NONE") == "数据降级/暂不建议"
    assert recommend_dca_action("NEUTRAL", technical_price_basis="unavailable") == "数据降级/暂不建议"

    # Normal Smart DCA sizing hints
    assert recommend_dca_action("NEUTRAL") == "0.5x/观望"
    assert recommend_dca_action("WATCH") == "1x"
    assert recommend_dca_action("MODERATE") == "1.5x"
    assert recommend_dca_action("STRONG") == "2x"
    assert recommend_dca_action("RARE") == "3x"
