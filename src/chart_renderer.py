# -*- coding: utf-8 -*-

"""Headless OO-Matplotlib diagnostic chart renderer for Opportunity snapshots."""

from __future__ import annotations

import io
import logging
import math
import threading
from datetime import date
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import matplotlib
import matplotlib.dates as mdates
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties, fontManager
from matplotlib.lines import Line2D
from matplotlib.patches import FancyBboxPatch
import numpy as np
import pandas as pd

from .config import (
    CHART_FONT_PATH,
    DATA_QUALITY_LABELS,
    HIGH_RISK_WARNING_LABELS,
    OPPORTUNITY_LEVEL_LABELS,
    SCORING_MODE_LABELS,
)
from .metrics import (
    LogTrendChannel,
    calculate_52w_high,
    calculate_52w_low,
    calculate_log_trend_channel,
    calculate_ma,
    calculate_ma200,
    calculate_ma200_reference_prices,
    score_crowding,
    score_ma200,
    score_pb,
    score_rsi14,
)
from .opportunity import (
    OpportunitySnapshot,
    _normalized_model,
    snapshot_dca_action,
    snapshot_key_drivers,
    snapshot_risk_warning,
)
from .scoring_config import DRAWDOWN_CANDIDATE_MODELS

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

matplotlib.rcParams["axes.unicode_minus"] = False

_CJK_FONT_CANDIDATES = (
    "WenQuanYi Zen Hei",
    "WenQuanYi Micro Hei",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "Source Han Sans CN",
    "PingFang SC",
    "Hiragino Sans GB",
    "Microsoft YaHei",
    "SimHei",
    "Droid Sans Fallback",
)

_CACHED_FONT_SPEC: Optional[tuple[str, str]] = None  # (kind: 'path'|'family', value)
_FONT_WARNED = False
_FONT_LOCK = threading.Lock()

_CHART_CROWDING_LABELS = {
    "LOW": "低拥挤",
    "NORMAL": "正常",
    "ELEVATED": "偏热",
    "OVERHEATED": "过热",
}

# Theme palette (warm light canvas inspired by clean mobile dashboard cards)
_BG_CANVAS = "#FAF9F6"
_BG_CARD = "#FFFFFF"
_BORDER = "#E5E7EB"
_TEXT_PRIMARY = "#1F2937"
_TEXT_SECONDARY = "#6B7280"
_TEXT_MUTED = "#9CA3AF"
_COLOR_PRICE = "#C2410C"       # warm terracotta
_COLOR_TREND = "#374151"       # charcoal dashed
_COLOR_BAND_1 = "#FDBA74"      # soft amber 1σ
_COLOR_BAND_2 = "#FED7AA"      # lighter peach 2σ
_COLOR_MA200 = "#7C3AED"       # purple
_COLOR_MA60 = "#059669"        # emerald
_COLOR_HIGH = "#DC2626"        # red (overheated / +2σ)
_COLOR_LOW = "#16A34A"         # green (dip / -2σ)
_COLOR_ACCENT = "#2563EB"      # blue
_COLOR_BAR_BG = "#F3F4F6"

_LEVEL_COLORS = {
    "NEUTRAL": ("#6B7280", "#F3F4F6"),
    "WATCH": ("#B45309", "#FEF3C7"),
    "MODERATE": ("#15803D", "#DCFCE7"),
    "STRONG": ("#047857", "#D1FAE5"),
    "RARE": ("#B91C1C", "#FEE2E2"),
}


def _resolve_font_properties(
    *,
    size: float = 10.0,
    weight: str = "normal",
) -> FontProperties:
    """Resolve a CJK-capable FontProperties without crashing on minimal hosts."""
    global _CACHED_FONT_SPEC, _FONT_WARNED

    with _FONT_LOCK:
        if _CACHED_FONT_SPEC is None:
            if CHART_FONT_PATH:
                custom = Path(CHART_FONT_PATH).expanduser()
                if custom.is_file():
                    _CACHED_FONT_SPEC = ("path", str(custom))
                else:
                    logger.warning("CHART_FONT_PATH 指向的字体文件不存在: %s", CHART_FONT_PATH)

        if _CACHED_FONT_SPEC is None:
            available = {f.name: f.name for f in fontManager.ttflist}
            for candidate in _CJK_FONT_CANDIDATES:
                if candidate in available:
                    _CACHED_FONT_SPEC = ("family", candidate)
                    break

        if _CACHED_FONT_SPEC is None:
            for font_entry in fontManager.ttflist:
                lowered = font_entry.name.lower()
                if any(token in lowered for token in ("cjk", "han sans", "wenquanyi", "wqy", "yahei", "simhei", "pingfang")):
                    _CACHED_FONT_SPEC = ("family", font_entry.name)
                    break

        if _CACHED_FONT_SPEC is None:
            if not _FONT_WARNED:
                logger.warning("未检测到可用中文字体，图表将回退至 DejaVu Sans（中文可能显示为方块）。")
                _FONT_WARNED = True
            _CACHED_FONT_SPEC = ("family", "DejaVu Sans")

        kind, value = _CACHED_FONT_SPEC
    if kind == "path":
        return FontProperties(fname=value, size=size, weight=weight)
    return FontProperties(family=value, size=size, weight=weight)


def _finite(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _fmt(value: Optional[float], digits: int = 2, suffix: str = "", signed: bool = False) -> str:
    num = _finite(value)
    if num is None:
        return "暂无"
    fmt = f"{{:{'+' if signed else ''}.{digits}f}}{{}}"
    return fmt.format(num, suffix)


def price_display_info(snapshot: OpportunitySnapshot) -> tuple[str, Optional[float], Optional[str]]:
    """Return (label, price_value, ruler_label) strictly matching ``technical_price_basis``."""
    basis = snapshot.technical_price_basis
    spot = _finite(snapshot.spot_price)
    tech = _finite(snapshot.price)
    if basis == "qfq_realtime":
        return ("现价", spot if spot is not None else tech, "现价")
    if basis == "qfq_history_close":
        return ("历史收盘价", tech, "历史收盘")
    if spot is not None:
        return ("参考现价", spot, None)
    return ("技术价", None, None)


def degraded_score_labels(snapshot: OpportunitySnapshot) -> tuple[Optional[str], Optional[str]]:
    """Return (badge_tag, notice) for degraded/fallback scores, matching detail view conditions."""
    is_v2_fallback = getattr(snapshot, "active_model_available", None) is False
    is_partial = snapshot.technical_price_basis == "unavailable"
    model_name = snapshot.scoring_model or "候选模型"
    if is_v2_fallback and is_partial:
        return (
            "V2降级·部分评分",
            f"V2 降级评分（{model_name} 回撤不可用，仅供诊断） · 部分评分（不含 MA200/RSI14/拥挤度）",
        )
    if is_v2_fallback:
        return (
            "V2降级·仅供诊断",
            f"V2 降级评分（{model_name} 回撤不可用，仅供诊断）",
        )
    if is_partial:
        return (
            "部分评分",
            "部分评分（复权历史不可用，不含 MA200/RSI14/拥挤度）",
        )
    return (None, None)


_BASIS_CHECK_REL_TOL = 1e-3
_HISTORY_CLOSE_REL_TOL = 1e-4


def build_chart_series_for_snapshot(
    snapshot: OpportunitySnapshot,
    hist_df: Optional[pd.DataFrame],
) -> tuple[Optional[pd.Series], Optional[LogTrendChannel]]:
    """Build a qfq close series aligned to ``snapshot`` and its optional log trend channel.

    Returns ``(None, None)`` when adjustment-basis consistency cannot be confirmed
    (e.g. an ex-dividend event shifted historical qfq prices after an older snapshot).
    """
    if snapshot.technical_price_basis == "unavailable":
        return None, None
    if hist_df is None or hist_df.empty or "收盘" not in hist_df.columns:
        return None, None
    if hist_df.attrs.get("price_basis") != "qfq":
        return None, None

    asof = _parse_iso_date(snapshot.technical_price_date)
    if asof is None:
        return None, None

    raw_closes = pd.to_numeric(hist_df["收盘"], errors="coerce")
    raw_dates = pd.to_datetime(hist_df.index, errors="coerce")
    if getattr(raw_dates, "tz", None) is not None:
        raw_dates = raw_dates.tz_convert(SHANGHAI_TZ)

    frame = pd.DataFrame(
        {
            "date": [ts.date() if pd.notna(ts) else None for ts in raw_dates],
            "close": raw_closes.values,
        }
    ).dropna(subset=["date", "close"])
    frame = frame[frame["close"] > 0]
    if frame.empty:
        return None, None
    frame = frame.drop_duplicates("date", keep="last").sort_values("date")

    basis_asof = _parse_iso_date(hist_df.attrs.get("price_basis_asof"))
    snap_date = _parse_iso_date(snapshot.snapshot_at) or asof
    same_day_basis = basis_asof is not None and basis_asof == snap_date

    frame = frame[frame["date"] <= asof]
    if frame.empty:
        return None, None

    series = pd.Series(
        frame["close"].to_numpy(dtype=float),
        index=pd.to_datetime(frame["date"]),
    )

    snap_price = _finite(snapshot.price)
    asof_ts = pd.Timestamp(asof)
    confirmed_anchors = 0

    if snapshot.technical_price_basis == "qfq_history_close":
        if snap_price is None or snap_price <= 0:
            return None, None
        if asof_ts in series.index:
            hist_close = float(series.loc[asof_ts])
            if abs(hist_close - snap_price) / max(snap_price, 1e-9) > _HISTORY_CLOSE_REL_TOL:
                return None, None
            confirmed_anchors += 1
        elif not same_day_basis:
            return None, None

    candidate = series.copy()
    if (
        snap_price is not None
        and snap_price > 0
        and snapshot.technical_price_basis in {"qfq_realtime", "qfq_history_close"}
    ):
        candidate.loc[asof_ts] = snap_price
        candidate = candidate.sort_index()

    anchor_checks = [
        (snapshot.ma200, calculate_ma200(candidate) if len(candidate) >= 200 else None),
        (snapshot.ma60, calculate_ma(candidate, 60) if len(candidate) >= 60 else None),
        (snapshot.high_52w, calculate_52w_high(candidate) if len(candidate) >= 252 else None),
        (snapshot.low_52w, calculate_52w_low(candidate) if len(candidate) >= 252 else None),
    ]
    for expected_raw, actual_raw in anchor_checks:
        expected = _finite(expected_raw)
        actual = _finite(actual_raw)
        if expected is not None and expected > 0 and actual is not None and actual > 0:
            if abs(actual - expected) / max(abs(expected), 1e-9) > _BASIS_CHECK_REL_TOL:
                return None, None
            confirmed_anchors += 1

    if not same_day_basis and confirmed_anchors == 0:
        return None, None

    trend_channel = calculate_log_trend_channel(candidate)
    return candidate, trend_channel


def _draw_card(fig: Figure, x: float, y: float, w: float, h: float) -> None:
    patch = FancyBboxPatch(
        (x, y),
        w,
        h,
        boxstyle="round,pad=0.008,rounding_size=0.016",
        transform=fig.transFigure,
        facecolor=_BG_CARD,
        edgecolor=_BORDER,
        linewidth=1.0,
        zorder=0,
    )
    fig.add_artist(patch)


def _draw_header(fig: Figure, snapshot: OpportunitySnapshot) -> None:
    _draw_card(fig, 0.035, 0.785, 0.93, 0.185)

    # Left: asset & benchmark identity
    asset_title = f"{snapshot.asset_name or snapshot.asset_code} ({snapshot.asset_code})"
    if len(asset_title) > 28:
        asset_title = asset_title[:27] + "…"
    fig.text(
        0.06, 0.938, asset_title,
        fontproperties=_resolve_font_properties(size=14.5, weight="bold"),
        color=_TEXT_PRIMARY, va="center",
    )

    sub_parts = [f"估值基准：{snapshot.benchmark_name or snapshot.benchmark_code} ({snapshot.benchmark_code})"]
    if snapshot.pricing_asset_code and snapshot.pricing_asset_code != snapshot.asset_code:
        sub_parts.append(f"代理 {snapshot.pricing_asset_code}")
    sub_text = " · ".join(sub_parts)
    if len(sub_text) > 44:
        sub_text = sub_text[:43] + "…"
    fig.text(
        0.06, 0.907, sub_text,
        fontproperties=_resolve_font_properties(size=9.0),
        color=_TEXT_SECONDARY, va="center",
    )

    # Smart DCA / risk / degraded-model notice line
    dca_text = snapshot_dca_action(snapshot)
    risk = snapshot_risk_warning(snapshot)
    badge_tag, degraded_notice = degraded_score_labels(snapshot)
    drivers = None if degraded_notice else snapshot_key_drivers(snapshot)
    if degraded_notice:
        hint_text = degraded_notice
        hint_color = "#B45309"
    else:
        hint_text = f"参考定投：{dca_text}"
        hint_color = _TEXT_SECONDARY
        if risk in HIGH_RISK_WARNING_LABELS:
            risk_badge = {
                "OVERHEATED_HIGH": "高位过热",
                "OVERVALUED_HIGH": "高位偏贵",
                "STRETCHED_HIGH": "趋势高位",
            }.get(risk, "高位风险")
            hint_text += f"  |  {risk_badge}"
            hint_color = _COLOR_HIGH
        elif snapshot.crowding_level == "OVERHEATED":
            hint_text += "  |  拥挤过热（已封顶）"
            hint_color = "#C2410C"
    fig.text(
        0.06, 0.879 if drivers else 0.868, hint_text,
        fontproperties=_resolve_font_properties(size=8.6 if degraded_notice else 9.0, weight="bold" if (risk or degraded_notice) else "normal"),
        color=hint_color, va="center",
    )
    if drivers:
        drivers_text = drivers if len(drivers) <= 68 else drivers[:67] + "…"
        fig.text(
            0.06, 0.850, drivers_text,
            fontproperties=_resolve_font_properties(size=7.6),
            color=_TEXT_PRIMARY, va="center",
        )

    # Right: score badge + level pill (+ degraded tag when applicable)
    level_label = OPPORTUNITY_LEVEL_LABELS.get(snapshot.level, snapshot.level or "中性")
    fg_color, bg_color = _LEVEL_COLORS.get(snapshot.level, _LEVEL_COLORS["NEUTRAL"])
    if badge_tag:
        fg_color, bg_color = ("#B45309", "#FEF3C7")
    badge = FancyBboxPatch(
        (0.755, 0.862), 0.185, 0.088,
        boxstyle="round,pad=0.006,rounding_size=0.014",
        transform=fig.transFigure,
        facecolor=bg_color, edgecolor=fg_color, linewidth=1.2, zorder=1,
    )
    fig.add_artist(badge)
    if badge_tag:
        fig.text(
            0.8475, 0.922, f"{snapshot.total_score:.0f} 分",
            fontproperties=_resolve_font_properties(size=16.5, weight="bold"),
            color=fg_color, ha="center", va="center", zorder=2,
        )
        fig.text(
            0.8475, 0.892, level_label,
            fontproperties=_resolve_font_properties(size=8.8, weight="bold"),
            color=fg_color, ha="center", va="center", zorder=2,
        )
        fig.text(
            0.8475, 0.870, badge_tag,
            fontproperties=_resolve_font_properties(size=7.0, weight="bold"),
            color=fg_color, ha="center", va="center", zorder=2,
        )
    else:
        fig.text(
            0.8475, 0.916, f"{snapshot.total_score:.0f} 分",
            fontproperties=_resolve_font_properties(size=18, weight="bold"),
            color=fg_color, ha="center", va="center", zorder=2,
        )
        fig.text(
            0.8475, 0.880, level_label,
            fontproperties=_resolve_font_properties(size=9.2, weight="bold"),
            color=fg_color, ha="center", va="center", zorder=2,
        )

    # KPI strip at bottom of header card
    price_label, display_price, _ = price_display_info(snapshot)
    if snapshot.technical_price_basis == "qfq_history_close":
        short_date = snapshot.technical_price_date[5:10] if snapshot.technical_price_date and len(snapshot.technical_price_date) >= 10 else None
        kpi_price_label = f"历史收盘({short_date})" if short_date else "历史收盘价"
    else:
        kpi_price_label = price_label
    kpis = [
        (kpi_price_label, _fmt(display_price, 3)),
        ("股息率", _fmt(snapshot.dividend_yield_used, 2, "%")),
        ("股债利差", _fmt(snapshot.dividend_bond_spread, 2, "", signed=True)),
        ("PB", _fmt(snapshot.pb, 2)),
        ("RSI14", _fmt(snapshot.rsi14, 1)),
        ("拥挤度", _fmt(snapshot.crowding_ratio, 2, "x")),
    ]
    strip_y = 0.802
    fig.lines.append(
        Line2D(
            [0.055, 0.945], [0.838, 0.838],
            transform=fig.transFigure, color=_BORDER, linewidth=0.8,
        )
    )
    col_w = 0.89 / len(kpis)
    for idx, (label, val) in enumerate(kpis):
        cx = 0.055 + col_w * (idx + 0.5)
        fig.text(
            cx, strip_y + 0.021, label,
            fontproperties=_resolve_font_properties(size=8.0),
            color=_TEXT_MUTED, ha="center", va="center",
        )
        fig.text(
            cx, strip_y - 0.001, val,
            fontproperties=_resolve_font_properties(size=10.0, weight="bold"),
            color=_TEXT_PRIMARY, ha="center", va="center",
        )


def _draw_trend_panel(
    fig: Figure,
    snapshot: OpportunitySnapshot,
    price_series: Optional[pd.Series],
    trend_channel: Optional[LogTrendChannel],
) -> None:
    _draw_card(fig, 0.035, 0.435, 0.93, 0.325)
    fig.text(
        0.06, 0.738, "价格走势与对数趋势通道",
        fontproperties=_resolve_font_properties(size=11.0, weight="bold"),
        color=_TEXT_PRIMARY, va="center",
    )

    if trend_channel is None and (price_series is None or price_series.empty):
        placeholder_msg = (
            "复权历史行情不可用，暂无法绘制走势图"
            if snapshot.technical_price_basis == "unavailable"
            else "复权基准已变化或无法确认与快照一致，已保留快照指标并省略走势与 Z 值"
        )
        fig.text(
            0.5, 0.585, placeholder_msg,
            fontproperties=_resolve_font_properties(size=9.8),
            color=_TEXT_MUTED, ha="center", va="center",
        )
        return

    ax = fig.add_axes([0.095, 0.478, 0.82, 0.228])
    ax.set_facecolor(_BG_CARD)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color(_BORDER)
        ax.spines[spine].set_linewidth(0.8)
    ax.grid(axis="y", color="#F3F4F6", linewidth=0.8, zorder=0)

    if trend_channel is not None:
        x_dates = pd.to_datetime(trend_channel.dates)
        y_prices = trend_channel.prices

        ax.fill_between(
            x_dates, trend_channel.lower_2, trend_channel.upper_2,
            color=_COLOR_BAND_2, alpha=0.35, label="±2σ", zorder=1,
        )
        ax.fill_between(
            x_dates, trend_channel.lower_1, trend_channel.upper_1,
            color=_COLOR_BAND_1, alpha=0.32, label="±1σ", zorder=2,
        )
        ax.plot(
            x_dates, trend_channel.trend,
            color=_COLOR_TREND, linestyle="--", linewidth=1.1, label="趋势线", zorder=3,
        )
        ax.plot(x_dates, y_prices, color=_COLOR_PRICE, linewidth=1.35, label="前复权", zorder=4)

        # Rolling MA200 if enough data
        if len(y_prices) >= 200:
            ma200_line = pd.Series(y_prices).rolling(200).mean().to_numpy()
            ax.plot(x_dates, ma200_line, color=_COLOR_MA200, linewidth=0.95, alpha=0.85, label="MA200", zorder=4)

        # Highlight ±2σ outliers
        high_mask = y_prices > trend_channel.upper_2
        low_mask = y_prices < trend_channel.lower_2
        if np.any(high_mask):
            ax.scatter(x_dates[high_mask], y_prices[high_mask], s=14, color=_COLOR_HIGH, zorder=5, label=">+2σ")
        if np.any(low_mask):
            ax.scatter(x_dates[low_mask], y_prices[low_mask], s=14, color=_COLOR_LOW, zorder=5, label="<-2σ")

        # Annotate latest point with Z-score cleanly in right margin space
        last_x = x_dates[-1]
        last_y = float(y_prices[-1])
        ax.scatter([last_x], [last_y], s=28, color=_COLOR_PRICE, edgecolor="white", linewidth=0.8, zorder=6)
        span_days = max((trend_channel.end_date - trend_channel.start_date).days, 60)
        ax.set_xlim(x_dates[0] - pd.Timedelta(days=int(span_days * 0.02)), last_x + pd.Timedelta(days=int(span_days * 0.16)))
        z_color = _COLOR_LOW if trend_channel.current_z <= -1.0 else (_COLOR_HIGH if trend_channel.current_z >= 1.0 else _TEXT_PRIMARY)
        ax.annotate(
            f"{last_y:.3f}\nZ={trend_channel.current_z:+.2f}σ",
            xy=(last_x, last_y),
            xytext=(8, 0),
            textcoords="offset points",
            ha="left",
            va="center",
            fontproperties=_resolve_font_properties(size=7.6, weight="bold"),
            color=z_color,
            bbox=dict(boxstyle="round,pad=0.22", facecolor="white", edgecolor=_BORDER, alpha=0.95),
            zorder=7,
        )

        # Right-side subtitle summary
        meta = (
            f"{trend_channel.start_date.isoformat()} ~ {trend_channel.end_date.isoformat()}"
            f"（{trend_channel.obs_count}日） · 年化 {trend_channel.annualized_growth * 100:+.1f}%"
            f" · ±1σ≈{trend_channel.sigma_pct * 100:.1f}%"
        )
        fig.text(
            0.06, 0.716, meta,
            fontproperties=_resolve_font_properties(size=7.8),
            color=_TEXT_SECONDARY, va="center",
        )
        fig.text(
            0.94, 0.452, "趋势通道仅作诊断参考，不计入评分",
            fontproperties=_resolve_font_properties(size=7.4),
            color=_TEXT_MUTED, ha="right", va="center",
        )
        handles, _ = ax.get_legend_handles_labels()
        legend = ax.legend(
            loc="upper left", ncol=max(1, len(handles)), frameon=False,
            prop=_resolve_font_properties(size=6.8),
            handlelength=1.1, handletextpad=0.35, columnspacing=0.65,
        )
        for text in legend.get_texts():
            text.set_color(_TEXT_SECONDARY)
    else:
        s = price_series.sort_index()
        x_dates = pd.to_datetime(s.index)
        y_prices = s.to_numpy(dtype=float)
        ax.plot(x_dates, y_prices, color=_COLOR_PRICE, linewidth=1.4, label="前复权", zorder=3)
        if len(y_prices) >= 60:
            ma60_line = pd.Series(y_prices).rolling(60).mean().to_numpy()
            ax.plot(x_dates, ma60_line, color=_COLOR_MA60, linewidth=1.0, alpha=0.85, label="MA60", zorder=2)
        if len(y_prices) >= 200:
            ma200_line = pd.Series(y_prices).rolling(200).mean().to_numpy()
            ax.plot(x_dates, ma200_line, color=_COLOR_MA200, linewidth=1.05, alpha=0.9, label="MA200", zorder=2)
        last_x = x_dates[-1]
        last_y = float(y_prices[-1])
        ax.scatter([last_x], [last_y], s=28, color=_COLOR_PRICE, edgecolor="white", linewidth=0.8, zorder=5)
        span_days = max((x_dates[-1] - x_dates[0]).days, 30)
        ax.set_xlim(x_dates[0] - pd.Timedelta(days=int(span_days * 0.02)), last_x + pd.Timedelta(days=int(span_days * 0.14)))
        ax.annotate(
            f"{last_y:.3f}",
            xy=(last_x, last_y),
            xytext=(8, 0),
            textcoords="offset points",
            ha="left",
            va="center",
            fontproperties=_resolve_font_properties(size=7.6, weight="bold"),
            color=_TEXT_PRIMARY,
            bbox=dict(boxstyle="round,pad=0.22", facecolor="white", edgecolor=_BORDER, alpha=0.95),
            zorder=6,
        )
        fig.text(
            0.06, 0.716, "历史不足 2 年或长历史不可用，展示近期走势与均线",
            fontproperties=_resolve_font_properties(size=7.8),
            color=_TEXT_SECONDARY, va="center",
        )
        legend = ax.legend(
            loc="upper left", ncol=3, frameon=False,
            prop=_resolve_font_properties(size=7.2),
        )
        for text in legend.get_texts():
            text.set_color(_TEXT_SECONDARY)

    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=2, maxticks=6))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.tick_params(axis="both", labelsize=7.5, colors=_TEXT_SECONDARY, length=2.5)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(_resolve_font_properties(size=7.5))


def _layout_ruler_labels(
    items: list[tuple[float, str, str, bool]],
    x_min: float,
    x_max: float,
) -> list[tuple[float, float, int, str, str, bool]]:
    """Assign alternating above/below tiers and nudge text positions to reduce overlap."""
    span = max(x_max - x_min, 1e-6)
    min_gap = span * 0.145
    ordered = sorted(items, key=lambda item: item[0])

    # Separate current price so it always gets prominent top placement.
    placed_above: list[float] = []
    placed_below: list[float] = []
    result: list[tuple[float, float, int, str, str, bool]] = []

    for idx, (val, label, color, is_current) in enumerate(ordered):
        if is_current:
            side = 1
        elif idx % 2 == 0:
            side = -1
        else:
            side = 1

        bucket = placed_above if side == 1 else placed_below
        text_x = val
        if bucket and text_x - bucket[-1] < min_gap:
            text_x = bucket[-1] + min_gap
        bucket.append(text_x)
        result.append((val, text_x, side, label, color, is_current))

    # Clamp overflow on the right by shifting the bucket leftward cleanly.
    for side in (1, -1):
        indices = [i for i, row in enumerate(result) if row[2] == side]
        if not indices:
            continue
        limit = x_max + span * 0.03
        for pos in reversed(indices):
            val, tx, s, label, color, is_cur = result[pos]
            if tx > limit:
                tx = limit
                result[pos] = (val, tx, s, label, color, is_cur)
            limit = tx - min_gap

        left_limit = x_min - span * 0.03
        for pos in indices:
            val, tx, s, label, color, is_cur = result[pos]
            if tx < left_limit:
                tx = left_limit
                result[pos] = (val, tx, s, label, color, is_cur)
            left_limit = tx + min_gap

    return result


def _draw_price_ruler(fig: Figure, snapshot: OpportunitySnapshot) -> None:
    _draw_card(fig, 0.035, 0.258, 0.93, 0.155)
    fig.text(
        0.06, 0.391, "一维关键价位标尺",
        fontproperties=_resolve_font_properties(size=11.0, weight="bold"),
        color=_TEXT_PRIMARY, va="center",
    )

    edge_parts = []
    if _finite(snapshot.position_52w) is not None:
        edge_parts.append(f"52周位置 {snapshot.position_52w * 100:.0f}%")
    if _finite(snapshot.ma200_deviation) is not None:
        edge_parts.append(f"MA200偏离 {snapshot.ma200_deviation * 100:+.1f}%")
    if edge_parts:
        fig.text(
            0.94, 0.391, " · ".join(edge_parts),
            fontproperties=_resolve_font_properties(size=8.6, weight="bold"),
            color=_TEXT_SECONDARY, ha="right", va="center",
        )

    landmarks: list[tuple[float, str, str, bool]] = []
    low_52w = _finite(snapshot.low_52w)
    high_52w = _finite(snapshot.high_52w)
    ma200 = _finite(snapshot.ma200)
    ma60 = _finite(snapshot.ma60)
    _, cur_price, ruler_label = price_display_info(snapshot)

    if low_52w is not None:
        landmarks.append((low_52w, f"52周低\n{low_52w:.3f}", _TEXT_SECONDARY, False))
    ma_refs = calculate_ma200_reference_prices(ma200)
    if ma_refs is not None:
        landmarks.append((ma_refs["minus_10"], f"-10%\n{ma_refs['minus_10']:.3f}", _COLOR_LOW, False))
        landmarks.append((ma_refs["minus_5"], f"-5%\n{ma_refs['minus_5']:.3f}", "#10B981", False))
        landmarks.append((ma_refs["ma200"], f"MA200\n{ma_refs['ma200']:.3f}", _COLOR_MA200, False))
    if ma60 is not None:
        landmarks.append((ma60, f"MA60\n{ma60:.3f}", _COLOR_MA60, False))
    if high_52w is not None:
        landmarks.append((high_52w, f"52周高\n{high_52w:.3f}", _TEXT_SECONDARY, False))
    if ruler_label is not None and cur_price is not None and cur_price > 0:
        landmarks.append((cur_price, f"{ruler_label}\n{cur_price:.3f}", _COLOR_PRICE, True))

    if len(landmarks) < 2:
        fig.text(
            0.5, 0.322, "关键价位数据不足，暂无法绘制标尺",
            fontproperties=_resolve_font_properties(size=9.5),
            color=_TEXT_MUTED, ha="center", va="center",
        )
        return

    vals = [item[0] for item in landmarks]
    raw_min, raw_max = min(vals), max(vals)
    pad = max((raw_max - raw_min) * 0.10, raw_min * 0.015, 0.01)
    x_min, x_max = raw_min - pad, raw_max + pad

    ax = fig.add_axes([0.075, 0.270, 0.85, 0.108])
    ax.set_facecolor(_BG_CARD)
    ax.axis("off")
    ax.set_xlim(x_min - (x_max - x_min) * 0.06, x_max + (x_max - x_min) * 0.06)
    ax.set_ylim(-1.25, 1.35)

    # Track bar
    ax.plot([x_min, x_max], [0, 0], color="#E5E7EB", linewidth=7.0, solid_capstyle="round", zorder=1)
    if low_52w is not None and high_52w is not None and high_52w > low_52w:
        ax.plot([low_52w, high_52w], [0, 0], color="#CBD5E1", linewidth=7.0, solid_capstyle="round", zorder=2)

    placed = _layout_ruler_labels(landmarks, x_min, x_max)
    for val, text_x, side, label, color, is_current in placed:
        y_text = 0.62 if side == 1 else -0.62
        ax.plot(
            [val, text_x], [0.08 * side, y_text * 0.72],
            color=color, linewidth=0.9 if is_current else 0.7, alpha=0.8, zorder=3,
        )
        ax.scatter(
            [val], [0],
            s=95 if is_current else 38,
            color=color,
            edgecolor="white",
            linewidth=1.2 if is_current else 0.7,
            zorder=5 if is_current else 4,
        )
        ax.text(
            text_x, y_text, label,
            fontproperties=_resolve_font_properties(size=7.6 if is_current else 7.0, weight="bold" if is_current else "normal"),
            color=color,
            ha="center",
            va="bottom" if side == 1 else "top",
            zorder=6,
        )


def _draw_score_bars(fig: Figure, snapshot: OpportunitySnapshot) -> None:
    _draw_card(fig, 0.035, 0.060, 0.93, 0.178)
    is_v2_fallback = getattr(snapshot, "active_model_available", None) is False
    is_partial = snapshot.technical_price_basis == "unavailable"
    if is_v2_fallback and is_partial:
        bars_title = "因子得分拆解（V2 降级诊断 · 部分评分）"
    elif is_v2_fallback:
        bars_title = "因子得分拆解（V2 降级诊断）"
    elif is_partial:
        bars_title = "因子得分拆解（部分评分）"
    else:
        bars_title = "因子得分拆解（总分 100）"
    fig.text(
        0.06, 0.217, bars_title,
        fontproperties=_resolve_font_properties(size=11.0, weight="bold"),
        color=_TEXT_PRIMARY, va="center",
    )
    tech_subtotal = (
        float(snapshot.long_term_score or 0)
        + float(snapshot.tactical_score or 0)
        + float(snapshot.crowding_score or 0)
    )
    fig.text(
        0.94, 0.217,
        f"估值 {snapshot.valuation_score:.0f}/45 · 技术与拥挤 {tech_subtotal:.0f}/55",
        fontproperties=_resolve_font_properties(size=8.4, weight="bold"),
        color=_TEXT_SECONDARY, ha="right", va="center",
    )

    pb_pts = score_pb(snapshot.pb, snapshot.pb_percentile)
    rsi_pts = score_rsi14(snapshot.rsi14)
    crowd_pts = score_crowding(snapshot.crowding_ratio)

    dy_note = _fmt(snapshot.dividend_yield_used, 2, "%")
    if _finite(snapshot.dividend_yield_percentile) is not None:
        dy_note += f" (P{snapshot.dividend_yield_percentile * 100:.0f})"
    spread_note = _fmt(snapshot.dividend_bond_spread, 2, "", signed=True)
    if _finite(snapshot.spread_percentile) is not None:
        spread_note += f" (P{snapshot.spread_percentile * 100:.0f})"
    pb_note = _fmt(snapshot.pb, 2)
    if _finite(snapshot.pb_percentile) is not None:
        pb_note += f" (P{snapshot.pb_percentile * 100:.0f})"
    ma_note = _fmt(None if snapshot.ma200_deviation is None else snapshot.ma200_deviation * 100, 1, "%", signed=True)
    rsi_note = _fmt(snapshot.rsi14, 1)
    crowd_note = _fmt(snapshot.crowding_ratio, 2, "x")
    if snapshot.crowding_level:
        crowd_label = _CHART_CROWDING_LABELS.get(snapshot.crowding_level, "")
        if crowd_label:
            crowd_note += f" {crowd_label}"

    rows: list[tuple[str, float, float, str, bool]] = [
        ("股息率", float(snapshot.dividend_yield_score or 0), 20.0, dy_note, False),
        ("股债利差/比值", float(snapshot.spread_score or 0), 15.0, spread_note, False),
        ("PB 估值", float(pb_pts), 10.0, pb_note, False),
    ]

    cand_spec = DRAWDOWN_CANDIDATE_MODELS.get(_normalized_model(snapshot.scoring_model))
    if (
        cand_spec is not None
        and snapshot.ma200_score is not None
        and snapshot.drawdown_score is not None
        and getattr(snapshot, "active_model_available", None) is not False
    ):
        dd_note = _fmt(
            None if snapshot.drawdown_percentile_252 is None else snapshot.drawdown_percentile_252 * 100,
            0, "%分位",
        )
        rows.append(("MA200 位置", float(snapshot.ma200_score), float(cand_spec["ma200_weight"]), ma_note, False))
        rows.append(("回撤分位", float(snapshot.drawdown_score), float(cand_spec["dd_weight"]), dd_note, False))
    else:
        rows.append(("MA200 位置", float(score_ma200(snapshot.ma200_deviation)), 25.0, ma_note, False))

    rows.append(("RSI14 节奏", float(rsi_pts), 20.0, rsi_note, False))
    rows.append(("交易拥挤度", float(crowd_pts), 10.0, crowd_note, snapshot.crowding_level == "OVERHEATED"))

    ax = fig.add_axes([0.21, 0.073, 0.50, 0.128])
    ax.set_facecolor(_BG_CARD)
    ax.axis("off")
    n = len(rows)
    ax.set_xlim(0, 1.0)
    ax.set_ylim(-0.5, n - 0.5)

    for idx, (label, pts, maximum, detail, is_overheated) in enumerate(reversed(rows)):
        ratio = max(0.0, min(1.0, pts / maximum)) if maximum > 0 else 0.0
        if detail == "暂无":
            bar_color = _COLOR_BAR_BG
            detail_color = _TEXT_MUTED
            detail_weight = "normal"
        elif is_overheated:
            bar_color = _COLOR_HIGH
            detail_color = _COLOR_HIGH
            detail_weight = "bold"
        elif ratio >= 0.65:
            bar_color = "#15803D"
            detail_color = _TEXT_PRIMARY
            detail_weight = "normal"
        elif ratio <= 0.30:
            bar_color = "#F59E0B"
            detail_color = _COLOR_PRICE
            detail_weight = "bold"
        else:
            bar_color = _COLOR_ACCENT
            detail_color = "#4B5563"
            detail_weight = "normal"
        # Background track
        ax.barh(idx, 1.0, height=0.52, color=_COLOR_BAR_BG, edgecolor="none", zorder=1)
        if ratio > 0:
            ax.barh(idx, ratio, height=0.52, color=bar_color, alpha=0.90, edgecolor="none", zorder=2)

        ax.text(
            -0.025, idx, label,
            transform=ax.get_yaxis_transform(),
            fontproperties=_resolve_font_properties(size=8.2),
            color=_TEXT_PRIMARY, ha="right", va="center",
        )
        score_text = f"{pts:.1f}/{maximum:g}" if abs(pts - round(pts)) >= 0.05 else f"{pts:.0f}/{maximum:g}"
        ax.text(
            1.025, idx, f"{score_text}   {detail}",
            transform=ax.get_yaxis_transform(),
            fontproperties=_resolve_font_properties(size=7.6, weight=detail_weight),
            color=detail_color, ha="left", va="center",
        )


def _draw_footer(fig: Figure, snapshot: OpportunitySnapshot) -> None:
    mode_label = SCORING_MODE_LABELS.get(snapshot.scoring_mode, snapshot.scoring_mode or "暂无")
    quality_label = DATA_QUALITY_LABELS.get(snapshot.data_quality, snapshot.data_quality or "暂无")
    left_text = (
        f"日期：技术 {snapshot.technical_price_date or '暂无'}"
        f" · 估值 {snapshot.valuation_date or '暂无'}"
        f" · 国债 {snapshot.cn10y_date or '暂无'}"
        f"   |   模式：{mode_label} · 质量：{quality_label}"
    )
    fig.text(
        0.045, 0.028, left_text,
        fontproperties=_resolve_font_properties(size=7.2),
        color=_TEXT_MUTED, va="center",
    )
    fig.text(
        0.955, 0.028, "量化监控信号，非投资建议",
        fontproperties=_resolve_font_properties(size=7.2),
        color=_TEXT_MUTED, ha="right", va="center",
    )


def render_opportunity_chart(
    snapshot: OpportunitySnapshot,
    price_series: Optional[pd.Series] = None,
    *,
    trend_channel: Optional[LogTrendChannel] = None,
) -> bytes:
    """Render a portrait PNG diagnostic card for ``snapshot`` using OO Matplotlib."""
    fig = Figure(figsize=(7.6, 9.8), dpi=150, facecolor=_BG_CANVAS)
    try:
        FigureCanvasAgg(fig)
        _draw_header(fig, snapshot)
        _draw_trend_panel(fig, snapshot, price_series, trend_channel)
        _draw_price_ruler(fig, snapshot)
        _draw_score_bars(fig, snapshot)
        _draw_footer(fig, snapshot)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=150, facecolor=_BG_CANVAS)
        return buf.getvalue()
    finally:
        fig.clear()
