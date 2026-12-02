#!/usr/bin/env python3
"""Replay the frozen V1 Opportunity score against local history.

The replay is deliberately a report, not an optimizer.  It reads valuation
and China 10Y rows from SQLite and fetches the ETF's adjusted history through
the normal provider layer.  Every value used to calculate a score is bounded
by the replay date; forward returns are added only after that calculation.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sqlite3
import sys
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests

# ``python scripts/analyze_scoring.py`` does not put the repository root on
# ``sys.path``; make the documented CLI work without requiring installation.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import config as runtime_config
from src.config import (
    BROAD_MARKET_SYMBOL,
    CSI_DIVIDEND_YIELD_FIELD,
    MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
    RSI_PERIOD,
    TECHNICAL_HISTORY_DAYS,
    VALUATION_PERCENTILE_LOOKBACK_YEARS,
    VALUATION_PERCENTILE_MIN_OBS,
)
from src.market import (
    CHINA_CALENDAR,
    LOCAL_CALENDAR_COVERAGE_END,
    LOCAL_CALENDAR_COVERAGE_START,
    _trade_day_cache,
    calendar_covers,
    ensure_trade_days_loaded,
)
from src.metrics import (
    calculate_52w_drawdown,
    calculate_52w_high,
    calculate_crowding_ratio,
    calculate_dividend_bond_ratio,
    calculate_ma200,
    calculate_ma200_deviation,
    calculate_ma60_deviation,
    calculate_percentile,
    calculate_relative_strength_60d,
    classify_crowding_level,
    classify_opportunity_level,
    score_crowding,
    score_dividend_bond_spread,
    score_dividend_yield,
    score_ma200,
    score_pb,
    score_rsi14,
    total_score,
)
from src.presets import get_asset_preset
from src.scoring_config import (
    OPPORTUNITY_LEVELS,
    SMART_DCA_MULTIPLIERS,
)
from src.utils import get_sina_symbol

HORIZONS = (21, 63, 126, 252)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
PRICE_ADJUSTMENTS = ("hfq", "qfq")
PRICE_SOURCES = ("etf", "nav", "auto")
SMART_DCA_WEIGHTS = SMART_DCA_MULTIPLIERS
COMPONENT_COLUMNS = (
    "dividend_yield_score",
    "spread_score",
    "pb_score",
    "ma200_score",
    "rsi14_score",
    "crowding_subscore",
)
COMPONENT_MAXIMUMS = {
    "dividend_yield_score": 20,
    "spread_score": 15,
    "pb_score": 10,
    "ma200_score": 25,
    "rsi14_score": 20,
    "crowding_subscore": 10,
}


def _as_date(value: Any) -> Optional[date]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        parsed = pd.to_datetime(value, errors="coerce")
    except (TypeError, ValueError, OverflowError):
        return None
    if pd.isna(parsed):
        return None
    return parsed.date()


def _number(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(str(value).strip().replace("%", ""))
    except (TypeError, ValueError):
        return None
    return number if pd.notna(number) and number == number and abs(number) != float("inf") else None


def _field(row: Any, *names: str) -> Any:
    if isinstance(row, Mapping):
        for name in names:
            if name in row:
                return row[name]
        return None
    keys = row.keys() if hasattr(row, "keys") else ()
    for name in names:
        if name in keys:
            return row[name]
    return None


def _records(rows: Any) -> list[Any]:
    if rows is None:
        return []
    if isinstance(rows, pd.DataFrame):
        return rows.to_dict("records")
    return list(rows)


def _normalise_price_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Return a sorted ``date``/``close`` (and optional ``amount``) frame and reject bad observations."""
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["date", "close", "amount"])
    attrs = dict(getattr(frame, "attrs", {}))
    result = frame.copy()
    close_column = next(
        (name for name in ("收盘", "close", "Close", "adj_close", "adjusted_close") if name in result.columns),
        None,
    )
    if close_column is None:
        raise ValueError("adjusted history has no close column")
    date_column = next(
        (name for name in ("日期", "date", "Date", "datetime") if name in result.columns),
        None,
    )
    amount_column = next(
        (name for name in ("成交额", "amount", "Amount") if name in result.columns),
        None,
    )
    dates = result[date_column] if date_column else pd.Series(result.index, index=result.index)
    parsed_dates = pd.Series(pd.to_datetime(dates, errors="coerce"), index=result.index)
    if getattr(parsed_dates.dt, "tz", None) is not None:
        parsed_dates = parsed_dates.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    amount_values = (
        pd.to_numeric(result[amount_column], errors="coerce")
        if amount_column is not None
        else pd.Series(float("nan"), index=result.index)
    )
    result = pd.DataFrame(
        {
            "date": parsed_dates.dt.date,
            "close": pd.to_numeric(result[close_column], errors="coerce"),
            "amount": amount_values,
        }
    )
    result = result.dropna(subset=["date", "close"])
    result = result[result["close"] > 0]
    result = result.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    result.attrs.update(attrs)
    return result


def _normalise_valuations(rows: Any) -> list[dict[str, Any]]:
    result = []
    for row in _records(rows):
        row_date = _as_date(_field(row, "valuation_date", "日期", "date"))
        if row_date is None:
            continue
        result.append(
            {
                "date": row_date,
                "dividend_yield1": _number(_field(row, "dividend_yield1", "股息率1")),
                "dividend_yield2": _number(_field(row, "dividend_yield2", "股息率2", "dividend_yield", "股息率")),
                "pe2": _number(_field(row, "pe2", "市盈率2", "pe", "市盈率")),
                "pb": _number(_field(row, "pb", "市净率")),
                "benchmark_name": _field(row, "benchmark_name", "指数名称", "指数中文简称"),
            }
        )
    return sorted(result, key=lambda row: row["date"])


def _normalise_bonds(rows: Any) -> list[dict[str, Any]]:
    result = []
    for row in _records(rows):
        row_date = _as_date(_field(row, "yield_date", "日期", "date"))
        value = _number(_field(row, "cn10y", "10年", "close", "收盘"))
        if row_date is not None and value is not None:
            result.append({"date": row_date, "cn10y": value, "source": _field(row, "source")})
    return sorted(result, key=lambda row: row["date"])


def _years_before(value: date, years: int) -> date:
    return (pd.Timestamp(value) - pd.DateOffset(years=years)).date()


def _latest_on_or_before(rows: list[dict[str, Any]], target: date) -> Optional[dict[str, Any]]:
    candidates = [row for row in rows if row["date"] <= target]
    return max(candidates, key=lambda row: row["date"]) if candidates else None


def _match_bond(rows: list[dict[str, Any]], target: date, max_gap_days: int = 7) -> Optional[dict[str, Any]]:
    matched = _latest_on_or_before(rows, target)
    return matched if matched is not None and (target - matched["date"]).days <= max_gap_days else None


def _dated_spreads(
    valuations: list[dict[str, Any]],
    bonds: list[dict[str, Any]],
    field: str,
    end_date: date,
    lookback_years: int,
) -> list[tuple[date, float]]:
    cutoff = _years_before(end_date, lookback_years)
    values = []
    for valuation in valuations:
        valuation_date = valuation["date"]
        if not cutoff <= valuation_date <= end_date:
            continue
        dividend_yield = valuation.get(field)
        bond = _match_bond(bonds, valuation_date)
        if dividend_yield is not None and bond is not None:
            values.append((valuation_date, dividend_yield - bond["cn10y"]))
    return values


def _history_is_mature(values: list[tuple[date, float]], minimum_observations: int, minimum_span_years: float) -> bool:
    if len(values) < minimum_observations:
        return False
    dates = [value_date for value_date, _ in values]
    return (max(dates) - min(dates)).days / 365.0 >= minimum_span_years


def _classify_level(
    score: float,
    *,
    valuation_available: bool,
    valuation_score: float,
    stale_valuation: bool,
    scoring_mode: str,
    crowding_ratio: Optional[float] = None,
) -> str:
    return classify_opportunity_level(
        score,
        valuation_available=valuation_available,
        valuation_score=valuation_score,
        stale_valuation=stale_valuation,
        min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
        scoring_mode=scoring_mode,
        crowding_ratio=crowding_ratio,
    )


def _has_weekday(start_d: date, end_d: date) -> bool:
    if start_d > end_d:
        return False
    if (end_d - start_d).days >= 2:
        return True
    cursor = start_d
    while cursor <= end_d:
        if cursor.weekday() < 5:
            return True
        cursor += timedelta(days=1)
    return False


def _build_offline_xshg_session_counter(min_date: date, max_date: date):
    """Build an offline O(log N) XSHG trading-session counter over ``[min_date, max_date]``.

    Returns ``None`` when any weekday in ``(obs_date, current_date]`` falls outside
    both the local XSHG calendar and any already-loaded provider trade-day cache
    (never triggers network calls during replay).
    """
    local_start = max(min_date, LOCAL_CALENDAR_COVERAGE_START)
    local_end = min(max_date, LOCAL_CALENDAR_COVERAGE_END)
    local_xshg_days = (
        [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=local_start, end_date=local_end)]
        if local_start <= local_end
        else []
    )

    raw_cached = _trade_day_cache.get("days")
    cached_first = _trade_day_cache.get("first")
    cached_last = _trade_day_cache.get("last")
    cached_xshg_days = (
        sorted(raw_cached)
        if isinstance(raw_cached, set) and cached_first is not None and cached_last is not None
        else None
    )

    def sessions_elapsed(obs_date: date, current_date: date) -> Optional[int]:
        if obs_date > current_date:
            return None
        if obs_date == current_date:
            return 0
        interval_start = obs_date + timedelta(days=1)
        interval_end = current_date
        total = 0

        cov_start = max(interval_start, LOCAL_CALENDAR_COVERAGE_START)
        cov_end = min(interval_end, LOCAL_CALENDAR_COVERAGE_END)
        if cov_start <= cov_end:
            total += bisect_right(local_xshg_days, cov_end) - bisect_left(local_xshg_days, cov_start)

        uncovered_ranges: list[tuple[date, date]] = []
        if interval_start < LOCAL_CALENDAR_COVERAGE_START:
            before_end = min(interval_end, LOCAL_CALENDAR_COVERAGE_START - timedelta(days=1))
            if interval_start <= before_end:
                uncovered_ranges.append((interval_start, before_end))
        if interval_end > LOCAL_CALENDAR_COVERAGE_END:
            after_start = max(interval_start, LOCAL_CALENDAR_COVERAGE_END + timedelta(days=1))
            if after_start <= interval_end:
                uncovered_ranges.append((after_start, interval_end))

        for sub_start, sub_end in uncovered_ranges:
            if not _has_weekday(sub_start, sub_end):
                continue
            if cached_xshg_days is not None and cached_first <= sub_start and sub_end <= cached_last:
                total += bisect_right(cached_xshg_days, sub_end) - bisect_left(cached_xshg_days, sub_start)
            else:
                return None

        return total

    return sessions_elapsed


def _stale_by_price_sessions(valuation_date: date, current_date: date, price_dates: list[date], maximum: int) -> bool:
    """Count sessions from the adjusted ETF rows, avoiding a replay network call."""
    sessions = sum(valuation_date < value_date <= current_date for value_date in price_dates)
    return sessions > maximum


def _causal_rsi_series(closes: pd.Series, period: int) -> list[Optional[float]]:
    """Compute causal Wilder RSI matching calculate_rsi_wilder(closes[:i+1]) at every index."""
    n = len(closes)
    result: list[Optional[float]] = [None] * n
    if period <= 0 or n < period + 1:
        return result
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -1 * delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    for i in range(period, n):
        ag = avg_gain.iloc[i]
        al = avg_loss.iloc[i]
        if pd.isna(ag) or pd.isna(al):
            continue
        if ag == 0 and al == 0:
            result[i] = 50.0
        elif al == 0:
            result[i] = 100.0
        elif ag == 0:
            result[i] = 0.0
        else:
            val = 100.0 - (100.0 / (1.0 + ag / al))
            result[i] = round(float(val), 2) if math.isfinite(val) else None
    return result


def replay_scores(
    prices: pd.DataFrame,
    valuations: Iterable[Any],
    bonds: Iterable[Any],
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
    rsi_period: int = RSI_PERIOD,
    minimum_observations: int = VALUATION_PERCENTILE_MIN_OBS,
    minimum_span_years: float = float(getattr(runtime_config, "VALUATION_PERCENTILE_MIN_SPAN_YEARS", 2.0)),
    lookback_years: int = VALUATION_PERCENTILE_LOOKBACK_YEARS,
    stale_max_trading_days: int = int(getattr(runtime_config, "VALUATION_STALE_MAX_TRADING_DAYS", 3)),
    market_prices: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """Calculate one score per price date with no look-ahead data access."""
    price_rows = _normalise_price_frame(prices)
    valuation_rows = _normalise_valuations(valuations)
    bond_rows = _normalise_bonds(bonds)
    field = "dividend_yield1" if CSI_DIVIDEND_YIELD_FIELD == "股息率1" else "dividend_yield2"
    price_dates = price_rows["date"].tolist()
    n_prices = len(price_rows)
    if not n_prices or not valuation_rows:
        empty = pd.DataFrame()
        empty.attrs["valuation_percentile_min_obs"] = minimum_observations
        empty.attrs["valuation_percentile_min_span_years"] = minimum_span_years
        return empty

    close_series = price_rows["close"].astype(float)
    close_arr = close_series.tolist()
    ma200_series = close_series.rolling(200, min_periods=200).mean().tolist()
    ma60_series = close_series.rolling(60, min_periods=60).mean().tolist()
    high_52w_series = close_series.rolling(252, min_periods=252).max().tolist()
    rsi_series = _causal_rsi_series(close_series, rsi_period)
    rsi14_series = _causal_rsi_series(close_series, 14)

    crowding_series: list[Optional[float]] = [None] * n_prices
    if "amount" in price_rows.columns and price_rows["amount"].notna().any():
        valid_pos = []
        for idx, amt in enumerate(price_rows["amount"].tolist()):
            if amt is not None and pd.notna(amt) and float(amt) > 0:
                valid_pos.append(float(amt))
            if len(valid_pos) >= 60:
                crowding_series[idx] = calculate_crowding_ratio(valid_pos)

    rs60_by_date: dict[date, float] = {}
    rs_common_dates: list[date] = []
    if market_prices is not None and not market_prices.empty:
        norm_market = _normalise_price_frame(market_prices)
        if not norm_market.empty:
            aligned = (
                price_rows[["date", "close"]]
                .rename(columns={"close": "asset"})
                .merge(
                    norm_market[["date", "close"]].rename(columns={"close": "market"}),
                    on="date",
                    how="inner",
                )
                .sort_values("date")
                .reset_index(drop=True)
            )
            if len(aligned) >= 61:
                a_ret = aligned["asset"] / aligned["asset"].shift(60) - 1.0
                m_ret = aligned["market"] / aligned["market"].shift(60) - 1.0
                rs_vals = a_ret - m_ret
                for d_val, rs_val in zip(aligned["date"].tolist(), rs_vals.tolist()):
                    if pd.notna(rs_val) and math.isfinite(rs_val):
                        rs60_by_date[d_val] = float(rs_val)
                        rs_common_dates.append(d_val)

    bond_dates = [row["date"] for row in bond_rows]

    def fast_match_bond(target: date) -> Optional[dict[str, Any]]:
        pos = bisect_right(bond_dates, target)
        if pos and (target - bond_dates[pos - 1]).days <= 7:
            return bond_rows[pos - 1]
        return None

    dy_dates: list[date] = []
    dy_vals: list[float] = []
    pe_dates: list[date] = []
    pe_vals: list[float] = []
    pb_dates: list[date] = []
    pb_vals: list[float] = []
    spread_dates: list[date] = []
    spread_vals: list[float] = []
    for row in valuation_rows:
        vd = row["date"]
        dy_v = row.get(field)
        if dy_v is not None:
            dy_dates.append(vd)
            dy_vals.append(dy_v)
            b = fast_match_bond(vd)
            if b is not None:
                spread_dates.append(vd)
                spread_vals.append(dy_v - b["cn10y"])
        if row.get("pe2") is not None:
            pe_dates.append(vd)
            pe_vals.append(row["pe2"])
        if row.get("pb") is not None and row["pb"] > 0:
            pb_dates.append(vd)
            pb_vals.append(row["pb"])

    def slice_window(
        dates_list: list[date],
        values_list: list[float],
        cutoff_date: date,
        end_date: date,
    ) -> tuple[list[float], bool]:
        lo = bisect_left(dates_list, cutoff_date)
        hi = bisect_right(dates_list, end_date)
        count = hi - lo
        if count < minimum_observations:
            return values_list[lo:hi], False
        span = (dates_list[hi - 1] - dates_list[lo]).days / 365.0
        return values_list[lo:hi], span >= minimum_span_years

    val_metrics_cache: dict[tuple[Optional[int], Optional[int], Optional[int]], tuple[Any, ...]] = {}
    all_calendar_dates = [price_dates[0], price_dates[-1]]
    for date_list in (dy_dates, pe_dates, pb_dates):
        if date_list:
            all_calendar_dates.append(date_list[0])
            all_calendar_dates.append(date_list[-1])
    xshg_sessions_elapsed = _build_offline_xshg_session_counter(
        min(all_calendar_dates), max(all_calendar_dates)
    )
    output: list[dict[str, Any]] = []

    for index, current_date in enumerate(price_dates):
        if end and current_date > end:
            break
        if start and current_date < start:
            continue
        # A replay cannot invent a valuation before an indicator's first available row,
        # and a PE/PB-only row must not shadow an earlier still-valid dividend yield.
        dy_pos = bisect_right(dy_dates, current_date)
        pe_pos = bisect_right(pe_dates, current_date)
        pb_pos = bisect_right(pb_dates, current_date)
        if not (dy_pos or pe_pos or pb_pos):
            continue
        dy_idx = dy_pos - 1 if dy_pos else None
        pe_idx = pe_pos - 1 if pe_pos else None
        pb_idx = pb_pos - 1 if pb_pos else None
        cache_key = (dy_idx, pe_idx, pb_idx)

        if cache_key not in val_metrics_cache:
            if dy_idx is not None:
                valuation_date = dy_dates[dy_idx]
                dividend_yield = dy_vals[dy_idx]
                valuation_available = True
                bond = fast_match_bond(valuation_date)
                cn10y = bond["cn10y"] if bond else None
                spread = dividend_yield - cn10y if cn10y is not None else None
                ratio = calculate_dividend_bond_ratio(dividend_yield, cn10y)

                dy_cutoff = _years_before(valuation_date, lookback_years)
                dy_slice, dy_mature = slice_window(dy_dates, dy_vals, dy_cutoff, valuation_date)
                spread_slice, spread_mature = slice_window(spread_dates, spread_vals, dy_cutoff, valuation_date)
                dy_pct = calculate_percentile(dividend_yield, dy_slice) if dy_mature else None
                spread_pct = calculate_percentile(spread, spread_slice) if spread_mature and spread is not None else None
            else:
                candidate_dates = [
                    d for d in (
                        pe_dates[pe_idx] if pe_idx is not None else None,
                        pb_dates[pb_idx] if pb_idx is not None else None,
                    ) if d is not None
                ]
                valuation_date = max(candidate_dates)
                dividend_yield = None
                valuation_available = False
                bond = fast_match_bond(valuation_date)
                cn10y = bond["cn10y"] if bond else None
                spread = ratio = dy_pct = spread_pct = None

            if pe_idx is not None:
                pe2 = pe_vals[pe_idx]
                pe_date = pe_dates[pe_idx]
                pe_slice, pe_mature = slice_window(pe_dates, pe_vals, _years_before(pe_date, lookback_years), pe_date)
                pe_pct = calculate_percentile(pe2, pe_slice) if pe_mature else None
            else:
                pe2 = None
                pe_pct = None

            if pb_idx is not None:
                pb = pb_vals[pb_idx]
                pb_date = pb_dates[pb_idx]
                pb_slice, pb_mature = slice_window(pb_dates, pb_vals, _years_before(pb_date, lookback_years), pb_date)
                pb_pct = calculate_percentile(pb, pb_slice) if pb_mature else None
            else:
                pb = None
                pb_date = None
                pb_pct = None

            if not valuation_available:
                scoring_mode = "NONE"
            elif dy_pct is not None and spread_pct is not None:
                scoring_mode = "PERCENTILE"
            elif dy_pct is None and spread_pct is None:
                scoring_mode = "ABSOLUTE_FALLBACK"
            else:
                scoring_mode = "MIXED"

            val_metrics_cache[cache_key] = (
                valuation_date, dividend_yield, pe2, pb, pb_date, valuation_available, bond, cn10y,
                spread, ratio, dy_pct, spread_pct, pe_pct, pb_pct, scoring_mode,
            )

        (
            valuation_date, dividend_yield, pe2, pb, pb_date, valuation_available, bond, cn10y,
            spread, ratio, dy_percentile, spread_percentile, pe_percentile, pb_percentile, scoring_mode,
        ) = val_metrics_cache[cache_key]

        current_price = float(close_arr[index])
        ma200 = ma200_series[index]
        if ma200 is not None and pd.isna(ma200):
            ma200 = None
        ma_deviation = calculate_ma200_deviation(current_price, ma200)
        ma60 = ma60_series[index]
        if ma60 is not None and pd.isna(ma60):
            ma60 = None
        ma60_deviation = calculate_ma200_deviation(current_price, ma60)
        high_52w = high_52w_series[index]
        if high_52w is not None and pd.isna(high_52w):
            high_52w = None
        drawdown = calculate_52w_drawdown(current_price, high_52w)
        rsi = rsi_series[index]
        rsi14 = rsi14_series[index]
        crowding_ratio = crowding_series[index]
        crowding_level = classify_crowding_level(crowding_ratio)

        relative_strength_60d = None
        if rs_common_dates:
            rs_pos = bisect_right(rs_common_dates, current_date)
            if rs_pos:
                relative_strength_60d = rs60_by_date.get(rs_common_dates[rs_pos - 1])

        sessions = xshg_sessions_elapsed(valuation_date, current_date)
        stale = sessions is None or sessions > stale_max_trading_days
        pb_sessions = (
            xshg_sessions_elapsed(pb_date, current_date)
            if pb_date is not None
            else None
        )
        pb_stale = pb_date is not None and (pb_sessions is None or pb_sessions > stale_max_trading_days)
        effective_pb = None if pb_stale else pb
        effective_pb_percentile = None if pb_stale else pb_percentile

        dividend_yield_score = score_dividend_yield(dividend_yield, dy_percentile)
        spread_score = score_dividend_bond_spread(spread, ratio, spread_percentile)
        pb_score = score_pb(effective_pb, effective_pb_percentile)
        ma200_score = score_ma200(ma_deviation)
        rsi14_score = score_rsi14(rsi14)
        crowding_subscore = score_crowding(crowding_ratio)
        valuation_score = total_score(dividend_yield_score, spread_score, pb_score)
        long_term_score = ma200_score
        tactical_score = rsi14_score
        crowding_score = crowding_subscore
        score = total_score(valuation_score, long_term_score, tactical_score, crowding_score)
        level = _classify_level(
            score,
            valuation_available=valuation_available,
            valuation_score=valuation_score,
            stale_valuation=stale,
            scoring_mode=scoring_mode,
            crowding_ratio=crowding_ratio,
        )

        output.append(
            {
                "date": current_date,
                "price": current_price,
                "valuation_date": valuation_date,
                "cn10y_date": bond["date"] if bond else None,
                "cn10y_source": bond.get("source") if bond else None,
                "dividend_yield_used": dividend_yield,
                "pe2": pe2,
                "pb": effective_pb,
                "cn10y": cn10y,
                "dividend_bond_spread": spread,
                "dividend_bond_ratio": ratio,
                "dividend_yield_percentile": dy_percentile,
                "spread_percentile": spread_percentile,
                "pe_percentile": pe_percentile,
                "pb_percentile": effective_pb_percentile,
                "dividend_yield_score": dividend_yield_score,
                "spread_score": spread_score,
                "pb_score": pb_score,
                "ma200_score": ma200_score,
                "rsi14_score": rsi14_score,
                "crowding_subscore": crowding_subscore,
                "valuation_score": valuation_score,
                "long_term_score": long_term_score,
                "tactical_score": tactical_score,
                "crowding_score": crowding_score,
                "total_score": score,
                "score": score,
                "level": level,
                "scoring_mode": scoring_mode,
                "stale_valuation": stale,
                "calendar_unavailable": sessions is None or (pb_date is not None and pb_sessions is None),
                "ma200_deviation": ma_deviation,
                "ma60_deviation": ma60_deviation,
                "drawdown_52w": drawdown,
                "rsi6": rsi,
                "rsi14": rsi14,
                "crowding_ratio": crowding_ratio,
                "crowding_level": crowding_level,
                "relative_strength_60d": relative_strength_60d,
            }
        )

    result = pd.DataFrame(output)
    result.attrs["valuation_percentile_min_obs"] = minimum_observations
    result.attrs["valuation_percentile_min_span_years"] = minimum_span_years
    if result.empty:
        return result
    result = result.sort_values("date").reset_index(drop=True)
    for horizon in HORIZONS:
        result[f"forward_{horizon}d"] = result["price"].shift(-horizon) / result["price"] - 1
    return result


def simulate_smart_dca(
    result: pd.DataFrame,
    freq_days: int = 21,
    weights: Optional[dict[str, float]] = None,
) -> Optional[dict[str, Any]]:
    """Simulate periodic Smart DCA filling at the next session after signal generation."""
    if result is None or result.empty or "price" not in result.columns or "level" not in result.columns:
        return None
    if freq_days < 1:
        raise ValueError("freq_days must be >= 1")
    clean = result.dropna(subset=["price", "level"]).copy()
    clean = clean[clean["price"] > 0].reset_index(drop=True)
    if len(clean) < 2:
        return None

    tier_weights = weights or SMART_DCA_WEIGHTS
    fixed_invested = 0.0
    fixed_shares = 0.0
    smart_invested = 0.0
    smart_shares = 0.0
    contributions = 0

    fixed_peak = 0.0
    fixed_max_dd = 0.0
    smart_peak = 0.0
    smart_max_dd = 0.0

    for idx in range(len(clean)):
        price = float(clean.iloc[idx]["price"])
        if idx > 0 and (idx - 1) % freq_days == 0:
            signal_level = str(clean.iloc[idx - 1]["level"])
            contributions += 1
            fixed_invested += 1.0
            fixed_shares += 1.0 / price
            w = float(tier_weights.get(signal_level, 1.0))
            smart_invested += w
            smart_shares += w / price

        if fixed_invested > 0:
            fixed_nav = (fixed_shares * price) / fixed_invested
            fixed_peak = max(fixed_peak, fixed_nav)
            if fixed_peak > 0:
                fixed_max_dd = max(fixed_max_dd, 1.0 - fixed_nav / fixed_peak)
        if smart_invested > 0:
            smart_nav = (smart_shares * price) / smart_invested
            smart_peak = max(smart_peak, smart_nav)
            if smart_peak > 0:
                smart_max_dd = max(smart_max_dd, 1.0 - smart_nav / smart_peak)

    if fixed_invested <= 0 or smart_invested <= 0 or fixed_shares <= 0 or smart_shares <= 0:
        return None
    last_price = float(clean.iloc[-1]["price"])
    fixed_value = fixed_shares * last_price
    smart_value = smart_shares * last_price
    fixed_return = (fixed_value / fixed_invested - 1.0) * 100.0
    smart_return = (smart_value / smart_invested - 1.0) * 100.0
    fixed_avg_cost = fixed_invested / fixed_shares
    smart_avg_cost = smart_invested / smart_shares
    cost_discount = (fixed_avg_cost - smart_avg_cost) / fixed_avg_cost * 100.0

    return {
        "contributions": contributions,
        "fixed_invested": fixed_invested,
        "fixed_value": fixed_value,
        "fixed_return_pct": fixed_return,
        "fixed_avg_cost": fixed_avg_cost,
        "fixed_max_dd_pct": fixed_max_dd * 100.0,
        "smart_invested": smart_invested,
        "smart_value": smart_value,
        "smart_return_pct": smart_return,
        "smart_avg_cost": smart_avg_cost,
        "smart_max_dd_pct": smart_max_dd * 100.0,
        "excess_return_pct": smart_return - fixed_return,
        "cost_discount_pct": cost_discount,
    }


def load_local_history(db_path: str, benchmark: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only the persisted valuation and bond tables; never writes SQLite."""
    if db_path == ":memory:":
        connection = sqlite3.connect(db_path)
    else:
        path = Path(db_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"database not found: {path}")
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        valuations = connection.execute(
            "SELECT * FROM benchmark_valuation_snapshots WHERE benchmark_code = ? ORDER BY valuation_date",
            (str(benchmark),),
        ).fetchall()
        bonds = connection.execute(
            "SELECT * FROM macro_yield_snapshots ORDER BY yield_date"
        ).fetchall()
        return list(valuations), list(bonds)
    finally:
        connection.close()


async def _fetch_adjusted_history(asset: str, days: int, price_adjust: str = "hfq") -> pd.DataFrame:
    if price_adjust not in PRICE_ADJUSTMENTS:
        raise ValueError(f"unsupported replay price adjustment: {price_adjust}")
    from src.provider_bootstrap import install_data_provider_patch

    install_data_provider_patch()
    from src.data_fetcher import get_history_data

    frame = await get_history_data(asset, days, price_adjust=price_adjust)
    if frame is None or frame.empty:
        raise RuntimeError(f"no {price_adjust} ETF history returned for {asset}")
    if frame.attrs.get("price_basis") != price_adjust:
        raise RuntimeError(
            f"provider did not confirm {price_adjust} history; replay aborted"
        )
    return frame


def fetch_adjusted_history(
    asset: str,
    start: Optional[date],
    end: Optional[date],
    earliest_valuation: Optional[date],
    price_adjust: str = "hfq",
) -> pd.DataFrame:
    today = datetime.now(SHANGHAI_TZ).date()
    requested_start = start or earliest_valuation or (today - timedelta(days=365 * 5))
    fetch_start = requested_start - timedelta(days=TECHNICAL_HISTORY_DAYS)
    days = max(TECHNICAL_HISTORY_DAYS, (today - fetch_start).days + 1)
    frame = asyncio.run(_fetch_adjusted_history(asset, days, price_adjust))
    normalised = _normalise_price_frame(frame)
    if end is not None:
        normalised = normalised[normalised["date"] <= end]
        normalised.attrs.update(frame.attrs)
    return normalised.reset_index(drop=True)


def fetch_nav_history(
    asset: str,
    end: Optional[date] = None,
) -> pd.DataFrame:
    """Fetch dividend-reinvested cumulative NAV + Sina ETF turnover amount (free sources)."""
    import akshare as ak

    nav = ak.fund_open_fund_info_em(symbol=asset, indicator="累计净值走势")
    if nav is None or nav.empty:
        raise RuntimeError(f"no cumulative NAV history returned for {asset}")
    nav = nav.copy()
    nav["date"] = pd.to_datetime(nav["净值日期"], errors="coerce").dt.date
    nav["close"] = pd.to_numeric(nav["累计净值"], errors="coerce")
    nav = nav[["date", "close"]].dropna()

    try:
        sina_df = ak.fund_etf_hist_sina(symbol=get_sina_symbol(asset))
        if sina_df is not None and not sina_df.empty and "amount" in sina_df.columns:
            sina_df = sina_df.copy()
            sina_df["date"] = pd.to_datetime(sina_df["date"], errors="coerce").dt.date
            sina_df["amount"] = pd.to_numeric(sina_df["amount"], errors="coerce")
            nav = nav.merge(sina_df[["date", "amount"]], on="date", how="left")
    except Exception:
        pass

    normalised = _normalise_price_frame(nav)
    if end is not None:
        normalised = normalised[normalised["date"] <= end]
    normalised.attrs["price_basis"] = "nav"
    return normalised.reset_index(drop=True)


def fetch_market_history(symbol: str = BROAD_MARKET_SYMBOL) -> pd.DataFrame:
    import akshare as ak

    raw = ak.stock_zh_index_daily(symbol=symbol)
    return _normalise_price_frame(raw)


def fetch_cn10y_history_range(start_date: date, end_date: date) -> list[dict[str, Any]]:
    import akshare as ak

    from src.valuation_fetcher import normalize_bond_frame

    rows: list[dict[str, Any]] = []
    cursor = start_date
    while cursor <= end_date:
        chunk_end = min(cursor + timedelta(days=349), end_date)
        raw = ak.bond_china_yield(
            start_date=cursor.strftime("%Y%m%d"),
            end_date=chunk_end.strftime("%Y%m%d"),
        )
        norm = normalize_bond_frame(raw)
        if norm is not None and not norm.empty:
            for _, row in norm.iterrows():
                rows.append({"yield_date": row["日期"], "cn10y": float(row["cn10y"]), "source": "chinabond"})
        cursor = chunk_end + timedelta(days=1)
    return rows


def _danjuan_row_date(row: Mapping[str, Any]) -> Optional[date]:
    ts = row.get("ts")
    if ts is not None:
        try:
            return pd.to_datetime(float(ts), unit="ms", utc=True).tz_convert(SHANGHAI_TZ).date()
        except (TypeError, ValueError, OverflowError):
            pass
    return _as_date(row.get("date"))


def _danjuan_row_dy_pct(row: Mapping[str, Any]) -> Optional[float]:
    explicit_pct = _number(row.get("dividend_yield"))
    if explicit_pct is not None and explicit_pct >= 0:
        return explicit_pct
    raw_yield = _number(row.get("yeild") if "yeild" in row else row.get("yield"))
    if raw_yield is None or raw_yield < 0:
        return None
    return raw_yield * 100.0 if ("yeild" in row or raw_yield < 1.0) else raw_yield


def build_danjuan_research_history(
    dj_code: str,
    detail: Mapping[str, Any],
    pe_hist: Mapping[str, Any],
    pb_hist: Mapping[str, Any],
    dy_hist: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Build point-in-time Danjuan valuation rows without back-projecting current DY."""
    d_data = detail.get("data") or {}
    curr_pe = _number(d_data.get("pe"))
    curr_pb = _number(d_data.get("pb"))
    curr_dy = _number(d_data.get("yeild"))
    detail_dy = (curr_dy * 100.0) if (curr_dy is not None and curr_dy >= 0) else None
    detail_date = _danjuan_row_date(d_data)
    benchmark_name = d_data.get("name") or dj_code

    pe_rows = (pe_hist.get("data") or {}).get("index_eva_pe_growths", [])
    pb_rows = (pb_hist.get("data") or {}).get("index_eva_pb_growths", [])
    pb_by_ts = {row["ts"]: _number(row.get("pb")) for row in pb_rows if "ts" in row}
    pb_by_date = {
        d: _number(row.get("pb"))
        for row in pb_rows
        if (d := _danjuan_row_date(row)) is not None
    }

    dy_by_date: dict[date, float] = {}
    if isinstance(dy_hist, Mapping):
        dy_data = dy_hist.get("data")
        if isinstance(dy_data, Mapping):
            for key in ("index_eva_yeild_growths", "index_eva_yield_growths", "items", "growths"):
                items = dy_data.get(key)
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, Mapping):
                            continue
                        item_date = _danjuan_row_date(item)
                        item_dy = _danjuan_row_dy_pct(item)
                        if item_date is not None and item_dy is not None:
                            dy_by_date[item_date] = item_dy

    records: list[dict[str, Any]] = []
    seen_dates: set[date] = set()
    for row in pe_rows:
        if not isinstance(row, Mapping):
            continue
        pe_val = _number(row.get("pe"))
        row_date = _danjuan_row_date(row)
        if row_date is None or pe_val is None or pe_val <= 0:
            continue
        ts = row.get("ts")
        pb_val = pb_by_ts.get(ts) if ts is not None else pb_by_date.get(row_date)
        dy_val = _danjuan_row_dy_pct(row)
        if dy_val is None:
            dy_val = dy_by_date.get(row_date)
        if dy_val is None and detail_date is not None and row_date == detail_date:
            dy_val = detail_dy
        seen_dates.add(row_date)
        records.append(
            {
                "valuation_date": row_date,
                "pe2": pe_val,
                "pb": pb_val,
                "dividend_yield1": dy_val,
                "dividend_yield2": dy_val,
                "benchmark_name": benchmark_name,
            }
        )

    if detail_date is not None and detail_date not in seen_dates and (
        (curr_pe is not None and curr_pe > 0) or detail_dy is not None
    ):
        records.append(
            {
                "valuation_date": detail_date,
                "pe2": curr_pe if (curr_pe is not None and curr_pe > 0) else None,
                "pb": curr_pb,
                "dividend_yield1": detail_dy,
                "dividend_yield2": detail_dy,
                "benchmark_name": benchmark_name,
            }
        )

    return sorted(records, key=lambda rec: rec["valuation_date"])


def merge_point_in_time_valuations(
    research_rows: Iterable[Mapping[str, Any]],
    local_rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Combine research PE/PB with local point-in-time DY strictly on matching dates."""
    merged: dict[date, dict[str, Any]] = {}
    for row in research_rows:
        row_date = _as_date(_field(row, "valuation_date", "日期", "date"))
        if row_date is None:
            continue
        merged[row_date] = {
            "valuation_date": row_date,
            "pe2": _number(_field(row, "pe2", "市盈率2", "pe", "市盈率")),
            "pb": _number(_field(row, "pb", "市净率")),
            "dividend_yield1": _number(_field(row, "dividend_yield1", "股息率1")),
            "dividend_yield2": _number(_field(row, "dividend_yield2", "股息率2", "dividend_yield", "股息率")),
            "benchmark_name": _field(row, "benchmark_name", "指数名称", "指数中文简称"),
        }

    for row in local_rows:
        row_date = _as_date(_field(row, "valuation_date", "日期", "date"))
        if row_date is None:
            continue
        dy1 = _number(_field(row, "dividend_yield1", "股息率1"))
        dy2 = _number(_field(row, "dividend_yield2", "股息率2", "dividend_yield", "股息率"))
        pe2 = _number(_field(row, "pe2", "市盈率2", "pe", "市盈率"))
        pb = _number(_field(row, "pb", "市净率"))
        name = _field(row, "benchmark_name", "指数名称", "指数中文简称")
        existing = merged.get(row_date)
        if existing is None:
            if dy1 is not None or dy2 is not None:
                merged[row_date] = {
                    "valuation_date": row_date,
                    "pe2": pe2,
                    "pb": pb,
                    "dividend_yield1": dy1 if dy1 is not None else dy2,
                    "dividend_yield2": dy2 if dy2 is not None else dy1,
                    "benchmark_name": name,
                }
        else:
            if dy2 is not None:
                existing["dividend_yield2"] = dy2
            if dy1 is not None:
                existing["dividend_yield1"] = dy1
            elif dy2 is not None and existing["dividend_yield1"] is None:
                existing["dividend_yield1"] = dy2
            if existing["pe2"] is None and pe2 is not None:
                existing["pe2"] = pe2
            if existing["pb"] is None and pb is not None:
                existing["pb"] = pb
            if existing["benchmark_name"] is None and name is not None:
                existing["benchmark_name"] = name

    return [merged[d] for d in sorted(merged)]


def fetch_danjuan_research_history(dj_code: str) -> list[dict[str, Any]]:
    """Fetch free 5Y weekly PE/PB from Danjuan using only point-in-time observations."""
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
    detail = requests.get(f"https://danjuanfunds.com/djapi/index_eva/detail/{dj_code}", headers=headers, timeout=10).json()
    pe_hist = requests.get(f"https://danjuanfunds.com/djapi/index_eva/pe_history/{dj_code}?day=5y", headers=headers, timeout=10).json()
    pb_hist = requests.get(f"https://danjuanfunds.com/djapi/index_eva/pb_history/{dj_code}?day=5y", headers=headers, timeout=10).json()
    return build_danjuan_research_history(dj_code, detail, pe_hist, pb_hist)


def _parse_cli_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must be YYYY-MM-DD") from exc


def _spearman(series_a: pd.Series, series_b: pd.Series) -> float:
    pair = pd.concat([series_a, series_b], axis=1).dropna()
    if len(pair) < 30 or pair.iloc[:, 0].nunique() < 2 or pair.iloc[:, 1].nunique() < 2:
        return float("nan")
    return float(pair.iloc[:, 0].rank().corr(pair.iloc[:, 1].rank()))


def print_report(result: pd.DataFrame, price_adjust: str = "hfq") -> None:
    print(f"Replay technical price basis: {price_adjust.upper()} (6-factor orthogonal model)")
    if price_adjust == "qfq":
        print("WARNING: qfq historical prices are restated after corporate actions")
    if result.empty:
        print("Available period: none")
        print("Observations: 0")
        print("\nScoring mode distribution:")
        for mode in ("PERCENTILE", "MIXED", "ABSOLUTE_FALLBACK", "NONE"):
            print(f"{mode:<18} {0:>6}")
        print("WARNING: no mature PERCENTILE observations are available.")
        print("Do not use this replay to tune weights or thresholds yet.")
        print(
            "Available valuation history does not satisfy the configured maturity rules: "
            f">= {VALUATION_PERCENTILE_MIN_OBS} observations and "
            f">= {float(getattr(runtime_config, 'VALUATION_PERCENTILE_MIN_SPAN_YEARS', 2.0)):g} years of span."
        )
        return
    first, last = result["date"].min(), result["date"].max()
    print(f"Available period: {first} → {last}")
    print(f"Observations: {len(result)}")
    calendar_unavailable = result.get("calendar_unavailable")
    if calendar_unavailable is not None and calendar_unavailable.any():
        print(
            f"XSHG calendar coverage is unavailable for {calendar_unavailable.sum()} observations. "
            "Valuation or PB freshness could not be verified for those rows."
        )
    print("\nScore distribution:")
    counts = result["level"].value_counts()
    for _, level, _ in OPPORTUNITY_LEVELS:
        count = int(counts.get(level, 0))
        print(f"{level:<10} {count:>6} {count / len(result) * 100:>6.1f}%")

    print("\nScoring mode distribution:")
    modes = ("PERCENTILE", "MIXED", "ABSOLUTE_FALLBACK", "NONE")
    mode_counts = result["scoring_mode"].value_counts()
    for mode in modes:
        print(f"{mode:<18} {int(mode_counts.get(mode, 0)):>6}")
    if not int(mode_counts.get("PERCENTILE", 0)):
        minimum_observations = result.attrs.get(
            "valuation_percentile_min_obs", VALUATION_PERCENTILE_MIN_OBS
        )
        minimum_span_years = result.attrs.get(
            "valuation_percentile_min_span_years",
            float(getattr(runtime_config, "VALUATION_PERCENTILE_MIN_SPAN_YEARS", 2.0)),
        )
        print("WARNING: no mature PERCENTILE observations are available.")
        print("Do not use this replay to tune weights or thresholds yet.")
        print(
            "Available valuation/spread history does not satisfy the configured maturity rules: "
            f">= {minimum_observations} observations and "
            f">= {minimum_span_years:g} years of span."
        )
    print("\nScore quantiles:")
    for label, quantile in (("p10", .10), ("p25", .25), ("median", .50), ("p75", .75), ("p90", .90), ("p95", .95)):
        print(f"{label:<7} {result['score'].quantile(quantile):.2f}")
    print(f"{'max':<7} {result['score'].max():.2f}")

    comp_columns = [c for c in COMPONENT_COLUMNS if c in result.columns]
    comp_maximums = COMPONENT_MAXIMUMS

    print("\nComponent correlations (Pearson / Spearman):")
    pearson = result[comp_columns].corr(method="pearson")
    spearman = result[comp_columns].rank().corr(method="pearson")
    print("Pearson:")
    print(pearson.to_string(float_format=lambda value: f"{value:.3f}"))
    print("Spearman:")
    print(spearman.to_string(float_format=lambda value: f"{value:.3f}"))
    pairs = (
        ("DY score", "dividend_yield_score", "Spread score", "spread_score"),
        ("MA200 score", "ma200_score", "RSI14 score", "rsi14_score"),
        ("Long-Term score", "long_term_score", "Crowding score", "crowding_score"),
    )
    for left_label, left, right_label, right in pairs:
        if left not in result.columns or right not in result.columns:
            continue
        pair = result[[left, right]].dropna()
        if len(pair) < 2 or pair[left].nunique() < 2 or pair[right].nunique() < 2:
            pearson_value = spearman_value = float("nan")
        else:
            pearson_value = pair.corr().loc[left, right]
            spearman_value = pair.rank().corr().loc[left, right]
        print(
            f"corr({left_label}, {right_label}) = "
            f"{pearson_value:.3f} / {spearman_value:.3f}"
        )

    print("\nLevel forward performance:")
    header = "Level       N" + "".join(f"  +{h}d median  +{h}d positive%" for h in HORIZONS)
    print(header)
    for _, level, _ in OPPORTUNITY_LEVELS:
        subset = result[result["level"] == level]
        values = [f"{level:<10} {len(subset):>3}"]
        for horizon in HORIZONS:
            forward = subset[f"forward_{horizon}d"].dropna()
            values.append(f"{forward.median() * 100:>10.2f}% {forward.gt(0).mean() * 100:>8.1f}%" if len(forward) else f"{'N/A':>10} {'N/A':>8}")
        print(" ".join(values))

    print("\nThreshold frequency:")
    for threshold in (60, 75, 85):
        count = int(result["score"].ge(threshold).sum())
        print(f"score >= {threshold}: {count} ({count / len(result) * 100:.1f}%)")

    print("\nComponent sensitivity:")
    for column in comp_columns:
        if column not in result.columns:
            continue
        values = result[column]
        maximum = comp_maximums[column]
        print(
            f"{column}: mean={values.mean():.2f}, median={values.median():.2f}, "
            f"std={values.std():.2f}, zero={values.eq(0).mean() * 100:.1f}%, "
            f"max={values.eq(maximum).mean() * 100:.1f}%"
        )

    factor_specs = [
        ("total_score", "Total Score", 1.0),
        ("dividend_yield_used", "Dividend Yield", 1.0),
        ("dividend_bond_spread", "DY - CN10Y Spread", 1.0),
        ("dividend_bond_ratio", "DY / CN10Y Ratio", 1.0),
        ("pb", "PB (inverted)", -1.0),
        ("ma200_deviation", "MA200 Dev (inverted)", -1.0),
        ("drawdown_52w", "52w Drawdown", 1.0),
        ("ma60_deviation", "MA60 Dev (inverted)", -1.0),
        ("rsi14", "RSI14 (inverted)", -1.0),
        ("rsi6", "RSI6 (inverted)", -1.0),
        ("crowding_ratio", "Crowding (inverted)", -1.0),
        ("relative_strength_60d", "RelStrength60 (inv)", -1.0),
    ]
    ic_rows = []
    for col, label, sign in factor_specs:
        if col not in result.columns or result[col].dropna().shape[0] < 30:
            continue
        ics = [_spearman(result[col] * sign, result[f"forward_{h}d"]) for h in HORIZONS]
        ic_rows.append((label, ics))
    if ic_rows:
        print("\nFactor Spearman IC (+21d / +63d / +126d / +252d):")
        print(f"{'Factor':<22} " + " ".join(f"{f'+{h}d':>8}" for h in HORIZONS))
        for label, ics in ic_rows:
            vals = " ".join(f"{v:>8.3f}" if pd.notna(v) else f"{'N/A':>8}" for v in ics)
            print(f"{label:<22} {vals}")

    dca = simulate_smart_dca(result)
    if dca is not None:
        print("\nSmart DCA vs Fixed DCA (every 21 trading days, next-session fill):")
        print(
            f"Contributions={dca['contributions']} | "
            f"Fixed Return={dca['fixed_return_pct']:.2f}% (AvgCost={dca['fixed_avg_cost']:.4f}, MaxDD={dca['fixed_max_dd_pct']:.2f}%) | "
            f"Smart Return={dca['smart_return_pct']:.2f}% (AvgCost={dca['smart_avg_cost']:.4f}, MaxDD={dca['smart_max_dd_pct']:.2f}%) | "
            f"Excess={dca['excess_return_pct']:+.2f}pp, CostDiscount={dca['cost_discount_pct']:+.2f}%"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Replay Dividend Opportunity scoring (6-factor model)")
    parser.add_argument("--asset", required=True, help="ETF/asset code, e.g. 515180 or 008163")
    parser.add_argument("--benchmark", required=True, help="Benchmark code, e.g. 000922 or SPCLLHCP")
    parser.add_argument("--start", type=_parse_cli_date)
    parser.add_argument("--end", type=_parse_cli_date)
    parser.add_argument(
        "--price-adjust",
        choices=PRICE_ADJUSTMENTS,
        default="hfq",
        help="historical replay price basis (default: hfq)",
    )
    parser.add_argument(
        "--price-source",
        choices=PRICE_SOURCES,
        default="etf",
        help="price history source: etf (default), nav (cumulative NAV + Sina volume), or auto",
    )
    parser.add_argument(
        "--include-market",
        action="store_true",
        help="fetch free Sina CSI 300 history for factor IC audit",
    )
    parser.add_argument(
        "--danjuan-code",
        help="optional Danjuan index code (e.g. SH000922, CSIH30269) for 5Y research replay",
    )
    parser.add_argument("--db", default=os.getenv("DB_FILE", "rules.db"))
    parser.add_argument("--csv", help="write replay rows to this CSV path")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.start and args.end and args.start > args.end:
        print("--start must not be after --end", file=sys.stderr)
        return 2
    try:
        if args.danjuan_code:
            valuation_rows = fetch_danjuan_research_history(args.danjuan_code)
            db_path = Path(args.db).expanduser()
            if db_path.is_file():
                local_vals, _ = load_local_history(args.db, args.benchmark)
                if local_vals:
                    valuation_rows = merge_point_in_time_valuations(valuation_rows, local_vals)
            dy_count = sum(
                1 for row in valuation_rows
                if _number(row.get("dividend_yield2")) is not None
            )
            print(
                f"Research mode: loaded {len(valuation_rows)} Danjuan rows for {args.danjuan_code} "
                f"(point-in-time historical valuation, {dy_count} DY rows)"
            )
            if dy_count <= 1:
                print(
                    "NOTE: Danjuan public API only provides historical PE/PB; "
                    "import point-in-time historical DY via scripts/import_valuation_csv.py."
                )
            if valuation_rows:
                first_d = min(r["valuation_date"] for r in valuation_rows)
                last_d = max(r["valuation_date"] for r in valuation_rows)
                bond_rows = fetch_cn10y_history_range(first_d - timedelta(days=7), last_d)
            else:
                bond_rows = []
        else:
            valuation_rows, bond_rows = load_local_history(args.db, args.benchmark)

        normalised_valuations = _normalise_valuations(valuation_rows)
        if not normalised_valuations:
            print_report(pd.DataFrame(), args.price_adjust)
            return 0
        earliest = normalised_valuations[0]["date"]
        preset = get_asset_preset(args.asset)
        pricing_asset = preset.pricing_asset_code if preset else args.asset
        if pricing_asset != args.asset:
            print(f"Asset {args.asset} mapped to pricing proxy {pricing_asset}")

        if args.price_source == "nav":
            prices = fetch_nav_history(pricing_asset, args.end)
        elif args.price_source == "auto":
            try:
                prices = fetch_adjusted_history(
                    pricing_asset, args.start, args.end, earliest, args.price_adjust
                )
            except Exception as exc:
                print(f"ETF history unavailable ({exc}); falling back to cumulative NAV + Sina volume")
                prices = fetch_nav_history(pricing_asset, args.end)
        else:
            prices = fetch_adjusted_history(
                pricing_asset,
                args.start,
                args.end,
                earliest,
                args.price_adjust,
            )

        if not prices.empty:
            last_price_date = prices["date"].iloc[-1]
            for boundary in (last_price_date, earliest + timedelta(days=1)):
                if earliest < boundary <= last_price_date and not calendar_covers(boundary):
                    asyncio.run(ensure_trade_days_loaded(datetime.combine(boundary, time.min, SHANGHAI_TZ)))
                    break

        market_prices = fetch_market_history() if args.include_market else None
        replay_kwargs = {
            "start": args.start,
            "end": args.end,
            "market_prices": market_prices,
        }
        if args.danjuan_code:
            # Weekly Danjuan observations (~52/year): adapt obs maturity for research mode.
            replay_kwargs["minimum_observations"] = 104

        result = replay_scores(prices, valuation_rows, bond_rows, **replay_kwargs)
        print_report(result, args.price_adjust)

        if args.csv:
            result.to_csv(args.csv, index=False)
        return 0
    except (FileNotFoundError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"replay failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
