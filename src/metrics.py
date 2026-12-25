"""Pure opportunity metrics and scoring functions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
import statistics
from typing import Iterable, Optional, Sequence

import numpy as np
import pandas as pd

from .scoring_config import (
    CROWDING_BUCKETS,
    CROWDING_ELEVATED_THRESHOLD,
    CROWDING_LOW_THRESHOLD,
    CROWDING_OVERHEAT_THRESHOLD,
    DEFAULT_MIN_VALUATION_SCORE,
    DIVIDEND_YIELD_BUCKETS,
    HIGH_RISK_DY_PERCENTILE_MAX,
    HIGH_RISK_MA200_DEVIATION_MIN,
    HIGH_RISK_OVERVALUED_TOTAL_SCORE_MAX,
    HIGH_RISK_TREND_Z_MIN,
    HIGH_RISK_VALUATION_SCORE_MAX,
    MA200_BUCKETS,
    OPPORTUNITY_LEVELS,
    PB_BUCKETS,
    RATIO_BUCKETS,
    RSI14_BUCKETS,
    SMART_DCA_MULTIPLIERS,
    SPREAD_BUCKETS,
    TREND_CHANNEL_MAX_SESSIONS,
)


def _valid_values(values: Iterable[float]) -> list[float]:
    result = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            result.append(number)
    return result


def _clamp_score(score: float, maximum: float) -> float:
    try:
        value = float(score)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return round(max(0.0, min(float(maximum), value)), 2)


def _bucket_score(value: Optional[float], buckets: Sequence[tuple[float, float]], maximum: float) -> float:
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    for boundary, score in buckets:
        if number < boundary:
            return float(score)
    return float(maximum)


def valid_close_count(closes: Iterable[float]) -> int:
    return len(_valid_values(closes))


def calculate_ma200(closes: Iterable[float]) -> Optional[float]:
    values = _valid_values(closes)
    if len(values) < 200:
        return None
    return float(sum(values[-200:]) / 200)


def calculate_ma200_deviation(current_price: Optional[float], ma200: Optional[float]) -> Optional[float]:
    if current_price is None or ma200 is None or ma200 == 0:
        return None
    try:
        current = float(current_price)
        average = float(ma200)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current) or not math.isfinite(average) or average == 0:
        return None
    return current / average - 1


def calculate_52w_high(closes: Iterable[float]) -> Optional[float]:
    values = _valid_values(closes)
    if len(values) < 252:
        return None
    return max(values[-252:])


def calculate_52w_low(closes: Iterable[float]) -> Optional[float]:
    values = _valid_values(closes)
    if len(values) < 252:
        return None
    return min(values[-252:])


def calculate_52w_position(
    current_price: Optional[float],
    low_52w: Optional[float],
    high_52w: Optional[float],
) -> Optional[float]:
    current = _finite_float(current_price)
    low = _finite_float(low_52w)
    high = _finite_float(high_52w)
    if current is None or low is None or high is None or high <= low:
        return None
    return max(0.0, min(1.0, (current - low) / (high - low)))


def calculate_ma200_reference_prices(ma200: Optional[float]) -> Optional[dict[str, float]]:
    base = _finite_float(ma200)
    if base is None or base <= 0:
        return None
    return {
        "ma200": base,
        "minus_5": base * 0.95,
        "minus_10": base * 0.90,
        "plus_10": base * 1.10,
    }


def calculate_history_summary(values: Iterable[float]) -> Optional[tuple[float, float, float]]:
    valid = _valid_values(values)
    if not valid:
        return None
    return (float(sum(valid) / len(valid)), float(min(valid)), float(max(valid)))


@dataclass(frozen=True)
class LogTrendChannel:
    """Log-linear OLS regression trend channel (purely diagnostic)."""

    dates: list[date]
    prices: np.ndarray
    trend: np.ndarray
    upper_1: np.ndarray
    lower_1: np.ndarray
    upper_2: np.ndarray
    lower_2: np.ndarray
    current_z: float
    annualized_growth: float
    sigma_pct: float
    start_date: date
    end_date: date
    obs_count: int
    span_years: float


def calculate_log_trend_channel(
    closes: pd.Series,
    *,
    min_obs: int = 504,
    min_span_years: float = 2.0,
    max_sessions: Optional[int] = TREND_CHANNEL_MAX_SESSIONS,
    max_calendar_days: Optional[int] = None,
) -> Optional[LogTrendChannel]:
    """Fit a log-linear OLS channel over positive finite closes; diagnostic only."""
    if closes is None or closes.empty:
        return None
    normalized = _normalize_date_series(closes)
    if max_calendar_days is not None and max_calendar_days > 0 and not normalized.empty:
        cutoff = normalized.index.max() - pd.Timedelta(days=int(max_calendar_days))
        normalized = normalized.loc[normalized.index >= cutoff]
    if max_sessions is not None and max_sessions > 0 and len(normalized) > max_sessions:
        normalized = normalized.iloc[-max_sessions:]
    if len(normalized) < min_obs:
        return None
    dates = [ts.date() for ts in normalized.index]
    start_date = dates[0]
    end_date = dates[-1]
    span_years = (end_date - start_date).days / 365.0
    if span_years < min_span_years:
        return None
    prices = normalized.to_numpy(dtype=float)
    if not np.all(np.isfinite(prices)) or np.any(prices <= 0):
        return None
    elapsed_years = np.array([(d - start_date).days / 365.25 for d in dates], dtype=float)
    log_prices = np.log(prices)
    try:
        slope, intercept = np.polyfit(elapsed_years, log_prices, 1)
    except (np.linalg.LinAlgError, ValueError, TypeError):
        return None
    if not (math.isfinite(slope) and math.isfinite(intercept)):
        return None
    fitted_log = intercept + slope * elapsed_years
    residuals = log_prices - fitted_log
    sigma = float(np.std(residuals, ddof=1))
    if not math.isfinite(sigma) or sigma <= 1e-12:
        return None
    current_z = float(residuals[-1] / sigma)
    annualized_growth = math.exp(float(slope)) - 1.0
    sigma_pct = math.exp(sigma) - 1.0
    if not (math.isfinite(current_z) and math.isfinite(annualized_growth) and math.isfinite(sigma_pct)):
        return None
    return LogTrendChannel(
        dates=dates,
        prices=prices,
        trend=np.exp(fitted_log),
        upper_1=np.exp(fitted_log + sigma),
        lower_1=np.exp(fitted_log - sigma),
        upper_2=np.exp(fitted_log + 2.0 * sigma),
        lower_2=np.exp(fitted_log - 2.0 * sigma),
        current_z=current_z,
        annualized_growth=annualized_growth,
        sigma_pct=sigma_pct,
        start_date=start_date,
        end_date=end_date,
        obs_count=len(dates),
        span_years=span_years,
    )


def calculate_52w_drawdown(current_price: Optional[float], high_52w: Optional[float]) -> Optional[float]:
    if current_price is None or high_52w is None or high_52w == 0:
        return None
    try:
        current = float(current_price)
        high = float(high_52w)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current) or not math.isfinite(high) or high == 0:
        return None
    return 1 - current / high


def calculate_percentile(current: Optional[float], history: Iterable[float]) -> Optional[float]:
    """Return the average-rank percentile; ties receive the same midpoint rank."""
    if current is None:
        return None
    try:
        current_value = float(current)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current_value):
        return None
    values = _valid_values(history)
    if not values:
        return None
    less = sum(value < current_value for value in values)
    equal = sum(value == current_value for value in values)
    # Mid-rank for ties; for an unseen value this is the midpoint between neighbors.
    return max(0.0, min(1.0, (less + (equal + 1) / 2) / len(values)))


def _finite_float(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _descending_bucket_score(
    value: Optional[float],
    buckets: Sequence[tuple[float, float]],
    maximum: float,
) -> float:
    number = _finite_float(value)
    if number is None:
        return 0.0
    for boundary, score in buckets:
        if number >= boundary:
            return float(score)
    return float(maximum)


def _operator_bucket_score(
    value: Optional[float],
    buckets: Sequence[tuple[str, float, float]],
) -> float:
    number = _finite_float(value)
    if number is None:
        return 0.0
    for operator, boundary, score in buckets:
        if (operator == ">" and number > boundary) or (operator == ">=" and number >= boundary):
            return float(score)
    return 0.0


def score_dividend_yield(value: Optional[float], percentile: Optional[float] = None) -> float:
    if _finite_float(value) is None:
        return 0.0
    if percentile is not None:
        return _clamp_score(float(percentile) * 20, 20)
    return _clamp_score(_bucket_score(value, DIVIDEND_YIELD_BUCKETS, 20), 20)


def score_dividend_bond_spread(
    spread: Optional[float],
    ratio: Optional[float] = None,
    spread_percentile: Optional[float] = None,
) -> float:
    if _finite_float(spread) is None and _finite_float(ratio) is None:
        return 0.0
    if spread_percentile is not None:
        return _clamp_score(float(spread_percentile) * 15, 15)
    spread_pts = _bucket_score(spread, SPREAD_BUCKETS, 15) if spread is not None else 0.0
    ratio_pts = _bucket_score(ratio, RATIO_BUCKETS, 15) if ratio is not None else 0.0
    return _clamp_score(max(spread_pts, ratio_pts), 15)


def score_pb(pb: Optional[float], pb_percentile: Optional[float] = None) -> float:
    pb_val = _finite_float(pb)
    if pb_val is None or pb_val <= 0:
        return 0.0
    if pb_percentile is not None:
        return _clamp_score((1.0 - float(pb_percentile)) * 10, 10)
    return _clamp_score(_descending_bucket_score(pb_val, PB_BUCKETS, 10), 10)


def score_ma200(deviation: Optional[float]) -> float:
    return _clamp_score(_operator_bucket_score(deviation, MA200_BUCKETS), 25)


def score_rsi14(rsi14: Optional[float]) -> float:
    return _clamp_score(_descending_bucket_score(rsi14, RSI14_BUCKETS, 20), 20)


def score_crowding(crowding_ratio: Optional[float]) -> float:
    value = _finite_float(crowding_ratio)
    if value is None or value <= 0:
        return 0.0
    return _clamp_score(_descending_bucket_score(value, CROWDING_BUCKETS, 10), 10)


def classify_opportunity_level(
    total_score_value: float,
    valuation_available: bool = True,
    valuation_score: float = 45,
    stale_valuation: bool = False,
    min_valuation_score: float = DEFAULT_MIN_VALUATION_SCORE,
    scoring_mode: str = "PERCENTILE",
    crowding_ratio: Optional[float] = None,
) -> str:
    score = _clamp_score(total_score_value, 100)
    level = "NEUTRAL"
    for boundary, candidate, _ in OPPORTUNITY_LEVELS:
        if score >= boundary:
            level = candidate
    if not valuation_available or stale_valuation or valuation_score < min_valuation_score:
        if level in {"MODERATE", "STRONG", "RARE"}:
            return "WATCH"
    if scoring_mode == "NONE" and level in {"MODERATE", "STRONG", "RARE"}:
        return "WATCH"
    if scoring_mode in {"MIXED", "ABSOLUTE_FALLBACK"} and level == "RARE":
        level = "STRONG"
    if (
        crowding_ratio is not None
        and math.isfinite(crowding_ratio)
        and crowding_ratio >= CROWDING_OVERHEAT_THRESHOLD
        and level in {"STRONG", "RARE"}
    ):
        return "MODERATE"
    return level


def level_rank(level: Optional[str]) -> int:
    return {name: index for index, (_, name, _) in enumerate(OPPORTUNITY_LEVELS)}.get(level or "NEUTRAL", 0)


def is_level_upgrade(previous: Optional[str], current: Optional[str]) -> bool:
    return level_rank(current) > level_rank(previous)


def level_icon(level: Optional[str]) -> str:
    return {name: icon for _, name, icon in OPPORTUNITY_LEVELS}.get(level or "NEUTRAL", "⚪")


def total_score(*scores: Optional[float]) -> float:
    values = []
    for score in scores:
        try:
            value = float(score or 0)
        except (TypeError, ValueError):
            value = 0
        values.append(value if math.isfinite(value) else 0)
    return _clamp_score(sum(values), 100)


# --- Auxiliary diagnostic & crowding metrics ---

def calculate_ma(closes: Iterable[float], window: int) -> Optional[float]:
    if window <= 0:
        return None
    values = _valid_values(closes)
    if len(values) < window:
        return None
    return float(sum(values[-window:]) / window)


def calculate_ma60_deviation(
    current_price: Optional[float], closes: Iterable[float]
) -> Optional[float]:
    ma60 = calculate_ma(closes, 60)
    return calculate_ma200_deviation(current_price, ma60)


def calculate_dividend_bond_ratio(
    dividend_yield: Optional[float], cn10y: Optional[float]
) -> Optional[float]:
    if dividend_yield is None or cn10y is None:
        return None
    try:
        dy = float(dividend_yield)
        bond = float(cn10y)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(dy) or not math.isfinite(bond) or bond <= 0 or dy < 0:
        return None
    return dy / bond


def calculate_crowding_ratio(
    amounts: Iterable[float],
    short_window: int = 20,
    long_window: int = 120,
    min_long_periods: int = 60,
) -> Optional[float]:
    """20d mean turnover amount divided by 120d median turnover amount."""
    valid = [value for value in _valid_values(amounts) if value > 0]
    required = max(short_window, min_long_periods)
    if len(valid) < required or short_window <= 0 or long_window <= 0:
        return None
    short_mean = sum(valid[-short_window:]) / short_window
    long_median = statistics.median(valid[-long_window:])
    if not math.isfinite(long_median) or long_median <= 0:
        return None
    return short_mean / long_median


def classify_crowding_level(crowding_ratio: Optional[float]) -> Optional[str]:
    if crowding_ratio is None:
        return None
    try:
        value = float(crowding_ratio)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    if value >= CROWDING_OVERHEAT_THRESHOLD:
        return "OVERHEATED"
    if value >= CROWDING_ELEVATED_THRESHOLD:
        return "ELEVATED"
    if value <= CROWDING_LOW_THRESHOLD:
        return "LOW"
    return "NORMAL"


def _normalize_date_series(series: pd.Series) -> pd.Series:
    if series is None or series.empty:
        return pd.Series(dtype=float)
    values = pd.to_numeric(series, errors="coerce")
    dates = pd.to_datetime(series.index, errors="coerce")
    frame = pd.DataFrame({"date": dates.normalize(), "value": values.values}).dropna()
    frame = frame[frame["value"] > 0]
    if frame.empty:
        return pd.Series(dtype=float)
    frame = frame.drop_duplicates("date", keep="last").sort_values("date")
    return pd.Series(frame["value"].values, index=frame["date"])


def calculate_relative_strength_60d(
    asset_closes: pd.Series,
    market_closes: pd.Series,
    window: int = 60,
) -> Optional[float]:
    """60d excess return vs broad market, aligned strictly up to asset's latest date."""
    if window <= 0 or asset_closes is None or market_closes is None:
        return None
    asset_s = _normalize_date_series(asset_closes)
    mkt_s = _normalize_date_series(market_closes)
    if asset_s.empty or mkt_s.empty:
        return None
    mkt_s = mkt_s.loc[mkt_s.index <= asset_s.index.max()]
    aligned = pd.concat([asset_s.rename("asset"), mkt_s.rename("market")], axis=1, join="inner").dropna()
    if len(aligned) < window + 1:
        return None
    a_now, a_prev = float(aligned["asset"].iloc[-1]), float(aligned["asset"].iloc[-1 - window])
    m_now, m_prev = float(aligned["market"].iloc[-1]), float(aligned["market"].iloc[-1 - window])
    if a_prev <= 0 or m_prev <= 0:
        return None
    result = (a_now / a_prev - 1.0) - (m_now / m_prev - 1.0)
    return float(result) if math.isfinite(result) else None


VALID_ADVICE_DATA_QUALITIES = frozenset({"OK", "INSUFFICIENT_VALUATION_HISTORY"})


def _advice_data_is_degraded(
    scoring_mode: str,
    technical_price_basis: str,
    data_quality: Optional[str] = "OK",
) -> bool:
    if scoring_mode == "NONE" or technical_price_basis == "unavailable":
        return True
    if data_quality is not None and data_quality not in VALID_ADVICE_DATA_QUALITIES:
        return True
    return False


def assess_high_risk_warning(
    *,
    scoring_mode: str = "PERCENTILE",
    technical_price_basis: str = "qfq_realtime",
    data_quality: Optional[str] = "OK",
    valuation_components_complete: bool = True,
    valuation_score: Optional[float] = None,
    dividend_yield_percentile: Optional[float] = None,
    ma200_deviation: Optional[float] = None,
    crowding_ratio: Optional[float] = None,
    total_score: Optional[float] = None,
    trend_channel_z: Optional[float] = None,
) -> Optional[str]:
    """Identify stretched high-valuation, high-crowding, or trend-channel high zones (no sell scoring)."""
    if _advice_data_is_degraded(scoring_mode, technical_price_basis, data_quality):
        return None
    val_s = _finite_float(valuation_score)
    dy_pct = _finite_float(dividend_yield_percentile)
    ma_dev = _finite_float(ma200_deviation)
    crowd = _finite_float(crowding_ratio)
    tot = _finite_float(total_score)
    trend_z = _finite_float(trend_channel_z)

    expensive_by_score = (
        valuation_components_complete
        and val_s is not None
        and val_s <= HIGH_RISK_VALUATION_SCORE_MAX
    )
    expensive_by_dy_pct = dy_pct is not None and dy_pct < HIGH_RISK_DY_PERCENTILE_MAX
    expensive = expensive_by_score or expensive_by_dy_pct
    stretched = ma_dev is not None and ma_dev >= HIGH_RISK_MA200_DEVIATION_MIN
    overheated = crowd is not None and crowd >= CROWDING_OVERHEAT_THRESHOLD

    if overheated and (expensive or stretched):
        return "OVERHEATED_HIGH"
    if (
        valuation_components_complete
        and expensive
        and stretched
        and tot is not None
        and tot < HIGH_RISK_OVERVALUED_TOTAL_SCORE_MAX
    ):
        return "OVERVALUED_HIGH"
    if stretched and trend_z is not None and trend_z >= HIGH_RISK_TREND_Z_MIN:
        return "STRETCHED_HIGH"
    return None


def recommend_dca_action(
    level: Optional[str],
    *,
    scoring_mode: str = "PERCENTILE",
    technical_price_basis: str = "qfq_realtime",
    data_quality: Optional[str] = "OK",
    risk_warning: Optional[str] = None,
) -> str:
    """Map opportunity level and high-risk status to a concise DCA sizing hint."""
    if _advice_data_is_degraded(scoring_mode, technical_price_basis, data_quality):
        return "数据降级/暂不建议"
    if risk_warning == "OVERHEATED_HIGH":
        return "暂停定投/评估止盈"
    if risk_warning == "OVERVALUED_HIGH":
        return "暂停定投/注意回撤"
    if risk_warning == "STRETCHED_HIGH":
        return "暂停定投/等回落"
    normalized_level = level or "NEUTRAL"
    multiplier = SMART_DCA_MULTIPLIERS.get(normalized_level, 0.5)
    if normalized_level == "NEUTRAL":
        return f"{multiplier:g}x/观望"
    return f"{multiplier:g}x"
