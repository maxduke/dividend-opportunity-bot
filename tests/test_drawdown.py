from datetime import date, timedelta

import pandas as pd
import pytest

from src.drawdown import (
    build_drawdown_features,
    build_drawdown_features_batch,
    calculate_drawdown_percentile,
    calculate_max_drawdown,
    evaluate_drawdown_candidate,
    rolling_current_drawdown,
    score_drawdown_percentile,
)
from src.market import CHINA_CALENDAR


def _xshg_dates(count: int, end: str = "2026-12-04") -> list[date]:
    days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2018-01-01", end_date=end)]
    assert len(days) >= count
    return days[-count:]


def test_golden_current_and_max_drawdown_examples():
    d4 = pd.date_range("2026-01-01", periods=4, freq="D")
    s1 = pd.Series([100.0, 120.0, 90.0, 108.0], index=d4.date)
    cd1 = rolling_current_drawdown(s1, window=4)
    mdd1 = calculate_max_drawdown(s1, window=4)
    assert cd1.iloc[-1] == pytest.approx(0.10)
    assert mdd1.value == pytest.approx(0.25)
    assert mdd1.peak_date == date(2026, 1, 2)
    assert mdd1.trough_date == date(2026, 1, 3)

    d3 = pd.date_range("2026-01-01", periods=3, freq="D")
    s2 = pd.Series([80.0, 100.0, 120.0], index=d3.date)
    assert rolling_current_drawdown(s2, window=3).iloc[-1] == pytest.approx(0.0)
    mdd2 = calculate_max_drawdown(s2, window=3)
    assert mdd2.value == pytest.approx(0.0)
    assert mdd2.peak_date is None
    assert mdd2.trough_date is None

    # Chronology check: 70 -> 100 -> 90 is 10% (from peak 100 to trough 90), NOT 30%.
    s3 = pd.Series([70.0, 100.0, 90.0], index=d3.date)
    mdd3 = calculate_max_drawdown(s3, window=3)
    assert mdd3.value == pytest.approx(0.10)
    assert mdd3.peak_date == date(2026, 1, 2)
    assert mdd3.trough_date == date(2026, 1, 3)


def test_golden_percentile_and_n_minus_one_unavailable():
    ref = [0.0, 0.1, 0.1, 0.2]
    assert calculate_drawdown_percentile(0.1, ref) == pytest.approx(0.5)
    assert calculate_drawdown_percentile(0.25, ref) == pytest.approx(1.0)
    assert calculate_drawdown_percentile(0.0, [0.0, 0.0, 0.0, 0.0]) == pytest.approx(0.5)
    assert score_drawdown_percentile(0.5, 0.0) == 0.0

    d2 = pd.date_range("2026-01-01", periods=2, freq="D")
    s_short = pd.Series([100.0, 90.0], index=d2.date)
    assert pd.isna(rolling_current_drawdown(s_short, window=3).iloc[-1])
    assert calculate_max_drawdown(s_short, window=3).value is None


@pytest.mark.parametrize(
    ("q", "cd", "expected"),
    [
        (0.0, 0.01, 0.0),
        (0.2999, 0.05, 0.0),
        (0.30, 0.05, 2.0),
        (0.4999, 0.05, 2.0),
        (0.50, 0.05, 4.0),
        (0.6999, 0.05, 4.0),
        (0.70, 0.05, 6.0),
        (0.8499, 0.05, 6.0),
        (0.85, 0.05, 8.0),
        (0.9499, 0.05, 8.0),
        (0.95, 0.05, 10.0),
        (1.0, 0.05, 10.0),
        (0.99, 0.0, 0.0),
        (0.5, 1e-12, 0.0),
    ],
)
def test_percentile_bucket_boundaries_and_zero_override(q, cd, expected):
    assert score_drawdown_percentile(q, cd) == expected


def test_percentile_tie_tolerance():
    ref = [0.10, 0.10 + 5e-11, 0.20]
    q = calculate_drawdown_percentile(0.10, ref, tie_tolerance=1e-10)
    assert q == pytest.approx((0 + 0.5 * 2) / 3)


def test_future_bars_appended_do_not_change_earlier_features():
    dates = _xshg_dates(1100)
    closes = [100.0 + (i % 50) * 0.4 - (i % 13) * 0.3 for i in range(1100)]
    cutoff_idx = 1020

    before = build_drawdown_features(
        dates[: cutoff_idx + 1],
        closes[: cutoff_idx + 1],
        price_basis="hfq",
    )

    extended_closes = list(closes)
    for j in range(cutoff_idx + 1, 1100):
        extended_closes[j] = 999.0 if j % 2 == 0 else 1.0
    after = build_drawdown_features(
        dates[: cutoff_idx + 1],
        extended_closes[: cutoff_idx + 1],
        price_basis="hfq",
    )
    assert before == after

    batch_before = build_drawdown_features_batch(dates[: cutoff_idx + 1], closes[: cutoff_idx + 1], price_basis="hfq")
    batch_after = build_drawdown_features_batch(dates, extended_closes, price_basis="hfq")
    assert batch_before[cutoff_idx] == batch_after[cutoff_idx] == before


def test_batch_matches_single_date_point_in_time_exactly():
    dates = _xshg_dates(1050)
    closes = [10.0 + 0.01 * i + (i % 17) * 0.08 for i in range(1050)]
    batch = build_drawdown_features_batch(dates, closes, price_basis="hfq")
    for idx in (59, 119, 251, 500, 755, 1007, 1049):
        single = build_drawdown_features(dates[: idx + 1], closes[: idx + 1], price_basis="hfq")
        assert batch[idx] == single


def test_invalid_inputs_and_calendar_gap_handling():
    dates = _xshg_dates(1020)
    closes = [100.0] * 1020

    # Duplicate date
    dup_dates = list(dates)
    dup_dates[-1] = dup_dates[-2]
    res_dup = build_drawdown_features(dup_dates, closes)
    assert res_dup.drawdown_status == "INVALID_DATA"
    assert res_dup.drawdown_reason == "duplicate-dates"

    # Future date beyond asof
    res_fut = build_drawdown_features(dates, closes, asof_date=dates[-2])
    assert res_fut.drawdown_status == "INVALID_DATA"
    assert res_fut.drawdown_reason == "future-date"

    # Non-positive price
    bad_closes = list(closes)
    bad_closes[500] = 0.0
    res_zero = build_drawdown_features(dates, bad_closes)
    assert res_zero.drawdown_status == "INVALID_DATA"
    assert res_zero.drawdown_reason == "invalid-price"

    # Missing XSHG session inside recent window without suspension evidence
    gap_dates = dates[:900] + dates[901:]
    gap_closes = closes[:900] + closes[901:]
    res_gap = build_drawdown_features(gap_dates, gap_closes)
    assert res_gap.drawdown_status == "INVALID_DATA"
    assert res_gap.drawdown_reason == "calendar-gap-in-window"
    assert res_gap.drawdown_percentile_252 is None

    # Verified market suspension allows continuity
    res_susp = build_drawdown_features(gap_dates, gap_closes, known_suspensions=[dates[900]])
    assert res_susp.drawdown_status == "MATURE_FULL"
    assert res_susp.drawdown_percentile_252 is not None


def test_maturity_gates_and_partial_rare_cap():
    dates = _xshg_dates(1100)
    closes = [120.0 - (i % 30) * 0.5 for i in range(1100)]

    # 755 total bars -> 503 prior CD252 obs (< 504) -> INSUFFICIENT_HISTORY
    insufficient = build_drawdown_features(dates[:755], closes[:755], price_basis="qfq")
    assert insufficient.drawdown_status == "INSUFFICIENT_HISTORY"
    assert insufficient.drawdown_percentile_252 is None
    assert insufficient.max_drawdown_3y is None

    # 756 total bars -> 504 prior CD252 obs -> MATURE_PARTIAL (if span >= 2y)
    # 504 trading sessions spans ~2.07 calendar years.
    partial = build_drawdown_features(dates[:756], closes[:756], price_basis="qfq")
    assert partial.drawdown_status == "MATURE_PARTIAL"
    assert partial.drawdown_ref_count == 504
    assert partial.drawdown_percentile_252 is not None
    assert partial.max_drawdown_3y is not None

    # Partial reference caps candidate level at STRONG instead of RARE.
    shadow_partial = evaluate_drawdown_candidate(
        technical_basis_available=True,
        valuation_score=45.0,
        ma200_deviation=-0.15,
        tactical_score=20.0,
        crowding_score=10.0,
        drawdown_features=partial,
        valuation_available=True,
        stale_valuation=False,
        scoring_mode="PERCENTILE",
    )
    assert shadow_partial.total_score >= 85.0
    assert shadow_partial.level == "STRONG"
    assert shadow_partial.reason == "partial-drawdown-history-rare-cap"

    # 1008 total bars -> 756 prior CD252 obs -> MATURE_FULL (RARE allowed).
    full = build_drawdown_features(dates[:1008], closes[:1008], price_basis="qfq")
    assert full.drawdown_status == "MATURE_FULL"
    assert full.drawdown_ref_count == 756
    shadow_full = evaluate_drawdown_candidate(
        technical_basis_available=True,
        valuation_score=45.0,
        ma200_deviation=-0.15,
        tactical_score=20.0,
        crowding_score=10.0,
        drawdown_features=full,
        valuation_available=True,
        stale_valuation=False,
        scoring_mode="PERCENTILE",
    )
    assert shadow_full.total_score >= 85.0
    assert shadow_full.level == "RARE"


def test_intraday_replace_vs_append_and_fallback_asof():
    dates = _xshg_dates(1020)
    closes = [100.0] * 1020
    # Drop on last completed day vs intraday drop
    closes[-1] = 95.0
    today = dates[-1]
    yesterday = dates[-2]

    # Case A: hist already has partial row for today; intraday quote replaces it,
    # and MDD + reference R_t use completed bars strictly < today (ending at yesterday).
    feat_replace = build_drawdown_features(
        dates,
        closes,
        current_price=80.0,
        current_date=today,
        is_intraday=True,
        price_basis="qfq_realtime",
    )
    feat_append = build_drawdown_features(
        dates[:-1],
        closes[:-1],
        current_price=80.0,
        current_date=today,
        is_intraday=True,
        price_basis="qfq_realtime",
    )
    assert feat_replace.current_drawdown_252 == pytest.approx(0.20)
    assert feat_append.current_drawdown_252 == pytest.approx(0.20)
    assert feat_replace.drawdown_mdd_asof_date == yesterday
    assert feat_append.drawdown_mdd_asof_date == yesterday
    assert feat_replace.drawdown_ref_end == yesterday
    assert feat_append.drawdown_ref_end == yesterday

    # Case B: fallback as of historical close date (not wall clock)
    feat_fallback = build_drawdown_features(
        dates[:-1],
        closes[:-1],
        current_date=yesterday,
        is_intraday=False,
        price_basis="qfq_history_close",
        asof_date=yesterday,
    )
    assert feat_fallback.drawdown_asof_date == yesterday
    assert feat_fallback.drawdown_mdd_asof_date == yesterday
    assert feat_fallback.drawdown_ref_end == dates[-3]


def test_candidate_scoring_unrounded_ma15_and_null_when_missing():
    dates = _xshg_dates(1010)
    closes = [100.0] * 1009 + [90.0]
    feat = build_drawdown_features(dates, closes, price_basis="qfq")

    # score_ma200(-0.02) == 13 -> 0.6 * 13 = 7.8 (not rounded to 8 before total)
    # cd252 = 0.10 -> q = 1.0 -> dd_score = 10.0
    res = evaluate_drawdown_candidate(
        technical_basis_available=True,
        valuation_score=30.0,
        ma200_deviation=-0.02,
        tactical_score=8.0,
        crowding_score=5.0,
        drawdown_features=feat,
        valuation_available=True,
        stale_valuation=False,
        scoring_mode="PERCENTILE",
    )
    assert res.ma200_score == pytest.approx(7.8)
    assert res.drawdown_score == pytest.approx(10.0)
    assert res.total_score == pytest.approx(60.8)

    missing_ma = evaluate_drawdown_candidate(
        technical_basis_available=True,
        valuation_score=30.0,
        ma200_deviation=None,
        tactical_score=8.0,
        crowding_score=5.0,
        drawdown_features=feat,
        valuation_available=True,
        stale_valuation=False,
    )
    assert missing_ma.total_score is None
    assert missing_ma.level is None
    assert missing_ma.reason == "ma200-unavailable"
