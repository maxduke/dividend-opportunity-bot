"""Pure opportunity metrics and scoring functions."""

from __future__ import annotations

import math
import statistics
from typing import Iterable, Optional, Sequence

import pandas as pd

from .scoring_config import (
    CROWDING_ELEVATED_THRESHOLD,
    CROWDING_LOW_THRESHOLD,
    CROWDING_OVERHEAT_THRESHOLD,
    DIVIDEND_YIELD_BUCKETS,
    DRAWDOWN_BUCKETS,
    HIGH_RISK_DY_PERCENTILE_MAX,
    HIGH_RISK_MA200_DEVIATION_MIN,
    HIGH_RISK_OVERVALUED_TOTAL_SCORE_MAX,
    HIGH_RISK_VALUATION_SCORE_MAX,
    MA200_BUCKETS,
    OPPORTUNITY_LEVELS,
    RSI_BUCKETS,
    SMART_DCA_MULTIPLIERS,
    SPREAD_BUCKETS,
    V2_CROWDING_BUCKETS,
    V2_DIVIDEND_YIELD_BUCKETS,
    V2_MA200_BUCKETS,
    V2_MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
    V2_PB_BUCKETS,
    V2_RATIO_BUCKETS,
    V2_RSI14_BUCKETS,
    V2_SPREAD_BUCKETS,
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


def score_dividend_yield(value: Optional[float], percentile: Optional[float] = None) -> float:
    if value is None:
        return 0.0
    if percentile is not None:
        return _clamp_score(float(percentile) * 30, 30)
    return _clamp_score(_bucket_score(value, DIVIDEND_YIELD_BUCKETS, 30), 30)


def score_dividend_bond_spread(value: Optional[float], percentile: Optional[float] = None) -> float:
    if value is None:
        return 0.0
    if percentile is not None:
        return _clamp_score(float(percentile) * 20, 20)
    return _clamp_score(_bucket_score(value, SPREAD_BUCKETS, 20), 20)


def score_ma200(deviation: Optional[float]) -> float:
    if deviation is None:
        return 0.0
    try:
        value = float(deviation)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    for operator, boundary, score in MA200_BUCKETS:
        if (operator == ">" and value > boundary) or (operator == ">=" and value >= boundary):
            return float(score)
    return 0.0


def score_drawdown(drawdown: Optional[float]) -> float:
    return _clamp_score(_bucket_score(drawdown, DRAWDOWN_BUCKETS, 10), 10)


def score_rsi(rsi: Optional[float]) -> float:
    if rsi is None:
        return 0.0
    try:
        value = float(rsi)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    for boundary, score in RSI_BUCKETS:
        if value >= boundary:
            return float(score)
    return 20.0


def classify_opportunity_level(
    total_score: float,
    valuation_available: bool = True,
    valuation_score: float = 50,
    stale_valuation: bool = False,
    min_valuation_score: float = 20,
    scoring_mode: str = "PERCENTILE",
) -> str:
    score = _clamp_score(total_score, 100)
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
        return "STRONG"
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


# --- V2 enhanced metrics and scoring functions ---

def _descending_bucket_score(
    value: Optional[float],
    buckets: Sequence[tuple[float, float]],
    maximum: float,
) -> float:
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    for boundary, score in buckets:
        if number >= boundary:
            return float(score)
    return float(maximum)


def _operator_bucket_score(
    value: Optional[float],
    buckets: Sequence[tuple[str, float, float]],
) -> float:
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    for operator, boundary, score in buckets:
        if (operator == ">" and number > boundary) or (operator == ">=" and number >= boundary):
            return float(score)
    return 0.0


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


def score_dividend_yield_v2(value: Optional[float], percentile: Optional[float] = None) -> float:
    if value is None:
        return 0.0
    if percentile is not None:
        return _clamp_score(float(percentile) * 20, 20)
    return _clamp_score(_bucket_score(value, V2_DIVIDEND_YIELD_BUCKETS, 20), 20)


def score_spread_or_ratio_v2(
    spread: Optional[float],
    ratio: Optional[float] = None,
    spread_percentile: Optional[float] = None,
) -> float:
    if spread is None and ratio is None:
        return 0.0
    if spread_percentile is not None:
        return _clamp_score(float(spread_percentile) * 15, 15)
    spread_pts = _bucket_score(spread, V2_SPREAD_BUCKETS, 15) if spread is not None else 0.0
    ratio_pts = _bucket_score(ratio, V2_RATIO_BUCKETS, 15) if ratio is not None else 0.0
    return _clamp_score(max(spread_pts, ratio_pts), 15)


def score_pb_v2(pb: Optional[float], pb_percentile: Optional[float] = None) -> float:
    if pb is None:
        return 0.0
    try:
        pb_val = float(pb)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(pb_val) or pb_val <= 0:
        return 0.0
    if pb_percentile is not None:
        return _clamp_score((1.0 - float(pb_percentile)) * 10, 10)
    return _clamp_score(_descending_bucket_score(pb_val, V2_PB_BUCKETS, 10), 10)


def score_ma200_v2(deviation: Optional[float]) -> float:
    return _clamp_score(_operator_bucket_score(deviation, V2_MA200_BUCKETS), 25)


def score_rsi14_v2(rsi14: Optional[float]) -> float:
    return _clamp_score(_descending_bucket_score(rsi14, V2_RSI14_BUCKETS, 20), 20)


def score_crowding_v2(crowding_ratio: Optional[float]) -> float:
    if crowding_ratio is None:
        return 0.0
    try:
        value = float(crowding_ratio)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return _clamp_score(_descending_bucket_score(value, V2_CROWDING_BUCKETS, 10), 10)


def classify_opportunity_level_v2(
    total_score_value: float,
    *,
    valuation_available: bool = True,
    valuation_score: float = 45,
    stale_valuation: bool = False,
    min_valuation_score: float = V2_MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
    scoring_mode: str = "PERCENTILE",
    crowding_ratio: Optional[float] = None,
) -> str:
    level = classify_opportunity_level(
        total_score_value,
        valuation_available=valuation_available,
        valuation_score=valuation_score,
        stale_valuation=stale_valuation,
        min_valuation_score=min_valuation_score,
        scoring_mode=scoring_mode,
    )
    if (
        crowding_ratio is not None
        and math.isfinite(crowding_ratio)
        and crowding_ratio >= CROWDING_OVERHEAT_THRESHOLD
        and level in {"STRONG", "RARE"}
    ):
        return "MODERATE"
    return level


def _finite_float(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def assess_high_risk_warning(
    *,
    scoring_mode: str = "PERCENTILE",
    technical_price_basis: str = "qfq_realtime",
    valuation_score: Optional[float] = None,
    dividend_yield_percentile: Optional[float] = None,
    ma200_deviation: Optional[float] = None,
    crowding_ratio: Optional[float] = None,
    total_score: Optional[float] = None,
) -> Optional[str]:
    """Identify stretched high-valuation or high-crowding zones (no sell scoring)."""
    if scoring_mode == "NONE" or technical_price_basis == "unavailable":
        return None
    val_s = _finite_float(valuation_score)
    dy_pct = _finite_float(dividend_yield_percentile)
    ma_dev = _finite_float(ma200_deviation)
    crowd = _finite_float(crowding_ratio)
    tot = _finite_float(total_score)

    expensive = (
        (val_s is not None and val_s <= HIGH_RISK_VALUATION_SCORE_MAX)
        or (dy_pct is not None and dy_pct < HIGH_RISK_DY_PERCENTILE_MAX)
    )
    stretched = ma_dev is not None and ma_dev >= HIGH_RISK_MA200_DEVIATION_MIN
    overheated = crowd is not None and crowd >= CROWDING_OVERHEAT_THRESHOLD

    if overheated and (expensive or stretched):
        return "OVERHEATED_HIGH"
    if expensive and stretched and tot is not None and tot < HIGH_RISK_OVERVALUED_TOTAL_SCORE_MAX:
        return "OVERVALUED_HIGH"
    return None


def recommend_dca_action(
    level: Optional[str],
    *,
    scoring_mode: str = "PERCENTILE",
    technical_price_basis: str = "qfq_realtime",
    risk_warning: Optional[str] = None,
) -> str:
    """Map opportunity level and high-risk status to a concise DCA sizing hint."""
    if scoring_mode == "NONE" or technical_price_basis == "unavailable":
        return "数据降级/暂不建议"
    if risk_warning == "OVERHEATED_HIGH":
        return "暂停定投/评估止盈"
    if risk_warning == "OVERVALUED_HIGH":
        return "暂停定投/注意回撤"
    normalized_level = level or "NEUTRAL"
    multiplier = SMART_DCA_MULTIPLIERS.get(normalized_level, 0.5)
    if normalized_level == "NEUTRAL":
        return f"{multiplier:g}x/观望"
    return f"{multiplier:g}x"
