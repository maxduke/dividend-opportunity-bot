import io
import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from PIL import Image

from src.chart_renderer import build_chart_series_for_snapshot, render_opportunity_chart
from src.metrics import calculate_log_trend_channel
from src.opportunity import OpportunitySnapshot


def _make_hist_df(days: int = 800, start: date = date(2023, 1, 2), growth: float = 0.08):
    dates = pd.bdate_range(start, periods=days)
    t = np.arange(days) / 252.0
    rng = np.random.default_rng(42)
    closes = 1.0 * np.exp(growth * t + 0.05 * np.sin(t * 6.0) + rng.normal(0, 0.015, days))
    df = pd.DataFrame({"收盘": closes, "成交额": [1e7] * days}, index=dates)
    df.attrs["price_basis"] = "qfq"
    df.attrs["price_basis_asof"] = dates[-1].date().isoformat()
    return df


def _make_snapshot(**overrides) -> OpportunitySnapshot:
    base = dict(
        rule_id=1,
        asset_code="515180",
        asset_name="易方达中证红利ETF",
        benchmark_code="000922",
        benchmark_name="中证红利",
        snapshot_at="2026-12-22T14:50:00+08:00",
        price=1.579,
        spot_price=1.579,
        ma200=1.546,
        ma200_deviation=0.0214,
        ma60=1.560,
        low_52w=1.363,
        high_52w=1.662,
        position_52w=0.722,
        drawdown_52w=0.05,
        dividend_yield_used=4.78,
        dividend_yield_percentile=0.65,
        cn10y=1.51,
        dividend_bond_spread=3.27,
        spread_percentile=0.72,
        pb=0.88,
        pb_percentile=0.30,
        rsi14=42.1,
        crowding_ratio=0.92,
        crowding_level="NORMAL",
        dividend_yield_score=13.0,
        spread_score=10.8,
        valuation_score=30.8,
        long_term_score=7.0,
        tactical_score=14.0,
        crowding_score=5.0,
        total_score=56.8,
        level="WATCH",
        scoring_mode="PERCENTILE",
        data_quality="OK",
        technical_price_date="2026-12-22",
        technical_price_basis="qfq_realtime",
        valuation_date="2026-12-21",
        cn10y_date="2026-12-21",
    )
    base.update(overrides)
    return OpportunitySnapshot(**base)


def _assert_valid_png(png_bytes: bytes):
    assert isinstance(png_bytes, bytes)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(png_bytes)) as img:
        assert img.format == "PNG"
        assert img.width >= 800
        assert img.height >= 1000


def test_render_full_trend_channel_chart():
    df = _make_hist_df(800)
    last_date = df.index[-1].date().isoformat()
    last_price = float(df["收盘"].iloc[-1])
    snap = _make_snapshot(
        price=last_price,
        spot_price=last_price,
        technical_price_date=last_date,
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is not None and len(series) == 800
    assert channel is not None and math.isfinite(channel.current_z)
    png = render_opportunity_chart(snap, series, trend_channel=channel)
    _assert_valid_png(png)


def test_render_short_history_fallback_without_channel():
    df = _make_hist_df(300, start=date(2025, 6, 1))
    last_date = df.index[-1].date().isoformat()
    last_price = float(df["收盘"].iloc[-1])
    snap = _make_snapshot(
        price=last_price,
        spot_price=last_price,
        technical_price_date=last_date,
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is not None
    assert channel is None
    png = render_opportunity_chart(snap, series, trend_channel=None)
    _assert_valid_png(png)


def test_render_without_price_series_or_landmarks():
    snap = _make_snapshot(
        price=None,
        spot_price=None,
        ma200=None,
        ma200_deviation=None,
        ma60=None,
        low_52w=None,
        high_52w=None,
        position_52w=None,
        technical_price_basis="unavailable",
        data_quality="DEGRADED",
    )
    png = render_opportunity_chart(snap, None, trend_channel=None)
    _assert_valid_png(png)


def test_render_high_risk_and_drawdown_candidate_model():
    df = _make_hist_df(750)
    last_date = df.index[-1].date().isoformat()
    snap = _make_snapshot(
        price=float(df["收盘"].iloc[-1]),
        spot_price=float(df["收盘"].iloc[-1]),
        technical_price_date=last_date,
        scoring_model="v2_dd_15_10_v1",
        active_model_available=True,
        ma200_score=12.0,
        drawdown_score=6.0,
        drawdown_percentile_252=0.72,
        valuation_score=8.0,
        dividend_yield_percentile=0.05,
        ma200_deviation=0.14,
        crowding_ratio=1.75,
        crowding_level="OVERHEATED",
        total_score=20.0,
        level="NEUTRAL",
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    png = render_opportunity_chart(snap, series, trend_channel=channel)
    _assert_valid_png(png)


def test_render_clustered_ruler_landmarks_no_error():
    snap = _make_snapshot(
        price=1.500,
        spot_price=1.500,
        ma200=1.500,
        ma60=1.501,
        low_52w=1.495,
        high_52w=1.505,
        position_52w=0.5,
        ma200_deviation=0.0,
    )
    png = render_opportunity_chart(snap, None, trend_channel=None)
    _assert_valid_png(png)


def test_build_chart_series_rejects_unadjusted_history():
    df = _make_hist_df(600)
    df.attrs["price_basis"] = "unadjusted_fallback"
    snap = _make_snapshot(technical_price_date=df.index[-1].date().isoformat())
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is None and channel is None


def test_build_chart_series_clips_future_bars_and_applies_snapshot_price():
    df = _make_hist_df(600)
    target_date = df.index[-10].date()
    snap = _make_snapshot(
        price=2.345,
        spot_price=2.345,
        technical_price_date=target_date.isoformat(),
        technical_price_basis="qfq_realtime",
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is not None
    assert series.index.max().date() == target_date
    assert float(series.iloc[-1]) == pytest.approx(2.345)
    assert channel is not None and channel.end_date == target_date


def test_build_chart_series_returns_none_when_technical_basis_unavailable():
    df = _make_hist_df(600)
    snap = _make_snapshot(
        technical_price_date=df.index[-1].date().isoformat(),
        technical_price_basis="unavailable",
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is None and channel is None
