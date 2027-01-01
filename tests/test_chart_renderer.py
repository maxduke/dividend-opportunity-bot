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
    closes = df["收盘"]
    last_date = df.index[-1].date().isoformat()
    last_price = float(closes.iloc[-1])
    snap = _make_snapshot(
        price=last_price,
        spot_price=last_price,
        ma200=float(closes.iloc[-200:].mean()),
        ma60=float(closes.iloc[-60:].mean()),
        high_52w=float(closes.iloc[-252:].max()),
        low_52w=float(closes.iloc[-252:].min()),
        snapshot_at=f"{last_date}T14:50:00+08:00",
        technical_price_date=last_date,
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is not None and len(series) == 800
    assert channel is not None and math.isfinite(channel.current_z)
    png = render_opportunity_chart(snap, series, trend_channel=channel)
    _assert_valid_png(png)


def test_render_short_history_fallback_without_channel():
    df = _make_hist_df(300, start=date(2025, 6, 1))
    closes = df["收盘"]
    last_date = df.index[-1].date().isoformat()
    last_price = float(closes.iloc[-1])
    snap = _make_snapshot(
        price=last_price,
        spot_price=last_price,
        ma200=float(closes.iloc[-200:].mean()),
        ma60=float(closes.iloc[-60:].mean()),
        high_52w=float(closes.iloc[-252:].max()),
        low_52w=float(closes.iloc[-252:].min()),
        snapshot_at=f"{last_date}T14:50:00+08:00",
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
    closes = df["收盘"]
    last_date = df.index[-1].date().isoformat()
    snap = _make_snapshot(
        price=float(closes.iloc[-1]),
        spot_price=float(closes.iloc[-1]),
        ma200=float(closes.iloc[-200:].mean()),
        ma60=float(closes.iloc[-60:].mean()),
        high_52w=float(closes.iloc[-252:].max()),
        low_52w=float(closes.iloc[-252:].min()),
        snapshot_at=f"{last_date}T14:50:00+08:00",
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
    clipped = df.loc[df.index.date <= target_date]["收盘"]
    snap = _make_snapshot(
        price=2.345,
        spot_price=2.345,
        ma200=float(pd.concat([clipped.iloc[:-1], pd.Series([2.345])]).iloc[-200:].mean()),
        ma60=float(pd.concat([clipped.iloc[:-1], pd.Series([2.345])]).iloc[-60:].mean()),
        high_52w=float(pd.concat([clipped.iloc[:-1], pd.Series([2.345])]).iloc[-252:].max()),
        low_52w=float(pd.concat([clipped.iloc[:-1], pd.Series([2.345])]).iloc[-252:].min()),
        snapshot_at=f"{target_date.isoformat()}T14:50:00+08:00",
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


def test_cross_ex_dividend_old_snapshot_omits_series_and_trend_channel():
    df = _make_hist_df(800)
    old_date = df.index[-2].date()
    old_close = float(df["收盘"].iloc[-2])
    old_slice = df["收盘"].iloc[:-1]
    snap = _make_snapshot(
        price=old_close,
        spot_price=old_close,
        ma200=float(old_slice.iloc[-200:].mean()),
        ma60=float(old_slice.iloc[-60:].mean()),
        high_52w=float(old_slice.iloc[-252:].max()),
        low_52w=float(old_slice.iloc[-252:].min()),
        snapshot_at=f"{old_date.isoformat()}T15:10:00+08:00",
        technical_price_date=old_date.isoformat(),
        technical_price_basis="qfq_history_close",
    )

    # Unshifted next-day history with matching anchors succeeds.
    series_ok, channel_ok = build_chart_series_for_snapshot(snap, df)
    assert series_ok is not None and channel_ok is not None
    assert float(series_ok.iloc[-1]) == pytest.approx(old_close)

    # Simulate subsequent ex-dividend shifting historical qfq closes down by 0.05.
    shifted = df.copy()
    shifted["收盘"] = shifted["收盘"] - 0.05
    shifted.attrs.update(price_basis="qfq", price_basis_asof=df.index[-1].date().isoformat())
    series_bad, channel_bad = build_chart_series_for_snapshot(snap, shifted)
    assert series_bad is None and channel_bad is None

    # Chart still renders cleanly using persisted snapshot metrics without fabricating Z.
    png = render_opportunity_chart(snap, series_bad, trend_channel=channel_bad)
    _assert_valid_png(png)


def test_price_display_info_and_degraded_labels_match_basis():
    from matplotlib.figure import Figure
    from src.chart_renderer import (
        _draw_header,
        _draw_price_ruler,
        _draw_score_bars,
        degraded_score_labels,
        price_display_info,
    )

    # 1. qfq_history_close distinguishes historical close from spot_price
    hist_snap = _make_snapshot(
        price=1.100,
        spot_price=1.200,
        technical_price_basis="qfq_history_close",
        technical_price_date="2026-09-09",
    )
    assert price_display_info(hist_snap) == ("历史收盘价", 1.100, "历史收盘")
    fig = Figure(figsize=(7.6, 9.8), dpi=150)
    _draw_header(fig, hist_snap)
    _draw_price_ruler(fig, hist_snap)
    all_text = " ".join(t.get_text() for t in fig.texts) + " " + " ".join(
        t.get_text() for ax in fig.axes for t in ax.texts
    )
    assert "历史收盘(09-09)" in all_text
    assert "1.100" in all_text
    assert "1.200" not in all_text
    assert "现价" not in all_text
    fig.clear()

    # 2. unavailable never labels stale price as 现价 and omits ruler point
    unavail_snap = _make_snapshot(
        price=1.100,
        spot_price=1.200,
        technical_price_basis="unavailable",
        active_model_available=False,
        scoring_model="v2_dd_15_10_v1",
    )
    assert price_display_info(unavail_snap) == ("参考现价", 1.200, None)
    badge_tag, notice = degraded_score_labels(unavail_snap)
    assert badge_tag == "V2降级·部分评分"
    assert "v2_dd_15_10_v1" in notice and "部分评分" in notice

    fig2 = Figure(figsize=(7.6, 9.8), dpi=150)
    _draw_header(fig2, unavail_snap)
    _draw_price_ruler(fig2, unavail_snap)
    _draw_score_bars(fig2, unavail_snap)
    all_text2 = " ".join(t.get_text() for t in fig2.texts) + " " + " ".join(
        t.get_text() for ax in fig2.axes for t in ax.texts
    )
    assert "V2降级·部分评分" in all_text2
    assert "V2 降级评分" in all_text2
    assert "v2_dd_15_10_v1" in all_text2
    assert "1.100" not in all_text2
    fig2.clear()

    # 3. V2 fallback only (technical prices available)
    fallback_snap = _make_snapshot(
        active_model_available=False,
        scoring_model="v2_dd_15_10_v1",
    )
    badge_tag3, notice3 = degraded_score_labels(fallback_snap)
    assert badge_tag3 == "V2降级·仅供诊断"
    assert "V2 降级评分" in notice3 and "v2_dd_15_10_v1" in notice3

    # 4. Partial score only
    partial_snap = _make_snapshot(technical_price_basis="unavailable")
    badge_tag4, notice4 = degraded_score_labels(partial_snap)
    assert badge_tag4 == "部分评分"
    assert "部分评分" in notice4


def test_render_full_trend_channel_chart_uses_matching_anchors():
    df = _make_hist_df(800)
    closes = df["收盘"]
    snap = _make_snapshot(
        price=float(closes.iloc[-1]),
        spot_price=float(closes.iloc[-1]),
        ma200=float(closes.iloc[-200:].mean()),
        ma60=float(closes.iloc[-60:].mean()),
        high_52w=float(closes.iloc[-252:].max()),
        low_52w=float(closes.iloc[-252:].min()),
        snapshot_at=f"{df.index[-1].date().isoformat()}T14:50:00+08:00",
        technical_price_date=df.index[-1].date().isoformat(),
    )
    series, channel = build_chart_series_for_snapshot(snap, df)
    assert series is not None and channel is not None
    _assert_valid_png(render_opportunity_chart(snap, series, trend_channel=channel))


def test_trend_legend_single_row_and_score_bar_subtotals():
    from matplotlib.figure import Figure
    from src.chart_renderer import _draw_header, _draw_score_bars, _draw_trend_panel

    df = _make_hist_df(800)
    closes = df["收盘"]
    # Add volatility spikes so both >+2σ and <-2σ legend entries appear
    df_vol = df.copy()
    df_vol.iloc[100, 0] = df_vol.iloc[100, 0] * 1.45
    df_vol.iloc[300, 0] = df_vol.iloc[300, 0] * 0.65
    closes = df_vol["收盘"]
    snap = _make_snapshot(
        price=float(closes.iloc[-1]),
        spot_price=float(closes.iloc[-1]),
        ma200=float(closes.iloc[-200:].mean()),
        ma60=float(closes.iloc[-60:].mean()),
        high_52w=float(closes.iloc[-252:].max()),
        low_52w=float(closes.iloc[-252:].min()),
        valuation_score=39.0,
        dividend_yield_score=16.0,
        spread_score=15.0,
        long_term_score=3.0,
        tactical_score=4.0,
        crowding_score=0.0,
        crowding_ratio=1.59,
        crowding_level="ELEVATED",
        ma200_deviation=0.0865,
        snapshot_at=f"{df_vol.index[-1].date().isoformat()}T14:50:00+08:00",
        technical_price_date=df_vol.index[-1].date().isoformat(),
    )
    series, channel = build_chart_series_for_snapshot(snap, df_vol)
    assert series is not None and channel is not None

    fig = Figure(figsize=(7.6, 9.8), dpi=150)
    _draw_header(fig, snap)
    _draw_trend_panel(fig, snap, series, channel)
    _draw_score_bars(fig, snap)
    legend = fig.axes[0].get_legend()
    handles, _ = fig.axes[0].get_legend_handles_labels()
    assert legend is not None and len(handles) >= 6
    assert legend._ncols == len(handles)
    all_text = " ".join(t.get_text() for t in fig.texts)
    assert "估值 39/45 · 技术与拥挤 7/55" in all_text
    assert "看点：估值偏优(39/45)" in all_text
    fig.clear()


def test_render_stretched_high_warning_badge():
    from matplotlib.figure import Figure
    from src.chart_renderer import _draw_header

    snap = _make_snapshot(
        valuation_score=24.0,
        dividend_yield_percentile=0.45,
        ma200_deviation=0.12,
        crowding_ratio=1.1,
        crowding_level="NORMAL",
        total_score=40.0,
        level="NEUTRAL",
        trend_channel_z=1.35,
    )
    fig = Figure(figsize=(7.6, 9.8), dpi=150)
    _draw_header(fig, snap)
    all_text = " ".join(t.get_text() for t in fig.texts)
    assert "暂停定投/等回落" in all_text
    assert "趋势高位" in all_text
    fig.clear()


def test_price_ruler_matches_high_based_briefing_not_ma_offsets():
    from matplotlib.figure import Figure
    from src.chart_renderer import _draw_price_ruler

    fig = Figure()
    _draw_price_ruler(fig, _make_snapshot(high_52w=1.5, ma200=1.358, price=1.47, drawdown_52w=.02))
    labels = {text.get_text() for text in fig.axes[0].texts}
    assert {"回撤5%\n1.425", "回撤8%\n1.380", "回撤12%\n1.320", "回撤15%\n1.275"} <= labels
    assert "MA200\n1.358" in labels
