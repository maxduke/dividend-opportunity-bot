"""Opportunity evaluation orchestration and alert/snapshot helpers."""

from __future__ import annotations

import html
import json
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

from .config import (
    CROWDING_LEVEL_LABELS,
    CSI_DIVIDEND_YIELD_FIELD,
    DATA_QUALITY_LABELS,
    DRAWDOWN_HISTORY_DAYS,
    DRAWDOWN_STATUS_LABELS,
    ENABLE_DRAWDOWN_DIAGNOSTICS,
    ENABLE_DRAWDOWN_SHADOW,
    HIGH_RISK_WARNING_LABELS,
    KEY_HIST_CACHE,
    KEY_LONG_HIST_CACHE,
    MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
    OPPORTUNITY_ACTIVE_MODEL,
    OPPORTUNITY_ALERT_COOLDOWN_MINUTES,
    OPPORTUNITY_ALERT_THRESHOLD,
    OPPORTUNITY_LEVEL_LABELS,
    OPPORTUNITY_MAX_ALERTS_PER_DAY,
    TECHNICAL_BASIS_LABELS,
    TECHNICAL_HISTORY_DAYS,
    VALUATION_PERCENTILE_LOOKBACK_YEARS,
    VALUATION_PERCENTILE_MIN_OBS,
    VALUATION_PERCENTILE_MIN_SPAN_YEARS,
    VALUATION_SOURCE_LABELS,
    VALUATION_STALE_MAX_TRADING_DAYS,
    SCORING_MODE_LABELS,
    SCORING_MODEL,
)
from .data_fetcher import (
    RealtimeQuote,
    _fetch_all_realtime_quotes,
    build_indicator_close_series,
    calculate_rsi,
    calculate_rsi_wilder,
    get_history_data_cached,
    get_long_history_data_cached,
    history_cache_is_fresh,
    history_dates_are_current,
    long_history_is_usable,
    runtime_history_is_usable,
)
from . import database
from .database import db_execute
from .drawdown import (
    DrawdownFeatures,
    build_drawdown_features,
    evaluate_drawdown_candidate,
)
from .market import ensure_trade_days_loaded, trading_sessions_elapsed
from .presets import get_benchmark_meta, resolve_pricing_asset_code
from .metrics import (
    VALID_ADVICE_DATA_QUALITIES,
    assess_high_risk_warning,
    calculate_52w_drawdown,
    calculate_52w_high,
    calculate_52w_low,
    calculate_52w_position,
    calculate_crowding_ratio,
    calculate_dividend_bond_ratio,
    calculate_history_summary,
    calculate_log_trend_channel,
    calculate_ma,
    calculate_ma200,
    calculate_ma200_deviation,
    calculate_ma200_reference_prices,
    calculate_ma60_deviation,
    calculate_percentile,
    calculate_relative_strength_60d,
    classify_crowding_level,
    classify_opportunity_level,
    is_level_upgrade,
    level_icon,
    recommend_dca_action,
    score_crowding,
    score_dividend_bond_spread,
    score_dividend_yield,
    score_ma200,
    score_pb,
    score_rsi14,
    total_score,
    valid_close_count,
)
from .scoring_config import (
    CROWDING_OVERHEAT_THRESHOLD,
    DRAWDOWN_CANDIDATE_MODELS,
    DRAWDOWN_FEATURE_VERSION,
    DRAWDOWN_SHADOW_MODEL_ID,
)
from .utils import split_message
from .valuation_fetcher import (
    BondCurve,
    get_bond_history,
    get_cached_cn10y,
    get_cached_valuation,
    get_valuation_history,
)

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class OpportunitySnapshot:
    rule_id: int
    asset_code: str
    asset_name: str
    benchmark_code: str
    benchmark_name: str
    snapshot_at: str
    price: Optional[float] = None
    spot_price: Optional[float] = None
    rsi6: Optional[float] = None
    ma200: Optional[float] = None
    ma200_deviation: Optional[float] = None
    high_52w: Optional[float] = None
    drawdown_52w: Optional[float] = None
    low_52w: Optional[float] = None
    position_52w: Optional[float] = None
    ma60: Optional[float] = None
    dy_history_mean: Optional[float] = None
    dy_history_min: Optional[float] = None
    dy_history_max: Optional[float] = None
    spread_history_mean: Optional[float] = None
    spread_history_min: Optional[float] = None
    spread_history_max: Optional[float] = None
    pe1: Optional[float] = None
    pe2: Optional[float] = None
    dividend_yield1: Optional[float] = None
    dividend_yield2: Optional[float] = None
    dividend_yield_used: Optional[float] = None
    dividend_yield_percentile: Optional[float] = None
    cn10y: Optional[float] = None
    dividend_bond_spread: Optional[float] = None
    spread_percentile: Optional[float] = None
    dividend_yield_score: float = 0
    spread_score: float = 0
    valuation_score: float = 0
    long_term_score: float = 0
    tactical_score: float = 0
    total_score: float = 0
    level: str = "NEUTRAL"
    scoring_mode: str = "NONE"
    data_quality: str = "DEGRADED"
    data_notes: list[str] = field(default_factory=list)
    valuation_date: Optional[str] = None
    cn10y_date: Optional[str] = None
    cn10y_source: Optional[str] = None
    technical_price_date: Optional[str] = None
    technical_price_basis: str = "unavailable"
    pb: Optional[float] = None
    pricing_asset_code: Optional[str] = None
    valuation_source: Optional[str] = None
    scoring_model: str = "v2"
    dividend_bond_ratio: Optional[float] = None
    pe_percentile: Optional[float] = None
    pb_percentile: Optional[float] = None
    rsi14: Optional[float] = None
    ma60_deviation: Optional[float] = None
    crowding_ratio: Optional[float] = None
    crowding_level: Optional[str] = None
    relative_strength_60d: Optional[float] = None
    crowding_score: float = 0
    score_delta: Optional[float] = None
    score_delta_reason: Optional[str] = None
    current_drawdown_60: Optional[float] = None
    current_drawdown_120: Optional[float] = None
    max_drawdown_3y: Optional[float] = None
    max_drawdown_3y_peak_date: Optional[str] = None
    max_drawdown_3y_trough_date: Optional[str] = None
    max_drawdown_5y: Optional[float] = None
    drawdown_percentile_252: Optional[float] = None
    drawdown_ref_count: Optional[int] = None
    drawdown_ref_start: Optional[str] = None
    drawdown_ref_end: Optional[str] = None
    drawdown_asof_date: Optional[str] = None
    drawdown_mdd_asof_date: Optional[str] = None
    drawdown_price_basis: Optional[str] = None
    drawdown_status: Optional[str] = None
    drawdown_reason: Optional[str] = None
    drawdown_feature_version: Optional[str] = None
    shadow_model_id: Optional[str] = None
    shadow_ma200_score: Optional[float] = None
    shadow_drawdown_score: Optional[float] = None
    shadow_total_score: Optional[float] = None
    shadow_level: Optional[str] = None
    shadow_reason: Optional[str] = None
    active_model_available: Optional[bool] = None
    ma200_score: Optional[float] = None
    drawdown_score: Optional[float] = None
    trend_channel_z: Optional[float] = None
    # Transient evidence from this evaluation, never inferred from a saved date alone.
    confirmed_close: bool = False

    @property
    def has_pb(self) -> bool:
        return self.pb is not None and math.isfinite(self.pb) and self.pb > 0


def _now() -> datetime:
    return datetime.now(SHANGHAI_TZ)


def _float_or_none(value) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if pd.notna(result) else None


def _date_or_none(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _row_value(row, key: str, default=None):
    """Read dict-like provider/database rows without assuming every column exists."""
    if hasattr(row, key) and not isinstance(row, dict):
        try:
            return getattr(row, key)
        except AttributeError:
            pass
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _format_signed_delta(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return f"{round(value):+d}"
    return f"{value:+.1f}"


def _snapshot_feature_version(scoring_model: Optional[str], drawdown_feature_version: Optional[str]) -> str:
    model = _normalized_model(scoring_model, "v2")
    if model in {"v1", "v2"}:
        return ""
    return str(drawdown_feature_version or DRAWDOWN_FEATURE_VERSION).strip().lower()


def _valuation_changes(previous, current):
    """Recover PB points from the stored valuation subtotal, including percentile mode."""
    old_dy = _float_or_none(_row_value(previous, "dividend_yield_score"))
    old_spread = _float_or_none(_row_value(previous, "spread_score"))
    old_val = _float_or_none(_row_value(previous, "valuation_score"))
    if None in (old_dy, old_spread, old_val):
        return []
    dy = current.dividend_yield_score - old_dy
    spread = current.spread_score - old_spread
    pb = current.valuation_score - old_val - dy - spread
    old_pb = (_float_or_none(_row_value(previous, "pb")) or 0) > 0
    new_pb = current.has_pb
    label = "PB"
    if old_pb != new_pb:
        label = "PB补齐" if new_pb else "PB缺失"
    changes = [
        f"{key}{_format_signed_delta(value)}"
        for key, value in (("股息率", dy), ("股债", spread), (label, pb))
        if abs(value) >= 0.05
    ]
    if old_pb != new_pb and abs(pb) < 0.05:
        changes.append(label)
    for key, name in (("valuation_source", "估值来源"), ("scoring_mode", "估值模式")):
        old = _row_value(previous, key)
        new = getattr(current, key)
        if old and new and old != new:
            changes.append(f"{name}变化")
    return changes


def compute_score_attribution(
    previous_snapshot,
    current_snapshot: OpportunitySnapshot,
) -> tuple[Optional[float], Optional[str]]:
    """Explain total score change vs the previous snapshot of the same model & feature version."""
    if previous_snapshot is None:
        return None, None
    prev_model = str(_row_value(previous_snapshot, "scoring_model") or "v1").strip().lower()
    curr_model = str(current_snapshot.scoring_model or "v1").strip().lower()
    if prev_model != curr_model:
        return None, None
    prev_fv = _snapshot_feature_version(prev_model, _row_value(previous_snapshot, "drawdown_feature_version"))
    curr_fv = _snapshot_feature_version(curr_model, current_snapshot.drawdown_feature_version)
    if prev_fv != curr_fv:
        return None, None

    prev_total = _float_or_none(_row_value(previous_snapshot, "total_score"))
    if prev_total is None:
        return None, None
    delta = round(current_snapshot.total_score - prev_total, 2)
    valuation_changes = _valuation_changes(previous_snapshot, current_snapshot)
    if abs(delta) < 0.05 and not valuation_changes:
        return 0.0, "持平"

    prev_val = _float_or_none(_row_value(previous_snapshot, "valuation_score")) or 0.0
    prev_lt = _float_or_none(_row_value(previous_snapshot, "long_term_score")) or 0.0
    prev_tac = _float_or_none(_row_value(previous_snapshot, "tactical_score")) or 0.0
    prev_crowd = _float_or_none(_row_value(previous_snapshot, "crowding_score"))
    if prev_crowd is None:
        prev_crowd = max(0.0, prev_total - prev_val - prev_lt - prev_tac) if curr_model != "v1" else 0.0

    diffs = [("估值", current_snapshot.valuation_score - prev_val)]
    if curr_model in DRAWDOWN_CANDIDATE_MODELS and current_snapshot.ma200_score is not None and current_snapshot.drawdown_score is not None:
        prev_ma = _float_or_none(_row_value(previous_snapshot, "ma200_score"))
        prev_dd = _float_or_none(_row_value(previous_snapshot, "drawdown_score"))
        if prev_ma is not None and prev_dd is not None:
            diffs.append(("MA200", current_snapshot.ma200_score - prev_ma))
            diffs.append(("回撤", current_snapshot.drawdown_score - prev_dd))
        else:
            diffs.append(("长期", current_snapshot.long_term_score - prev_lt))
    else:
        diffs.append(("长期", current_snapshot.long_term_score - prev_lt))
    diffs.append(("战术", current_snapshot.tactical_score - prev_tac))
    if curr_model != "v1":
        diffs.append(("拥挤", current_snapshot.crowding_score - prev_crowd))

    parts = [f"{label}{_format_signed_delta(diff)}" for label, diff in diffs if abs(diff) >= 0.05]
    summary = _format_signed_delta(delta) if abs(delta) >= 0.05 else "持平"
    if parts:
        summary = f"{summary}（{'、'.join(parts)}）"
    if valuation_changes:
        summary += " · " + "、".join(valuation_changes)
    return delta, summary


def _completed_turnover_amounts(hist_df: pd.DataFrame, now: datetime) -> Optional[pd.Series]:
    """Return turnover amounts strictly from completed trading sessions."""
    if hist_df is None or hist_df.empty:
        return None
    amount_col = next((col for col in ("成交额", "amount") if col in hist_df.columns), None)
    if amount_col is None:
        return None

    current = now.astimezone(SHANGHAI_TZ) if now.tzinfo else now.replace(tzinfo=SHANGHAI_TZ)
    today = current.date()
    fetched_at = _parse_datetime(hist_df.attrs.get("fetched_at"))
    today_closed = current.time() >= time(15, 0) and not (
        fetched_at is not None and fetched_at.date() == today and fetched_at.time() < time(15, 0)
    )

    parsed_dates = pd.to_datetime(hist_df.index, errors="coerce")
    if getattr(parsed_dates, "tz", None) is not None:
        parsed_dates = parsed_dates.tz_convert(SHANGHAI_TZ)
    amounts = pd.to_numeric(hist_df[amount_col], errors="coerce")
    frame = pd.DataFrame(
        {
            "date": [ts.date() if pd.notna(ts) else None for ts in parsed_dates],
            "amount": amounts.values,
        }
    ).dropna(subset=["date", "amount"])
    frame = frame[frame["amount"] > 0]
    if frame.empty:
        return None
    frame = frame[frame["date"] <= today] if today_closed else frame[frame["date"] < today]
    if frame.empty:
        return None
    frame = frame.drop_duplicates("date", keep="last").sort_values("date")
    return frame["amount"]


def _display_label(labels: dict[str, str], value: str | None) -> str:
    return labels.get(value, value) if value else '暂无'


def _history_spreads(valuation_rows, bonds: BondCurve, field: str) -> list[tuple[date, float]]:
    field = "dividend_yield1" if field == "股息率1" else "dividend_yield2"
    spreads = []
    for row in valuation_rows:
        value = _float_or_none(row[field])
        valuation_date = _date_or_none(row["valuation_date"])
        if value is None or valuation_date is None:
            continue
        bond = bonds.as_of(valuation_date)
        if bond is not None:
            cn10y = _float_or_none(bond["cn10y"])
            if cn10y is not None:
                spreads.append((valuation_date, value - cn10y))
    return spreads


def _dated_values(rows, value_field: str) -> list[tuple[date, float]]:
    """Keep only valid valuation observations together with their dates."""
    values = []
    for row in rows:
        value = _float_or_none(row[value_field])
        row_date = _date_or_none(row["valuation_date"])
        if value is not None and row_date is not None:
            values.append((row_date, value))
    return values


def _history_maturity(
    dated_values: list[tuple[date, float]],
    min_observations: int = VALUATION_PERCENTILE_MIN_OBS,
    min_span_years: float = VALUATION_PERCENTILE_MIN_SPAN_YEARS,
) -> tuple[int, float, bool]:
    """Return count, actual date span, and mature-percentile eligibility."""
    valid = [
        (row_date, value)
        for row_date, value in dated_values
        if isinstance(row_date, date) and _float_or_none(value) is not None
    ]
    if not valid:
        return 0, 0.0, False
    dates = [row_date for row_date, _ in valid]
    span_years = (max(dates) - min(dates)).days / 365.0 if len(dates) >= 2 else 0.0
    count = len(valid)
    return count, span_years, count >= min_observations and span_years >= min_span_years


def _quality(
    valuation_available: bool,
    stale: bool,
    bond_available: bool,
    technical_complete: bool,
    dy_history_complete: bool,
    spread_history_complete: bool,
) -> str:
    if not valuation_available:
        return "VALUATION_UNAVAILABLE"
    if stale:
        return "STALE_VALUATION"
    if not bond_available:
        return "BOND_YIELD_UNAVAILABLE"
    if not technical_complete and (not dy_history_complete or not spread_history_complete):
        return "DEGRADED"
    if not technical_complete:
        return "INSUFFICIENT_TECHNICAL_HISTORY"
    if not dy_history_complete or not spread_history_complete:
        return "INSUFFICIENT_VALUATION_HISTORY"
    return "OK"


def configured_trend_window_days() -> int:
    """Return the single calendar-day window shared by decision and chart trend channels."""
    return (
        max(TECHNICAL_HISTORY_DAYS, DRAWDOWN_HISTORY_DAYS)
        if ENABLE_DRAWDOWN_DIAGNOSTICS
        else TECHNICAL_HISTORY_DAYS
    )


def compute_trend_channel(closes: pd.Series):
    """Single shared entry point for both decision Z and chart trend channel."""
    return calculate_log_trend_channel(
        closes,
        max_calendar_days=configured_trend_window_days(),
    )


async def evaluate_opportunity(
    rule,
    context,
    spot_price: Optional[float] = None,
    hist_df=None,
    quote: Optional[RealtimeQuote] = None,
    fetch_quote: bool = True,
    market_df=None,
    previous_snapshot=None,
    long_hist_df=None,
) -> OpportunitySnapshot:
    """Evaluate one rule; network data is supplied by shared caches where possible."""
    now = _now()
    await ensure_trade_days_loaded(now)
    bot_data = context.bot_data
    asset_code = str(rule["asset_code"])
    pricing_code = resolve_pricing_asset_code(rule)
    benchmark_code = str(rule["benchmark_code"])
    asset_name = str(rule["asset_name"] or asset_code)
    benchmark_name = str(rule["benchmark_name"] or benchmark_code)
    notes: list[str] = []

    cache = bot_data.setdefault(KEY_HIST_CACHE, {})
    supplied_history = hist_df is not None
    if hist_df is None:
        hist_df = cache.get(pricing_code)
    if not supplied_history and not history_cache_is_fresh(
        hist_df, TECHNICAL_HISTORY_DAYS, now
    ):
        fetched = await get_history_data_cached(context, pricing_code, TECHNICAL_HISTORY_DAYS, now)
        if fetched is not None and not fetched.empty:
            bot_data.setdefault(KEY_HIST_CACHE, {})[pricing_code] = fetched
            hist_df = fetched
    if quote is None and isinstance(spot_price, RealtimeQuote):
        quote = spot_price
        spot_price = quote.price
    if quote is None and spot_price is None and fetch_quote:
        quotes, _ = await _fetch_all_realtime_quotes(context, [pricing_code])
        quote = quotes.get(pricing_code)
    elif quote is None and spot_price is not None:
        quote = RealtimeQuote(float(spot_price), None)
    if spot_price is None and quote is not None:
        spot_price = quote.price

    indicator_series = build_indicator_close_series(hist_df, quote, now=now)
    closes = indicator_series.closes
    current_price = _float_or_none(indicator_series.current_price)
    historical_closes = (
        valid_close_count(hist_df["收盘"])
        if hist_df is not None and not hist_df.empty and "收盘" in hist_df.columns
        else 0
    )
    technical_basis_available = (
        hist_df is not None
        and not hist_df.empty
        and hist_df.attrs.get("price_basis") == "qfq"
        and not closes.empty
        and (
            supplied_history
            or runtime_history_is_usable(hist_df, TECHNICAL_HISTORY_DAYS, now)
        )
    )
    ma200 = calculate_ma200(closes) if technical_basis_available and historical_closes >= 200 else None
    ma_deviation = calculate_ma200_deviation(current_price, ma200)
    ma60 = calculate_ma(closes, 60) if technical_basis_available and historical_closes >= 60 else None
    ma60_deviation = (
        calculate_ma60_deviation(current_price, closes)
        if technical_basis_available and historical_closes >= 60
        else None
    )
    high_52w = calculate_52w_high(closes) if technical_basis_available and historical_closes >= 252 else None
    low_52w = calculate_52w_low(closes) if technical_basis_available and historical_closes >= 252 else None
    position_52w = calculate_52w_position(current_price, low_52w, high_52w)
    drawdown = calculate_52w_drawdown(current_price, high_52w)
    rsi6 = calculate_rsi(closes) if technical_basis_available and not closes.empty else None
    rsi14 = (
        calculate_rsi_wilder(closes, period=14)
        if technical_basis_available and not closes.empty
        else None
    )
    crowding_ratio = None
    crowding_level = None
    if technical_basis_available and hist_df is not None and not hist_df.empty:
        completed_amounts = _completed_turnover_amounts(hist_df, now)
        if completed_amounts is not None:
            crowding_ratio = calculate_crowding_ratio(completed_amounts)
            crowding_level = classify_crowding_level(crowding_ratio)

    relative_strength_60d = None
    if technical_basis_available and market_df is not None and not market_df.empty:
        mkt_col = next((col for col in ("收盘", "close") if col in market_df.columns), None)
        if mkt_col is not None:
            relative_strength_60d = calculate_relative_strength_60d(
                closes, market_df[mkt_col]
            )

    technical_complete = ma200 is not None and high_52w is not None
    technical_price_basis = (
        "qfq_realtime" if technical_basis_available and indicator_series.spot_used
        else "qfq_history_close" if technical_basis_available
        else "unavailable"
    )
    technical_price_date = (
        indicator_series.price_date.isoformat()
        if indicator_series.price_date is not None else None
    )
    if indicator_series.note:
        notes.append(indicator_series.note)
    if not technical_basis_available:
        notes.append("复权历史数据不可用，已停用 MA200、52 周回撤和 RSI")
    elif ma200 is None:
        notes.append("MA200 不可用：有效收盘价少于 200 条")
    if technical_basis_available and high_52w is None:
        notes.append("52 周回撤不可用：有效收盘价少于 252 条")
    if hist_df is None or hist_df.empty:
        notes.append("技术历史数据不可用")

    valuation = await get_cached_valuation(benchmark_code, bot_data)
    valuation_date = _date_or_none(_row_value(valuation, "valuation_date")) if valuation else None
    valuation_field = "dividend_yield1" if CSI_DIVIDEND_YIELD_FIELD == "股息率1" else "dividend_yield2"
    valuation_available = valuation is not None and _float_or_none(valuation[valuation_field]) is not None
    dividend_yield1 = _float_or_none(valuation["dividend_yield1"]) if valuation else None
    dividend_yield2 = _float_or_none(valuation["dividend_yield2"]) if valuation else None
    dividend_yield_used = _float_or_none(valuation[valuation_field]) if valuation else None
    pe1 = _float_or_none(valuation["pe1"]) if valuation else None
    pe2 = _float_or_none(valuation["pe2"]) if valuation else None
    pb = _float_or_none(_row_value(valuation, "pb")) if valuation else None
    valuation_source = _row_value(valuation, "source") if valuation else None
    stale = False
    if not valuation:
        notes.append("股息率不可用，已启用估值安全门控")
    elif not valuation_available:
        notes.append(f"所选股息率字段不可用：{CSI_DIVIDEND_YIELD_FIELD}")
    elif valuation_date is None:
        # A value without a date cannot be trusted as fresh.  Keep the value
        # visible for diagnostics, but let the normal stale gate cap the level.
        stale = True
        notes.append("估值日期不可用，无法判断数据新鲜度")
    elif valuation_date > now.date():
        stale = True
        notes.append("估值日期在未来，新鲜度无效")
    else:
        try:
            sessions = trading_sessions_elapsed(valuation_date, now.date())
        except Exception as exc:
            logger.warning("交易日历新鲜度判断失败: %s", exc)
            sessions = None
        if sessions is None:
            stale = True
            notes.append("交易日历新鲜度不可用，已启用估值安全门控")
        else:
            stale = sessions > VALUATION_STALE_MAX_TRADING_DAYS
            if stale:
                notes.append(
                    f"估值日期 {valuation_date.isoformat()} 已过去 {sessions} 个交易日 "
                    f"（上限 {VALUATION_STALE_MAX_TRADING_DAYS}）"
                )

    dy_percentile = None
    spread_percentile = None
    pe_percentile = None
    pb_percentile = None
    spread = None
    dividend_bond_ratio = None
    cn10y = None
    cn10y_date = None
    cn10y_source = None
    dy_history_complete = False
    spread_history_complete = False
    dy_history_mean = dy_history_min = dy_history_max = None
    spread_history_mean = spread_history_min = spread_history_max = None
    if valuation and valuation_date:
        cutoff = (
            pd.Timestamp(valuation_date)
            - pd.DateOffset(years=VALUATION_PERCENTILE_LOOKBACK_YEARS)
        ).date()
        valuation_rows = get_valuation_history(benchmark_code, cutoff, valuation_date)
        dy_dated_values = _dated_values(valuation_rows, valuation_field)
        dy_history = [value for _, value in dy_dated_values]
        dy_observations, dy_span_years, dy_history_complete = _history_maturity(dy_dated_values)
        if dy_history_complete and dividend_yield_used is not None:
            dy_percentile = calculate_percentile(dividend_yield_used, dy_history)
            dy_summary = calculate_history_summary(dy_history)
            if dy_summary is not None:
                dy_history_mean, dy_history_min, dy_history_max = dy_summary
            notes.append(
                f"股息率历史：{dy_observations} 条，跨度 {dy_span_years:.1f} 年；已使用历史分位"
            )
        else:
            notes.append(
                f"股息率历史分位不可用：{dy_observations} 条，跨度 {dy_span_years:.1f} 年；已使用绝对值阈值"
            )

        pe_dated_values = _dated_values(valuation_rows, "pe2")
        if _history_maturity(pe_dated_values)[2] and pe2 is not None:
            pe_percentile = calculate_percentile(pe2, [value for _, value in pe_dated_values])
        pb_dated_values = _dated_values(valuation_rows, "pb")
        if _history_maturity(pb_dated_values)[2] and pb is not None:
            pb_percentile = calculate_percentile(pb, [value for _, value in pb_dated_values])

        latest_bond = await get_cached_cn10y(bot_data)
        # The earliest valuation in the lookback may match a bond up to 7 days older.
        bonds = BondCurve(get_bond_history(
            start_date=cutoff - timedelta(days=7), end_date=valuation_date
        ))
        matched_bond = bonds.as_of(valuation_date)
        if matched_bond is None and latest_bond is not None:
            matched_bond = BondCurve([latest_bond]).as_of(valuation_date)
        if matched_bond is not None:
            cn10y = _float_or_none(matched_bond["cn10y"])
            cn10y_date = matched_bond["yield_date"]
            cn10y_source = matched_bond["source"]
            if cn10y is not None and dividend_yield_used is not None:
                spread = dividend_yield_used - cn10y
                dividend_bond_ratio = calculate_dividend_bond_ratio(dividend_yield_used, cn10y)
        else:
            notes.append("估值日期前 7 个自然日内没有中国十年期国债数据")

        spread_rows = _history_spreads(valuation_rows, bonds, CSI_DIVIDEND_YIELD_FIELD)
        spread_values = [value for _, value in spread_rows]
        spread_observations, spread_span_years, spread_history_complete = _history_maturity(spread_rows)
        if spread_history_complete and spread is not None:
            spread_percentile = calculate_percentile(spread, spread_values)
            spread_summary = calculate_history_summary(spread_values)
            if spread_summary is not None:
                spread_history_mean, spread_history_min, spread_history_max = spread_summary
            notes.append(
                f"股息率—国债利差历史：{spread_observations} 条，跨度 {spread_span_years:.1f} 年；已使用历史分位"
            )
        elif not spread_history_complete:
            notes.append(
                f"股息率—国债利差分位不可用：{spread_observations} 条，跨度 {spread_span_years:.1f} 年；已使用绝对值阈值"
            )
    else:
        notes.append("依赖估值数据的利差不可用")

    if not valuation_available:
        scoring_mode = "NONE"
    elif dy_percentile is not None and spread_percentile is not None:
        scoring_mode = "PERCENTILE"
    elif dy_percentile is None and spread_percentile is None:
        scoring_mode = "ABSOLUTE_FALLBACK"
    else:
        scoring_mode = "MIXED"

    dividend_yield_score = score_dividend_yield(dividend_yield_used, dy_percentile)
    spread_score = score_dividend_bond_spread(spread, dividend_bond_ratio, spread_percentile)
    pb_score = score_pb(pb, pb_percentile)
    if valuation_available and (pb is None or pb <= 0):
        notes.append("PB 缺失，PB 估值项计 0 分，已停用基于估值分的高位偏贵判定")
    valuation_score = total_score(dividend_yield_score, spread_score, pb_score)
    long_term_score = score_ma200(ma_deviation)
    tactical_score = score_rsi14(rsi14)
    crowding_score = score_crowding(crowding_ratio)
    score = total_score(valuation_score, long_term_score, tactical_score, crowding_score)
    level = classify_opportunity_level(
        score,
        valuation_available=valuation_available,
        valuation_score=valuation_score,
        stale_valuation=stale,
        min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
        scoring_mode=scoring_mode,
        crowding_ratio=crowding_ratio,
    )
    if (
        crowding_ratio is not None
        and crowding_ratio >= CROWDING_OVERHEAT_THRESHOLD
    ):
        notes.append(
            f"交易拥挤过热（量比 {crowding_ratio:.2f}），机会等级最高封顶为中等机会"
        )
    data_quality = _quality(
        valuation_available,
        stale,
        cn10y is not None,
        technical_complete,
        dy_history_complete,
        spread_history_complete,
    )
    if not technical_basis_available and data_quality == "INSUFFICIENT_TECHNICAL_HISTORY":
        data_quality = "DEGRADED"
    if data_quality == "OK" and indicator_series.degraded:
        data_quality = "DEGRADED"
    if cn10y_source == "sina":
        notes.append("中国十年期国债数据来源：Sina 回退源")

    bm_meta = get_benchmark_meta(benchmark_code)
    if bm_meta and bm_meta.methodology_revision_date and bm_meta.methodology_revision_note:
        rev_date = _date_or_none(bm_meta.methodology_revision_date)
        obs_date = valuation_date or now.date()
        if rev_date is not None and obs_date >= rev_date:
            notes.append(bm_meta.methodology_revision_note)

    dd_features: Optional[DrawdownFeatures] = None
    shadow_result = None
    dd_frame = None
    if ENABLE_DRAWDOWN_DIAGNOSTICS:
        dd_frame = long_hist_df
        if dd_frame is None:
            long_cache = bot_data.get(KEY_LONG_HIST_CACHE, {})
            cached_long = long_cache.get(pricing_code)
            if history_cache_is_fresh(cached_long, DRAWDOWN_HISTORY_DAYS, now, is_long=True):
                dd_frame = cached_long
            elif supplied_history:
                dd_frame = hist_df
            else:
                dd_frame = await get_long_history_data_cached(
                    context, pricing_code, DRAWDOWN_HISTORY_DAYS, now
                )

        if not technical_basis_available:
            dd_features = DrawdownFeatures(
                drawdown_price_basis=technical_price_basis,
                drawdown_status="UNAVAILABLE",
                drawdown_reason="technical-basis-unavailable",
            )
        elif dd_frame is None or dd_frame.empty or "收盘" not in dd_frame.columns:
            dd_features = DrawdownFeatures(
                drawdown_price_basis=technical_price_basis,
                drawdown_status="UNAVAILABLE",
                drawdown_reason="long-history-unavailable",
            )
        elif dd_frame.attrs.get("price_basis") != "qfq" or (
            long_hist_df is None
            and not supplied_history
            and not history_dates_are_current(dd_frame, now)
        ):
            dd_features = DrawdownFeatures(
                drawdown_price_basis=technical_price_basis,
                drawdown_status="UNAVAILABLE",
                drawdown_reason="long-history-basis-or-date-invalid",
            )
        else:
            dd_closes = pd.to_numeric(dd_frame["收盘"], errors="coerce")
            dd_dates = pd.to_datetime(dd_frame.index, errors="coerce")
            if getattr(dd_dates, "tz", None) is not None:
                dd_dates = dd_dates.tz_convert(SHANGHAI_TZ)
            parsed_dd_dates = [ts.date() if pd.notna(ts) else None for ts in dd_dates]
            dd_features = build_drawdown_features(
                parsed_dd_dates,
                dd_closes.tolist(),
                current_price=current_price,
                current_date=indicator_series.price_date,
                is_intraday=indicator_series.spot_used,
                price_basis=technical_price_basis,
                asof_date=indicator_series.price_date,
                check_calendar_gaps=True,
                require_completed_window=True,
            )

        if ENABLE_DRAWDOWN_SHADOW:
            shadow_result = evaluate_drawdown_candidate(
                model_id=DRAWDOWN_SHADOW_MODEL_ID,
                technical_basis_available=technical_basis_available,
                valuation_score=valuation_score,
                ma200_deviation=ma_deviation,
                tactical_score=tactical_score,
                crowding_score=crowding_score,
                drawdown_features=dd_features,
                valuation_available=valuation_available,
                stale_valuation=stale,
                min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
                scoring_mode=scoring_mode,
                crowding_ratio=crowding_ratio,
            )

    trend_channel_z: Optional[float] = None
    if technical_basis_available:
        trend_frame = (
            dd_frame
            if (
                ENABLE_DRAWDOWN_DIAGNOSTICS
                and dd_frame is not None
                and not dd_frame.empty
                and "收盘" in dd_frame.columns
                and dd_frame.attrs.get("price_basis") == "qfq"
                and (
                    long_hist_df is not None
                    or supplied_history
                    or history_dates_are_current(dd_frame, now)
                )
            )
            else hist_df
        )

        if trend_frame is not None:
            if trend_frame is hist_df:
                trend_closes = closes
            else:
                trend_series = build_indicator_close_series(trend_frame, quote, now=now)
                trend_closes = trend_series.closes if not trend_series.closes.empty else None
            if trend_closes is not None and not trend_closes.empty:
                tc = compute_trend_channel(trend_closes)
                if tc is not None:
                    trend_channel_z = float(tc.current_z)

    def _iso_or_none(value: Optional[date]) -> Optional[str]:
        return value.isoformat() if isinstance(value, date) else None

    active_model = _normalized_model(OPPORTUNITY_ACTIVE_MODEL, "v2")
    scoring_model_used = "v2"
    active_model_available: Optional[bool] = None
    ma200_subscore: Optional[float] = long_term_score
    drawdown_subscore: Optional[float] = None
    effective_long_term = long_term_score
    effective_total = score
    effective_level = level

    if active_model != "v2":
        scoring_model_used = active_model
        active_cand = evaluate_drawdown_candidate(
            model_id=active_model,
            technical_basis_available=technical_basis_available,
            valuation_score=valuation_score,
            ma200_deviation=ma_deviation,
            tactical_score=tactical_score,
            crowding_score=crowding_score,
            drawdown_features=dd_features,
            valuation_available=valuation_available,
            stale_valuation=stale,
            min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
            scoring_mode=scoring_mode,
            crowding_ratio=crowding_ratio,
        )
        if active_cand.total_score is not None:
            active_model_available = True
            ma200_subscore = active_cand.ma200_score
            drawdown_subscore = active_cand.drawdown_score
            effective_long_term = round((ma200_subscore or 0.0) + (drawdown_subscore or 0.0), 2)
            effective_total = active_cand.total_score
            effective_level = active_cand.level or "NEUTRAL"
            if active_cand.reason == "partial-drawdown-history-rare-cap":
                notes.append("回撤历史尚处于部分参考窗口（2年+），最高机会等级封顶为较强机会")
        else:
            active_model_available = False
            ma200_subscore = None
            drawdown_subscore = None
            notes.append(
                f"当前启用模型 {active_model} 的回撤数据不可用（{active_cand.reason or 'unavailable'}），"
                "以下 V2 评分仅作诊断参考，不触发告警或定投建议"
            )

    snapshot = OpportunitySnapshot(
        rule_id=int(rule["id"]),
        asset_code=asset_code,
        asset_name=asset_name,
        benchmark_code=benchmark_code,
        benchmark_name=benchmark_name,
        snapshot_at=now.isoformat(),
        price=current_price,
        spot_price=_float_or_none(spot_price),
        rsi6=rsi6,
        ma200=ma200,
        ma200_deviation=ma_deviation,
        high_52w=high_52w,
        drawdown_52w=drawdown,
        low_52w=low_52w,
        position_52w=position_52w,
        ma60=ma60,
        dy_history_mean=dy_history_mean,
        dy_history_min=dy_history_min,
        dy_history_max=dy_history_max,
        spread_history_mean=spread_history_mean,
        spread_history_min=spread_history_min,
        spread_history_max=spread_history_max,
        pe1=pe1,
        pe2=pe2,
        pb=pb,
        dividend_yield1=dividend_yield1,
        dividend_yield2=dividend_yield2,
        dividend_yield_used=dividend_yield_used,
        dividend_yield_percentile=dy_percentile,
        cn10y=cn10y,
        dividend_bond_spread=spread,
        spread_percentile=spread_percentile,
        dividend_yield_score=dividend_yield_score,
        spread_score=spread_score,
        valuation_score=valuation_score,
        long_term_score=effective_long_term,
        tactical_score=tactical_score,
        total_score=effective_total,
        level=effective_level,
        scoring_mode=scoring_mode,
        data_quality=data_quality,
        data_notes=notes,
        valuation_date=_row_value(valuation, "valuation_date") if valuation else None,
        valuation_source=valuation_source,
        cn10y_date=cn10y_date,
        cn10y_source=cn10y_source,
        technical_price_date=technical_price_date,
        technical_price_basis=technical_price_basis,
        confirmed_close=technical_price_basis == "qfq_history_close" and not indicator_series.degraded,
        pricing_asset_code=pricing_code,
        scoring_model=scoring_model_used,
        dividend_bond_ratio=dividend_bond_ratio,
        pe_percentile=pe_percentile,
        pb_percentile=pb_percentile,
        rsi14=rsi14,
        ma60_deviation=ma60_deviation,
        crowding_ratio=crowding_ratio,
        crowding_level=crowding_level,
        relative_strength_60d=relative_strength_60d,
        crowding_score=crowding_score,
        current_drawdown_60=dd_features.current_drawdown_60 if dd_features else None,
        current_drawdown_120=dd_features.current_drawdown_120 if dd_features else None,
        max_drawdown_3y=dd_features.max_drawdown_3y if dd_features else None,
        max_drawdown_3y_peak_date=_iso_or_none(dd_features.max_drawdown_3y_peak_date) if dd_features else None,
        max_drawdown_3y_trough_date=_iso_or_none(dd_features.max_drawdown_3y_trough_date) if dd_features else None,
        max_drawdown_5y=dd_features.max_drawdown_5y if dd_features else None,
        drawdown_percentile_252=dd_features.drawdown_percentile_252 if dd_features else None,
        drawdown_ref_count=dd_features.drawdown_ref_count if dd_features else None,
        drawdown_ref_start=_iso_or_none(dd_features.drawdown_ref_start) if dd_features else None,
        drawdown_ref_end=_iso_or_none(dd_features.drawdown_ref_end) if dd_features else None,
        drawdown_asof_date=_iso_or_none(dd_features.drawdown_asof_date) if dd_features else None,
        drawdown_mdd_asof_date=_iso_or_none(dd_features.drawdown_mdd_asof_date) if dd_features else None,
        drawdown_price_basis=dd_features.drawdown_price_basis if dd_features else None,
        drawdown_status=dd_features.drawdown_status if dd_features else None,
        drawdown_reason=dd_features.drawdown_reason if dd_features else None,
        drawdown_feature_version=dd_features.drawdown_feature_version if dd_features else None,
        shadow_model_id=shadow_result.model_id if shadow_result else None,
        shadow_ma200_score=shadow_result.ma200_score if shadow_result else None,
        shadow_drawdown_score=shadow_result.drawdown_score if shadow_result else None,
        shadow_total_score=shadow_result.total_score if shadow_result else None,
        shadow_level=shadow_result.level if shadow_result else None,
        shadow_reason=shadow_result.reason if shadow_result else None,
        active_model_available=active_model_available,
        ma200_score=ma200_subscore,
        drawdown_score=drawdown_subscore,
        trend_channel_z=trend_channel_z,
    )
    if previous_snapshot is None and int(rule["id"]) > 0 and database._conn is not None:
        try:
            previous_snapshot = latest_opportunity_snapshot(int(rule["id"]))
        except Exception as exc:
            logger.debug("读取上次机会快照失败(rule=%s): %s", rule["id"], exc)
            previous_snapshot = None
    snapshot.score_delta, snapshot.score_delta_reason = compute_score_attribution(
        previous_snapshot, snapshot
    )
    logger.info(
        "[OPPORTUNITY] %s / asset %s DY=%s CN10Y=%s Spread=%s MADev=%s RSI14=%s Crowd=%s Score=%s Level=%s Mode=%s",
        benchmark_code,
        asset_code,
        dividend_yield_used,
        cn10y,
        spread,
        ma_deviation,
        rsi14,
        crowding_ratio,
        score,
        level,
        scoring_mode,
    )
    return snapshot


def latest_opportunity_snapshot(rule_id: int):
    return db_execute(
        "SELECT * FROM opportunity_snapshots WHERE rule_id = ? ORDER BY snapshot_at DESC LIMIT 1",
        (rule_id,),
        fetchone=True,
    )


def _normalized_model(value: Optional[str], default: str = "") -> str:
    text = str(value or "").strip().lower()
    return text or default


_INVALID_MONITOR_QUALITIES = {
    "VALUATION_UNAVAILABLE": "valuation-unavailable",
    "STALE_VALUATION": "stale-valuation",
    "BOND_YIELD_UNAVAILABLE": "bond-yield-unavailable",
    "INSUFFICIENT_TECHNICAL_HISTORY": "insufficient-technical-history",
}


def monitor_snapshot_validity(snapshot) -> tuple[bool, Optional[str]]:
    """Shared validity gate for monitor alerting and alert-baseline updates."""
    if getattr(snapshot, "active_model_available", None) is False:
        return False, "candidate-drawdown-unavailable"
    basis = getattr(snapshot, "technical_price_basis", None)
    if basis == "unavailable":
        return False, "technical-data-unavailable"
    quality = getattr(snapshot, "data_quality", None)
    if quality in _INVALID_MONITOR_QUALITIES:
        return False, _INVALID_MONITOR_QUALITIES[quality]
    return True, None


def snapshot_is_valid_monitor_baseline(snapshot) -> bool:
    valid, _ = monitor_snapshot_validity(snapshot)
    return valid


def snapshot_should_persist(rule_id: int, snapshot: OpportunitySnapshot, alert_sent: bool = False) -> bool:
    if alert_sent:
        return True
    previous = latest_opportunity_snapshot(rule_id)
    if previous is None:
        return True
    if _normalized_model(_row_value(previous, "scoring_model"), "v1") != _normalized_model(
        snapshot.scoring_model, SCORING_MODEL
    ):
        return True
    if _valuation_changes(previous, snapshot):
        return True
    if previous["level"] != snapshot.level:
        return True
    return abs(float(previous["total_score"] or 0) - snapshot.total_score) >= 5


def save_opportunity_snapshot(
    snapshot: OpportunitySnapshot,
    alert_sent: bool = False,
    critical: bool = False,
) -> Optional[int]:
    """Save a snapshot and return its ID; critical writes propagate DB errors."""
    return db_execute(
        """
        INSERT INTO opportunity_snapshots (
            rule_id, snapshot_at, price, rsi6, ma200, ma200_deviation,
            high_52w, drawdown_52w, low_52w, position_52w, ma60,
            dy_history_mean, dy_history_min, dy_history_max,
            spread_history_mean, spread_history_min, spread_history_max,
            pe1, pe2, pb, dividend_yield1, dividend_yield2,
            dividend_yield_used, dividend_yield_percentile, cn10y,
            dividend_bond_spread, spread_percentile, dividend_yield_score,
            spread_score, valuation_score, long_term_score, tactical_score,
            total_score, level, scoring_mode, scoring_model, data_quality, data_notes,
            valuation_date, valuation_source, cn10y_date, cn10y_source,
            technical_price_date, technical_price_basis, pricing_asset_code,
            dividend_bond_ratio, pe_percentile, pb_percentile, rsi14,
            ma60_deviation, crowding_ratio, crowding_level,
            relative_strength_60d, score_delta, score_delta_reason,
            current_drawdown_60, current_drawdown_120, max_drawdown_3y,
            max_drawdown_3y_peak_date, max_drawdown_3y_trough_date, max_drawdown_5y,
            drawdown_percentile_252, drawdown_ref_count, drawdown_ref_start,
            drawdown_ref_end, drawdown_asof_date, drawdown_mdd_asof_date,
            drawdown_price_basis, drawdown_status, drawdown_reason,
            drawdown_feature_version, shadow_model_id, shadow_ma200_score,
            shadow_drawdown_score, shadow_total_score, shadow_level, shadow_reason,
            active_model_available, ma200_score, drawdown_score,
            alert_sent, spot_price, trend_channel_z
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            snapshot.rule_id,
            snapshot.snapshot_at,
            snapshot.price,
            snapshot.rsi6,
            snapshot.ma200,
            snapshot.ma200_deviation,
            snapshot.high_52w,
            snapshot.drawdown_52w,
            snapshot.low_52w,
            snapshot.position_52w,
            snapshot.ma60,
            snapshot.dy_history_mean,
            snapshot.dy_history_min,
            snapshot.dy_history_max,
            snapshot.spread_history_mean,
            snapshot.spread_history_min,
            snapshot.spread_history_max,
            snapshot.pe1,
            snapshot.pe2,
            snapshot.pb,
            snapshot.dividend_yield1,
            snapshot.dividend_yield2,
            snapshot.dividend_yield_used,
            snapshot.dividend_yield_percentile,
            snapshot.cn10y,
            snapshot.dividend_bond_spread,
            snapshot.spread_percentile,
            snapshot.dividend_yield_score,
            snapshot.spread_score,
            snapshot.valuation_score,
            snapshot.long_term_score,
            snapshot.tactical_score,
            snapshot.total_score,
            snapshot.level,
            snapshot.scoring_mode,
            snapshot.scoring_model,
            snapshot.data_quality,
            json.dumps(snapshot.data_notes, ensure_ascii=False),
            snapshot.valuation_date,
            snapshot.valuation_source,
            snapshot.cn10y_date,
            snapshot.cn10y_source,
            snapshot.technical_price_date,
            snapshot.technical_price_basis,
            snapshot.pricing_asset_code,
            snapshot.dividend_bond_ratio,
            snapshot.pe_percentile,
            snapshot.pb_percentile,
            snapshot.rsi14,
            snapshot.ma60_deviation,
            snapshot.crowding_ratio,
            snapshot.crowding_level,
            snapshot.relative_strength_60d,
            snapshot.score_delta,
            snapshot.score_delta_reason,
            snapshot.current_drawdown_60,
            snapshot.current_drawdown_120,
            snapshot.max_drawdown_3y,
            snapshot.max_drawdown_3y_peak_date,
            snapshot.max_drawdown_3y_trough_date,
            snapshot.max_drawdown_5y,
            snapshot.drawdown_percentile_252,
            snapshot.drawdown_ref_count,
            snapshot.drawdown_ref_start,
            snapshot.drawdown_ref_end,
            snapshot.drawdown_asof_date,
            snapshot.drawdown_mdd_asof_date,
            snapshot.drawdown_price_basis,
            snapshot.drawdown_status,
            snapshot.drawdown_reason,
            snapshot.drawdown_feature_version,
            snapshot.shadow_model_id,
            snapshot.shadow_ma200_score,
            snapshot.shadow_drawdown_score,
            snapshot.shadow_total_score,
            snapshot.shadow_level,
            snapshot.shadow_reason,
            None if snapshot.active_model_available is None else int(bool(snapshot.active_model_available)),
            snapshot.ma200_score,
            snapshot.drawdown_score,
            int(alert_sent),
            snapshot.spot_price,
            snapshot.trend_channel_z,
        ),
        swallow_errors=not (critical or alert_sent),
        return_lastrowid=True,
    )


def record_rule_evaluation(
    rule_id: int,
    snapshot: OpportunitySnapshot,
    now: Optional[datetime] = None,
    *,
    monitor: bool = False,
    model_reset_date: Optional[str] = None,
) -> None:
    """Record the latest display result; only valid monitor runs advance the alert baseline.

    The observation timestamp guards against a slow, older manual or briefing
    evaluation overwriting a newer result shown on the rule card.
    """
    observed_at = snapshot.snapshot_at
    display_is_newer = "last_observed_at IS NULL OR last_observed_at <= ?"
    advance_monitor = monitor and snapshot_is_valid_monitor_baseline(snapshot)
    curr_model = _normalized_model(getattr(snapshot, "scoring_model", None), SCORING_MODEL)
    curr_feature_version = _snapshot_feature_version(
        curr_model, getattr(snapshot, "drawdown_feature_version", None)
    )
    monitor_columns = (
        "last_monitor_score = ?, last_monitor_level = ?, last_monitor_model = ?, "
        "last_monitor_feature_version = ?, "
        if advance_monitor
        else ""
    )
    monitor_params: tuple = (
        (
            snapshot.total_score,
            snapshot.level,
            curr_model,
            curr_feature_version or None,
        )
        if advance_monitor
        else ()
    )
    if advance_monitor and model_reset_date is not None:
        monitor_columns += "last_monitor_model_reset_date = ?, "
        monitor_params += (model_reset_date,)
    db_execute(
        f"""UPDATE opportunity_rules SET {monitor_columns}
            last_score = CASE WHEN {display_is_newer} THEN ? ELSE last_score END,
            last_level = CASE WHEN {display_is_newer} THEN ? ELSE last_level END,
            last_observed_at = CASE WHEN {display_is_newer} THEN ? ELSE last_observed_at END,
            updated_at = ? WHERE id = ?""",
        (*monitor_params, observed_at, snapshot.total_score,
         observed_at, snapshot.level, observed_at, observed_at,
         (now or _now()).isoformat(), rule_id),
        swallow_errors=False,
    )


def record_rule_alert(rule_id: int, snapshot: OpportunitySnapshot, now: Optional[datetime] = None) -> None:
    alert_at = (now or _now()).isoformat()
    db_execute(
        """
        UPDATE opportunity_rules
        SET last_alert_score = ?, last_alert_level = ?, last_alert_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (snapshot.total_score, snapshot.level, alert_at, alert_at, rule_id),
        swallow_errors=False,
    )


def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ)


DRAWDOWN_TIERS = (5, 8, 12, 15)


def drawdown_tier(dd: float) -> int:
    return max((t for t in DRAWDOWN_TIERS if dd + 1e-12 >= t / 100), default=0)


def drawdown_targets(snapshot: OpportunitySnapshot) -> dict[int, float]:
    high = getattr(snapshot, "high_52w", None)
    dd = getattr(snapshot, "drawdown_52w", None)
    if (
        high is None or not math.isfinite(high) or high <= 0
        or dd is None or not 0 <= dd < 1
        or snapshot.technical_price_basis == "unavailable"
    ):
        return {}
    return {t: high * (1 - t / 100) for t in DRAWDOWN_TIERS}


def format_drawdown_targets(
    snapshot: OpportunitySnapshot, *, compact: bool = False, notified_tier: int = 0
) -> str:
    prices = drawdown_targets(snapshot)
    if not prices:
        return ""
    high, dd = snapshot.high_52w, snapshot.drawdown_52w
    proxy = getattr(snapshot, "pricing_asset_code", None)
    label = "代理ETF " if proxy and proxy != snapshot.asset_code else ""
    prefix = f"{label}252日回撤 {dd:.2%}"
    tier = drawdown_tier(dd)
    if tier:
        prefix += f" · 当前 {tier}% 档"
    if compact:
        if notified_tier > tier:
            prefix += f" · 本轮已报 {notified_tier}% 档"
        following = next((t for t in DRAWDOWN_TIERS if t > max(tier, notified_tier)), None)
        if following is None:
            return prefix
        remaining = (following / 100 - dd) / (1 - dd)
        return prefix + f" · 下档 {following}% ≈ {prices[following]:.3f}（再跌 {remaining:.2%}）"
    targets = " ｜ ".join(f"{t}% ≈ {value:.3f}" for t, value in prices.items())
    return f"{prefix}（前复权高点 {high:.3f}）\n回撤观察价：{targets}\n"


def should_send_opportunity_alert(
    rule,
    snapshot: OpportunitySnapshot,
    now: Optional[datetime] = None,
    alerts_today: int = 0,
    highest_alert_level_today: Optional[str] = None,
) -> tuple[bool, str]:
    now = now or _now()
    valid, invalid_reason = monitor_snapshot_validity(snapshot)
    if not valid:
        return False, invalid_reason
    threshold = float(rule["min_score"])
    previous_score = _float_or_none(rule["last_monitor_score"])
    previous_level = rule["last_monitor_level"]
    previous_model = _normalized_model(_row_value(rule, "last_monitor_model"))
    previous_fv = _snapshot_feature_version(
        previous_model, _row_value(rule, "last_monitor_feature_version")
    )
    current_model = _normalized_model(getattr(snapshot, "scoring_model", None), SCORING_MODEL)
    current_fv = _snapshot_feature_version(
        current_model, getattr(snapshot, "drawdown_feature_version", None)
    )
    if previous_score is None:
        return False, "below-threshold-or-no-baseline"
    if (previous_model, previous_fv) != (current_model, current_fv):
        return False, "model-baseline-reset"
    if snapshot.total_score < threshold:
        return False, "below-threshold-or-no-baseline"
    crossed_threshold = previous_score < threshold <= snapshot.total_score
    upgraded = is_level_upgrade(previous_level, snapshot.level) and snapshot.total_score >= threshold
    if not crossed_threshold and not upgraded:
        return False, "no-crossing"

    last_alert_at = _parse_datetime(rule["last_alert_at"])
    notified_level = highest_alert_level_today
    if last_alert_at is not None and last_alert_at.date() == now.date():
        last_level = _row_value(rule, "last_alert_level")
        if last_level and (not notified_level or is_level_upgrade(notified_level, last_level)):
            notified_level = last_level
    # Returning to an already notified level is not a new escalation.
    if upgraded and notified_level and not is_level_upgrade(notified_level, snapshot.level):
        return False, "already-alerted-level"
    override = upgraded and (not notified_level or is_level_upgrade(notified_level, snapshot.level))
    # Midnight must not let a repeated level bypass an ongoing cooldown.
    if last_alert_at is not None and (now - last_alert_at).total_seconds() < OPPORTUNITY_ALERT_COOLDOWN_MINUTES * 60:
        last_level = _row_value(rule, "last_alert_level")
        if last_level and not is_level_upgrade(last_level, snapshot.level):
            override = False
    if not override and alerts_today >= OPPORTUNITY_MAX_ALERTS_PER_DAY:
        return False, "daily-limit"
    if not override and last_alert_at is not None:
        elapsed = (now - last_alert_at).total_seconds() / 60
        if elapsed < OPPORTUNITY_ALERT_COOLDOWN_MINUTES:
            return False, "cooldown"
    return True, "level-upgrade" if upgraded else "threshold-crossing"


def _snapshot_valuation_components_complete(snapshot: OpportunitySnapshot) -> bool:
    dy = _float_or_none(snapshot.dividend_yield_used)
    cn10y = _float_or_none(snapshot.cn10y)
    return dy is not None and cn10y is not None and snapshot.has_pb


def snapshot_risk_warning(snapshot: OpportunitySnapshot) -> Optional[str]:
    if getattr(snapshot, "active_model_available", None) is False:
        return None
    return assess_high_risk_warning(
        scoring_mode=snapshot.scoring_mode,
        technical_price_basis=snapshot.technical_price_basis,
        data_quality=snapshot.data_quality,
        valuation_components_complete=_snapshot_valuation_components_complete(snapshot),
        valuation_score=snapshot.valuation_score,
        dividend_yield_percentile=snapshot.dividend_yield_percentile,
        ma200_deviation=snapshot.ma200_deviation,
        crowding_ratio=snapshot.crowding_ratio,
        total_score=snapshot.total_score,
        trend_channel_z=getattr(snapshot, "trend_channel_z", None),
    )


def snapshot_dca_action(snapshot: OpportunitySnapshot) -> str:
    if getattr(snapshot, "active_model_available", None) is False:
        return "数据降级/暂不建议"
    return recommend_dca_action(
        snapshot.level,
        scoring_mode=snapshot.scoring_mode,
        technical_price_basis=snapshot.technical_price_basis,
        data_quality=snapshot.data_quality,
        risk_warning=snapshot_risk_warning(snapshot),
    )


def sort_briefing_rules(user_rules, snapshots: dict) -> list:
    """Sort rules for briefing: valid scores desc, degraded desc, failed last."""
    def sort_key(rule):
        snap = snapshots.get(rule["id"])
        rule_id = int(rule["id"])
        if snap is None:
            return (2, 0.0, rule_id)
        degraded = (
            getattr(snap, "active_model_available", None) is False
            or snap.technical_price_basis == "unavailable"
            or snap.scoring_mode == "NONE"
            or snap.data_quality not in VALID_ADVICE_DATA_QUALITIES
        )
        return (1 if degraded else 0, -float(snap.total_score or 0.0), rule_id)

    return sorted(user_rules, key=sort_key)


def format_briefing_overview(ordered_rules, snapshots: dict) -> str:
    """Format a compact top priority summary sorted by score."""
    if not ordered_rules:
        return ""
    lines = ["🏆 <b>今日优先级速览</b>"]
    for index, rule in enumerate(ordered_rules, 1):
        snap = snapshots.get(rule["id"])
        if snap is None:
            lines.append(f"{index}. ❓ <code>{html.escape(str(rule['asset_code']))}</code> 查询失败")
            continue
        icon = level_icon(snap.level)
        level_label = _display_label(OPPORTUNITY_LEVEL_LABELS, snap.level)
        dca_text = snapshot_dca_action(snap)
        risk = snapshot_risk_warning(snap)
        if risk == "OVERHEATED_HIGH":
            badge = " 🔥高位过热"
        elif risk == "OVERVALUED_HIGH":
            badge = " ⚠️高位偏贵"
        elif risk == "STRETCHED_HIGH":
            badge = " ⏸️趋势高位"
        elif snap.crowding_level == "OVERHEATED":
            badge = " ⚠️拥挤过热"
        else:
            badge = ""
        short_name = html.escape(str(snap.asset_name or snap.asset_code)[:20])
        lines.append(
            f"{index}. {icon} <code>{html.escape(snap.asset_code)}</code> {short_name}"
            f" · <b>{snap.total_score:.0f}分</b>（{html.escape(level_label)} · 参考 {html.escape(dca_text)}）{badge}"
        )
    return "\n".join(lines) + "\n\n"


_ANOMALY_DATA_QUALITIES = frozenset(
    {
        "DEGRADED",
        "VALUATION_UNAVAILABLE",
        "STALE_VALUATION",
        "BOND_YIELD_UNAVAILABLE",
        "INSUFFICIENT_TECHNICAL_HISTORY",
    }
)


def rule_has_model_transition(rule, snapshot: OpportunitySnapshot) -> bool:
    """Return True when a rule has an explicit prior monitor model differing from snapshot."""
    prev_model = _normalized_model(_row_value(rule, "last_monitor_model"))
    if not prev_model:
        return False
    curr_model = _normalized_model(getattr(snapshot, "scoring_model", None), SCORING_MODEL)
    prev_fv = _snapshot_feature_version(
        prev_model, _row_value(rule, "last_monitor_feature_version")
    )
    curr_fv = _snapshot_feature_version(
        curr_model, getattr(snapshot, "drawdown_feature_version", None)
    )
    return (prev_model, prev_fv) != (curr_model, curr_fv)


def confirmed_briefing_close(snapshot: OpportunitySnapshot, now: Optional[datetime] = None) -> bool:
    return (
        snapshot.technical_price_basis == "qfq_history_close"
        and snapshot.confirmed_close
        and snapshot.technical_price_date == _effective_briefing_date(snapshot, now).isoformat()
    )


def should_rebaseline_monitor_in_briefing(
    rule,
    snapshot: OpportunitySnapshot,
    *,
    intraday_monitor_enabled: bool,
) -> bool:
    """Reset a stale model baseline during daily briefing when intraday monitor is off."""
    if intraday_monitor_enabled:
        return False
    if not rule_has_model_transition(rule, snapshot):
        return False
    if not snapshot_is_valid_monitor_baseline(snapshot):
        return False
    if snapshot.technical_price_basis != "qfq_realtime" and not confirmed_briefing_close(snapshot):
        return False
    if snapshot.data_quality in _ANOMALY_DATA_QUALITIES:
        return False
    return True


def _effective_briefing_date(
    snapshot: OpportunitySnapshot,
    now: Optional[datetime] = None,
) -> date:
    if now is not None:
        return (now.astimezone(SHANGHAI_TZ) if now.tzinfo else now).date()
    parsed = _parse_datetime(getattr(snapshot, "snapshot_at", None))
    if parsed is not None:
        return parsed.date()
    return _now().date()


def rule_in_model_reset_cooldown_today(
    rule,
    snapshot: OpportunitySnapshot,
    now: Optional[datetime] = None,
) -> bool:
    """Return True when a rule's model baseline was already reset on this Shanghai date."""
    reset_date = _date_or_none(_row_value(rule, "last_monitor_model_reset_date"))
    if reset_date is None:
        return False
    return reset_date == _effective_briefing_date(snapshot, now)


def briefing_drawdown_change(rule, snapshot: OpportunitySnapshot, now: Optional[datetime]) -> Optional[int]:
    """Positive = newly reached tier; zero = rearmed; None = no state change."""
    dd = snapshot.drawdown_52w
    if (
        not drawdown_targets(snapshot)
        or (snapshot.technical_price_basis != "qfq_realtime" and not confirmed_briefing_close(snapshot, now))
        or snapshot.technical_price_date != _effective_briefing_date(snapshot, now).isoformat()
        or snapshot.data_quality not in VALID_ADVICE_DATA_QUALITIES
        or snapshot.scoring_mode == "NONE"
        or snapshot.active_model_available is False
        or rule_has_model_transition(rule, snapshot)
        or rule_in_model_reset_cooldown_today(rule, snapshot, now=now)
    ):
        return None
    prior = _row_value(rule, "last_drawdown_tier") or 0
    if prior and dd <= 0.02 + 1e-12:
        return 0
    tier = drawdown_tier(dd)
    return tier if tier > prior else None


def smart_briefing_triggers(
    ordered_rules,
    snapshots: dict,
    now: Optional[datetime] = None,
    *,
    tier_changes: Optional[dict[int, int]] = None,
) -> tuple[bool, list[str]]:
    """Return whether smart briefing should push and concise human-readable reasons."""
    reasons: list[str] = []
    for rule in ordered_rules:
        snap = snapshots.get(rule["id"])
        if snap is None:
            reasons.append(f"{rule['asset_code']} 查询失败")
            continue
        if getattr(snap, "active_model_available", None) is False:
            reasons.append(f"{snap.asset_code} 候选模型回撤数据不可用（降级）")
            continue
        confirmed = confirmed_briefing_close(snap, now)
        if snap.technical_price_basis == "qfq_history_close" and not confirmed:
            reasons.append(f"{snap.asset_code} 数据异常/降级（仅有历史收盘价）")
            continue
        if (snap.technical_price_basis != "qfq_realtime" and not confirmed) or snap.data_quality in _ANOMALY_DATA_QUALITIES:
            displayed_quality = (
                "DEGRADED" if snap.technical_price_basis == "unavailable" else snap.data_quality
            )
            reasons.append(
                f"{snap.asset_code} 数据异常/降级（{_display_label(DATA_QUALITY_LABELS, displayed_quality)}）"
            )
            continue
        if rule_has_model_transition(rule, snap) or rule_in_model_reset_cooldown_today(
            rule, snap, now=now
        ):
            continue
        tier = (
            tier_changes.get(rule["id"])
            if tier_changes is not None
            else briefing_drawdown_change(rule, snap, now)
        )
        if tier:
            reasons.append(f"{snap.asset_code} 触及 {tier}% 回撤观察档")
        min_score = _float_or_none(_row_value(rule, "min_score"))
        if min_score is None:
            min_score = float(OPPORTUNITY_ALERT_THRESHOLD)
        if snap.scoring_mode != "NONE" and snap.total_score >= min_score:
            reasons.append(
                f"{snap.asset_code} 达到补仓阈值（{snap.total_score:g} ≥ {min_score:g}）"
            )
    return bool(reasons), reasons


def _format_drawdown_diagnostic_section(snapshot: OpportunitySnapshot) -> str:
    """Format Phase 1 drawdown & shadow diagnostics without altering V2 scoring UI."""
    status = getattr(snapshot, "drawdown_status", None)
    if not status:
        return ""

    def pct(value: Optional[float], digits: int = 1) -> str:
        return "暂无" if value is None else f"{float(value) * 100:.{digits}f}%"

    cd60 = pct(getattr(snapshot, "current_drawdown_60", None))
    cd120 = pct(getattr(snapshot, "current_drawdown_120", None))
    cd252_val = getattr(snapshot, "current_drawdown_252", None)
    if cd252_val is None:
        cd252_val = getattr(snapshot, "drawdown_52w", None)
    cd252 = pct(cd252_val)

    mdd_3y = getattr(snapshot, "max_drawdown_3y", None)
    mdd_asof = getattr(snapshot, "drawdown_mdd_asof_date", None)
    peak_d = getattr(snapshot, "max_drawdown_3y_peak_date", None)
    trough_d = getattr(snapshot, "max_drawdown_3y_trough_date", None)
    if mdd_3y is not None:
        span_note = f"{peak_d} → {trough_d}；" if peak_d and trough_d else ""
        asof_note = f"截至 {html.escape(mdd_asof)} 上一有效收盘" if mdd_asof else "截至上一有效收盘"
        mdd_line = f"近3年历史最大回撤：{float(mdd_3y) * 100:.1f}%（{span_note}{asof_note}，仅作历史风险参考）\n"
    else:
        mdd_line = "近3年历史最大回撤：暂无（历史不足）\n"

    q_val = getattr(snapshot, "drawdown_percentile_252", None)
    ref_count = getattr(snapshot, "drawdown_ref_count", None)
    if q_val is not None and status in {"MATURE_FULL", "MATURE_PARTIAL"}:
        prefix = "部分参考；" if status == "MATURE_PARTIAL" else ""
        obs_text = f"{ref_count}个历史观测；含252日预热" if ref_count is not None else "含252日预热"
        pct_line = f"252日回撤历史分位：{float(q_val) * 100:.0f}%（{prefix}{obs_text}）\n"
    else:
        reason = getattr(snapshot, "drawdown_reason", None)
        if status == "INSUFFICIENT_HISTORY":
            status_text = "暂无（历史不足）"
        else:
            status_text = html.escape(_display_label(DRAWDOWN_STATUS_LABELS, status))
            if reason:
                status_text += f"（{html.escape(reason)}）"
        pct_line = f"252日回撤历史分位：{status_text}\n"

    basis_label = _display_label(
        TECHNICAL_BASIS_LABELS, getattr(snapshot, "drawdown_price_basis", None)
    )
    asof_date = getattr(snapshot, "drawdown_asof_date", None) or "暂无"
    basis_line = f"回撤口径：{html.escape(basis_label)}；截至 {html.escape(asof_date)}\n"

    shadow_id = getattr(snapshot, "shadow_model_id", None)
    shadow_total = getattr(snapshot, "shadow_total_score", None)
    shadow_reason = getattr(snapshot, "shadow_reason", None)
    if shadow_id:
        if shadow_total is not None:
            shadow_line = (
                f"研究评分：V2 {snapshot.total_score:.1f} / 候选 {html.escape(shadow_id)} "
                f"{float(shadow_total):.1f}（仅验证，不作为操作信号）\n"
            )
        else:
            reason_suffix = f"：{html.escape(shadow_reason)}" if shadow_reason else ""
            shadow_line = (
                f"研究评分：V2 {snapshot.total_score:.1f} / 候选 {html.escape(shadow_id)} "
                f"暂无{reason_suffix}（仅验证，不作为操作信号）\n"
            )
    else:
        shadow_line = ""

    return (
        "📉 <b>回撤与风险（研究指标）</b>\n"
        f"近60/120/252交易日当前回撤：{cd60} / {cd120} / {cd252}\n"
        f"{mdd_line}"
        f"{pct_line}"
        f"{basis_line}"
        f"{shadow_line}\n"
    )


def _position_bar(position: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, float(position)))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def _classify_ma200_label(ma200_deviation: float) -> str:
    dev = ma200_deviation * 100
    if dev <= -5:
        return "低于年线"
    if dev <= 5:
        return "贴近均线"
    return "高于年线"


def _classify_rsi14_label(rsi14: float) -> str:
    if rsi14 < 35:
        return "偏超卖"
    if rsi14 < 50:
        return "偏弱"
    if rsi14 <= 65:
        return "中性"
    return "偏强"


_DRIVER_CROWDING_LABELS = {
    "LOW": "低拥挤",
    "NORMAL": "拥挤正常",
    "ELEVATED": "拥挤偏热",
    "OVERHEATED": "拥挤过热",
}


def snapshot_one_line_summary(snapshot: OpportunitySnapshot) -> str:
    """Concise diagnostic synthesis without trading directives."""
    parts: list[str] = []
    if snapshot.dividend_bond_spread is not None:
        if snapshot.spread_percentile is not None:
            parts.append(
                f"利差 {snapshot.dividend_bond_spread:+.2f}（分位 {snapshot.spread_percentile * 100:.0f}%）"
            )
        else:
            parts.append(f"利差 {snapshot.dividend_bond_spread:+.2f}")
    elif snapshot.dividend_yield_used is not None:
        parts.append(f"股息率 {snapshot.dividend_yield_used:.2f}%")

    if snapshot.ma200_deviation is not None:
        parts.append(f"MA200 {snapshot.ma200_deviation * 100:+.1f}%({_classify_ma200_label(snapshot.ma200_deviation)})")
    elif snapshot.position_52w is not None:
        parts.append(f"52周位置 {snapshot.position_52w * 100:.0f}%")

    if snapshot.rsi14 is not None:
        parts.append(f"RSI14 {snapshot.rsi14:.0f}({_classify_rsi14_label(snapshot.rsi14)})")

    if snapshot.crowding_level == "OVERHEATED":
        parts.append("拥挤过热")
    elif snapshot.crowding_level == "LOW":
        parts.append("低拥挤")

    return " · ".join(parts) if parts else "当前数据有限，请结合明细观察"


def snapshot_key_drivers(snapshot: OpportunitySnapshot) -> Optional[str]:
    """Summarize the main positive drivers and drags without altering scoring."""
    if (
        snapshot.scoring_mode == "NONE"
        or snapshot.technical_price_basis == "unavailable"
        or getattr(snapshot, "active_model_available", None) is False
    ):
        return None
    strong: list[str] = []
    drags: list[str] = []

    val_ratio = float(snapshot.valuation_score or 0) / 45.0
    if snapshot.dividend_yield_used is not None and val_ratio >= 0.60:
        # Monotone: missing PB/bond can only reduce the score, so >=27/45 is already strong.
        strong.append(f"估值偏优({snapshot.valuation_score:.0f}/45)")
    elif _snapshot_valuation_components_complete(snapshot) and val_ratio <= 0.30:
        drags.append(f"估值偏贵({snapshot.valuation_score:.0f}/45)")

    has_long_term_metric = snapshot.ma200_deviation is not None or (
        snapshot.drawdown_score is not None and snapshot.active_model_available is True
    )
    if has_long_term_metric:
        lt_ratio = float(snapshot.long_term_score or 0) / 25.0
        if lt_ratio >= 0.60:
            if snapshot.ma200_deviation is not None:
                strong.append(
                    f"{_classify_ma200_label(snapshot.ma200_deviation)}"
                    f"(MA200 {snapshot.ma200_deviation * 100:+.1f}%)"
                )
            else:
                strong.append(f"长期低位({snapshot.long_term_score:.0f}/25)")
        elif lt_ratio <= 0.30:
            if snapshot.ma200_deviation is not None:
                drags.append(
                    f"{_classify_ma200_label(snapshot.ma200_deviation)}"
                    f"(MA200 {snapshot.ma200_deviation * 100:+.1f}%)"
                )
            else:
                drags.append(f"长期弱({snapshot.long_term_score:.0f}/25)")

    if snapshot.rsi14 is not None:
        tac_ratio = float(snapshot.tactical_score or 0) / 20.0
        rsi_text = f"RSI14 {snapshot.rsi14:.0f}({_classify_rsi14_label(snapshot.rsi14)})"
        if tac_ratio >= 0.60:
            strong.append(rsi_text)
        elif tac_ratio <= 0.30:
            drags.append(rsi_text)

    if snapshot.crowding_ratio is not None:
        crowd_ratio_pts = float(snapshot.crowding_score or 0) / 10.0
        crowd_level = snapshot.crowding_level or classify_crowding_level(snapshot.crowding_ratio)
        crowd_tag = _DRIVER_CROWDING_LABELS.get(crowd_level or "", "拥挤正常")
        crowd_text = f"{crowd_tag}({snapshot.crowding_ratio:.2f}x)"
        if crowd_ratio_pts >= 0.60:
            strong.append(crowd_text)
        elif crowd_ratio_pts <= 0.30:
            drags.append(crowd_text)

    segments: list[str] = []
    if strong:
        segments.append(f"看点：{'、'.join(strong)}")
    if drags:
        segments.append(f"拖累：{'、'.join(drags)}")
    return " ｜ ".join(segments) if segments else None


def format_opportunity_detail(snapshot: OpportunitySnapshot, alert_reason: Optional[str] = None) -> str:
    icon = level_icon(snapshot.level)
    safe_asset = html.escape(snapshot.asset_name)
    safe_benchmark = html.escape(snapshot.benchmark_name)

    def f(value, digits=2, suffix=""):
        return "暂无" if value is None else f"{float(value):.{digits}f}{suffix}"

    notes = "\n".join(f"- {html.escape(note)}" for note in snapshot.data_notes) or "- 无"
    trigger = {
        "threshold-crossing": "分数跨过该规则告警阈值",
        "level-upgrade": "机会等级升级",
    }.get(alert_reason or "")
    trigger_line = f"触发原因：<b>{trigger}</b>\n\n" if trigger else ""
    partial_warning = (
        "⚠️ <b>部分评分</b>\n"
        "复权技术历史数据不可用，本次结果不包含 MA200 / RSI14 / 拥挤度，请勿理解为完整评分。\n\n"
        if snapshot.technical_price_basis == "unavailable"
        else ""
    )
    if getattr(snapshot, "active_model_available", None) is False:
        partial_warning += (
            f"⚠️ <b>候选模型降级（{html.escape(str(snapshot.scoring_model))}）</b>\n"
            "当前回撤参考数据不可用，下方 V2 评分仅作诊断展示，不作为操作建议。\n\n"
        )
    price_lines = (
        f"当前价：{f(snapshot.spot_price if snapshot.spot_price is not None else snapshot.price, 3)}\n"
        if snapshot.technical_price_basis == "qfq_realtime"
        else (
            f"现价：{f(snapshot.spot_price, 3)} · 技术价：{f(snapshot.price, 3)}"
            f" · 技术日期：{html.escape(snapshot.technical_price_date or '暂无')}\n"
        )
    )
    proxy_line = (
        f"行情代理：<code>{html.escape(snapshot.pricing_asset_code)}</code>\n"
        if snapshot.pricing_asset_code and snapshot.pricing_asset_code != snapshot.asset_code
        else ""
    )
    delta_line = (
        f"较上次：{html.escape(snapshot.score_delta_reason)}\n"
        if snapshot.score_delta_reason
        else ""
    )

    # Deduplicated dividend yield line
    dp1 = snapshot.dividend_yield1
    dp2 = snapshot.dividend_yield2
    both_missing = dp1 is None and dp2 is None
    both_equal = dp1 is not None and dp2 is not None and abs(float(dp1) - float(dp2)) < 1e-6
    if snapshot.valuation_source == "etf_holdings":
        dy_line = f"股息率：{f(snapshot.dividend_yield_used, 2, '%')}（ETF 持仓估算）\n"
    elif both_missing or both_equal:
        dy_line = f"股息率：{f(snapshot.dividend_yield_used, 2, '%')}（{CSI_DIVIDEND_YIELD_FIELD}）\n"
    else:
        dy_line = (
            f"股息率：{f(snapshot.dividend_yield_used, 2, '%')}"
            f"（{CSI_DIVIDEND_YIELD_FIELD}；D/P1 {f(dp1, 2, '%')} / D/P2 {f(dp2, 2, '%')}）\n"
        )

    # Deduplicated PE + PB line
    pe1 = snapshot.pe1
    pe2 = snapshot.pe2
    if pe1 is not None and pe2 is not None and abs(float(pe1) - float(pe2)) >= 1e-6:
        pe_part = f"PE1：{f(pe1, 2)} / PE2：{f(pe2, 2)}"
    else:
        pe_val = pe2 if pe2 is not None else pe1
        pe_part = f"PE：{f(pe_val, 2)}"
    pe_pb_line = f"{pe_part} · PB：{f(snapshot.pb, 2)}\n" if snapshot.has_pb else f"{pe_part}\n"

    if snapshot.valuation_source == "csindex" and snapshot.has_pb:
        pe_pb_line += "PB 可含 ETF 持仓估算\n"

    mode_label = _display_label(SCORING_MODE_LABELS, snapshot.scoring_mode)
    pct_parts: list[str] = []
    if snapshot.dividend_yield_percentile is not None:
        pct_parts.append(f"股息率 {snapshot.dividend_yield_percentile * 100:.0f}%")
    if snapshot.spread_percentile is not None:
        pct_parts.append(f"利差 {snapshot.spread_percentile * 100:.0f}%")
    if snapshot.pe_percentile is not None:
        pct_parts.append(f"PE {snapshot.pe_percentile * 100:.0f}%")
    if snapshot.pb_percentile is not None:
        pct_parts.append(f"PB {snapshot.pb_percentile * 100:.0f}%")
    if not pct_parts:
        percentile_lines = f"历史分位：暂无（<code>{html.escape(mode_label)}</code>）\n"
    else:
        percentile_lines = (
            f"分位：{' · '.join(pct_parts)}\n"
            f"评分模式：<code>{html.escape(mode_label)}</code>\n"
        )

    bond_line = (
        f"国债10Y：{f(snapshot.cn10y, 2, '%')}（{html.escape(snapshot.cn10y_source or '暂无')}）"
        f" · 利差：{f(snapshot.dividend_bond_spread, 2, ' 个百分点')}\n"
    )
    if snapshot.dividend_bond_ratio is not None:
        bond_line = (
            f"国债10Y：{f(snapshot.cn10y, 2, '%')}（{html.escape(snapshot.cn10y_source or '暂无')}）"
            f" · 股息率/国债比值：{f(snapshot.dividend_bond_ratio, 2, 'x')}\n"
            f"股息率—国债利差：{f(snapshot.dividend_bond_spread, 2, ' 个百分点')}\n"
        )

    ma_line = (
        f"MA200：{f(snapshot.ma200, 3)}"
        f"（偏离 {f(None if snapshot.ma200_deviation is None else snapshot.ma200_deviation * 100, 2, '%')}）\n"
    )

    pb_score = score_pb(snapshot.pb, snapshot.pb_percentile)
    rs_line = (
        f"相对沪深300（60日）：{snapshot.relative_strength_60d * 100:+.2f}%\n"
        if snapshot.relative_strength_60d is not None
        else ""
    )
    crowding_line = (
        f"交易拥挤度（20/120量比）：{f(snapshot.crowding_ratio, 2, 'x')}（{html.escape(_display_label(CROWDING_LEVEL_LABELS, snapshot.crowding_level))}）\n"
        if snapshot.crowding_ratio is not None
        else "交易拥挤度（20/120量比）：暂无\n"
    )

    cand_spec = DRAWDOWN_CANDIDATE_MODELS.get(_normalized_model(snapshot.scoring_model))
    if (
        cand_spec is not None
        and snapshot.ma200_score is not None
        and snapshot.drawdown_score is not None
        and getattr(snapshot, "active_model_available", None) is not False
    ):
        breakdown = (
            f"🧮 <b>评分明细</b>\n"
            f"股息率：{snapshot.dividend_yield_score:.0f} / 20 ｜ 利差/比值：{snapshot.spread_score:.0f} / 15\n"
            f"PB 估值：{pb_score:.0f} / 10 ｜ RSI14：{score_rsi14(snapshot.rsi14):.0f} / 20\n"
            f"MA200：{snapshot.ma200_score:.1f} / {cand_spec['ma200_weight']:g} ｜ 回撤分位：{snapshot.drawdown_score:.1f} / {cand_spec['dd_weight']:g}\n"
            f"交易拥挤度：{score_crowding(snapshot.crowding_ratio):.0f} / 10\n\n"
        )
    else:
        breakdown = (
            f"🧮 <b>评分明细</b>\n"
            f"股息率：{snapshot.dividend_yield_score:.0f} / 20 ｜ 利差/比值：{snapshot.spread_score:.0f} / 15\n"
            f"PB 估值：{pb_score:.0f} / 10 ｜ MA200：{score_ma200(snapshot.ma200_deviation):.0f} / 25\n"
            f"RSI14：{score_rsi14(snapshot.rsi14):.0f} / 20 ｜ 交易拥挤度：{score_crowding(snapshot.crowding_ratio):.0f} / 10\n\n"
        )

    if snapshot.valuation_source in (None, "", "csindex"):
        valuation_date_part = f"中证估值：{html.escape(snapshot.valuation_date or '暂无')}"
    else:
        source_label = _display_label(VALUATION_SOURCE_LABELS, snapshot.valuation_source)
        valuation_date_part = (
            f"指数估值：{html.escape(snapshot.valuation_date or '暂无')}（{html.escape(source_label)}）"
        )
    risk = snapshot_risk_warning(snapshot)
    risk_line = f"{html.escape(HIGH_RISK_WARNING_LABELS[risk])}\n" if risk in HIGH_RISK_WARNING_LABELS else ""
    dca_line = f"参考定投：{html.escape(snapshot_dca_action(snapshot))}\n"
    conclusion_line = f"结论：{html.escape(snapshot_one_line_summary(snapshot))}\n"
    drivers = snapshot_key_drivers(snapshot)
    drivers_line = f"重点：{html.escape(drivers)}\n" if drivers else ""

    dy_range_line = (
        f"股息率区间（近{VALUATION_PERCENTILE_LOOKBACK_YEARS}年）："
        f"均值 {snapshot.dy_history_mean:.2f}%（{snapshot.dy_history_min:.2f}% ~ {snapshot.dy_history_max:.2f}%）\n"
        if (
            snapshot.dy_history_mean is not None
            and snapshot.dy_history_min is not None
            and snapshot.dy_history_max is not None
        )
        else ""
    )
    spread_range_line = (
        f"利差区间（近{VALUATION_PERCENTILE_LOOKBACK_YEARS}年）："
        f"均值 {snapshot.spread_history_mean:.2f}（{snapshot.spread_history_min:.2f} ~ {snapshot.spread_history_max:.2f}）\n"
        if (
            snapshot.spread_history_mean is not None
            and snapshot.spread_history_min is not None
            and snapshot.spread_history_max is not None
        )
        else ""
    )
    position_52w_line = (
        f"52周位置：{snapshot.position_52w * 100:.0f}% [{_position_bar(snapshot.position_52w)}]"
        f"（低 {f(snapshot.low_52w, 3)} ~ 高 {f(snapshot.high_52w, 3)}）\n"
        if snapshot.position_52w is not None
        else ""
    )
    ma_refs = calculate_ma200_reference_prices(snapshot.ma200)
    ref_prices_line = (
        f"MA200 +10%警戒 {ma_refs['plus_10']:.3f}\n"
        if ma_refs and snapshot.ma200_deviation is not None and snapshot.ma200_deviation >= 0.05
        else ""
    )
    trend_z_line = (
        f"对数趋势通道：Z={snapshot.trend_channel_z:+.2f}σ（近5年因果口径）\n"
        if snapshot.trend_channel_z is not None
        else ""
    )
    drawdown_section = _format_drawdown_diagnostic_section(snapshot)
    return (
        f"{icon} <b>红利机会 · {html.escape(_display_label(OPPORTUNITY_LEVEL_LABELS, snapshot.level))}</b>\n"
        f"评分：<b>{snapshot.total_score:.0f} / 100</b> · {dca_line}"
        f"{conclusion_line}"
        f"{drivers_line}"
        f"{risk_line}"
        f"{delta_line}\n"
        f"{partial_warning}"
        f"{trigger_line}"
        f"{safe_asset} (<code>{html.escape(snapshot.asset_code)}</code>)\n"
        f"{proxy_line}"
        f"估值基准：{safe_benchmark} (<code>{html.escape(snapshot.benchmark_code)}</code>)\n\n"
        f"📊 <b>估值</b> {snapshot.valuation_score:.0f} / 45\n"
        f"{dy_line}"
        f"{pe_pb_line}"
        f"{bond_line}"
        f"{percentile_lines}"
        f"{dy_range_line}"
        f"{spread_range_line}\n"
        f"📉 <b>长期</b> {snapshot.long_term_score:.0f} / 25\n"
        f"{price_lines}"
        f"{ma_line}"
        f"{position_52w_line}"
        f"{ref_prices_line}"
        f"{format_drawdown_targets(snapshot)}"
        f"{trend_z_line}\n"
        f"⚡ <b>战术</b> {snapshot.tactical_score:.0f} / 20 · 🌊 <b>拥挤风控</b> {snapshot.crowding_score:.0f} / 10\n"
        f"RSI14：{f(snapshot.rsi14, 2)}\n"
        f"{crowding_line}"
        f"{rs_line}\n"
        f"{drawdown_section}"
        f"{breakdown}"
        f"📅 <b>数据日期</b>\n"
        f"技术价格：{html.escape(snapshot.technical_price_date or '暂无')} · "
        f"价格基准：<code>{html.escape(_display_label(TECHNICAL_BASIS_LABELS, snapshot.technical_price_basis))}</code>\n"
        f"{valuation_date_part} · 中国十年期国债：{html.escape(snapshot.cn10y_date or '暂无')}（{html.escape(snapshot.cn10y_source or '暂无')}）\n"
        f"数据质量：<code>{html.escape(_display_label(DATA_QUALITY_LABELS, snapshot.data_quality))}</code>\n"
        f"备注：\n{notes}"
    )


def valuation_origin(snapshot: OpportunitySnapshot, *, show_pb: bool = False) -> str:
    """Only the row source is stored. A CSI row can include a separately supplied PB."""
    source = getattr(snapshot, "valuation_source", None)
    if source == "etf_holdings":
        return "估值来自 ETF 持仓估算\n"
    if source == "csv_import":
        return "估值来自本地导入\n"
    if source == "csindex":
        pb = " · PB 可含 ETF 持仓估算" if show_pb and snapshot.has_pb else ""
        return f"中证指数{CSI_DIVIDEND_YIELD_FIELD}{pb}\n"
    return ""


def format_yield_summary(snapshot: OpportunitySnapshot) -> str:
    if snapshot.dividend_yield_used is None:
        return "股息率暂无\n"
    line = f"股息率 {snapshot.dividend_yield_used:.2f}%"
    if snapshot.dividend_bond_spread is not None:
        line += f" · 股债利差 {snapshot.dividend_bond_spread:+.2f} 个百分点"
    return line + "\n" + valuation_origin(snapshot)


def format_metric_lines(snapshot: OpportunitySnapshot) -> list[str]:
    """Metrics for the compact automatic alert."""
    def f(value, digits, suffix="", scale=1):
        return "暂无" if value is None else f"{float(value) * scale:.{digits}f}{suffix}"

    lines = [
        f"股息率：{f(snapshot.dividend_yield_used, 2, '%')}",
        f"股息率—国债利差：{f(snapshot.dividend_bond_spread, 2, ' 个百分点')}",
    ]
    if origin := valuation_origin(snapshot, show_pb=True):
        lines.append(origin.rstrip())
    if snapshot.has_pb:
        lines.append(f"PB：{f(snapshot.pb, 2)}")
    elif snapshot.dividend_yield_used is not None:
        lines.append("PB 缺失，估值中该项计 0 分")
    lines.extend([
        f"MA200 偏离度：{f(snapshot.ma200_deviation, 1, '%', 100)}",
        f"RSI14：{f(snapshot.rsi14, 1)}",
    ])
    return lines


def format_opportunity_alert(snapshot: OpportunitySnapshot, reason: Optional[str] = None) -> str:
    """Compact automatic alert; full audit remains available via /opcheck."""
    icon = level_icon(snapshot.level)
    metrics = "\n".join(format_metric_lines(snapshot))
    trigger = {
        "threshold-crossing": "分数跨过告警阈值",
        "level-upgrade": "机会等级升级",
    }.get(reason or "", "机会告警")
    proxy_line = (
        f"行情代理：<code>{html.escape(snapshot.pricing_asset_code)}</code>\n"
        if snapshot.pricing_asset_code and snapshot.pricing_asset_code != snapshot.asset_code
        else ""
    )
    score_lines = (
        f"估值：{snapshot.valuation_score:.0f}/45\n"
        f"长期：{snapshot.long_term_score:.0f}/25\n"
        f"战术：{snapshot.tactical_score:.0f}/20\n"
        f"拥挤风控：{snapshot.crowding_score:.0f}/10\n\n"
    )
    risk = snapshot_risk_warning(snapshot)
    risk_block = f"{html.escape(HIGH_RISK_WARNING_LABELS[risk])}\n\n" if risk in HIGH_RISK_WARNING_LABELS else ""
    return (
        f"{icon} <b>红利机会 · {_display_label(OPPORTUNITY_LEVEL_LABELS, snapshot.level)}</b> — <b>{snapshot.total_score:.0f}/100</b>\n\n"
        f"{html.escape(snapshot.asset_name)} (<code>{html.escape(snapshot.asset_code)}</code>)\n"
        f"{proxy_line}"
        f"估值基准：{html.escape(snapshot.benchmark_name)}\n\n"
        f"{score_lines}"
        f"{metrics}\n"
        f"{format_drawdown_targets(snapshot)}\n"
        f"估值日期：{html.escape(snapshot.valuation_date or '暂无')}\n"
        f"国债日期：{html.escape(snapshot.cn10y_date or '暂无')}\n"
        f"价格日期：{html.escape(snapshot.technical_price_date or '暂无')}\n\n"
        f"模式：<code>{html.escape(_display_label(SCORING_MODE_LABELS, snapshot.scoring_mode))}</code>\n"
        f"数据：<code>{html.escape(_display_label(DATA_QUALITY_LABELS, snapshot.data_quality))}</code>\n\n"
        f"{risk_block}"
        f"触发原因：{html.escape(trigger)}\n"
        f"使用 /opcheck {snapshot.rule_id} 查看完整详情。"
    )


def format_opportunity_chunks(
    snapshot: OpportunitySnapshot,
    max_len: int = 3800,
    alert_reason: Optional[str] = None,
) -> list[str]:
    return split_message(
        format_opportunity_detail(snapshot, alert_reason=alert_reason),
        max_len=max_len,
    )
