import pandas as pd
import pytest

from src.metrics import (
    calculate_52w_drawdown,
    calculate_52w_high,
    calculate_ma200,
    calculate_ma200_deviation,
    calculate_percentile,
    score_crowding,
    score_ma200,
    score_rsi14,
)


def test_ma200_requires_200_valid_closes():
    assert calculate_ma200([1] * 199) is None
    assert calculate_ma200([1] * 200) == 1


def test_ma200_and_deviation_boundaries():
    assert calculate_ma200([10] * 200) == 10
    assert calculate_ma200_deviation(10, 10) == 0
    assert score_ma200(0.11) == 0
    assert score_ma200(0.05) == 3
    assert score_ma200(0) == 7
    assert score_ma200(-0.05) == 13
    assert score_ma200(-0.09) == 20
    assert score_ma200(-0.10) == 25


def test_52_week_requires_252_valid_closes():
    assert calculate_52w_high([1] * 251) is None
    assert calculate_52w_high([1] * 252) == 1
    assert calculate_52w_drawdown(80, 100) == pytest.approx(0.2)


def test_rsi14_boundaries():
    assert score_rsi14(65) == 0
    assert score_rsi14(55) == 4
    assert score_rsi14(45) == 8
    assert score_rsi14(35) == 14
    assert score_rsi14(28) == 18
    assert score_rsi14(27.9) == 20


def test_crowding_boundaries():
    assert score_crowding(0.70) == 10
    assert score_crowding(0.85) == 8
    assert score_crowding(1.00) == 5
    assert score_crowding(1.20) == 2
    assert score_crowding(1.50) == 0
    assert score_crowding(None) == 0
    assert score_crowding(0) == 0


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


def test_unified_scoring_buckets_and_overheated_crowding_gate():
    from src.metrics import (
        classify_opportunity_level,
        score_crowding,
        score_dividend_bond_spread,
        score_dividend_yield,
        score_ma200,
        score_pb,
        score_rsi14,
    )

    assert score_dividend_yield(5.2) == 20.0
    assert score_dividend_yield(4.6, percentile=0.8) == 16.0
    assert score_dividend_bond_spread(1.5, ratio=3.1) == 15.0
    assert score_pb(0.80) == 10.0
    assert score_pb(1.60) == 0.0
    assert score_pb(1.0, pb_percentile=0.2) == 8.0
    assert score_ma200(-0.12) == 25.0
    assert score_ma200(0.02) == 7.0
    assert score_rsi14(27.0) == 20.0
    assert score_rsi14(50.0) == 8.0
    assert score_crowding(0.70) == 10.0
    assert score_crowding(1.50) == 0.0

    # Normal crowding permits STRONG/RARE; OVERHEATED caps at MODERATE
    assert classify_opportunity_level(90, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=0.9) == "RARE"
    assert classify_opportunity_level(90, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=1.60) == "MODERATE"
    assert classify_opportunity_level(78, valuation_score=40, scoring_mode="PERCENTILE", crowding_ratio=1.75) == "MODERATE"
    assert classify_opportunity_level(80, valuation_score=15, scoring_mode="PERCENTILE", crowding_ratio=0.9) == "WATCH"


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

    # Data quality gating: stale valuation, missing bond yield, missing valuation, insufficient technicals, degraded
    for bad_quality in (
        "STALE_VALUATION",
        "BOND_YIELD_UNAVAILABLE",
        "VALUATION_UNAVAILABLE",
        "INSUFFICIENT_TECHNICAL_HISTORY",
        "DEGRADED",
    ):
        assert (
            assess_high_risk_warning(
                data_quality=bad_quality,
                valuation_score=6.0,
                dividend_yield_percentile=0.05,
                ma200_deviation=0.18,
                crowding_ratio=1.90,
                total_score=10.0,
            )
            is None
        )
        assert recommend_dca_action("NEUTRAL", data_quality=bad_quality) == "数据降级/暂不建议"
        assert recommend_dca_action("STRONG", data_quality=bad_quality) == "数据降级/暂不建议"

    # Cold-start INSUFFICIENT_VALUATION_HISTORY (fresh valuation & bond & full technicals) keeps advice active
    assert (
        assess_high_risk_warning(
            scoring_mode="ABSOLUTE_FALLBACK",
            data_quality="INSUFFICIENT_VALUATION_HISTORY",
            valuation_score=6.0,
            ma200_deviation=0.18,
            crowding_ratio=1.90,
            total_score=10.0,
        )
        == "OVERHEATED_HIGH"
    )
    assert recommend_dca_action("MODERATE", scoring_mode="ABSOLUTE_FALLBACK", data_quality="INSUFFICIENT_VALUATION_HISTORY") == "1.5x"

    # Incomplete valuation components (e.g. missing PB) must not trigger valuation-based OVERVALUED_HIGH,
    # or score-based OVERHEATED_HIGH, while low DY percentile + overheat still triggers OVERHEATED_HIGH.
    assert (
        assess_high_risk_warning(
            valuation_components_complete=False,
            valuation_score=8.0,
            ma200_deviation=0.12,
            crowding_ratio=1.0,
            total_score=17.0,
        )
        is None
    )
    assert (
        assess_high_risk_warning(
            valuation_components_complete=False,
            valuation_score=8.0,
            dividend_yield_percentile=0.50,
            ma200_deviation=0.0298,
            crowding_ratio=1.80,
            total_score=20.0,
        )
        is None
    )
    overheat_by_dy_pct = assess_high_risk_warning(
        valuation_components_complete=False,
        valuation_score=8.0,
        dividend_yield_percentile=0.0038,
        ma200_deviation=0.0298,
        crowding_ratio=1.80,
        total_score=20.0,
    )
    assert overheat_by_dy_pct == "OVERHEATED_HIGH"
    assert recommend_dca_action("NEUTRAL", risk_warning=overheat_by_dy_pct) == "暂停定投/评估止盈"
    assert recommend_dca_action("NEUTRAL", risk_warning=None) == "0.5x/观望"

    # Normal Smart DCA sizing hints
    assert recommend_dca_action("NEUTRAL") == "0.5x/观望"
    assert recommend_dca_action("WATCH") == "1x"
    assert recommend_dca_action("MODERATE") == "1.5x"
    assert recommend_dca_action("STRONG") == "2x"
    assert recommend_dca_action("RARE") == "3x"


def test_stretched_high_warning_and_priority():
    from src.metrics import assess_high_risk_warning, recommend_dca_action

    assert (
        assess_high_risk_warning(
            valuation_score=24.0,
            dividend_yield_percentile=0.45,
            ma200_deviation=0.12,
            crowding_ratio=1.1,
            total_score=40.0,
            trend_channel_z=1.05,
        )
        == "STRETCHED_HIGH"
    )
    assert recommend_dca_action("WATCH", risk_warning="STRETCHED_HIGH") == "暂停定投/等回落"

    # Below MA200 threshold, below Z threshold, missing Z, or degraded data => None
    assert assess_high_risk_warning(ma200_deviation=0.09, trend_channel_z=1.8) is None
    assert assess_high_risk_warning(ma200_deviation=0.12, trend_channel_z=0.99) is None
    assert assess_high_risk_warning(ma200_deviation=0.12, trend_channel_z=None) is None
    assert (
        assess_high_risk_warning(
            ma200_deviation=0.12,
            trend_channel_z=2.0,
            data_quality="STALE_VALUATION",
        )
        is None
    )

    # Priority: OVERHEATED_HIGH > OVERVALUED_HIGH > STRETCHED_HIGH
    assert (
        assess_high_risk_warning(
            valuation_score=8.0,
            ma200_deviation=0.12,
            crowding_ratio=1.7,
            total_score=20.0,
            trend_channel_z=2.0,
        )
        == "OVERHEATED_HIGH"
    )
    assert (
        assess_high_risk_warning(
            valuation_score=8.0,
            ma200_deviation=0.12,
            crowding_ratio=1.1,
            total_score=20.0,
            trend_channel_z=2.0,
        )
        == "OVERVALUED_HIGH"
    )


def test_log_trend_channel_caps_to_trailing_1260_sessions():
    import numpy as np
    from src.metrics import calculate_log_trend_channel

    dates = pd.bdate_range("2019-01-02", periods=1500)
    t = np.arange(1500, dtype=float)
    prices = np.exp(0.0003 * t + 0.05 * np.sin(t / 40.0))
    prices[:240] *= 2.5  # sharply different earlier regime
    series = pd.Series(prices, index=dates)

    ch_full = calculate_log_trend_channel(series)
    ch_tail = calculate_log_trend_channel(series.iloc[-1260:])
    assert ch_full is not None and ch_tail is not None
    assert ch_full.obs_count == 1260
    assert ch_full.current_z == pytest.approx(ch_tail.current_z)
    assert ch_full.start_date == ch_tail.start_date


def test_diagnostic_52w_position_ma200_refs_and_history_summary():
    from src.metrics import (
        calculate_52w_low,
        calculate_52w_position,
        calculate_history_summary,
        calculate_ma200_reference_prices,
    )

    assert calculate_52w_low([1.0] * 251) is None
    assert calculate_52w_low([2.0] + [1.5] * 250 + [1.2]) == pytest.approx(1.2)
    assert calculate_52w_position(1.5, 1.0, 2.0) == pytest.approx(0.5)
    assert calculate_52w_position(0.8, 1.0, 2.0) == pytest.approx(0.0)
    assert calculate_52w_position(2.5, 1.0, 2.0) == pytest.approx(1.0)
    assert calculate_52w_position(1.5, 2.0, 2.0) is None
    assert calculate_52w_position(None, 1.0, 2.0) is None

    refs = calculate_ma200_reference_prices(2.0)
    assert refs == {
        "ma200": pytest.approx(2.0),
        "minus_5": pytest.approx(1.9),
        "minus_10": pytest.approx(1.8),
        "plus_10": pytest.approx(2.2),
    }
    assert calculate_ma200_reference_prices(0) is None
    assert calculate_ma200_reference_prices(None) is None

    assert calculate_history_summary([2.0, 4.0, 6.0]) == (4.0, 2.0, 6.0)
    assert calculate_history_summary([float("nan"), float("inf")]) is None
    assert calculate_history_summary([]) is None


def test_log_trend_channel_exact_fit_and_guards():
    import math
    import numpy as np
    from src.metrics import calculate_log_trend_channel

    # Insufficient obs -> None
    short_dates = pd.bdate_range("2023-01-02", periods=503)
    assert calculate_log_trend_channel(pd.Series([1.0] * 503, index=short_dates)) is None

    # Sufficient obs but < 2 years span -> None (calendar days compressed)
    tight_dates = pd.date_range("2025-01-01", periods=510, freq="D")
    assert calculate_log_trend_channel(pd.Series(np.linspace(1.0, 1.2, 510), index=tight_dates)) is None

    # Exact flat series (zero residual variance) -> None
    flat_dates = pd.bdate_range("2022-01-03", periods=600)
    assert calculate_log_trend_channel(pd.Series([1.5] * 600, index=flat_dates)) is None

    # Exact exponential trend + known alternating residual
    dates = pd.bdate_range("2022-01-03", periods=600)
    t = np.array([(d.date() - dates[0].date()).days / 365.25 for d in dates])
    annual_g = 0.10
    slope = math.log(1.0 + annual_g)
    eps = np.where(np.arange(600) % 2 == 0, 0.05, -0.05)
    prices = np.exp(slope * t + eps)
    ch = calculate_log_trend_channel(pd.Series(prices, index=dates))
    assert ch is not None
    assert ch.obs_count == 600
    assert ch.annualized_growth == pytest.approx(annual_g, abs=1e-2)
    assert ch.current_z < 0  # last index 599 is odd -> negative residual
    assert ch.upper_1.shape == (600,)
    assert ch.lower_2.shape == (600,)
    assert ch.span_years >= 2.0
