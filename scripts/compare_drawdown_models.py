#!/usr/bin/env python3
"""Offline-first comparative replay, equal-budget DCA, and promotion validation."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time as time_mod
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.analyze_scoring import (
    HORIZONS,
    _as_date,
    _build_offline_xshg_session_counter,
    _causal_rsi_series,
    _normalise_bonds,
    _normalise_price_frame,
    _normalise_valuations,
    _number,
    _years_before,
    fetch_cn10y_history_range,
    fetch_danjuan_research_history,
    load_local_history,
)
from src import config as runtime_config
from src.config import (
    CSI_DIVIDEND_YIELD_FIELD,
    MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
    RSI_PERIOD,
    VALUATION_PERCENTILE_LOOKBACK_YEARS,
    VALUATION_PERCENTILE_MIN_OBS,
)
from src.drawdown import (
    build_drawdown_features_batch,
    evaluate_drawdown_candidate,
)
from src.market import CHINA_CALENDAR, LOCAL_CALENDAR_COVERAGE_END, LOCAL_CALENDAR_COVERAGE_START
from src.metrics import (
    VALID_ADVICE_DATA_QUALITIES,
    assess_high_risk_warning,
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
    recommend_dca_action,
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
    DRAWDOWN_CANDIDATE_MODELS,
    DRAWDOWN_FEATURE_VERSION,
    SMART_DCA_MULTIPLIERS,
)
from src.utils import get_sina_symbol

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_UNIVERSE: tuple[tuple[str, str], ...] = (
    ("515180", "000922"),
    ("515100", "930955"),
    ("512890", "H30269"),
    ("510880", "000015"),
    ("515450", "SPCLLHCP"),
)

# Verified trading suspensions (corporate-action halts) on XSHG.
KNOWN_SUSPENSIONS: dict[str, tuple[date, ...]] = {
    "512890": (date(2021, 10, 22),),  # 2-for-1 share split halt
}

DANJUAN_CODES: dict[str, str] = {
    "000922": "SH000922",
    "H30269": "CSIH30269",
    "000015": "SH000015",
}

METHODOLOGY_REVISION_NOTES: dict[str, str] = {
    "H30269": "2026-12 index methodology revision noted separately; active promotion blocked until post-revision gate/data verified",
    "000015": "2026-12 index methodology revision noted separately; active promotion blocked until post-revision gate/data verified",
}

CANDIDATE_ALIASES: dict[str, Optional[str]] = {
    "V2_CONTROL": None,
    "DD05": "v2_dd_20_5_v1",
    "DD10": "v2_dd_15_10_v1",
    "DD15": "v2_dd_10_15_v1",
    "DD25": "v2_dd_0_25_v1",
    "DD10_5Y": "v2_dd_15_10_v1",
}

PRIMARY_CANDIDATE = "DD10"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_head_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parents[1]),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out
    except Exception:
        return "unknown"


def parse_universe(spec: str) -> list[tuple[str, str]]:
    if not spec or spec.strip().lower() == "default":
        return list(DEFAULT_UNIVERSE)
    pairs: list[tuple[str, str]] = []
    for token in spec.split(","):
        item = token.strip()
        if not item:
            continue
        if ":" in item:
            asset, bm = item.split(":", 1)
            pairs.append((asset.strip(), bm.strip()))
        else:
            preset = get_asset_preset(item)
            if preset is None:
                raise ValueError(f"unknown asset {item!r}; specify asset:benchmark")
            pairs.append((preset.pricing_asset_code, preset.benchmark_code))
    if not pairs:
        raise ValueError("empty universe")
    return pairs


def _shift_xshg_session(obs_date: date, lag_sessions: int, xshg_sessions: list[date]) -> Optional[date]:
    """Return the XSHG trading session ``lag_sessions`` strictly after ``obs_date``."""
    if lag_sessions <= 0:
        return obs_date
    pos = bisect_right(xshg_sessions, obs_date)
    target_idx = pos + lag_sessions - 1
    if target_idx < len(xshg_sessions):
        return xshg_sessions[target_idx]
    return None


def _compute_forward_xshg_labels(
    price_rows: pd.DataFrame,
    horizons: Sequence[int] = HORIZONS,
) -> pd.DataFrame:
    """Attach true XSHG-calendar forward returns (signal-date and next-session execution)."""
    if price_rows.empty:
        return price_rows
    dates = price_rows["date"].tolist()
    first_d, last_d = dates[0], dates[-1]
    cal_start = max(first_d, LOCAL_CALENDAR_COVERAGE_START)
    cal_end = min(last_d, LOCAL_CALENDAR_COVERAGE_END)
    xshg_days = (
        [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=cal_start, end_date=cal_end)]
        if cal_start <= cal_end
        else sorted(set(dates))
    )
    price_by_date = {d: float(c) for d, c in zip(dates, price_rows["close"].tolist())}
    day_to_cal_idx = {d: idx for idx, d in enumerate(xshg_days)}

    out = price_rows.copy()
    exec_dates: list[Optional[date]] = []
    exec_prices: list[Optional[float]] = []
    exec_missing: list[bool] = []

    sig_forwards: dict[int, list[float]] = {h: [] for h in horizons}
    exec_forwards: dict[int, list[float]] = {h: [] for h in horizons}
    exec_mdds: dict[int, list[float]] = {h: [] for h in horizons}

    for d, p_t in zip(dates, price_rows["close"].tolist()):
        cal_i = day_to_cal_idx.get(d)
        next_d = xshg_days[cal_i + 1] if (cal_i is not None and cal_i + 1 < len(xshg_days)) else None
        p_next = price_by_date.get(next_d) if next_d is not None else None
        exec_dates.append(next_d)
        exec_prices.append(p_next)
        exec_missing.append(next_d is not None and p_next is None)

        for h in horizons:
            # Signal-date diagnostic horizon t -> t+h
            sig_target = (
                xshg_days[cal_i + h] if (cal_i is not None and cal_i + h < len(xshg_days)) else None
            )
            p_sig_h = price_by_date.get(sig_target) if sig_target is not None else None
            sig_forwards[h].append(
                (p_sig_h / float(p_t) - 1.0) if (p_sig_h is not None and p_t > 0) else float("nan")
            )

            # Primary actionable horizon t+1 -> t+1+h
            exec_target = (
                xshg_days[cal_i + 1 + h]
                if (cal_i is not None and cal_i + 1 + h < len(xshg_days))
                else None
            )
            p_exec_h = price_by_date.get(exec_target) if exec_target is not None else None
            if p_next is not None and p_next > 0 and p_exec_h is not None:
                exec_forwards[h].append(p_exec_h / p_next - 1.0)
                # Forward MDD from entry (t+1) through t+1+h
                window_prices = [
                    price_by_date.get(xshg_days[k])
                    for k in range(cal_i + 1, cal_i + 1 + h + 1)
                ]
                valid_wp = [float(x) for x in window_prices if x is not None and x > 0]
                if len(valid_wp) >= 2:
                    peak = valid_wp[0]
                    mdd = 0.0
                    for wp in valid_wp:
                        if wp > peak:
                            peak = wp
                        dd = 1.0 - wp / peak
                        if dd > mdd:
                            mdd = dd
                    exec_mdds[h].append(mdd)
                else:
                    exec_mdds[h].append(float("nan"))
            else:
                exec_forwards[h].append(float("nan"))
                exec_mdds[h].append(float("nan"))

    out["exec_date_next"] = exec_dates
    out["exec_price_next"] = exec_prices
    out["exec_missing"] = exec_missing
    for h in horizons:
        out[f"forward_{h}d"] = sig_forwards[h]
        out[f"forward_exec_{h}d"] = exec_forwards[h]
        out[f"forward_exec_mdd_{h}d"] = exec_mdds[h]
    return out


def replay_candidates(
    prices: pd.DataFrame,
    valuations: Iterable[Any],
    bonds: Iterable[Any],
    *,
    asset_code: str = "",
    benchmark_code: str = "",
    candidates: Sequence[str] = ("V2_CONTROL", "DD05", "DD10", "DD15", "DD25"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    price_basis: str = "hfq",
    availability_lag: int = 0,
    rsi_period: int = RSI_PERIOD,
    minimum_observations: int = VALUATION_PERCENTILE_MIN_OBS,
    minimum_span_years: float = float(getattr(runtime_config, "VALUATION_PERCENTILE_MIN_SPAN_YEARS", 2.0)),
    lookback_years: int = VALUATION_PERCENTILE_LOOKBACK_YEARS,
    stale_max_trading_days: int = int(getattr(runtime_config, "VALUATION_STALE_MAX_TRADING_DAYS", 3)),
    market_prices: Optional[pd.DataFrame] = None,
    known_suspensions: Optional[Iterable[date]] = None,
    require_valuation: bool = True,
) -> pd.DataFrame:
    """Replay V2_CONTROL and drawdown candidates causally on identical inputs."""
    price_rows = _normalise_price_frame(prices)
    if price_rows.empty:
        return pd.DataFrame()
    valuation_rows = _normalise_valuations(valuations)
    bond_rows = _normalise_bonds(bonds)
    if require_valuation and not valuation_rows:
        return pd.DataFrame()

    field = "dividend_yield1" if CSI_DIVIDEND_YIELD_FIELD == "股息率1" else "dividend_yield2"
    price_dates = price_rows["date"].tolist()
    n_prices = len(price_rows)

    suspensions = tuple(known_suspensions) if known_suspensions is not None else KNOWN_SUSPENSIONS.get(asset_code, ())
    dd_features_3y = build_drawdown_features_batch(
        price_dates,
        price_rows["close"].tolist(),
        price_basis=price_basis,
        check_calendar_gaps=True,
        known_suspensions=suspensions,
    )
    dd_features_5y = None
    if "DD10_5Y" in candidates:
        dd_features_5y = build_drawdown_features_batch(
            price_dates,
            price_rows["close"].tolist(),
            price_basis=price_basis,
            check_calendar_gaps=True,
            known_suspensions=suspensions,
            ref_target_obs=1260,
            ref_min_obs=1260,
            ref_min_span_years=4.0,
        )

    close_series = price_rows["close"].astype(float)
    close_arr = close_series.tolist()
    ma200_series = close_series.rolling(200, min_periods=200).mean().tolist()
    ma60_series = close_series.rolling(60, min_periods=60).mean().tolist()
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
                for d_val, rs_val in zip(aligned["date"].tolist(), (a_ret - m_ret).tolist()):
                    if pd.notna(rs_val) and math.isfinite(rs_val):
                        rs60_by_date[d_val] = float(rs_val)
                        rs_common_dates.append(d_val)

    all_cal_dates = [price_dates[0], price_dates[-1]]
    for vr in valuation_rows:
        all_cal_dates.append(vr["date"])
    for br in bond_rows:
        all_cal_dates.append(br["date"])
    min_cal, max_cal = min(all_cal_dates), max(all_cal_dates) + timedelta(days=14)
    cal_start = max(min_cal, LOCAL_CALENDAR_COVERAGE_START)
    cal_end = min(max_cal, LOCAL_CALENDAR_COVERAGE_END)
    xshg_sessions = (
        [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=cal_start, end_date=cal_end)]
        if cal_start <= cal_end
        else sorted(set(price_dates))
    )
    xshg_sessions_elapsed = _build_offline_xshg_session_counter(min_cal, max_cal)

    bond_dates = [row["date"] for row in bond_rows]

    def fast_match_bond(target: date) -> Optional[dict[str, Any]]:
        pos = bisect_right(bond_dates, target)
        if pos and (target - bond_dates[pos - 1]).days <= 7:
            return bond_rows[pos - 1]
        return None

    dy_dates: list[date] = []
    dy_avail_dates: list[date] = []
    dy_vals: list[float] = []
    pe_dates: list[date] = []
    pe_avail_dates: list[date] = []
    pe_vals: list[float] = []
    pb_dates: list[date] = []
    pb_avail_dates: list[date] = []
    pb_vals: list[float] = []
    spread_dates: list[date] = []
    spread_vals: list[float] = []

    for row in valuation_rows:
        vd = row["date"]
        avail_d = _shift_xshg_session(vd, availability_lag, xshg_sessions) or vd
        dy_v = row.get(field)
        if dy_v is not None:
            dy_dates.append(vd)
            dy_avail_dates.append(avail_d)
            dy_vals.append(dy_v)
            b = fast_match_bond(vd)
            if b is not None:
                spread_dates.append(vd)
                spread_vals.append(dy_v - b["cn10y"])
        if row.get("pe2") is not None:
            pe_dates.append(vd)
            pe_avail_dates.append(avail_d)
            pe_vals.append(row["pe2"])
        if row.get("pb") is not None and row["pb"] > 0:
            pb_dates.append(vd)
            pb_avail_dates.append(avail_d)
            pb_vals.append(row["pb"])

    def slice_window(dates_list, values_list, cutoff_date, end_date):
        lo = bisect_left(dates_list, cutoff_date)
        hi = bisect_right(dates_list, end_date)
        count = hi - lo
        if count < minimum_observations:
            return values_list[lo:hi], False
        span = (dates_list[hi - 1] - dates_list[lo]).days / 365.0
        return values_list[lo:hi], span >= minimum_span_years

    labeled_prices = _compute_forward_xshg_labels(price_rows, HORIZONS)
    val_metrics_cache: dict[tuple[Optional[int], Optional[int], Optional[int]], tuple[Any, ...]] = {}
    output: list[dict[str, Any]] = []

    for index, current_date in enumerate(price_dates):
        if end and current_date > end:
            break
        if start and current_date < start:
            continue

        dy_pos = bisect_right(dy_avail_dates, current_date)
        pe_pos = bisect_right(pe_avail_dates, current_date)
        pb_pos = bisect_right(pb_avail_dates, current_date)
        if require_valuation and not (dy_pos or pe_pos or pb_pos):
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
                valuation_date = max(candidate_dates) if candidate_dates else current_date
                dividend_yield = None
                valuation_available = False
                bond = fast_match_bond(valuation_date) if candidate_dates else None
                cn10y = bond["cn10y"] if bond else None
                spread = ratio = dy_pct = spread_pct = None

            if pe_idx is not None:
                pe2 = pe_vals[pe_idx]
                pe_date = pe_dates[pe_idx]
                pe_slice, pe_mature = slice_window(pe_dates, pe_vals, _years_before(pe_date, lookback_years), pe_date)
                pe_pct = calculate_percentile(pe2, pe_slice) if pe_mature else None
            else:
                pe2 = pe_pct = None

            if pb_idx is not None:
                pb = pb_vals[pb_idx]
                pb_date = pb_dates[pb_idx]
                pb_slice, pb_mature = slice_window(pb_dates, pb_vals, _years_before(pb_date, lookback_years), pb_date)
                pb_pct = calculate_percentile(pb, pb_slice) if pb_mature else None
            else:
                pb = pb_date = pb_pct = None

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
        dd_feat = dd_features_3y[index]
        rsi = rsi_series[index]
        rsi14 = rsi14_series[index]
        crowding_ratio = crowding_series[index]
        crowding_level = classify_crowding_level(crowding_ratio)

        relative_strength_60d = None
        if rs_common_dates:
            rs_pos = bisect_right(rs_common_dates, current_date)
            if rs_pos:
                relative_strength_60d = rs60_by_date.get(rs_common_dates[rs_pos - 1])

        if require_valuation:
            sessions = xshg_sessions_elapsed(valuation_date, current_date)
            stale = sessions is None or sessions > stale_max_trading_days
            pb_sessions = xshg_sessions_elapsed(pb_date, current_date) if pb_date is not None else None
            pb_stale = pb_date is not None and (pb_sessions is None or pb_sessions > stale_max_trading_days)
            effective_pb = None if pb_stale else pb
            effective_pb_percentile = None if pb_stale else pb_percentile
        else:
            stale = False
            effective_pb = None
            effective_pb_percentile = None

        dividend_yield_score = score_dividend_yield(dividend_yield, dy_percentile)
        spread_score = score_dividend_bond_spread(spread, ratio, spread_percentile)
        pb_score = score_pb(effective_pb, effective_pb_percentile)
        ma200_score = score_ma200(ma_deviation)
        rsi14_score = score_rsi14(rsi14)
        crowding_subscore = score_crowding(crowding_ratio)
        valuation_score = total_score(dividend_yield_score, spread_score, pb_score)
        v2_score = total_score(valuation_score, ma200_score, rsi14_score, crowding_subscore)
        v2_level = classify_opportunity_level(
            v2_score,
            valuation_available=valuation_available,
            valuation_score=valuation_score,
            stale_valuation=stale,
            min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
            scoring_mode=scoring_mode,
            crowding_ratio=crowding_ratio,
        )

        if not valuation_available:
            data_quality = "VALUATION_UNAVAILABLE"
        elif stale:
            data_quality = "STALE_VALUATION"
        elif cn10y is None:
            data_quality = "BOND_YIELD_UNAVAILABLE"
        elif ma200 is None or dd_feat.current_drawdown_252 is None:
            data_quality = "INSUFFICIENT_TECHNICAL_HISTORY"
        elif dy_percentile is None or spread_percentile is None:
            data_quality = "INSUFFICIENT_VALUATION_HISTORY"
        else:
            data_quality = "OK"

        val_complete = (
            dividend_yield is not None
            and cn10y is not None
            and effective_pb is not None
            and effective_pb > 0
        )
        v2_risk = assess_high_risk_warning(
            scoring_mode=scoring_mode,
            technical_price_basis=price_basis,
            data_quality=data_quality,
            valuation_components_complete=val_complete,
            valuation_score=valuation_score,
            dividend_yield_percentile=dy_percentile,
            ma200_deviation=ma_deviation,
            crowding_ratio=crowding_ratio,
            total_score=v2_score,
        )

        row_dict: dict[str, Any] = {
            "date": current_date,
            "asset": asset_code,
            "benchmark": benchmark_code,
            "price": current_price,
            "price_basis": price_basis,
            "valuation_date": valuation_date if require_valuation else None,
            "cn10y_date": bond["date"] if (bond and require_valuation) else None,
            "dividend_yield_used": dividend_yield,
            "cn10y": cn10y,
            "dividend_bond_spread": spread,
            "pb": effective_pb,
            "dividend_yield_percentile": dy_percentile,
            "spread_percentile": spread_percentile,
            "pb_percentile": effective_pb_percentile,
            "valuation_score": valuation_score,
            "ma200_deviation": ma_deviation,
            "ma60_deviation": ma60_deviation,
            "ma200_score": ma200_score,
            "rsi6": rsi,
            "rsi14": rsi14,
            "rsi14_score": rsi14_score,
            "crowding_ratio": crowding_ratio,
            "crowding_level": crowding_level,
            "crowding_score": crowding_subscore,
            "relative_strength_60d": relative_strength_60d,
            "scoring_mode": scoring_mode,
            "data_quality": data_quality,
            "stale_valuation": stale,
            "current_drawdown_60": dd_feat.current_drawdown_60,
            "current_drawdown_120": dd_feat.current_drawdown_120,
            "current_drawdown_252": dd_feat.current_drawdown_252,
            "drawdown_52w": dd_feat.current_drawdown_252,
            "max_drawdown_3y": dd_feat.max_drawdown_3y,
            "max_drawdown_5y": dd_feat.max_drawdown_5y,
            "drawdown_percentile_252": dd_feat.drawdown_percentile_252,
            "drawdown_ref_count": dd_feat.drawdown_ref_count,
            "drawdown_status": dd_feat.drawdown_status,
            "drawdown_reason": dd_feat.drawdown_reason,
            "drawdown_asof_date": dd_feat.drawdown_asof_date,
            "drawdown_mdd_asof_date": dd_feat.drawdown_mdd_asof_date,
            "drawdown_feature_version": DRAWDOWN_FEATURE_VERSION,
            "V2_CONTROL_score": v2_score,
            "V2_CONTROL_level": v2_level,
            "V2_CONTROL_risk": v2_risk,
            "exec_date_next": labeled_prices.iloc[index]["exec_date_next"],
            "exec_price_next": labeled_prices.iloc[index]["exec_price_next"],
            "exec_missing": bool(labeled_prices.iloc[index]["exec_missing"]),
        }
        for h in HORIZONS:
            row_dict[f"forward_{h}d"] = labeled_prices.iloc[index][f"forward_{h}d"]
            row_dict[f"forward_exec_{h}d"] = labeled_prices.iloc[index][f"forward_exec_{h}d"]
            row_dict[f"forward_exec_mdd_{h}d"] = labeled_prices.iloc[index][f"forward_exec_mdd_{h}d"]

        technical_basis_ok = ma200 is not None and dd_feat.current_drawdown_252 is not None
        for cand_name in candidates:
            if cand_name == "V2_CONTROL":
                continue
            model_id = CANDIDATE_ALIASES.get(cand_name, cand_name)
            feat_to_use = dd_features_5y[index] if cand_name == "DD10_5Y" and dd_features_5y is not None else dd_feat
            cand_res = evaluate_drawdown_candidate(
                model_id=model_id,
                technical_basis_available=technical_basis_ok,
                valuation_score=valuation_score,
                ma200_deviation=ma_deviation,
                tactical_score=rsi14_score,
                crowding_score=crowding_subscore,
                drawdown_features=feat_to_use,
                valuation_available=valuation_available,
                stale_valuation=stale,
                min_valuation_score=MIN_VALUATION_SCORE_FOR_OPPORTUNITY,
                scoring_mode=scoring_mode,
                crowding_ratio=crowding_ratio,
            )
            cand_risk = None
            if cand_res.total_score is not None:
                cand_risk = assess_high_risk_warning(
                    scoring_mode=scoring_mode,
                    technical_price_basis=price_basis,
                    data_quality=data_quality,
                    valuation_components_complete=val_complete,
                    valuation_score=valuation_score,
                    dividend_yield_percentile=dy_percentile,
                    ma200_deviation=ma_deviation,
                    crowding_ratio=crowding_ratio,
                    total_score=cand_res.total_score,
                )
            row_dict[f"{cand_name}_score"] = cand_res.total_score
            row_dict[f"{cand_name}_ma_score"] = cand_res.ma200_score
            row_dict[f"{cand_name}_dd_score"] = cand_res.drawdown_score
            row_dict[f"{cand_name}_level"] = cand_res.level
            row_dict[f"{cand_name}_reason"] = cand_res.reason
            row_dict[f"{cand_name}_risk"] = cand_risk
            if cand_name == "DD10_5Y":
                row_dict["dd5y_status"] = feat_to_use.drawdown_status
                row_dict["dd5y_percentile"] = feat_to_use.drawdown_percentile_252

        output.append(row_dict)

    result = pd.DataFrame(output)
    if not result.empty:
        result = result.sort_values("date").reset_index(drop=True)
    return result


def compute_chronological_splits(
    dates: Sequence[date],
    *,
    embargo_sessions: int = 63,
) -> dict[str, Any]:
    """Build global chronological 60/20/20 splits and expanding walk-forward folds."""
    unique_dates = sorted(set(dates))
    n = len(unique_dates)
    if n < 10:
        return {"dev": None, "val": None, "test": None, "folds": [], "embargo_sessions": embargo_sessions}
    dev_end_idx = max(0, int(n * 0.60) - 1)
    val_end_idx = max(dev_end_idx + 1, int(n * 0.80) - 1)
    test_start_idx = min(n - 1, val_end_idx + 1)

    splits: dict[str, Any] = {
        "total_sessions": n,
        "embargo_sessions": embargo_sessions,
        "dev": {"start": unique_dates[0].isoformat(), "end": unique_dates[dev_end_idx].isoformat()},
        "val": {"start": unique_dates[min(n - 1, dev_end_idx + 1)].isoformat(), "end": unique_dates[val_end_idx].isoformat()},
        "test": {"start": unique_dates[test_start_idx].isoformat(), "end": unique_dates[-1].isoformat()},
        "folds": [],
    }
    # Expanding walk-forward folds with >= 252 session test blocks when enough data exists.
    block = 252
    cursor = max(504, int(n * 0.40))
    fold_id = 1
    while cursor + block <= n:
        train_end_d = unique_dates[max(0, cursor - 1)]
        test_start_d = unique_dates[cursor]
        test_end_d = unique_dates[min(n - 1, cursor + block - 1)]
        splits["folds"].append({
            "fold": fold_id,
            "train_start": unique_dates[0].isoformat(),
            "train_end": train_end_d.isoformat(),
            "test_start": test_start_d.isoformat(),
            "test_end": test_end_d.isoformat(),
        })
        cursor += block
        fold_id += 1
    return splits


def assign_split_and_purge(
    df: pd.DataFrame,
    splits: Mapping[str, Any],
    *,
    embargo_sessions: int = 63,
) -> pd.DataFrame:
    if df.empty or not splits.get("dev"):
        return df
    out = df.copy()
    dev_end = date.fromisoformat(splits["dev"]["end"])
    val_end = date.fromisoformat(splits["val"]["end"])
    split_labels = []
    for d in out["date"].tolist():
        if d <= dev_end:
            split_labels.append("dev")
        elif d <= val_end:
            split_labels.append("val")
        else:
            split_labels.append("test")
    out["split"] = split_labels
    # Purge forward labels in dev/val that cross into the next split using XSHG calendar dates.
    first_d, last_d = out["date"].iloc[0], out["date"].iloc[-1]
    cal_start = max(first_d, LOCAL_CALENDAR_COVERAGE_START)
    cal_end = min(last_d + timedelta(days=500), LOCAL_CALENDAR_COVERAGE_END)
    xshg_days = (
        [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=cal_start, end_date=cal_end)]
        if cal_start <= cal_end
        else sorted(set(out["date"].tolist()))
    )
    day_to_cal_idx = {d: idx for idx, d in enumerate(xshg_days)}

    for split_name, end_d in (("dev", dev_end), ("val", val_end)):
        mask = out["split"] == split_name
        idxs = out.index[mask].tolist()
        for row_i in idxs:
            cal_i = day_to_cal_idx.get(out.loc[row_i, "date"])
            for h in HORIZONS:
                col = f"forward_exec_{h}d"
                if col not in out.columns:
                    continue
                if cal_i is None or cal_i + 1 + h >= len(xshg_days) or xshg_days[cal_i + 1 + h] > end_d:
                    out.loc[row_i, col] = float("nan")
        if len(idxs) > 0:
            emb_start = max(idxs[0], idxs[-1] - embargo_sessions + 1)
            out.loc[emb_start : idxs[-1], "purged_selection_63d"] = True
    if "purged_selection_63d" not in out.columns:
        out["purged_selection_63d"] = False
    else:
        out["purged_selection_63d"] = out["purged_selection_63d"].fillna(False).astype(bool)
    return out


def _compute_xirr(cashflows: list[tuple[date, float]]) -> Optional[float]:
    if len(cashflows) < 2:
        return None
    has_neg = any(cf < 0 for _, cf in cashflows)
    has_pos = any(cf > 0 for _, cf in cashflows)
    if not (has_neg and has_pos):
        return None
    t0 = cashflows[0][0]
    times = [(d - t0).days / 365.0 for d, _ in cashflows]
    amounts = [cf for _, cf in cashflows]

    def npv(rate: float) -> float:
        return sum(a / ((1.0 + rate) ** t) for t, a in zip(times, amounts))

    lo, hi = -0.95, 5.0
    f_lo, f_hi = npv(lo), npv(hi)
    if not (math.isfinite(f_lo) and math.isfinite(f_hi)) or f_lo * f_hi > 0:
        return None
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        f_mid = npv(mid)
        if abs(f_mid) < 1e-7:
            return mid
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return 0.5 * (lo + hi)


def simulate_equal_budget_dca(
    replay_df: pd.DataFrame,
    *,
    policy: str,
    base_budget: float = 1000.0,
    freq_days: int = 21,
    fee_bps: float = 10.0,
    annual_cash_yield: float = 0.0,
    initial_reserve_mult: float = 0.0,
    xshg_days: Optional[list[date]] = None,
    collect_ledger: bool = True,
) -> tuple[Optional[dict[str, Any]], pd.DataFrame]:
    """Causal equal-budget DCA simulator on true XSHG calendar sessions."""
    if replay_df is None or replay_df.empty or len(replay_df) < 2:
        return None, pd.DataFrame()
    if freq_days < 1:
        raise ValueError("freq_days must be >= 1")

    rows = replay_df if replay_df["date"].is_monotonic_increasing else replay_df.sort_values("date").reset_index(drop=True)
    row_dates = rows["date"].tolist()
    row_prices = rows["price"].tolist()
    first_d, last_d = row_dates[0], row_dates[-1]
    if xshg_days is None:
        cal_start = max(first_d, LOCAL_CALENDAR_COVERAGE_START)
        cal_end = min(last_d, LOCAL_CALENDAR_COVERAGE_END)
        xshg_days = (
            [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=cal_start, end_date=cal_end)]
            if cal_start <= cal_end
            else row_dates
        )

    lvl_col = "V2_CONTROL_level" if policy == "V2_CONTROL" else f"{policy}_level"
    risk_col = "V2_CONTROL_risk" if policy == "V2_CONTROL" else f"{policy}_risk"
    score_col = "V2_CONTROL_score" if policy == "V2_CONTROL" else f"{policy}_score"

    lvls = rows[lvl_col].tolist() if lvl_col in rows.columns else [None] * len(row_dates)
    risks = rows[risk_col].tolist() if risk_col in rows.columns else [None] * len(row_dates)
    scores = rows[score_col].tolist() if score_col in rows.columns else [None] * len(row_dates)
    s_modes = rows["scoring_mode"].tolist() if "scoring_mode" in rows.columns else ["NONE"] * len(row_dates)
    d_quals = rows["data_quality"].tolist() if "data_quality" in rows.columns else ["DEGRADED"] * len(row_dates)
    p_bases = rows["price_basis"].tolist() if "price_basis" in rows.columns else ["hfq"] * len(row_dates)

    row_idx_by_date = {d: i for i, d in enumerate(row_dates)}

    fee_rate = max(0.0, fee_bps / 10000.0)
    daily_cash_rate = (1.0 + max(0.0, annual_cash_yield)) ** (1.0 / 252.0) - 1.0

    cash = float(initial_reserve_mult * base_budget)
    total_contributed = float(cash)
    total_invested_net = 0.0
    total_fees = 0.0
    total_cash_interest = 0.0
    shares = 0.0
    contributions = 0
    fills = 0
    skipped_missing = 0
    skipped_gate = 0

    units = cash if cash > 0 else 0.0
    unit_nav = 1.0
    peak_unit_nav = 1.0
    max_flow_mdd = 0.0
    last_valid_price = float(row_prices[0])
    cashflows: list[tuple[date, float]] = []
    if cash > 0:
        cashflows.append((xshg_days[0], -cash))

    ledger_rows: list[dict[str, Any]] = []

    for cal_idx, cur_d in enumerate(xshg_days):
        cur_i = row_idx_by_date.get(cur_d)
        raw_p = row_prices[cur_i] if cur_i is not None else None
        cur_price = float(raw_p) if (raw_p is not None and pd.notna(raw_p) and raw_p > 0) else None
        val_price = cur_price if cur_price is not None else last_valid_price
        if cur_price is not None:
            last_valid_price = cur_price

        if cash > 0 and daily_cash_rate > 0:
            interest = cash * daily_cash_rate
            cash += interest
            total_cash_interest += interest

        equity_before_cf = cash + shares * val_price
        if units > 0:
            unit_nav = equity_before_cf / units

        external_inflow = 0.0
        fill_gross = 0.0
        fill_net = 0.0
        fill_fee = 0.0
        fill_shares = 0.0
        action_note = "hold"

        if cal_idx > 0 and (cal_idx - 1) % freq_days == 0:
            external_inflow = float(base_budget)
            contributions += 1
            total_contributed += external_inflow
            cash += external_inflow
            cashflows.append((cur_d, -external_inflow))
            if units <= 0:
                units = external_inflow / unit_nav
            else:
                units += external_inflow / unit_nav

            prev_d = xshg_days[cal_idx - 1]
            sig_i = row_idx_by_date.get(prev_d)

            if cur_price is None:
                skipped_missing += 1
                action_note = "missing_exec_price"
            elif policy == "FIXED":
                desired = float(base_budget)
                gross = min(desired, cash)
                if gross > 0:
                    fill_net = gross / (1.0 + fee_rate)
                    fill_fee = gross - fill_net
                    fill_shares = fill_net / cur_price
                    cash -= gross
                    shares += fill_shares
                    total_invested_net += fill_net
                    total_fees += fill_fee
                    fill_gross = gross
                    fills += 1
                    action_note = "fixed_buy"
            else:
                if sig_i is None:
                    skipped_gate += 1
                    action_note = "missing_signal"
                else:
                    lvl = lvls[sig_i]
                    risk = risks[sig_i]
                    score_val = scores[sig_i]
                    s_mode = str(s_modes[sig_i] or "NONE")
                    d_qual = str(d_quals[sig_i] or "DEGRADED")
                    p_basis = str(p_bases[sig_i] or "hfq")

                    if score_val is None or pd.isna(score_val) or lvl is None or pd.isna(lvl):
                        skipped_gate += 1
                        action_note = "candidate_unavailable"
                    else:
                        advice = recommend_dca_action(
                            str(lvl),
                            scoring_mode=s_mode,
                            technical_price_basis=p_basis,
                            data_quality=d_qual,
                            risk_warning=None if pd.isna(risk) else str(risk),
                        )
                        if advice.startswith("数据降级") or advice.startswith("暂停定投"):
                            skipped_gate += 1
                            action_note = f"gated:{advice}"
                        else:
                            mult = float(SMART_DCA_MULTIPLIERS.get(str(lvl), 0.5))
                            desired = float(base_budget) * mult
                            gross = min(desired, cash)
                            if gross > 0:
                                fill_net = gross / (1.0 + fee_rate)
                                fill_fee = gross - fill_net
                                fill_shares = fill_net / cur_price
                                cash -= gross
                                shares += fill_shares
                                total_invested_net += fill_net
                                total_fees += fill_fee
                                fill_gross = gross
                                fills += 1
                                action_note = f"smart_buy_{mult:g}x"

        assert cash >= -1e-9, f"negative cash invariant violated: {cash}"
        cash = max(0.0, cash)
        equity_after = cash + shares * val_price
        if units > 0:
            unit_nav = equity_after / units
            if unit_nav > peak_unit_nav:
                peak_unit_nav = unit_nav
            dd = 1.0 - unit_nav / peak_unit_nav if peak_unit_nav > 0 else 0.0
            if dd > max_flow_mdd:
                max_flow_mdd = dd

        if collect_ledger:
            ledger_rows.append({
                "policy": policy,
                "date": cur_d,
                "price": val_price,
                "external_inflow": external_inflow,
                "fill_gross": fill_gross,
                "fill_net": fill_net,
                "fill_fee": fill_fee,
                "fill_shares": fill_shares,
                "cash": cash,
                "shares": shares,
                "equity": equity_after,
                "unit_nav": unit_nav,
                "action": action_note,
            })

    if contributions == 0 or total_contributed <= 0:
        return None, pd.DataFrame(ledger_rows)

    final_wealth = cash + shares * last_valid_price
    expected_cash = total_contributed + total_cash_interest - total_invested_net - total_fees
    assert abs(cash - expected_cash) < 1e-6, f"cash conservation mismatch: {cash} vs {expected_cash}"

    cashflows.append((xshg_days[-1], final_wealth))
    xirr = _compute_xirr(cashflows) if collect_ledger else None
    avg_cost = (total_invested_net / shares) if shares > 0 else None
    twr_pct = (unit_nav - 1.0) * 100.0

    summary = {
        "policy": policy,
        "contributions": contributions,
        "fills": fills,
        "skipped_missing": skipped_missing,
        "skipped_gate": skipped_gate,
        "total_contributed": total_contributed,
        "total_invested_net": total_invested_net,
        "total_fees": total_fees,
        "ending_cash": cash,
        "cash_pct": cash / final_wealth * 100.0 if final_wealth > 0 else 0.0,
        "final_wealth": final_wealth,
        "total_return_on_contrib_pct": (final_wealth / total_contributed - 1.0) * 100.0,
        "twr_pct": twr_pct,
        "xirr_pct": (xirr * 100.0) if xirr is not None else None,
        "avg_cost": avg_cost,
        "flow_adj_mdd_pct": max_flow_mdd * 100.0,
    }
    return summary, pd.DataFrame(ledger_rows)


def extract_actionable_episodes(
    df: pd.DataFrame,
    *,
    model_col_prefix: str,
    min_separation_sessions: int = 20,
    fee_bps: float = 10.0,
    action_levels: frozenset[str] = frozenset({"MODERATE", "STRONG", "RARE"}),
) -> pd.DataFrame:
    """Collapse consecutive actionable sessions separated by >=20 sessions into episodes."""
    if df.empty:
        return pd.DataFrame()
    lvl_col = f"{model_col_prefix}_level"
    score_col = f"{model_col_prefix}_score"
    risk_col = f"{model_col_prefix}_risk"
    if lvl_col not in df.columns:
        return pd.DataFrame()

    uncond_63 = float(df["forward_exec_63d"].dropna().mean()) if "forward_exec_63d" in df.columns and not df["forward_exec_63d"].dropna().empty else float("nan")
    fee_rate = max(0.0, fee_bps / 10000.0)

    episodes: list[dict[str, Any]] = []
    last_ep_idx: Optional[int] = None
    in_streak = False

    for idx, row in df.iterrows():
        lvl = row.get(lvl_col)
        risk = row.get(risk_col)
        s_mode = str(row.get("scoring_mode") or "NONE")
        d_qual = str(row.get("data_quality") or "DEGRADED")
        qualifies = (
            lvl in action_levels
            and s_mode != "NONE"
            and d_qual in VALID_ADVICE_DATA_QUALITIES
            and (pd.isna(risk) or risk is None)
            and not bool(row.get("exec_missing", False))
        )
        if not qualifies:
            in_streak = False
            continue
        if in_streak:
            continue
        if last_ep_idx is not None and (idx - last_ep_idx) < min_separation_sessions:
            in_streak = True
            continue
        raw_63 = row.get("forward_exec_63d")
        net_63 = (float(raw_63) - fee_rate) if pd.notna(raw_63) else float("nan")
        excess_63 = (net_63 - uncond_63) if (pd.notna(net_63) and pd.notna(uncond_63)) else float("nan")
        episodes.append({
            "asset": row.get("asset"),
            "model": model_col_prefix,
            "date": row["date"],
            "exec_date_next": row.get("exec_date_next"),
            "split": row.get("split"),
            "score": row.get(score_col),
            "level": lvl,
            "cd252": row.get("current_drawdown_252"),
            "dd_pct": row.get("drawdown_percentile_252"),
            "ma200_dev": row.get("ma200_deviation"),
            "forward_exec_63d_net": net_63,
            "excess_63d": excess_63,
            "forward_exec_mdd_63d": row.get("forward_exec_mdd_63d"),
        })
        last_ep_idx = idx
        in_streak = True

    return pd.DataFrame(episodes)


def _spearman_pair(a: pd.Series, b: pd.Series) -> float:
    pair = pd.concat([a, b], axis=1).dropna()
    if len(pair) < 20 or pair.iloc[:, 0].nunique() < 2 or pair.iloc[:, 1].nunique() < 2:
        return float("nan")
    return float(pair.iloc[:, 0].rank().corr(pair.iloc[:, 1].rank()))


def _pearson_pair(a: pd.Series, b: pd.Series) -> float:
    pair = pd.concat([a, b], axis=1).dropna()
    if len(pair) < 20 or pair.iloc[:, 0].nunique() < 2 or pair.iloc[:, 1].nunique() < 2:
        return float("nan")
    return float(pair.iloc[:, 0].corr(pair.iloc[:, 1]))


def paired_block_bootstrap_dca(
    asset_dfs: Mapping[str, pd.DataFrame],
    *,
    candidate: str,
    block_size: int = 63,
    reps: int = 2000,
    seed: int = 42,
    base_budget: float = 1000.0,
    freq_days: int = 21,
    fee_bps: float = 10.0,
    annual_cash_yield: float = 0.0,
    initial_reserve_mult: float = 0.0,
) -> dict[str, Any]:
    """Paired common-calendar block bootstrap rerunning equal-budget DCA causally."""
    common_dates = None
    for df in asset_dfs.values():
        ds = set(df["date"].tolist())
        common_dates = ds if common_dates is None else (common_dates & ds)
    ordered_common = sorted(common_dates) if common_dates else []
    n_common = len(ordered_common)
    if n_common < max(block_size * 2, freq_days * 2):
        return {
            "status": "INCONCLUSIVE",
            "reason": f"insufficient-common-oos-sessions:{n_common}<{max(block_size * 2, freq_days * 2)}",
            "n_common": n_common,
            "ci_low_pp": None,
            "ci_high_pp": None,
            "mean_diff_pp": None,
        }

    # Precompute daily gross returns & aligned signal rows per asset on common_dates
    aligned_assets: dict[str, pd.DataFrame] = {}
    for asset, df in asset_dfs.items():
        sub = df[df["date"].isin(common_dates)].sort_values("date").reset_index(drop=True)
        sub["ret"] = sub["price"].pct_change().fillna(0.0)
        aligned_assets[asset] = sub

    blocks: list[tuple[int, int]] = []
    for start_i in range(0, n_common - block_size + 1, block_size):
        blocks.append((start_i, start_i + block_size))
    if len(blocks) < 2:
        return {
            "status": "INCONCLUSIVE",
            "reason": f"insufficient-blocks:{len(blocks)}<2",
            "n_common": n_common,
            "ci_low_pp": None,
            "ci_high_pp": None,
            "mean_diff_pp": None,
        }

    rng = np.random.default_rng(seed)
    n_blocks_draw = len(blocks)
    diffs_pp: list[float] = []
    synth_dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2005-01-01", end_date="2026-12-31")][: n_blocks_draw * block_size]

    for _ in range(reps):
        chosen = rng.integers(0, len(blocks), size=n_blocks_draw)
        per_asset_diff = []
        for asset, sub in aligned_assets.items():
            sampled_parts = [sub.iloc[blocks[b][0] : blocks[b][1]] for b in chosen]
            cat = pd.concat(sampled_parts, ignore_index=True)
            # Reconstruct synthetic causal price path from resampled daily returns
            prices_synth = 100.0 * (1.0 + cat["ret"]).cumprod()
            cat["price"] = prices_synth
            cat["date"] = synth_dates[: len(cat)]
            v2_sum, _ = simulate_equal_budget_dca(
                cat,
                policy="V2_CONTROL",
                base_budget=base_budget,
                freq_days=freq_days,
                fee_bps=fee_bps,
                annual_cash_yield=annual_cash_yield,
                initial_reserve_mult=initial_reserve_mult,
                xshg_days=synth_dates[: len(cat)],
                collect_ledger=False,
            )
            cand_sum, _ = simulate_equal_budget_dca(
                cat,
                policy=candidate,
                base_budget=base_budget,
                freq_days=freq_days,
                fee_bps=fee_bps,
                annual_cash_yield=annual_cash_yield,
                initial_reserve_mult=initial_reserve_mult,
                xshg_days=synth_dates[: len(cat)],
                collect_ledger=False,
            )
            if v2_sum and cand_sum and v2_sum["total_contributed"] > 0:
                diff = (cand_sum["final_wealth"] - v2_sum["final_wealth"]) / v2_sum["total_contributed"] * 100.0
                per_asset_diff.append(diff)
        if per_asset_diff:
            diffs_pp.append(float(np.mean(per_asset_diff)))

    if len(diffs_pp) < 100:
        return {
            "status": "INCONCLUSIVE",
            "reason": "bootstrap-replicates-insufficient",
            "n_common": n_common,
            "ci_low_pp": None,
            "ci_high_pp": None,
            "mean_diff_pp": None,
        }
    arr = np.sort(np.array(diffs_pp))
    return {
        "status": "OK",
        "n_common": n_common,
        "blocks": len(blocks),
        "reps": len(diffs_pp),
        "mean_diff_pp": float(np.mean(arr)),
        "ci_low_pp": float(np.quantile(arr, 0.025)),
        "ci_high_pp": float(np.quantile(arr, 0.975)),
    }


def evaluate_promotion_gates(
    *,
    candidate: str,
    oos_paired_dfs: Mapping[str, pd.DataFrame],
    oos_dca_v2: Mapping[str, dict[str, Any]],
    oos_dca_cand: Mapping[str, dict[str, Any]],
    oos_dca_fixed: Mapping[str, dict[str, Any]],
    oos_episodes_v2: pd.DataFrame,
    oos_episodes_cand: pd.DataFrame,
    bootstrap_result: Mapping[str, Any],
    sensitivity_wealth_diffs_pp: Mapping[str, Optional[float]],
    methodology_blocked_assets: Sequence[str] = (),
    tests_passed: bool = True,
) -> dict[str, Any]:
    """Evaluate all 6 preregistered promotion gates strictly."""
    qualifying = [a for a, df in oos_paired_dfs.items() if len(df) >= 200]
    oos_years = set()
    for a in qualifying:
        for d in oos_paired_dfs[a]["date"].tolist():
            oos_years.add(d.year)

    ep_assets_cand = set(oos_episodes_cand["asset"].tolist()) if not oos_episodes_cand.empty else set()
    ep_count_v2 = len(oos_episodes_v2)
    ep_count_cand = len(oos_episodes_cand)

    # Gate 1: Minimum evidence & provenance
    g1_reasons = []
    if not tests_passed:
        g1_reasons.append("tests-failed")
    if len(qualifying) < 3:
        g1_reasons.append(f"qualifying_assets={len(qualifying)}<3")
    if len(oos_years) < 2:
        g1_reasons.append(f"oos_years={len(oos_years)}<2")
    if ep_count_cand < 20 or len(ep_assets_cand) < 3:
        g1_reasons.append(f"episodes={ep_count_cand}<20_or_assets={len(ep_assets_cand)}<3")
    if methodology_blocked_assets and len(qualifying) - len([a for a in qualifying if a in methodology_blocked_assets]) < 3:
        g1_reasons.append("methodology-revision-blocks-universe")
    gate1_status = "PASS" if not g1_reasons else "INCONCLUSIVE"

    # If Gate 1 lacks minimum evidence, overall decision cannot be GO or well-powered NO_GO.
    wealth_diffs: dict[str, float] = {}
    mdd_diffs: dict[str, float] = {}
    fixed_diffs_v2: dict[str, float] = {}
    fixed_diffs_cand: dict[str, float] = {}
    for a in qualifying:
        v2s = oos_dca_v2.get(a)
        cds = oos_dca_cand.get(a)
        fxs = oos_dca_fixed.get(a)
        if v2s and cds and v2s["total_contributed"] > 0:
            wealth_diffs[a] = (cds["final_wealth"] - v2s["final_wealth"]) / v2s["total_contributed"] * 100.0
            mdd_diffs[a] = cds["flow_adj_mdd_pct"] - v2s["flow_adj_mdd_pct"]
        if fxs and v2s and fxs["total_contributed"] > 0:
            fixed_diffs_v2[a] = (v2s["final_wealth"] - fxs["final_wealth"]) / fxs["total_contributed"] * 100.0
        if fxs and cds and fxs["total_contributed"] > 0:
            fixed_diffs_cand[a] = (cds["final_wealth"] - fxs["final_wealth"]) / fxs["total_contributed"] * 100.0

    pooled_wealth_diff = float(np.mean(list(wealth_diffs.values()))) if wealth_diffs else None
    pooled_mdd_diff = float(np.mean(list(mdd_diffs.values()))) if mdd_diffs else None

    if gate1_status != "PASS":
        return {
            "candidate": candidate,
            "decision": "INCONCLUSIVE",
            "reasons": g1_reasons,
            "gates": {
                "gate1_evidence_provenance": {"status": gate1_status, "reasons": g1_reasons, "qualifying_assets": qualifying, "oos_years": sorted(oos_years)},
                "gate2_primary_wealth_and_ci": {"status": "INCONCLUSIVE", "pooled_diff_pp": pooled_wealth_diff, "bootstrap": bootstrap_result},
                "gate3_cross_asset_and_mdd": {"status": "INCONCLUSIVE", "asset_diffs_pp": wealth_diffs, "mdd_diffs_pp": mdd_diffs},
                "gate4_episode_precision_63d": {"status": "INCONCLUSIVE"},
                "gate5_frequency_gates_sensitivity": {"status": "INCONCLUSIVE", "sensitivities_pp": sensitivity_wealth_diffs_pp},
                "gate6_fixed_dca_context": {
                    "v2_vs_fixed_pp": float(np.mean(list(fixed_diffs_v2.values()))) if fixed_diffs_v2 else None,
                    "cand_vs_fixed_pp": float(np.mean(list(fixed_diffs_cand.values()))) if fixed_diffs_cand else None,
                },
            },
        }

    # Gate 2: Primary improvement > 0.5pp and paired bootstrap 95% lower bound >= 0
    if bootstrap_result.get("status") != "OK" or bootstrap_result.get("ci_low_pp") is None:
        gate2_status = "INCONCLUSIVE"
    elif pooled_wealth_diff is not None and pooled_wealth_diff > 0.5 and bootstrap_result["ci_low_pp"] >= 0.0:
        gate2_status = "PASS"
    else:
        gate2_status = "FAIL"

    # Gate 3: >= 2/3 assets nonnegative, max deterioration <= 2pp, MDD diff <= 2pp pooled and <= 5pp any
    nonneg_frac = sum(v >= 0 for v in wealth_diffs.values()) / len(wealth_diffs) if wealth_diffs else 0.0
    min_asset_diff = min(wealth_diffs.values()) if wealth_diffs else -999.0
    max_mdd_worse = max(mdd_diffs.values()) if mdd_diffs else 999.0
    gate3_pass = (
        nonneg_frac >= (2.0 / 3.0 - 1e-9)
        and min_asset_diff >= -2.0
        and (pooled_mdd_diff is not None and pooled_mdd_diff <= 2.0)
        and max_mdd_worse <= 5.0
    )
    gate3_status = "PASS" if gate3_pass else "FAIL"

    # Gate 4: 63-session episode precision
    v2_ret63 = oos_episodes_v2["forward_exec_63d_net"].dropna() if not oos_episodes_v2.empty else pd.Series(dtype=float)
    cd_ret63 = oos_episodes_cand["forward_exec_63d_net"].dropna() if not oos_episodes_cand.empty else pd.Series(dtype=float)
    if len(v2_ret63) == 0 or len(cd_ret63) == 0:
        gate4_status = "INCONCLUSIVE"
        mean_diff_pp = pos_diff_pp = None
    else:
        mean_diff_pp = (float(cd_ret63.mean()) - float(v2_ret63.mean())) * 100.0
        pos_diff_pp = (float(cd_ret63.gt(0).mean()) - float(v2_ret63.gt(0).mean())) * 100.0
        gate4_status = "PASS" if (mean_diff_pp >= -0.5 and pos_diff_pp >= -5.0) else "FAIL"

    # Gate 5: <= 25% episode count increase & sensitivities do not reverse > 0.5pp
    freq_ok = (ep_count_cand <= 1.25 * ep_count_v2) if ep_count_v2 > 0 else False
    sens_ok = all(v is not None and v >= -0.5 for v in sensitivity_wealth_diffs_pp.values()) if sensitivity_wealth_diffs_pp else True
    gate5_status = "PASS" if (freq_ok and sens_ok) else "FAIL"

    all_statuses = [gate1_status, gate2_status, gate3_status, gate4_status, gate5_status]
    if "FAIL" in all_statuses:
        decision = "NO_GO"
    elif "INCONCLUSIVE" in all_statuses:
        decision = "INCONCLUSIVE"
    else:
        decision = "GO"

    return {
        "candidate": candidate,
        "decision": decision,
        "reasons": [f"{k}:{v}" for k, v in zip(("g1", "g2", "g3", "g4", "g5"), all_statuses) if v != "PASS"],
        "gates": {
            "gate1_evidence_provenance": {"status": gate1_status, "qualifying_assets": qualifying, "oos_years": sorted(oos_years), "episodes_v2": ep_count_v2, "episodes_cand": ep_count_cand},
            "gate2_primary_wealth_and_ci": {"status": gate2_status, "pooled_diff_pp": pooled_wealth_diff, "bootstrap": bootstrap_result},
            "gate3_cross_asset_and_mdd": {"status": gate3_status, "nonneg_frac": nonneg_frac, "min_asset_diff_pp": min_asset_diff, "pooled_mdd_diff_pp": pooled_mdd_diff, "max_mdd_worse_pp": max_mdd_worse, "asset_diffs_pp": wealth_diffs},
            "gate4_episode_precision_63d": {"status": gate4_status, "mean_diff_pp": mean_diff_pp, "pos_rate_diff_pp": pos_diff_pp},
            "gate5_frequency_gates_sensitivity": {"status": gate5_status, "ep_count_v2": ep_count_v2, "ep_count_cand": ep_count_cand, "sensitivities_pp": sensitivity_wealth_diffs_pp},
            "gate6_fixed_dca_context": {
                "v2_vs_fixed_pp": float(np.mean(list(fixed_diffs_v2.values()))) if fixed_diffs_v2 else None,
                "cand_vs_fixed_pp": float(np.mean(list(fixed_diffs_cand.values()))) if fixed_diffs_cand else None,
            },
        },
    }


def fetch_and_pin_public_data(
    universe: Sequence[tuple[str, str]],
    *,
    data_dir: Path,
    cutoff_date: date,
) -> dict[str, Any]:
    """Explicitly opt-in fetch of real public ETF HFQ, true compounded NAV_TR, valuations, and CN10Y."""
    import akshare as ak

    data_dir.mkdir(parents=True, exist_ok=True)
    prices_dir = data_dir / "prices"
    vals_dir = data_dir / "valuations"
    prices_dir.mkdir(exist_ok=True)
    vals_dir.mkdir(exist_ok=True)

    pinned: dict[str, Any] = {
        "fetched_at": datetime.now(SHANGHAI_TZ).isoformat(),
        "cutoff_date": cutoff_date.isoformat(),
        "assets": {},
        "benchmarks": {},
        "cn10y": {},
    }

    start_str = "20180101"
    end_str = cutoff_date.strftime("%Y%m%d")

    for idx, (asset, benchmark) in enumerate(universe):
        asset_meta: dict[str, Any] = {"asset": asset, "benchmark": benchmark}
        # 1. Try EastMoney HFQ ETF prices with polite pacing & retry
        hfq_df = None
        for attempt in range(3):
            try:
                if idx > 0 or attempt > 0:
                    time_mod.sleep(1.5 * (attempt + 1))
                raw = ak.fund_etf_hist_em(
                    symbol=asset,
                    period="daily",
                    start_date=start_str,
                    end_date=end_str,
                    adjust="hfq",
                )
                if raw is not None and not raw.empty:
                    norm = _normalise_price_frame(raw)
                    norm = norm[norm["date"] <= cutoff_date].reset_index(drop=True)
                    if not norm.empty:
                        hfq_df = norm
                        break
            except Exception as exc:
                asset_meta["hfq_error"] = f"{type(exc).__name__}: {exc}"

        if hfq_df is not None:
            hfq_path = prices_dir / f"{asset}_hfq.csv"
            hfq_df.to_csv(hfq_path, index=False)
            asset_meta["hfq"] = {
                "file": str(hfq_path.relative_to(data_dir)),
                "sha256": _sha256_file(hfq_path),
                "rows": len(hfq_df),
                "start": hfq_df["date"].iloc[0].isoformat(),
                "end": hfq_df["date"].iloc[-1].isoformat(),
            }

        # 2. Compounded Total-Return Unit NAV (`nav_tr` via 单位净值走势 日增长率) + Sina turnover
        try:
            time_mod.sleep(0.8)
            unit_raw = ak.fund_open_fund_info_em(symbol=asset, indicator="单位净值走势")
            if unit_raw is not None and not unit_raw.empty:
                u = unit_raw.copy()
                u["date"] = pd.to_datetime(u["净值日期"], errors="coerce").dt.date
                u["unit_nav"] = pd.to_numeric(u["单位净值"], errors="coerce")
                u["daily_ret_pct"] = pd.to_numeric(u["日增长率"], errors="coerce")
                u = u.dropna(subset=["date", "unit_nav"]).sort_values("date").drop_duplicates("date", keep="last")
                u = u[u["date"] <= cutoff_date].reset_index(drop=True)
                if not u.empty:
                    rets = u["daily_ret_pct"].fillna(0.0) / 100.0
                    rets.iloc[0] = 0.0
                    u["close"] = float(u["unit_nav"].iloc[0]) * (1.0 + rets).cumprod()
                    try:
                        sina_df = ak.fund_etf_hist_sina(symbol=get_sina_symbol(asset))
                        if sina_df is not None and not sina_df.empty and "amount" in sina_df.columns:
                            s = sina_df.copy()
                            s["date"] = pd.to_datetime(s["date"], errors="coerce").dt.date
                            s["amount"] = pd.to_numeric(s["amount"], errors="coerce")
                            u = u.merge(s[["date", "amount"]], on="date", how="left")
                    except Exception:
                        pass
                    nav_tr = _normalise_price_frame(u[["date", "close"] + (["amount"] if "amount" in u.columns else [])])
                    nav_path = prices_dir / f"{asset}_nav_tr.csv"
                    nav_tr.to_csv(nav_path, index=False)
                    asset_meta["nav_tr"] = {
                        "file": str(nav_path.relative_to(data_dir)),
                        "sha256": _sha256_file(nav_path),
                        "rows": len(nav_tr),
                        "start": nav_tr["date"].iloc[0].isoformat(),
                        "end": nav_tr["date"].iloc[-1].isoformat(),
                    }
        except Exception as exc:
            asset_meta["nav_tr_error"] = f"{type(exc).__name__}: {exc}"

        pinned["assets"][asset] = asset_meta

    # 3. Benchmark valuations (CSI recent + Danjuan 5Y PE/PB where available)
    seen_bm: set[str] = set()
    for _, bm in universe:
        if bm in seen_bm:
            continue
        seen_bm.add(bm)
        bm_meta: dict[str, Any] = {"benchmark": bm}
        rows_combined: dict[date, dict[str, Any]] = {}

        if bm in DANJUAN_CODES:
            try:
                dj_rows = fetch_danjuan_research_history(DANJUAN_CODES[bm])
                for r in dj_rows:
                    vd = r["valuation_date"]
                    if vd <= cutoff_date:
                        rows_combined[vd] = {
                            "valuation_date": vd.isoformat(),
                            "pe2": r.get("pe2"),
                            "pb": r.get("pb"),
                            "dividend_yield1": r.get("dividend_yield1"),
                            "dividend_yield2": r.get("dividend_yield2"),
                            "source": "danjuan",
                        }
                bm_meta["danjuan_rows"] = len(dj_rows)
            except Exception as exc:
                bm_meta["danjuan_error"] = f"{type(exc).__name__}: {exc}"

        if bm != "SPCLLHCP":
            try:
                csi = ak.stock_zh_index_value_csindex(symbol=bm)
                if csi is not None and not csi.empty:
                    csi_count = 0
                    for _, r in csi.iterrows():
                        vd = _as_date(r.get("日期"))
                        if vd is None or vd > cutoff_date:
                            continue
                        csi_count += 1
                        rows_combined[vd] = {
                            "valuation_date": vd.isoformat(),
                            "pe2": _number(r.get("市盈率2")),
                            "pb": rows_combined.get(vd, {}).get("pb"),
                            "dividend_yield1": _number(r.get("股息率1")),
                            "dividend_yield2": _number(r.get("股息率2")),
                            "source": "csindex",
                        }
                    bm_meta["csindex_rows"] = csi_count
            except Exception as exc:
                bm_meta["csindex_error"] = f"{type(exc).__name__}: {exc}"

        if rows_combined:
            val_df = pd.DataFrame([rows_combined[d] for d in sorted(rows_combined)])
            val_path = vals_dir / f"{bm}.csv"
            val_df.to_csv(val_path, index=False)
            bm_meta["file"] = str(val_path.relative_to(data_dir))
            bm_meta["sha256"] = _sha256_file(val_path)
            bm_meta["rows"] = len(val_df)
            bm_meta["dy_rows"] = int(val_df["dividend_yield2"].notna().sum())
            bm_meta["start"] = val_df["valuation_date"].iloc[0]
            bm_meta["end"] = val_df["valuation_date"].iloc[-1]
        pinned["benchmarks"][bm] = bm_meta

    # 4. China 10Y yield
    try:
        bond_rows = fetch_cn10y_history_range(date(2018, 1, 1), cutoff_date)
        if bond_rows:
            bdf = pd.DataFrame(bond_rows)
            bdf["yield_date"] = bdf["yield_date"].map(lambda x: x.isoformat() if isinstance(x, date) else str(x)[:10])
            b_path = data_dir / "cn10y.csv"
            bdf.to_csv(b_path, index=False)
            pinned["cn10y"] = {
                "file": "cn10y.csv",
                "sha256": _sha256_file(b_path),
                "rows": len(bdf),
                "start": bdf["yield_date"].iloc[0],
                "end": bdf["yield_date"].iloc[-1],
            }
    except Exception as exc:
        pinned["cn10y_error"] = f"{type(exc).__name__}: {exc}"

    manifest_path = data_dir / "data_manifest.json"
    manifest_path.write_text(json.dumps(pinned, indent=2, ensure_ascii=False), encoding="utf-8")
    return pinned


def run_research_pipeline(
    *,
    universe: Sequence[tuple[str, str]],
    prices_by_asset: Mapping[str, pd.DataFrame],
    valuations_by_benchmark: Mapping[str, list[dict[str, Any]]],
    bonds: list[dict[str, Any]],
    output_dir: Path,
    price_basis: str = "hfq",
    candidates: Sequence[str] = ("V2_CONTROL", "DD05", "DD10", "DD15", "DD25"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    availability_lag: int = 1,
    dca_freq: int = 21,
    fee_bps: float = 10.0,
    cash_yield: float = 0.0,
    initial_reserve_mult: float = 0.0,
    bootstrap_reps: int = 2000,
    block_size: int = 63,
    seed: int = 42,
    source_manifest: Optional[Mapping[str, Any]] = None,
    tests_passed: bool = True,
) -> dict[str, Any]:
    """Execute full Phase 2 replay, ablation, equal-budget DCA, gates, and write all 9 artifacts."""
    output_dir.mkdir(parents=True, exist_ok=True)

    data_audit_rows: list[dict[str, Any]] = []
    replayed_by_asset: dict[str, pd.DataFrame] = {}
    exploratory_by_asset: dict[str, pd.DataFrame] = {}
    methodology_blocked: list[str] = []

    for asset, benchmark in universe:
        p_df = prices_by_asset.get(asset, pd.DataFrame())
        vals = valuations_by_benchmark.get(benchmark, [])
        if benchmark in METHODOLOGY_REVISION_NOTES:
            methodology_blocked.append(asset)

        p_norm = _normalise_price_frame(p_df) if not p_df.empty else pd.DataFrame()
        v_norm = _normalise_valuations(vals)
        dy_count = sum(1 for r in v_norm if r.get("dividend_yield2") is not None)

        df_full = replay_candidates(
            p_df,
            vals,
            bonds,
            asset_code=asset,
            benchmark_code=benchmark,
            candidates=candidates,
            start=start,
            end=end,
            price_basis=price_basis,
            availability_lag=availability_lag,
            require_valuation=True,
        )
        if not df_full.empty:
            replayed_by_asset[asset] = df_full

        # Also run technical-only exploratory replay (no valuation gating) across full ETF history
        df_exp = replay_candidates(
            p_df,
            [],
            [],
            asset_code=asset,
            benchmark_code=benchmark,
            candidates=candidates,
            start=start,
            end=end,
            price_basis=price_basis,
            availability_lag=0,
            require_valuation=False,
        )
        if not df_exp.empty:
            exploratory_by_asset[asset] = df_exp

        mature_full_n = int((df_exp["drawdown_status"] == "MATURE_FULL").sum()) if not df_exp.empty else 0
        mature_part_n = int((df_exp["drawdown_status"] == "MATURE_PARTIAL").sum()) if not df_exp.empty else 0
        invalid_n = int((df_exp["drawdown_status"] == "INVALID_DATA").sum()) if not df_exp.empty else 0
        pct_obs_n = int((df_full["scoring_mode"] == "PERCENTILE").sum()) if not df_full.empty else 0

        data_audit_rows.append({
            "asset": asset,
            "benchmark": benchmark,
            "price_basis": price_basis,
            "price_sessions": len(p_norm),
            "price_start": p_norm["date"].iloc[0].isoformat() if not p_norm.empty else None,
            "price_end": p_norm["date"].iloc[-1].isoformat() if not p_norm.empty else None,
            "known_suspensions": ";".join(d.isoformat() for d in KNOWN_SUSPENSIONS.get(asset, ())),
            "dd_mature_full_sessions": mature_full_n,
            "dd_mature_partial_sessions": mature_part_n,
            "dd_invalid_sessions": invalid_n,
            "valuation_total_rows": len(v_norm),
            "valuation_dy_rows": dy_count,
            "full_v2_replay_rows": len(df_full),
            "full_v2_percentile_rows": pct_obs_n,
            "revision_regime_note": METHODOLOGY_REVISION_NOTES.get(benchmark, "standard"),
        })

    # Global chronological split across eligible full-V2 rows (fallback to exploratory dates if empty)
    all_v2_dates = sorted({d for df in replayed_by_asset.values() for d in df["date"].tolist()})
    splits = compute_chronological_splits(all_v2_dates, embargo_sessions=63)
    for asset in list(replayed_by_asset):
        replayed_by_asset[asset] = assign_split_and_purge(replayed_by_asset[asset], splits, embargo_sessions=63)

    # Filter OOS (test split) paired observations where both V2 and primary DD10 are mature/eligible
    oos_paired: dict[str, pd.DataFrame] = {}
    oos_dca_v2: dict[str, dict[str, Any]] = {}
    oos_dca_cand: dict[str, dict[str, Any]] = {}
    oos_dca_fixed: dict[str, dict[str, Any]] = {}
    oos_ep_v2_parts: list[pd.DataFrame] = []
    oos_ep_cand_parts: list[pd.DataFrame] = []
    ledger_parts: list[pd.DataFrame] = []
    metrics_rows: list[dict[str, Any]] = []

    for asset, df in replayed_by_asset.items():
        oos = df[df.get("split") == "test"].copy() if "split" in df.columns else pd.DataFrame()
        if not oos.empty:
            paired_oos = oos[oos["drawdown_status"].isin({"MATURE_FULL", "MATURE_PARTIAL"}) & (oos["scoring_mode"] == "PERCENTILE")]
            if not paired_oos.empty:
                oos_paired[asset] = paired_oos
            for pol, target_dict in (
                ("FIXED", oos_dca_fixed),
                ("V2_CONTROL", oos_dca_v2),
                (PRIMARY_CANDIDATE, oos_dca_cand),
            ):
                summary, ledger = simulate_equal_budget_dca(
                    oos,
                    policy=pol,
                    freq_days=dca_freq,
                    fee_bps=fee_bps,
                    annual_cash_yield=cash_yield,
                    initial_reserve_mult=initial_reserve_mult,
                )
                if summary:
                    target_dict[asset] = summary
                if not ledger.empty:
                    ledger["asset"] = asset
                    ledger["scope"] = "oos_full_v2"
                    ledger_parts.append(ledger)
            ep_v2 = extract_actionable_episodes(oos, model_col_prefix="V2_CONTROL", fee_bps=fee_bps)
            ep_cd = extract_actionable_episodes(oos, model_col_prefix=PRIMARY_CANDIDATE, fee_bps=fee_bps)
            if not ep_v2.empty:
                oos_ep_v2_parts.append(ep_v2)
            if not ep_cd.empty:
                oos_ep_cand_parts.append(ep_cd)

    oos_ep_v2 = pd.concat(oos_ep_v2_parts, ignore_index=True) if oos_ep_v2_parts else pd.DataFrame()
    oos_ep_cand = pd.concat(oos_ep_cand_parts, ignore_index=True) if oos_ep_cand_parts else pd.DataFrame()

    bootstrap_res = paired_block_bootstrap_dca(
        oos_paired,
        candidate=PRIMARY_CANDIDATE,
        block_size=block_size,
        reps=bootstrap_reps,
        seed=seed,
        freq_days=dca_freq,
        fee_bps=fee_bps,
        annual_cash_yield=cash_yield,
        initial_reserve_mult=initial_reserve_mult,
    )

    # Sensitivities (weekly freq=5, 20bp fees, reserve=3B) on OOS full-V2
    sens_diffs: dict[str, Optional[float]] = {}
    if oos_paired:
        for s_name, kw in (
            ("weekly_5d", {"freq_days": 5, "fee_bps": fee_bps}),
            ("fee_20bps", {"freq_days": dca_freq, "fee_bps": 20.0}),
            ("reserve_3B", {"freq_days": dca_freq, "fee_bps": fee_bps, "initial_reserve_mult": 3.0}),
        ):
            s_diffs = []
            for asset, df in oos_paired.items():
                v2s, _ = simulate_equal_budget_dca(df, policy="V2_CONTROL", **kw)
                cds, _ = simulate_equal_budget_dca(df, policy=PRIMARY_CANDIDATE, **kw)
                if v2s and cds and v2s["total_contributed"] > 0:
                    s_diffs.append((cds["final_wealth"] - v2s["final_wealth"]) / v2s["total_contributed"] * 100.0)
            sens_diffs[s_name] = float(np.mean(s_diffs)) if s_diffs else None

    gate_results = evaluate_promotion_gates(
        candidate=PRIMARY_CANDIDATE,
        oos_paired_dfs=oos_paired,
        oos_dca_v2=oos_dca_v2,
        oos_dca_cand=oos_dca_cand,
        oos_dca_fixed=oos_dca_fixed,
        oos_episodes_v2=oos_ep_v2,
        oos_episodes_cand=oos_ep_cand,
        bootstrap_result=bootstrap_res,
        sensitivity_wealth_diffs_pp=sens_diffs,
        methodology_blocked_assets=methodology_blocked,
        tests_passed=tests_passed,
    )

    # Exploratory multi-year ETF drawdown diagnostics & technical ablation (clearly non-gating!)
    exploratory_summary: list[dict[str, Any]] = []
    for asset, df_exp in exploratory_by_asset.items():
        mature = df_exp[df_exp["drawdown_status"].isin({"MATURE_FULL", "MATURE_PARTIAL"})].copy()
        if mature.empty:
            continue
        sp_ma = _spearman_pair(mature["drawdown_percentile_252"], -mature["ma200_deviation"])
        sp_rsi = _spearman_pair(mature["drawdown_percentile_252"], -mature["rsi14"])
        sp_crd = _spearman_pair(mature["drawdown_percentile_252"], -mature["crowding_ratio"])
        cd_pos_dd = mature["DD10_dd_score"].fillna(0.0) > 0
        trivial_1pct = int((cd_pos_dd & (mature["current_drawdown_252"] > 1e-10) & (mature["current_drawdown_252"] < 0.01)).sum())
        trivial_2pct = int((cd_pos_dd & (mature["current_drawdown_252"] > 1e-10) & (mature["current_drawdown_252"] < 0.02)).sum())
        ic_v2_tech_63 = _spearman_pair(mature["ma200_score"] + mature["rsi14_score"] + mature["crowding_score"], mature["forward_exec_63d"])
        ic_dd10_tech_63 = _spearman_pair(mature["DD10_score"], mature["forward_exec_63d"])
        ic_dd_pct_63 = _spearman_pair(mature["drawdown_percentile_252"], mature["forward_exec_63d"])

        # Exploratory technical-only DCA on mature segment (scaled up to 100-pt technical threshold >= 35 for level classification)
        # Note: without valuation (45 pts), technical-only score max is 55, so we compare raw technical-score bucketed DCA via synthetic constant valuation_score=30 (for exploratory tech-ablation only!).
        synth_val_df = mature.copy()
        synth_val_df["valuation_score"] = 30.0
        synth_val_df["scoring_mode"] = "PERCENTILE"
        synth_val_df["data_quality"] = "OK"
        synth_val_df["V2_CONTROL_score"] = (30.0 + synth_val_df["ma200_score"] + synth_val_df["rsi14_score"] + synth_val_df["crowding_score"]).clip(0, 100)
        synth_val_df["V2_CONTROL_level"] = synth_val_df["V2_CONTROL_score"].map(
            lambda s: classify_opportunity_level(s, valuation_available=True, valuation_score=30.0, stale_valuation=False, scoring_mode="PERCENTILE")
        )
        synth_val_df["V2_CONTROL_risk"] = None
        synth_val_df["DD10_score"] = (30.0 + synth_val_df["DD10_ma_score"] + synth_val_df["DD10_dd_score"] + synth_val_df["rsi14_score"] + synth_val_df["crowding_score"]).clip(0, 100)
        synth_val_df["DD10_level"] = synth_val_df["DD10_score"].map(
            lambda s: classify_opportunity_level(s, valuation_available=True, valuation_score=30.0, stale_valuation=False, scoring_mode="PERCENTILE")
        )
        synth_val_df["DD10_risk"] = None

        fx_s, _ = simulate_equal_budget_dca(synth_val_df, policy="FIXED", freq_days=dca_freq, fee_bps=fee_bps)
        v2_s, _ = simulate_equal_budget_dca(synth_val_df, policy="V2_CONTROL", freq_days=dca_freq, fee_bps=fee_bps)
        dd_s, _ = simulate_equal_budget_dca(synth_val_df, policy="DD10", freq_days=dca_freq, fee_bps=fee_bps)
        diff_pp = (
            (dd_s["final_wealth"] - v2_s["final_wealth"]) / v2_s["total_contributed"] * 100.0
            if (dd_s and v2_s and v2_s["total_contributed"] > 0)
            else None
        )
        v2_vs_fx_pp = (
            (v2_s["final_wealth"] - fx_s["final_wealth"]) / fx_s["total_contributed"] * 100.0
            if (v2_s and fx_s and fx_s["total_contributed"] > 0)
            else None
        )
        dd_vs_fx_pp = (
            (dd_s["final_wealth"] - fx_s["final_wealth"]) / fx_s["total_contributed"] * 100.0
            if (dd_s and fx_s and fx_s["total_contributed"] > 0)
            else None
        )

        # Conditional 63d forward return by DD10 bucket
        bucket_stats: dict[str, Any] = {}
        for pts in (0.0, 2.0, 4.0, 6.0, 8.0, 10.0):
            sub_b = mature[mature["DD10_dd_score"] == pts]["forward_exec_63d"].dropna()
            bucket_stats[f"dd_pts_{int(pts)}_n"] = int(len(sub_b))
            bucket_stats[f"dd_pts_{int(pts)}_mean_pct"] = float(sub_b.mean() * 100.0) if len(sub_b) else None

        exp_row = {
            "asset": asset,
            "mature_sessions": int(len(mature)),
            "spearman_q_vs_inv_ma200": sp_ma,
            "spearman_q_vs_inv_rsi14": sp_rsi,
            "spearman_q_vs_inv_crowding": sp_crd,
            "dd_pts_gt0_sessions": int(cd_pos_dd.sum()),
            "trivial_dip_lt1pct_sessions": trivial_1pct,
            "trivial_dip_lt2pct_sessions": trivial_2pct,
            "ic_63d_v2_tech": ic_v2_tech_63,
            "ic_63d_dd10_tech": ic_dd10_tech_63,
            "ic_63d_dd_percentile": ic_dd_pct_63,
            "exp_tech_dca_dd10_vs_v2_pp": diff_pp,
            "exp_tech_dca_v2_vs_fixed_pp": v2_vs_fx_pp,
            "exp_tech_dca_dd10_vs_fixed_pp": dd_vs_fx_pp,
            **bucket_stats,
        }
        exploratory_summary.append(exp_row)
        metrics_rows.append({"scope": "exploratory_non_gating_tech", **exp_row})

    for a, dca_m in oos_dca_v2.items():
        metrics_rows.append({"scope": "oos_full_v2_dca", "asset": a, **dca_m})
    for a, dca_m in oos_dca_cand.items():
        metrics_rows.append({"scope": "oos_full_v2_dca", "asset": a, **dca_m})

    # Write all 9 required artifacts
    pd.DataFrame(data_audit_rows).to_csv(output_dir / "data_audit.csv", index=False)

    daily_all = pd.concat(replayed_by_asset.values(), ignore_index=True) if replayed_by_asset else pd.DataFrame()
    if daily_all.empty and exploratory_by_asset:
        # Include exploratory daily rows labeled clearly when full-V2 rows are too sparse or empty
        daily_all = pd.concat(exploratory_by_asset.values(), ignore_index=True)
    daily_all.to_csv(output_dir / "daily_scores.csv", index=False)

    (output_dir / "split_manifest.json").write_text(
        json.dumps({"splits": splits, "bootstrap": bootstrap_res}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    all_episodes = pd.concat([oos_ep_v2, oos_ep_cand], ignore_index=True) if (not oos_ep_v2.empty or not oos_ep_cand.empty) else pd.DataFrame(columns=["asset", "model", "date", "exec_date_next", "split", "score", "level", "forward_exec_63d_net", "excess_63d"])
    all_episodes.to_csv(output_dir / "episodes.csv", index=False)

    all_ledgers = pd.concat(ledger_parts, ignore_index=True) if ledger_parts else pd.DataFrame(columns=["policy", "date", "price", "external_inflow", "fill_gross", "fill_net", "fill_fee", "fill_shares", "cash", "shares", "equity", "unit_nav", "action"])
    all_ledgers.to_csv(output_dir / "dca_ledger.csv", index=False)

    pd.DataFrame(metrics_rows).to_csv(output_dir / "metrics.csv", index=False)
    (output_dir / "gate_results.json").write_text(json.dumps(gate_results, indent=2, ensure_ascii=False), encoding="utf-8")

    manifest = {
        "base_commit_sha": _git_head_sha(),
        "drawdown_feature_version": DRAWDOWN_FEATURE_VERSION,
        "price_basis": price_basis,
        "availability_lag_sessions": availability_lag,
        "dca_freq_sessions": dca_freq,
        "fee_bps": fee_bps,
        "cash_yield": cash_yield,
        "initial_reserve_mult": initial_reserve_mult,
        "bootstrap_reps": bootstrap_reps,
        "block_size": block_size,
        "seed": seed,
        "candidates": list(candidates),
        "primary_candidate": PRIMARY_CANDIDATE,
        "source_manifest": source_manifest or {},
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    report_md = _render_markdown_report(
        manifest=manifest,
        data_audit=data_audit_rows,
        splits=splits,
        gate_results=gate_results,
        exploratory_summary=exploratory_summary,
    )
    (output_dir / "report.md").write_text(report_md, encoding="utf-8")
    return {"gate_results": gate_results, "exploratory": exploratory_summary, "data_audit": data_audit_rows}


def _render_markdown_report(
    *,
    manifest: Mapping[str, Any],
    data_audit: list[dict[str, Any]],
    splits: Mapping[str, Any],
    gate_results: Mapping[str, Any],
    exploratory_summary: list[dict[str, Any]],
) -> str:
    lines = [
        "# Drawdown-Aware Opportunity Score — Phase 2 Empirical Audit Report",
        "",
        f"- **Decision**: **{gate_results['decision']}**",
        f"- **Reasons**: {', '.join(gate_results.get('reasons') or ['none'])}",
        f"- **Base Commit**: `{manifest['base_commit_sha']}`",
        f"- **Price Basis**: `{manifest['price_basis']}` | **Availability Lag**: `{manifest['availability_lag_sessions']}` sessions | **DCA Freq**: `{manifest['dca_freq_sessions']}` sessions | **Fee**: `{manifest['fee_bps']}` bps",
        "",
        "## 1. Data Audit & Point-in-Time Provenance",
        "",
        "| Asset | Benchmark | Sessions | Range | Suspensions | DD Mature Full | Val Rows | DY Rows | Full-V2 Pct Rows | Regime Note |",
        "|---|---|---:|---|---|---:|---:|---:|---:|---|",
    ]
    for r in data_audit:
        lines.append(
            f"| {r['asset']} | {r['benchmark']} | {r['price_sessions']} | {r['price_start']}..{r['price_end']} | "
            f"{r['known_suspensions'] or '-'} | {r['dd_mature_full_sessions']} | {r['valuation_total_rows']} | "
            f"{r['valuation_dy_rows']} | {r['full_v2_percentile_rows']} | {r['revision_regime_note']} |"
        )
    lines.extend([
        "",
        "### Methodological Pitfalls Verified",
        "- EastMoney `累计净值走势` is additive (not dividend-reinvested), distorting returns downward on ex-dividend distributions (verified on `510880` 2026-01-21); diagnostic NAV studies must use compounded `nav_tr` from `单位净值走势` (`日增长率`) rather than additive cumulative NAV.",
        "- `512890` had a verified 1-day trading halt on `2021-10-22` (2-for-1 share split); accounted for explicitly via `known_suspensions`.",
        "- Production remains on **V2** (`OPPORTUNITY_ACTIVE_MODEL=v2`).",
        "",
        "## 2. Official Full-V2 Promotion Gate Results",
        "",
        "```json",
        json.dumps(gate_results, indent=2, ensure_ascii=False),
        "```",
        "",
    ])
    if exploratory_summary:
        lines.extend([
            "## 3. Exploratory Multi-Year Technical & Drawdown Audit (NON-GATING)",
            "",
            "> **Note**: Where multi-year point-in-time historical dividend yield is unavailable from free public APIs, full-V2 gate evaluation remains `INCONCLUSIVE`. The table below measures real 2020–2026 ETF price behavior (collinearity with MA200/RSI14/crowding, trivial-dip quantile artifacts, and technical-only ablation with synthetic constant valuation=30) purely as diagnostic evidence.",
            "",
            "| Asset | Mature N | Spearman(q,-MA200) | Spearman(q,-RSI14) | DD>0 Days | Trivial Dip <1% | Trivial Dip <2% | Tech IC63 V2 | Tech IC63 DD10 | Exp Tech DCA DD10-V2 (pp) | Exp Tech V2-Fixed (pp) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for e in exploratory_summary:
            def fmt(v, d=3):
                return "N/A" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{d}f}"
            lines.append(
                f"| {e['asset']} | {e['mature_sessions']} | {fmt(e['spearman_q_vs_inv_ma200'])} | "
                f"{fmt(e['spearman_q_vs_inv_rsi14'])} | {e['dd_pts_gt0_sessions']} | "
                f"{e['trivial_dip_lt1pct_sessions']} | {e['trivial_dip_lt2pct_sessions']} | "
                f"{fmt(e['ic_63d_v2_tech'])} | {fmt(e['ic_63d_dd10_tech'])} | "
                f"{fmt(e['exp_tech_dca_dd10_vs_v2_pp'], 2)} | {fmt(e['exp_tech_dca_v2_vs_fixed_pp'], 2)} |"
            )
        lines.append("")
    return "\n".join(lines)


def _load_pinned_dataset(
    universe: Sequence[tuple[str, str]],
    data_dir: Path,
    price_basis: str,
    price_source: str,
    db_path: Optional[str],
    valuation_csv_dir: Optional[Path],
) -> tuple[dict[str, pd.DataFrame], dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[str, Any]]:
    manifest_file = data_dir / "data_manifest.json"
    src_manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else {}

    prices_by_asset: dict[str, pd.DataFrame] = {}
    vals_by_bm: dict[str, list[dict[str, Any]]] = {}
    bonds: list[dict[str, Any]] = []

    # Never mix ETF and NAV price bases inside one comparative run.
    use_basis = price_basis
    if price_source == "nav":
        use_basis = "nav_tr"
    elif price_source == "auto":
        all_have_etf = all((data_dir / "prices" / f"{asset}_{price_basis}.csv").is_file() for asset, _ in universe)
        if not all_have_etf:
            all_have_nav = all((data_dir / "prices" / f"{asset}_nav_tr.csv").is_file() for asset, _ in universe)
            if all_have_nav:
                use_basis = "nav_tr"

    for asset, bm in universe:
        p_path = data_dir / "prices" / f"{asset}_{use_basis}.csv"
        if p_path.is_file():
            df = pd.read_csv(p_path)
            df.attrs["price_basis"] = use_basis
            prices_by_asset[asset] = df

        if bm not in vals_by_bm:
            bm_rows: list[dict[str, Any]] = []
            if valuation_csv_dir:
                csv_p = valuation_csv_dir / f"{bm}.csv"
                if csv_p.is_file():
                    bm_rows.extend(pd.read_csv(csv_p).to_dict("records"))
            pinned_val = data_dir / "valuations" / f"{bm}.csv"
            if pinned_val.is_file():
                bm_rows.extend(pd.read_csv(pinned_val).to_dict("records"))
            if db_path and Path(db_path).expanduser().is_file():
                local_vals, local_bonds = load_local_history(db_path, bm)
                bm_rows.extend([dict(r) for r in local_vals])
                if not bonds and local_bonds:
                    bonds = [dict(r) for r in local_bonds]
            vals_by_bm[bm] = bm_rows

    if not bonds:
        bond_csv = data_dir / "cn10y.csv"
        if bond_csv.is_file():
            bonds = pd.read_csv(bond_csv).to_dict("records")

    return prices_by_asset, vals_by_bm, bonds, src_manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Comparative empirical validation for drawdown-aware Opportunity Score")
    parser.add_argument("--universe", default="default")
    parser.add_argument("--start", type=_as_date)
    parser.add_argument("--end", type=_as_date)
    parser.add_argument("--cutoff-date", type=_as_date, default=date(2026, 12, 7))
    parser.add_argument("--db", default=None)
    parser.add_argument("--valuation-csv-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=Path("research/data/20261207_public"))
    parser.add_argument("--fetch-data", action="store_true")
    parser.add_argument("--price-adjust", choices=("hfq", "qfq"), default="hfq")
    parser.add_argument("--price-source", choices=("auto", "etf", "nav"), default="auto")
    parser.add_argument("--candidates", default="V2_CONTROL,DD05,DD10,DD15,DD25")
    parser.add_argument("--availability-lag", type=int, default=1)
    parser.add_argument("--dca-freq", type=int, default=21)
    parser.add_argument("--fee-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.0)
    parser.add_argument("--initial-reserve-mult", type=float, default=0.0)
    parser.add_argument("--bootstrap-reps", type=int, default=2000)
    parser.add_argument("--block-size", type=int, default=63)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-dir", type=Path, default=Path("research/results/latest"))
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    universe = parse_universe(args.universe)
    cands = [c.strip() for c in args.candidates.split(",") if c.strip()]
    if args.fetch_data:
        fetch_and_pin_public_data(universe, data_dir=args.data_dir, cutoff_date=args.cutoff_date)

    prices_by_asset, vals_by_bm, bonds, src_manifest = _load_pinned_dataset(
        universe,
        args.data_dir,
        args.price_adjust,
        args.price_source,
        args.db,
        args.valuation_csv_dir,
    )
    # Determine actual price basis label consistently
    actual_bases = {df.attrs.get("price_basis") for df in prices_by_asset.values() if not df.empty}
    basis_label = next(iter(actual_bases)) if len(actual_bases) == 1 else (args.price_adjust if args.price_source != "nav" else "nav_tr")

    res = run_research_pipeline(
        universe=universe,
        prices_by_asset=prices_by_asset,
        valuations_by_benchmark=vals_by_bm,
        bonds=bonds,
        output_dir=args.output_dir,
        price_basis=basis_label or args.price_adjust,
        candidates=cands,
        start=args.start,
        end=args.end or args.cutoff_date,
        availability_lag=args.availability_lag,
        dca_freq=args.dca_freq,
        fee_bps=args.fee_bps,
        cash_yield=args.cash_yield,
        initial_reserve_mult=args.initial_reserve_mult,
        bootstrap_reps=args.bootstrap_reps,
        block_size=args.block_size,
        seed=args.seed,
        source_manifest=src_manifest,
    )
    print(f"Decision: {res['gate_results']['decision']} | Artifacts written to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
