"""Pure deterministic drawdown diagnostics, percentile, and shadow scoring."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional, Sequence

import pandas as pd

from .market import (
    CHINA_CALENDAR,
    LOCAL_CALENDAR_COVERAGE_END,
    LOCAL_CALENDAR_COVERAGE_START,
    _trade_day_cache,
)
from .metrics import (
    _clamp_score,
    _finite_float,
    classify_opportunity_level,
    score_ma200,
    total_score,
)
from .scoring_config import (
    DEFAULT_MIN_VALUATION_SCORE,
    DRAWDOWN_CANDIDATE_MODELS,
    DRAWDOWN_FEATURE_VERSION,
    DRAWDOWN_MDD_3Y_WINDOW,
    DRAWDOWN_MDD_5Y_WINDOW,
    DRAWDOWN_PERCENTILE_BUCKETS,
    DRAWDOWN_REF_MIN_OBS,
    DRAWDOWN_REF_MIN_SPAN_YEARS,
    DRAWDOWN_REF_TARGET_OBS,
    DRAWDOWN_SHADOW_MODEL_ID,
    DRAWDOWN_TIE_TOLERANCE,
    DRAWDOWN_ZERO_TOLERANCE,
)

_FLOAT_NOISE_TOL = 1e-12


@dataclass(frozen=True)
class MaxDrawdownResult:
    """Historical maximum drawdown over a completed-session window."""

    value: Optional[float]
    peak_date: Optional[date] = None
    trough_date: Optional[date] = None
    obs_count: int = 0
    reason: Optional[str] = None


@dataclass(frozen=True)
class DrawdownFeatures:
    """Point-in-time drawdown diagnostics and within-asset percentile features."""

    current_drawdown_60: Optional[float] = None
    current_drawdown_120: Optional[float] = None
    current_drawdown_252: Optional[float] = None
    max_drawdown_3y: Optional[float] = None
    max_drawdown_3y_peak_date: Optional[date] = None
    max_drawdown_3y_trough_date: Optional[date] = None
    max_drawdown_5y: Optional[float] = None
    drawdown_percentile_252: Optional[float] = None
    drawdown_ref_count: int = 0
    drawdown_ref_start: Optional[date] = None
    drawdown_ref_end: Optional[date] = None
    drawdown_asof_date: Optional[date] = None
    drawdown_mdd_asof_date: Optional[date] = None
    drawdown_price_basis: Optional[str] = None
    drawdown_status: str = "UNAVAILABLE"
    drawdown_reason: Optional[str] = None
    drawdown_feature_version: str = DRAWDOWN_FEATURE_VERSION


@dataclass(frozen=True)
class ShadowScoreResult:
    """Candidate drawdown-aware score and gated level."""

    model_id: str
    ma200_score: Optional[float] = None
    drawdown_score: Optional[float] = None
    total_score: Optional[float] = None
    level: Optional[str] = None
    reason: Optional[str] = None


def _coerce_date(value) -> Optional[date]:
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


def _expected_xshg_sessions(start_d: date, end_d: date) -> tuple[Optional[list[date]], Optional[str]]:
    """Return expected XSHG sessions in [start_d, end_d] offline, or a reason if uncovered."""
    if start_d > end_d:
        return [], None
    days: list[date] = []

    raw_cached = _trade_day_cache.get("days")
    cached_first = _trade_day_cache.get("first")
    cached_last = _trade_day_cache.get("last")
    cached_days = (
        sorted(raw_cached)
        if isinstance(raw_cached, set) and cached_first is not None and cached_last is not None
        else None
    )

    if start_d < LOCAL_CALENDAR_COVERAGE_START:
        before_end = min(end_d, LOCAL_CALENDAR_COVERAGE_START - timedelta(days=1))
        if cached_days is not None and cached_first <= start_d and before_end <= cached_last:
            lo = bisect_left(cached_days, start_d)
            hi = bisect_right(cached_days, before_end)
            days.extend(cached_days[lo:hi])
        else:
            cursor = start_d
            while cursor <= before_end:
                if cursor.weekday() < 5:
                    return None, "calendar-uncovered"
                cursor += timedelta(days=1)

    cov_start = max(start_d, LOCAL_CALENDAR_COVERAGE_START)
    cov_end = min(end_d, LOCAL_CALENDAR_COVERAGE_END)
    if cov_start <= cov_end:
        days.extend(ts.date() for ts in CHINA_CALENDAR.valid_days(start_date=cov_start, end_date=cov_end))

    if end_d > LOCAL_CALENDAR_COVERAGE_END:
        after_start = max(start_d, LOCAL_CALENDAR_COVERAGE_END + timedelta(days=1))
        if cached_days is not None and cached_first <= after_start and end_d <= cached_last:
            lo = bisect_left(cached_days, after_start)
            hi = bisect_right(cached_days, end_d)
            days.extend(cached_days[lo:hi])
        else:
            cursor = after_start
            while cursor <= end_d:
                if cursor.weekday() < 5:
                    return None, "calendar-uncovered"
                cursor += timedelta(days=1)

    return days, None


def _has_gap_in_range(
    missing_dates_sorted: Sequence[date],
    start_d: date,
    end_d: date,
) -> bool:
    if not missing_dates_sorted or start_d > end_d:
        return False
    pos = bisect_left(missing_dates_sorted, start_d)
    return pos < len(missing_dates_sorted) and missing_dates_sorted[pos] <= end_d


def validate_price_series(
    dates: Iterable,
    closes: Iterable,
    *,
    asof_date: Optional[date] = None,
    check_calendar_gaps: bool = True,
    known_suspensions: Optional[Iterable[date]] = None,
) -> tuple[Optional[pd.Series], Optional[str], tuple[date, ...]]:
    """Validate strict ordering, uniqueness, positivity, and XSHG session continuity.

    Never forward-fills, interpolates, or drops duplicate/invalid bars silently.
    """
    date_list = list(dates) if dates is not None else []
    close_list = list(closes) if closes is not None else []
    if not date_list or len(date_list) != len(close_list):
        return None, "empty-or-length-mismatch", ()

    parsed_dates: list[date] = []
    parsed_closes: list[float] = []
    seen: set[date] = set()
    prev_d: Optional[date] = None

    for raw_d, raw_c in zip(date_list, close_list):
        d = _coerce_date(raw_d)
        if d is None:
            return None, "invalid-date", ()
        if d in seen:
            return None, "duplicate-dates", ()
        if prev_d is not None and d < prev_d:
            return None, "unsorted-dates", ()
        if asof_date is not None and d > asof_date:
            return None, "future-date", ()
        val = _finite_float(raw_c)
        if val is None or val <= 0:
            return None, "invalid-price", ()
        seen.add(d)
        prev_d = d
        parsed_dates.append(d)
        parsed_closes.append(val)

    missing_gaps: tuple[date, ...] = ()
    if check_calendar_gaps and len(parsed_dates) >= 2:
        expected, cal_err = _expected_xshg_sessions(parsed_dates[0], parsed_dates[-1])
        if cal_err is not None or expected is None:
            return None, cal_err or "calendar-uncovered", ()
        suspensions = {_coerce_date(d) for d in (known_suspensions or ())}
        missing_gaps = tuple(
            d for d in expected if d not in seen and d not in suspensions
        )

    series = pd.Series(parsed_closes, index=parsed_dates, dtype=float)
    return series, None, missing_gaps


def rolling_current_drawdown(closes: pd.Series, window: int = 252) -> pd.Series:
    """Compute causal rolling current drawdown ``1 - P_t / max(P[t-N+1:t+1])``."""
    if window <= 0:
        raise ValueError("window must be positive")
    if closes is None or closes.empty:
        return pd.Series(dtype=float)
    values = pd.to_numeric(closes, errors="coerce").astype(float)
    rolling_peak = values.rolling(window=window, min_periods=window).max()
    dd = 1.0 - values / rolling_peak
    # Clamp tiny floating-point overshoot at exact highs to 0.0 without masking invalid NaNs.
    dd = dd.where(~(dd.notna() & (dd > -_FLOAT_NOISE_TOL) & (dd < 0.0)), 0.0)
    return dd


def calculate_max_drawdown(closes: pd.Series, window: int = DRAWDOWN_MDD_3Y_WINDOW) -> MaxDrawdownResult:
    """Compute chronological historical maximum drawdown over the trailing ``window`` bars."""
    if window <= 0:
        raise ValueError("window must be positive")
    if closes is None or closes.empty:
        return MaxDrawdownResult(value=None, obs_count=0, reason="empty-series")
    if len(closes) < window:
        return MaxDrawdownResult(
            value=None,
            obs_count=len(closes),
            reason=f"insufficient-obs:{len(closes)}<{window}",
        )

    tail = closes.iloc[-window:]
    running_peak = -1.0
    running_peak_date: Optional[date] = None
    best_dd = 0.0
    best_peak_date: Optional[date] = None
    best_trough_date: Optional[date] = None

    for raw_d, raw_p in zip(tail.index, tail.tolist()):
        p = _finite_float(raw_p)
        d = _coerce_date(raw_d)
        if p is None or p <= 0 or d is None:
            return MaxDrawdownResult(value=None, obs_count=len(tail), reason="invalid-price-in-window")
        if p > running_peak:
            running_peak = p
            running_peak_date = d
            continue
        dd = 1.0 - p / running_peak
        if dd < 0.0 and dd > -_FLOAT_NOISE_TOL:
            dd = 0.0
        if dd > best_dd + _FLOAT_NOISE_TOL:
            best_dd = dd
            best_peak_date = running_peak_date
            best_trough_date = d

    if best_dd <= _FLOAT_NOISE_TOL:
        return MaxDrawdownResult(
            value=0.0,
            peak_date=None,
            trough_date=None,
            obs_count=len(tail),
        )
    return MaxDrawdownResult(
        value=float(best_dd),
        peak_date=best_peak_date,
        trough_date=best_trough_date,
        obs_count=len(tail),
    )


def calculate_drawdown_percentile(
    current_drawdown: Optional[float],
    reference_drawdowns: Iterable[float],
    *,
    tie_tolerance: float = DRAWDOWN_TIE_TOLERANCE,
) -> Optional[float]:
    """Compute causal midpoint-tie percentile against historical reference ``R_t``."""
    cur = _finite_float(current_drawdown)
    if cur is None or cur < -_FLOAT_NOISE_TOL:
        return None
    if cur < 0.0:
        cur = 0.0

    refs: list[float] = []
    for raw in reference_drawdowns:
        val = _finite_float(raw)
        if val is not None and val >= -_FLOAT_NOISE_TOL:
            refs.append(0.0 if val < 0.0 else val)
    if not refs:
        return None

    less = 0
    equal = 0
    for val in refs:
        diff = val - cur
        if abs(diff) <= tie_tolerance:
            equal += 1
        elif diff < 0.0:
            less += 1
    q = (less + 0.5 * equal) / len(refs)
    return max(0.0, min(1.0, float(q)))


def score_drawdown_percentile(
    percentile: Optional[float],
    current_drawdown_252: Optional[float],
    *,
    max_points: float = 10.0,
    zero_tolerance: float = DRAWDOWN_ZERO_TOLERANCE,
) -> Optional[float]:
    """Map drawdown percentile to points; zero drawdown always scores 0."""
    q = _finite_float(percentile)
    cd = _finite_float(current_drawdown_252)
    if q is None or cd is None or max_points < 0:
        return None
    if cd <= zero_tolerance:
        return 0.0
    q_clamped = max(0.0, min(1.0, q))
    base_score = 10.0
    for boundary, pts in DRAWDOWN_PERCENTILE_BUCKETS:
        if q_clamped < boundary:
            base_score = float(pts)
            break
    return float(base_score * (float(max_points) / 10.0))


def _evaluate_features_from_validated(
    completed_series: pd.Series,
    missing_gaps: Sequence[date],
    *,
    eval_series: pd.Series,
    eval_date: date,
    is_intraday: bool,
    price_basis: Optional[str],
    require_completed_window: bool,
    ref_target_obs: int,
    ref_min_obs: int,
    ref_min_span_years: float,
    mdd_3y_window: int,
    mdd_5y_window: int,
    cd_windows: tuple[int, int, int],
    tie_tolerance: float,
    cd252_completed_cache: Optional[pd.Series] = None,
) -> DrawdownFeatures:
    n_completed = len(completed_series)
    mdd_asof = completed_series.index[-1] if n_completed > 0 else None

    def _window_has_gap(series: pd.Series, win: int) -> bool:
        if len(series) < win or not missing_gaps:
            return False
        return _has_gap_in_range(missing_gaps, series.index[-win], series.index[-1])

    def _compute_cd(win: int) -> tuple[Optional[float], bool]:
        if require_completed_window and n_completed < win:
            return None, False
        if len(eval_series) < win:
            return None, False
        # Completed window check covers completed bars; an intraday quote for today
        # sits on the current date and must not create a false gap before tomorrow.
        check_len = win - 1 if (is_intraday and n_completed > 0 and eval_series.index[-1] == eval_date) else win
        if check_len > 0 and n_completed >= check_len:
            if _has_gap_in_range(missing_gaps, completed_series.index[-check_len], completed_series.index[-1]):
                return None, True
        sub = eval_series.iloc[-win:]
        peak = float(sub.max())
        cur = float(sub.iloc[-1])
        if peak <= 0:
            return None, False
        dd = 1.0 - cur / peak
        if dd < 0.0 and dd > -_FLOAT_NOISE_TOL:
            dd = 0.0
        return float(dd), False

    w60, w120, w252 = cd_windows
    cd60, gap_60 = _compute_cd(w60)
    cd120, gap_120 = _compute_cd(w120)
    cd252, gap_252 = _compute_cd(w252)

    mdd3y_res = calculate_max_drawdown(completed_series, window=mdd_3y_window)
    mdd3y_gap = _window_has_gap(completed_series, mdd_3y_window)
    if mdd3y_gap:
        mdd3y = None
        mdd3y_peak = None
        mdd3y_trough = None
    else:
        mdd3y = mdd3y_res.value
        mdd3y_peak = mdd3y_res.peak_date
        mdd3y_trough = mdd3y_res.trough_date

    mdd5y: Optional[float] = None
    if n_completed >= mdd_5y_window and not _window_has_gap(completed_series, mdd_5y_window):
        mdd5y = calculate_max_drawdown(completed_series, window=mdd_5y_window).value

    # Reference R_t strictly excludes current observation date t.
    if cd252_completed_cache is None:
        cd252_completed = rolling_current_drawdown(completed_series, window=w252).dropna()
    else:
        cd252_completed = cd252_completed_cache

    if is_intraday:
        prior_cd = cd252_completed
    else:
        prior_cd = cd252_completed.loc[cd252_completed.index < eval_date]

    ref_slice = prior_cd.iloc[-ref_target_obs:] if len(prior_cd) > 0 else prior_cd
    ref_count = int(len(ref_slice))
    ref_start = ref_slice.index[0] if ref_count > 0 else None
    ref_end = ref_slice.index[-1] if ref_count > 0 else None

    # Check continuity over the full warmup + reference span needed for ref_slice.
    ref_gap = False
    if ref_count > 0 and missing_gaps:
        # First bar in ref_slice relies on w252 - 1 earlier completed bars.
        start_pos = bisect_left(list(completed_series.index), ref_start)
        warmup_start_pos = max(0, start_pos - (w252 - 1))
        warmup_start_date = completed_series.index[warmup_start_pos]
        if _has_gap_in_range(missing_gaps, warmup_start_date, ref_end):
            ref_gap = True

    span_years = ((ref_end - ref_start).days / 365.0) if (ref_start is not None and ref_end is not None) else 0.0

    q_val: Optional[float] = None
    status = "INSUFFICIENT_HISTORY"
    reason: Optional[str] = None

    if gap_252 or ref_gap:
        status = "INVALID_DATA"
        reason = "calendar-gap-in-window"
        q_val = None
    elif cd252 is None:
        status = "INSUFFICIENT_HISTORY"
        reason = f"insufficient-cd252-obs:{n_completed}<{w252}"
    elif ref_count >= ref_target_obs and span_years >= ref_min_span_years:
        q_val = calculate_drawdown_percentile(cd252, ref_slice.tolist(), tie_tolerance=tie_tolerance)
        status = "MATURE_FULL"
    elif ref_count >= ref_min_obs and span_years >= ref_min_span_years:
        q_val = calculate_drawdown_percentile(cd252, ref_slice.tolist(), tie_tolerance=tie_tolerance)
        status = "MATURE_PARTIAL"
        reason = f"partial-reference:{ref_count}/{ref_target_obs}"
    else:
        status = "INSUFFICIENT_HISTORY"
        if ref_count < ref_min_obs:
            reason = f"insufficient-ref-obs:{ref_count}<{ref_min_obs}"
        else:
            reason = f"insufficient-ref-span:{span_years:.2f}<{ref_min_span_years:.2f}"

    if gap_60 or gap_120 or mdd3y_gap:
        if reason is None:
            reason = "calendar-gap-in-diagnostic-window"

    return DrawdownFeatures(
        current_drawdown_60=cd60,
        current_drawdown_120=cd120,
        current_drawdown_252=cd252,
        max_drawdown_3y=mdd3y,
        max_drawdown_3y_peak_date=mdd3y_peak,
        max_drawdown_3y_trough_date=mdd3y_trough,
        max_drawdown_5y=mdd5y,
        drawdown_percentile_252=q_val,
        drawdown_ref_count=ref_count,
        drawdown_ref_start=ref_start,
        drawdown_ref_end=ref_end,
        drawdown_asof_date=eval_date,
        drawdown_mdd_asof_date=mdd_asof,
        drawdown_price_basis=price_basis,
        drawdown_status=status,
        drawdown_reason=reason,
        drawdown_feature_version=DRAWDOWN_FEATURE_VERSION,
    )


def build_drawdown_features(
    dates: Iterable,
    closes: Iterable,
    *,
    current_price: Optional[float] = None,
    current_date: Optional[date] = None,
    is_intraday: bool = False,
    price_basis: Optional[str] = None,
    asof_date: Optional[date] = None,
    check_calendar_gaps: bool = True,
    known_suspensions: Optional[Iterable[date]] = None,
    require_completed_window: bool = True,
    ref_target_obs: int = DRAWDOWN_REF_TARGET_OBS,
    ref_min_obs: int = DRAWDOWN_REF_MIN_OBS,
    ref_min_span_years: float = DRAWDOWN_REF_MIN_SPAN_YEARS,
    mdd_3y_window: int = DRAWDOWN_MDD_3Y_WINDOW,
    mdd_5y_window: int = DRAWDOWN_MDD_5Y_WINDOW,
    cd_windows: tuple[int, int, int] = (60, 120, 252),
    tie_tolerance: float = DRAWDOWN_TIE_TOLERANCE,
) -> DrawdownFeatures:
    """Compute all drawdown diagnostics and causal historical percentile for one observation."""
    series, err, missing_gaps = validate_price_series(
        dates,
        closes,
        asof_date=asof_date,
        check_calendar_gaps=check_calendar_gaps,
        known_suspensions=known_suspensions,
    )
    if series is None or err is not None:
        return DrawdownFeatures(
            drawdown_price_basis=price_basis,
            drawdown_status="INVALID_DATA",
            drawdown_reason=err or "invalid-series",
        )

    if current_date is not None:
        eval_date = _coerce_date(current_date)
        if eval_date is None or (asof_date is not None and eval_date > asof_date):
            return DrawdownFeatures(
                drawdown_price_basis=price_basis,
                drawdown_status="INVALID_DATA",
                drawdown_reason="invalid-current-date",
            )
    else:
        eval_date = series.index[-1]

    if is_intraday:
        # Completed history must strictly precede today's partial session.
        completed_series = series.loc[series.index < eval_date]
        if completed_series.empty:
            return DrawdownFeatures(
                drawdown_asof_date=eval_date,
                drawdown_price_basis=price_basis,
                drawdown_status="INSUFFICIENT_HISTORY",
                drawdown_reason="no-completed-history-before-intraday",
            )
        cur_p = _finite_float(current_price)
        if cur_p is None or cur_p <= 0:
            return DrawdownFeatures(
                drawdown_asof_date=eval_date,
                drawdown_mdd_asof_date=completed_series.index[-1],
                drawdown_price_basis=price_basis,
                drawdown_status="INVALID_DATA",
                drawdown_reason="invalid-current-price",
            )
        eval_series = pd.concat(
            [completed_series, pd.Series([cur_p], index=[eval_date], dtype=float)]
        )
    else:
        completed_series = series.loc[series.index <= eval_date]
        if completed_series.empty:
            return DrawdownFeatures(
                drawdown_asof_date=eval_date,
                drawdown_price_basis=price_basis,
                drawdown_status="INSUFFICIENT_HISTORY",
                drawdown_reason="no-completed-history",
            )
        eval_series = completed_series
        eval_date = completed_series.index[-1]

    return _evaluate_features_from_validated(
        completed_series,
        missing_gaps,
        eval_series=eval_series,
        eval_date=eval_date,
        is_intraday=is_intraday,
        price_basis=price_basis,
        require_completed_window=require_completed_window,
        ref_target_obs=ref_target_obs,
        ref_min_obs=ref_min_obs,
        ref_min_span_years=ref_min_span_years,
        mdd_3y_window=mdd_3y_window,
        mdd_5y_window=mdd_5y_window,
        cd_windows=cd_windows,
        tie_tolerance=tie_tolerance,
    )


def build_drawdown_features_batch(
    dates: Iterable,
    closes: Iterable,
    *,
    price_basis: Optional[str] = None,
    check_calendar_gaps: bool = True,
    known_suspensions: Optional[Iterable[date]] = None,
    ref_target_obs: int = DRAWDOWN_REF_TARGET_OBS,
    ref_min_obs: int = DRAWDOWN_REF_MIN_OBS,
    ref_min_span_years: float = DRAWDOWN_REF_MIN_SPAN_YEARS,
    mdd_3y_window: int = DRAWDOWN_MDD_3Y_WINDOW,
    mdd_5y_window: int = DRAWDOWN_MDD_5Y_WINDOW,
    cd_windows: tuple[int, int, int] = (60, 120, 252),
    tie_tolerance: float = DRAWDOWN_TIE_TOLERANCE,
) -> list[DrawdownFeatures]:
    """Compute causal completed-close drawdown features at every row ``i`` matching ``[:i+1]``."""
    series, err, missing_gaps = validate_price_series(
        dates,
        closes,
        check_calendar_gaps=check_calendar_gaps,
        known_suspensions=known_suspensions,
    )
    date_list = list(dates) if dates is not None else []
    if series is None or err is not None:
        return [
            DrawdownFeatures(
                drawdown_price_basis=price_basis,
                drawdown_status="INVALID_DATA",
                drawdown_reason=err or "invalid-series",
            )
            for _ in date_list
        ]

    w252 = cd_windows[2]
    cd252_full = rolling_current_drawdown(series, window=w252).dropna()
    results: list[DrawdownFeatures] = []
    for i in range(len(series)):
        sub = series.iloc[: i + 1]
        eval_date = sub.index[-1]
        cd252_sub = cd252_full.loc[cd252_full.index <= eval_date]
        results.append(
            _evaluate_features_from_validated(
                sub,
                missing_gaps,
                eval_series=sub,
                eval_date=eval_date,
                is_intraday=False,
                price_basis=price_basis,
                require_completed_window=True,
                ref_target_obs=ref_target_obs,
                ref_min_obs=ref_min_obs,
                ref_min_span_years=ref_min_span_years,
                mdd_3y_window=mdd_3y_window,
                mdd_5y_window=mdd_5y_window,
                cd_windows=cd_windows,
                tie_tolerance=tie_tolerance,
                cd252_completed_cache=cd252_sub,
            )
        )
    return results


def evaluate_drawdown_candidate(
    *,
    model_id: str = DRAWDOWN_SHADOW_MODEL_ID,
    technical_basis_available: bool,
    valuation_score: float,
    ma200_deviation: Optional[float],
    tactical_score: float,
    crowding_score: float,
    drawdown_features: Optional[DrawdownFeatures],
    valuation_available: bool,
    stale_valuation: bool,
    min_valuation_score: float = DEFAULT_MIN_VALUATION_SCORE,
    scoring_mode: str = "PERCENTILE",
    crowding_ratio: Optional[float] = None,
) -> ShadowScoreResult:
    """Evaluate a registered drawdown-aware candidate model without altering V2."""
    spec = DRAWDOWN_CANDIDATE_MODELS.get(model_id)
    if spec is None:
        return ShadowScoreResult(model_id=model_id, reason=f"unknown-candidate:{model_id}")

    ma_weight = float(spec["ma200_weight"])
    dd_weight = float(spec["dd_weight"])

    if not technical_basis_available:
        return ShadowScoreResult(model_id=model_id, reason="technical-basis-unavailable")
    if ma_weight > 0 and _finite_float(ma200_deviation) is None:
        return ShadowScoreResult(model_id=model_id, reason="ma200-unavailable")
    if drawdown_features is None:
        return ShadowScoreResult(model_id=model_id, reason="drawdown-features-unavailable")
    if drawdown_features.drawdown_status not in {"MATURE_FULL", "MATURE_PARTIAL"}:
        return ShadowScoreResult(
            model_id=model_id,
            reason=f"drawdown-not-mature:{drawdown_features.drawdown_status}",
        )

    dd_part = score_drawdown_percentile(
        drawdown_features.drawdown_percentile_252,
        drawdown_features.current_drawdown_252,
        max_points=dd_weight,
    )
    if dd_part is None:
        return ShadowScoreResult(model_id=model_id, reason="drawdown-score-unavailable")

    ma_part = (
        float(score_ma200(ma200_deviation)) * (ma_weight / 25.0)
        if ma_weight > 0
        else 0.0
    )

    candidate_total = total_score(
        valuation_score,
        ma_part,
        dd_part,
        tactical_score,
        crowding_score,
    )
    level = classify_opportunity_level(
        candidate_total,
        valuation_available=valuation_available,
        valuation_score=valuation_score,
        stale_valuation=stale_valuation,
        min_valuation_score=min_valuation_score,
        scoring_mode=scoring_mode,
        crowding_ratio=crowding_ratio,
    )
    reason = None
    if drawdown_features.drawdown_status == "MATURE_PARTIAL":
        if level == "RARE":
            level = "STRONG"
            reason = "partial-drawdown-history-rare-cap"
        else:
            reason = "partial-drawdown-history"

    return ShadowScoreResult(
        model_id=model_id,
        ma200_score=_clamp_score(ma_part, ma_weight),
        drawdown_score=_clamp_score(dd_part, dd_weight),
        total_score=candidate_total,
        level=level,
        reason=reason,
    )
