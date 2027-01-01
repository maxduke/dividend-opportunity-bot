# -*- coding: utf-8 -*-

import asyncio
import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from . import database, hithink_provider
from .config import (
    ADMIN_USER_ID,
    AKSHARE_CALL_TIMEOUT_SECONDS,
    AKSHARE_PROXY_CALL_TIMEOUT_SECONDS,
    BROAD_MARKET_SYMBOL,
    DRAWDOWN_HISTORY_DAYS,
    ENABLE_AKSHARE_PROXY_PATCH,
    ETF_PREFIXES,
    FETCH_FAILURE_THRESHOLD,
    FETCH_RETRY_ATTEMPTS,
    FETCH_RETRY_DELAY_SECONDS,
    HISTORY_FAILURE_COOLDOWN_MINUTES,
    HITHINK_ETF_MAX_SAFE_DAYS,
    KEY_BROAD_MARKET_CACHE,
    KEY_BROAD_MARKET_FAILURE_AT,
    KEY_CACHE_DATE,
    KEY_CACHE_PROVIDER,
    KEY_CACHE_REFRESHED_AT,
    KEY_HIST_CACHE,
    KEY_HIST_FAILURE_CACHE,
    KEY_LONG_HIST_CACHE,
    KEY_LONG_HIST_FAILURE_CACHE,
    KEY_NAME_CACHE,
    KEY_QUOTE_FAILURE_COUNTS,
    KEY_QUOTE_FAILURE_NOTIFIED,
    MARKET_DATA_PROVIDER,
    PRICE_ADJUSTMENT,
    REQUEST_INTERVAL_SECONDS,
    RSI_PERIOD,
    STOCK_PREFIXES,
    TECHNICAL_HISTORY_DAYS,
)
from .market import is_trading_day, trading_sessions_elapsed
from .provider_calls import run_provider_call
from .proxy_health import (
    POSITIVE,
    check_proxy_balance_async,
    notify_proxy_health,
    proxy_patch_active,
)
from .tencent_quote import (
    fetch_tencent_realtime_quote_sync,
    parse_tencent_realtime_quote,
)
from .utils import get_sina_symbol, normalize_hist_df

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
MAX_REALTIME_QUOTE_AGE = timedelta(minutes=5)
_EASTMONEY_PROXY_FUNCTIONS = frozenset({
    "stock_zh_a_hist_em",
    "fund_etf_hist_em",
    "stock_individual_info_em",
})


@dataclass(frozen=True)
class RealtimeQuote:
    """A provider quote together with the observation time, when available."""

    price: float
    timestamp: Optional[datetime] = None
    prev_close: Optional[float] = field(default=None, compare=False)
    volume: Optional[float] = field(default=None, compare=False)
    turnover: Optional[float] = field(default=None, compare=False)
    source: Optional[str] = field(default=None, compare=False)


@dataclass
class IndicatorPriceSeries:
    """Price observations used by technical indicators.

    ``closes`` never contains a synthetic non-trading-day observation.  When
    a quote cannot be safely merged, the latest confirmed historical close is
    retained instead.
    """

    closes: pd.Series
    current_price: Optional[float]
    price_date: Optional[date]
    spot_used: bool
    degraded: bool = False
    note: Optional[str] = None


def _to_shanghai_datetime(value) -> Optional[datetime]:
    """Parse a provider timestamp without allowing timezone exceptions out."""
    if value is None or (not isinstance(value, (datetime, pd.Timestamp)) and pd.isna(value)):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    try:
        if isinstance(value, pd.Timestamp):
            parsed = value.to_pydatetime()
        elif isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            # A bare minute ``time`` has no session date and must not be
            # silently assigned today's date by pandas.
            if len(text) <= 8 and text.count(":") >= 1:
                return None
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = pd.to_datetime(value, errors="coerce").to_pydatetime()
        except (TypeError, ValueError, AttributeError, OverflowError):
            return None
    if parsed is None or pd.isna(parsed):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ)


def _extract_realtime_timestamp(frame: pd.DataFrame, row) -> Optional[datetime]:
    """Extract the last-minute timestamp across AKShare's known schemas."""
    candidates = (
        "day", "datetime", "date", "time", "date_time",
        "日期时间", "日期", "时间", "日期时间戳",
    )
    columns = {str(column).lower(): column for column in frame.columns}
    for name in candidates:
        column = columns.get(name.lower())
        if column is None:
            continue
        timestamp = _to_shanghai_datetime(row[column])
        if timestamp is not None:
            return timestamp
    try:
        return _to_shanghai_datetime(frame.index[-1])
    except (IndexError, KeyError):
        return None


def _quote_from_value(quote) -> Optional[RealtimeQuote]:
    """Accept a quote object and old float callers at one compatibility edge."""
    if isinstance(quote, RealtimeQuote):
        try:
            price = float(quote.price)
        except (TypeError, ValueError):
            return None
        return quote if math.isfinite(price) and price > 0 else None
    try:
        price = float(quote)
    except (TypeError, ValueError):
        return None
    return RealtimeQuote(price, None) if math.isfinite(price) and price > 0 else None


def _is_trading_day(now: datetime) -> bool:
    """Use the existing XSHG calendar; a calendar failure means no session."""
    try:
        return bool(is_trading_day(now))
    except Exception as exc:
        # An unknown session must never gain a synthetic realtime bar.
        logger.warning("交易日历不可用，按非交易日处理: %s", exc)
        return False


def build_indicator_close_series(
    hist_df: Optional[pd.DataFrame],
    quote: Optional[RealtimeQuote],
    now: Optional[datetime] = None,
) -> IndicatorPriceSeries:
    """Build a qfq close series without inventing a daily bar."""
    current = now or datetime.now(SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    else:
        current = current.astimezone(SHANGHAI_TZ)
    today = current.date()

    if hist_df is None or hist_df.empty or "收盘" not in hist_df.columns:
        return IndicatorPriceSeries(
            pd.Series(dtype=float), None, None, False, True,
            "复权历史数据不可用",
        )

    closes = pd.to_numeric(hist_df["收盘"], errors="coerce").dropna().copy()
    if closes.empty:
        return IndicatorPriceSeries(
            pd.Series(dtype=float), None, None, False, True,
            "复权历史数据不可用",
        )
    try:
        closes.index = pd.to_datetime(closes.index)
        closes = closes.sort_index()
    except (TypeError, ValueError):
        return IndicatorPriceSeries(
            pd.Series(dtype=float), None, None, False, True,
            "复权历史数据不可用",
        )

    latest_index = closes.index[-1]
    if getattr(latest_index, "tzinfo", None) is not None:
        latest_date = latest_index.tz_convert(SHANGHAI_TZ).date()
    else:
        latest_date = latest_index.date()
    latest_price = float(closes.iloc[-1])
    if not history_dates_are_current(hist_df, current):
        return IndicatorPriceSeries(
            pd.Series(dtype=float), latest_price, latest_date, False, True,
            "历史行情日期过期、无效或交易日历不可用，已停用技术评分",
        )
    quote_obj = _quote_from_value(quote)
    trading_today = _is_trading_day(current)
    quote_time = _to_shanghai_datetime(quote_obj.timestamp) if quote_obj else None
    # During lunch and after close, age the quote against the last session end.
    reference = current
    if time(11, 30) <= current.time() < time(13):
        reference = current.replace(hour=11, minute=30, second=0, microsecond=0)
    elif current.time() >= time(15):
        reference = current.replace(hour=15, minute=0, second=0, microsecond=0)
    quote_is_today = bool(
        quote_time is not None
        and quote_time.date() == today
        and quote_time <= current
        and quote_time.time() >= time(9, 30)
        and trading_today
        and (quote_time.time() <= time(11, 30) or time(13) <= quote_time.time() <= time(15))
        and reference - quote_time <= MAX_REALTIME_QUOTE_AGE
    )

    basis = hist_df.attrs.get("price_basis")
    basis_asof = hist_df.attrs.get("price_basis_asof")
    try:
        basis_asof = date.fromisoformat(str(basis_asof)[:10])
    except (TypeError, ValueError):
        basis_asof = None
    current_qfq = basis == "qfq" and (basis_asof == today or latest_date == today)
    if not current_qfq:
        if basis != "qfq":
            note = (
                "ETF 复权历史数据不可用，技术价格基准不可用"
                if basis == "unadjusted_fallback"
                else "复权历史数据不可用，技术价格基准不可用"
            )
        else:
            note = (
                "前复权历史基准尚未确认适用于当前上海日期，"
                "使用最近确认的 qfq 收盘价"
            )
        return IndicatorPriceSeries(
            closes,
            latest_price,
            latest_date,
            False,
            True,
            note,
        )

    if quote_obj is not None and quote_is_today:
        if latest_date == today:
            closes.iloc[-1] = quote_obj.price
        else:
            today_ts = (
                pd.Timestamp(today, tz=closes.index.tz)
                if getattr(closes.index, "tz", None) is not None
                else pd.Timestamp(today)
            )
            closes.loc[today_ts] = quote_obj.price
            closes = closes.sort_index()
        return IndicatorPriceSeries(closes, quote_obj.price, today, True, False, None)

    if trading_today and current.time() >= time(15, 0) and latest_date == today:
        fetched_at = _to_shanghai_datetime(hist_df.attrs.get("fetched_at"))
        if (
            fetched_at is not None
            and fetched_at.date() == today
            and fetched_at <= current
            and fetched_at.time() >= time(15, 0)
        ):
            # Post-close settlement quotes (e.g. Tencent 16:14) exceed 15:00, but
            # today's confirmed qfq daily close is already present in hist_df.
            return IndicatorPriceSeries(closes, latest_price, today, False, False, None)

    note = None
    degraded = False
    if quote_obj is not None and quote_time is not None and quote_time.date() != today:
        note = "实时行情属于上一个交易日，使用最近确认的复权收盘价"
        degraded = True
    elif quote_obj is not None and not trading_today:
        note = "今天不是交易日，使用最近确认的复权收盘价"
        degraded = True
    elif quote_obj is None:
        note = "实时行情不可用，使用最近确认的 qfq 收盘价"
        degraded = True
    elif quote_time is None:
        note = "实时行情时间不可用，使用最近确认的 qfq 收盘价"
        degraded = True
    elif quote_time > current:
        note = "实时行情时间在未来，使用最近确认的 qfq 收盘价"
        degraded = True
    elif quote_time.time() < time(9, 30):
        note = "实时行情时间早于开盘时间，使用最近确认的 qfq 收盘价"
        degraded = True
    else:
        note = (
            f"实时行情已过期或不在交易时段（报价时间 {quote_time:%Y-%m-%d %H:%M}），"
            "使用最近确认的 qfq 收盘价"
        )
        degraded = True
    return IndicatorPriceSeries(closes, latest_price, latest_date, False, degraded, note)


# --- 重试逻辑（改进5: 指数退避） ---

async def _run_with_retries(operation, description: str, attempts: int = None):
    attempts = FETCH_RETRY_ATTEMPTS if attempts is None else attempts
    for attempt in range(1, attempts + 1):
        result = await operation()
        if result is not None:
            return result
        if attempt < attempts:
            delay = FETCH_RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                f"{description} 失败，{delay}秒后重试 "
                f"({attempt}/{attempts})。"
            )
            await asyncio.sleep(delay)
    return None


async def _call_akshare(function, *args, timeout_seconds=None, use_proxy=None, **kwargs):
    """Terminate and reap isolated provider calls on timeout or cancellation."""
    timeout = AKSHARE_CALL_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    needs_proxy = (
        bool(use_proxy)
        if use_proxy is not None
        else getattr(function, "__name__", None) in _EASTMONEY_PROXY_FUNCTIONS
    )
    try:
        return await run_provider_call(
            function, *args, timeout=timeout,
            proxy_active=needs_proxy and proxy_patch_active(), **kwargs,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "AKShare调用超时(%ss): %s",
            timeout,
            getattr(function, "__name__", repr(function)),
        )
        return None


def _em_retry_attempts():
    # The proxy itself already retries target requests; an application retry
    # would multiply billed attempts.
    return 1 if ENABLE_AKSHARE_PROXY_PATCH else None


def _valid_close_count(frame) -> int:
    if frame is None or getattr(frame, "empty", True):
        return 0
    column = "收盘" if "收盘" in frame.columns else "close" if "close" in frame.columns else None
    if column is None:
        return 0
    return int(pd.to_numeric(frame[column], errors="coerce").notna().sum())


def history_is_sufficient(frame, days: int) -> bool:
    minimum = 252 if days >= min(TECHNICAL_HISTORY_DAYS, 550) else RSI_PERIOD + 1
    return _valid_close_count(frame) >= minimum


def history_dates_are_current(frame, now) -> bool:
    """Require history through the previous session before appending today's quote.

    Today's bar may be incomplete or unpublished even just after the close.
    Fetch time alone never establishes the freshness of the returned bars.
    """
    try:
        if frame is None or frame.empty or "收盘" not in frame:
            return False
        index = pd.DatetimeIndex(pd.to_datetime(frame.index))
        if index.hasnans or index.has_duplicates:
            return False
        if index.tz is not None:
            index = index.tz_convert(SHANGHAI_TZ)
        latest = index.max().date()
        today = now.date() if isinstance(now, datetime) else now
        if latest > today:
            return False
        if latest == today:
            return True
        return trading_sessions_elapsed(latest, today - timedelta(days=1)) == 0
    except (TypeError, ValueError, OverflowError):
        return False


def runtime_history_is_usable(frame, days: int, now=None) -> bool:
    """Return whether a frame is current qfq history suitable for runtime scoring."""
    if frame is None or getattr(frame, "empty", True):
        return False
    current = now or datetime.now(SHANGHAI_TZ)
    if isinstance(current, datetime):
        if current.tzinfo is None:
            current = current.replace(tzinfo=SHANGHAI_TZ)
        current_date = current.astimezone(SHANGHAI_TZ).date()
    else:
        current_date = current
    try:
        basis_asof = date.fromisoformat(str(frame.attrs.get("price_basis_asof"))[:10])
    except (TypeError, ValueError):
        return False
    return (
        frame.attrs.get("technical_history_days", 0) >= days
        and history_is_sufficient(frame, days)
        and frame.attrs.get("price_basis") == PRICE_ADJUSTMENT == "qfq"
        and basis_asof == current_date
        and history_dates_are_current(frame, current_date)
    )


def history_failure_is_fresh(context: ContextTypes.DEFAULT_TYPE, asset_code: str, now=None) -> bool:
    if HISTORY_FAILURE_COOLDOWN_MINUTES <= 0:
        return False
    failed_at = context.bot_data.get(KEY_HIST_FAILURE_CACHE, {}).get(str(asset_code))
    if not failed_at:
        return False
    if not isinstance(failed_at, datetime):
        return False
    current = now or datetime.now(SHANGHAI_TZ)
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    return (current - failed_at).total_seconds() < HISTORY_FAILURE_COOLDOWN_MINUTES * 60


def long_history_failure_is_fresh(
    context: ContextTypes.DEFAULT_TYPE,
    asset_code: str,
    now=None,
) -> bool:
    if HISTORY_FAILURE_COOLDOWN_MINUTES <= 0:
        return False
    failed_at = context.bot_data.get(KEY_LONG_HIST_FAILURE_CACHE, {}).get(str(asset_code))
    if not isinstance(failed_at, datetime):
        return False
    current = now or datetime.now(SHANGHAI_TZ)
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    return (current - failed_at).total_seconds() < HISTORY_FAILURE_COOLDOWN_MINUTES * 60


def long_history_is_usable(frame, days: int = DRAWDOWN_HISTORY_DAYS, now=None) -> bool:
    """Return whether a frame is current qfq extended history suitable for drawdown reference."""
    if frame is None or getattr(frame, "empty", True):
        return False
    current = now or datetime.now(SHANGHAI_TZ)
    if isinstance(current, datetime):
        if current.tzinfo is None:
            current = current.replace(tzinfo=SHANGHAI_TZ)
        current_date = current.astimezone(SHANGHAI_TZ).date()
    else:
        current_date = current
    try:
        basis_asof = date.fromisoformat(str(frame.attrs.get("price_basis_asof"))[:10])
    except (TypeError, ValueError):
        return False
    return (
        frame.attrs.get("technical_history_days", 0) >= days
        and history_is_sufficient(frame, days)
        and frame.attrs.get("price_basis") == PRICE_ADJUSTMENT == "qfq"
        and basis_asof == current_date
        and history_dates_are_current(frame, current_date)
    )


def _needs_post_close_refresh(frame, now) -> bool:
    """Return True when an intraday-fetched same-day cache should refresh after 15:00."""
    if frame is None or not isinstance(now, datetime):
        return False
    current = (
        now.replace(tzinfo=SHANGHAI_TZ)
        if now.tzinfo is None
        else now.astimezone(SHANGHAI_TZ)
    )
    if current.time() < time(15, 0) or not _is_trading_day(current):
        return False
    raw_fetched = getattr(frame, "attrs", {}).get("fetched_at")
    if not raw_fetched:
        return False
    fetched_dt = _to_shanghai_datetime(raw_fetched)
    if fetched_dt is None:
        return False
    return fetched_dt.date() == current.date() and fetched_dt.time() < time(15, 0)


def history_cache_is_fresh(frame, days: int, now=None, *, is_long: bool = False) -> bool:
    """Return whether cached history matches provider, is usable, and is post-close fresh."""
    current = now or datetime.now(SHANGHAI_TZ)
    if isinstance(current, datetime):
        current = (
            current.replace(tzinfo=SHANGHAI_TZ)
            if current.tzinfo is None
            else current.astimezone(SHANGHAI_TZ)
        )
    if not _frame_matches_provider(frame, MARKET_DATA_PROVIDER):
        return False
    usable = (
        long_history_is_usable(frame, days, current)
        if is_long
        else runtime_history_is_usable(frame, days, current)
    )
    if not usable:
        return False
    return not _needs_post_close_refresh(frame, current)


# --- 缓存 ---

def _frame_matches_provider(frame, provider: str) -> bool:
    if frame is None:
        return False
    frame_provider = getattr(frame, "attrs", {}).get("provider")
    return frame_provider is None or frame_provider == provider


def _as_shanghai_date(now) -> date:
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=SHANGHAI_TZ).date()
        return now.astimezone(SHANGHAI_TZ).date()
    return now


def _attach_history_metadata(
    df: pd.DataFrame,
    *,
    asset_code: str,
    days: int,
    provider: str,
    source: str,
    price_adjust: str,
    today: datetime,
    window_clamped: bool = False,
) -> pd.DataFrame:
    df.attrs["technical_history_days"] = days
    df.attrs["requested_history_days"] = days
    df.attrs["fetched_at"] = today.isoformat()
    df.attrs["source"] = source
    df.attrs["provider"] = provider
    df.attrs["asset_code"] = str(asset_code)
    df.attrs["window_clamped"] = bool(window_clamped)
    try:
        idx_dates = pd.to_datetime(df.index, errors="coerce").dropna()
        if not idx_dates.empty and "收盘" in df.columns:
            closes_num = pd.to_numeric(df["收盘"], errors="coerce").dropna()
            df.attrs["first_completed_date"] = idx_dates.min().date().isoformat()
            df.attrs["last_completed_date"] = idx_dates.max().date().isoformat()
            df.attrs["obs_count"] = int(len(closes_num))
            hasher = hashlib.sha256()
            for ts, close_val in zip(df.index, pd.to_numeric(df["收盘"], errors="coerce")):
                if pd.notna(ts) and pd.notna(close_val):
                    hasher.update(f"{pd.Timestamp(ts).date().isoformat()}:{float(close_val):.8f};".encode())
            df.attrs["series_fingerprint"] = hasher.hexdigest()[:16]
    except Exception:
        pass
    if source == "sina" and asset_code.startswith(ETF_PREFIXES):
        logger.info(f"ETF({asset_code}) 使用新浪历史数据，仅能提供不复权数据。")
        df.attrs["price_basis"] = "unadjusted_fallback"
        df.attrs["price_basis_asof"] = today.date().isoformat()
    else:
        df.attrs["price_basis"] = price_adjust
        df.attrs["price_basis_asof"] = today.date().isoformat()
    return df


def validate_history_for_cache_replacement(
    fetched: Optional[pd.DataFrame],
    *,
    asset_code: str,
    provider: str,
    days: int,
    now: datetime,
    existing: Optional[pd.DataFrame] = None,
) -> tuple[bool, Optional[str]]:
    """Validate coverage and integrity before replacing a cached qfq history frame."""
    if fetched is None or getattr(fetched, "empty", True) or "收盘" not in fetched.columns:
        return False, "empty_or_missing_close"
    if fetched.attrs.get("price_basis") != PRICE_ADJUSTMENT:
        return False, "invalid_price_basis"
    fetched_provider = fetched.attrs.get("provider")
    if fetched_provider is not None and fetched_provider != provider:
        return False, "provider_mismatch"

    try:
        index = pd.DatetimeIndex(pd.to_datetime(fetched.index, errors="coerce"))
        if index.hasnans or index.has_duplicates or not index.is_monotonic_increasing:
            return False, "invalid_date_index"
        if index.tz is not None:
            index = index.tz_convert(SHANGHAI_TZ)
        current_date = _as_shanghai_date(now)
        new_first = index.min().date()
        new_last = index.max().date()
        if new_last > current_date:
            return False, "future_bar_date"
    except (TypeError, ValueError, OverflowError):
        return False, "invalid_date_index"

    closes = pd.to_numeric(fetched["收盘"], errors="coerce")
    if closes.isna().any():
        return False, "nan_close"
    close_values = closes.to_numpy(dtype=float)
    if not all(math.isfinite(val) and val > 0 for val in close_values):
        return False, "non_positive_close"

    if not history_is_sufficient(fetched, days):
        return False, "insufficient_bars"
    if not history_dates_are_current(fetched, current_date):
        return False, "stale_tail"

    if (
        existing is not None
        and not getattr(existing, "empty", True)
        and "收盘" in existing.columns
        and existing.attrs.get("price_basis") == PRICE_ADJUSTMENT
        and _frame_matches_provider(existing, provider)
    ):
        try:
            old_index = pd.DatetimeIndex(pd.to_datetime(existing.index, errors="coerce"))
            if not old_index.hasnans and len(old_index) > 0:
                if old_index.tz is not None:
                    old_index = old_index.tz_convert(SHANGHAI_TZ)
                prev_first = old_index.min().date()
                prev_last = old_index.max().date()
                if new_last < prev_last:
                    return False, "tail_regressed"

                prev_obs = _valid_close_count(existing)
                new_obs = len(close_values)
                prev_req_days = int(
                    existing.attrs.get("requested_history_days")
                    or existing.attrs.get("technical_history_days")
                    or 0
                )
                if prev_obs > 0 and days >= prev_req_days:
                    if new_obs < int(prev_obs * 0.90):
                        return False, "obs_count_truncated"
                    try:
                        prev_asof = date.fromisoformat(
                            str(existing.attrs.get("price_basis_asof"))[:10]
                        )
                        roll_days = max(0, (current_date - prev_asof).days)
                    except (TypeError, ValueError):
                        roll_days = 0
                    if new_first > prev_first + timedelta(days=roll_days + 30):
                        return False, "head_truncated"
        except (TypeError, ValueError, OverflowError):
            pass

    return True, None


def _reconstruct_persisted_frame(meta: dict, bar_rows: list[dict]) -> Optional[pd.DataFrame]:
    try:
        rows = []
        for row in bar_rows:
            rows.append(
                {
                    "日期": pd.Timestamp(row["trade_date"]),
                    "开盘": row.get("open"),
                    "最高": row.get("high"),
                    "最低": row.get("low"),
                    "收盘": row.get("close"),
                    "成交量": row.get("volume"),
                    "成交额": row.get("amount"),
                }
            )
        frame = pd.DataFrame(rows).set_index("日期").sort_index()
        frame.attrs.update(
            {
                "asset_code": str(meta["asset_code"]),
                "provider": str(meta["provider"]),
                "source": str(meta["provider"]),
                "price_basis": str(meta["price_basis"]),
                "price_basis_asof": str(meta["price_basis_asof"]),
                "technical_history_days": int(meta["requested_days"]),
                "requested_history_days": int(meta["requested_days"]),
                "first_completed_date": str(meta["first_date"]),
                "last_completed_date": str(meta["last_date"]),
                "obs_count": int(meta["obs_count"]),
                "series_fingerprint": meta.get("series_fingerprint"),
                "fetched_at": str(meta["fetched_at"]),
            }
        )
        return frame
    except Exception as exc:
        logger.warning("重建本地持久化历史缓存失败: %s", exc)
        return None


def _load_persisted_history(
    asset_code: str,
    provider: str,
    window_tier: str,
    *,
    refreshed_at: Optional[datetime] = None,
) -> tuple[Optional[pd.DataFrame], Optional[pd.DataFrame]]:
    if not database.is_db_ready():
        return None, None
    loaded = database.load_price_history_cache(str(asset_code), provider, window_tier)
    if loaded is None:
        return None, None
    meta, bars = loaded
    frame = _reconstruct_persisted_frame(meta, bars)
    if frame is None or frame.empty:
        return None, None
    if refreshed_at is not None:
        fetched_dt = _to_shanghai_datetime(frame.attrs.get("fetched_at"))
        refreshed_dt = _to_shanghai_datetime(refreshed_at)
        if fetched_dt is None or (refreshed_dt is not None and fetched_dt < refreshed_dt):
            return None, frame
    return frame, frame


def _persist_validated_history(
    asset_code: str,
    provider: str,
    window_tier: str,
    fetched: pd.DataFrame,
    days: int,
    now: datetime,
    *,
    existing: Optional[pd.DataFrame] = None,
) -> bool:
    if not database.is_db_ready():
        return True
    ok, reason = validate_history_for_cache_replacement(
        fetched,
        asset_code=asset_code,
        provider=provider,
        days=days,
        now=now,
        existing=existing,
    )
    if not ok:
        logger.warning(
            "跳过持久化历史缓存替换(%s, provider=%s, tier=%s): %s",
            asset_code,
            provider,
            window_tier,
            reason,
        )
        return False

    def _opt_float(val):
        if val is None or pd.isna(val):
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    bar_rows: list[tuple] = []
    index = pd.DatetimeIndex(pd.to_datetime(fetched.index))
    if index.tz is not None:
        index = index.tz_convert(SHANGHAI_TZ)
    for ts, (_, row) in zip(index, fetched.iterrows()):
        close_num = _opt_float(row.get("收盘"))
        if close_num is None or close_num <= 0:
            return False
        bar_rows.append(
            (
                str(asset_code),
                provider,
                window_tier,
                ts.date().isoformat(),
                _opt_float(row.get("开盘")),
                _opt_float(row.get("最高")),
                _opt_float(row.get("最低")),
                close_num,
                _opt_float(row.get("成交量")),
                _opt_float(row.get("成交额")),
            )
        )
    if not bar_rows:
        return False
    first_date = bar_rows[0][3]
    last_date = bar_rows[-1][3]
    meta_row = (
        str(asset_code),
        provider,
        window_tier,
        str(fetched.attrs.get("price_basis") or PRICE_ADJUSTMENT),
        str(fetched.attrs.get("price_basis_asof") or _as_shanghai_date(now).isoformat()),
        int(days),
        first_date,
        last_date,
        len(bar_rows),
        fetched.attrs.get("series_fingerprint"),
        str(fetched.attrs.get("fetched_at") or now.isoformat()),
    )
    try:
        database.replace_price_history_cache(
            str(asset_code), provider, window_tier, meta_row, bar_rows
        )
        return True
    except Exception as exc:
        logger.warning(
            "原子写入历史行情缓存失败(%s, provider=%s, tier=%s): %s",
            asset_code,
            provider,
            window_tier,
            exc,
        )
        return False


def ensure_daily_history_cache(context: ContextTypes.DEFAULT_TYPE, now: datetime) -> Dict[str, pd.DataFrame]:
    bot_data = context.bot_data
    today_str = now.strftime('%Y-%m-%d')
    cached_provider = bot_data.get(KEY_CACHE_PROVIDER)
    provider_changed = cached_provider is not None and cached_provider != MARKET_DATA_PROVIDER
    if bot_data.get(KEY_CACHE_DATE) != today_str or provider_changed:
        reason = "数据源切换" if provider_changed else "日期变更或首次运行"
        logger.info(f"{reason}，清空并重建 {today_str} ({MARKET_DATA_PROVIDER}) 的历史数据缓存。")
        bot_data[KEY_HIST_CACHE] = {}
        bot_data[KEY_HIST_FAILURE_CACHE] = {}
        bot_data[KEY_LONG_HIST_CACHE] = {}
        bot_data[KEY_LONG_HIST_FAILURE_CACHE] = {}
        bot_data[KEY_BROAD_MARKET_CACHE] = {}
        bot_data[KEY_BROAD_MARKET_FAILURE_AT] = {}
        bot_data[KEY_CACHE_DATE] = today_str
        bot_data[KEY_CACHE_PROVIDER] = MARKET_DATA_PROVIDER
    else:
        bot_data.setdefault(KEY_CACHE_PROVIDER, MARKET_DATA_PROVIDER)
        bot_data.setdefault(KEY_LONG_HIST_CACHE, {})
        bot_data.setdefault(KEY_LONG_HIST_FAILURE_CACHE, {})
    return bot_data.get(KEY_HIST_CACHE, {})


async def get_broad_market_history_cached(
    context: ContextTypes.DEFAULT_TYPE,
    now: Optional[datetime] = None,
    symbol: str = BROAD_MARKET_SYMBOL,
) -> Optional[pd.DataFrame]:
    """Share one daily free broad-market index history fetch across all rules."""
    current = now or datetime.now(SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    else:
        current = current.astimezone(SHANGHAI_TZ)

    locks = context.bot_data.setdefault("broad_market_locks", {})
    lock = locks.setdefault(symbol, asyncio.Lock())
    async with lock:
        ensure_daily_history_cache(context, current)
        market_cache = context.bot_data.setdefault(KEY_BROAD_MARKET_CACHE, {})
        cached = market_cache.get(symbol)
        if cached is not None and not cached.empty:
            return cached

        failures = context.bot_data.setdefault(KEY_BROAD_MARKET_FAILURE_AT, {})
        failed_at = failures.get(symbol)
        if (
            HISTORY_FAILURE_COOLDOWN_MINUTES > 0
            and isinstance(failed_at, datetime)
        ):
            failed_dt = failed_at.replace(tzinfo=SHANGHAI_TZ) if failed_at.tzinfo is None else failed_at
            if (current - failed_dt).total_seconds() < HISTORY_FAILURE_COOLDOWN_MINUTES * 60:
                return None

        async def operation():
            try:
                raw = await _call_akshare(
                    ak.index_zh_daily_sina,
                    symbol=symbol,
                    use_proxy=False,
                )
                if raw is None or raw.empty:
                    return None
                frame = normalize_hist_df(raw)
                if frame is None or frame.empty or "日期" not in frame.columns:
                    return None
                frame = frame.set_index("日期").sort_index()
                return frame
            except Exception as exc:
                logger.warning("获取宽基指数(%s)历史数据失败: %s", symbol, exc)
                return None

        fetched = await _run_with_retries(operation, f"获取宽基指数({symbol})")
        ensure_daily_history_cache(context, current)
        market_cache = context.bot_data.setdefault(KEY_BROAD_MARKET_CACHE, {})
        failures = context.bot_data.setdefault(KEY_BROAD_MARKET_FAILURE_AT, {})
        if fetched is None or fetched.empty:
            failures[symbol] = current
            return None
        market_cache[symbol] = fetched
        failures.pop(symbol, None)
        return fetched


# --- 资产名称缓存 ---

async def get_asset_name_with_cache(asset_code: str, context: ContextTypes.DEFAULT_TYPE) -> str:
    name_cache = context.bot_data.setdefault(KEY_NAME_CACHE, {})

    if asset_code in name_cache:
        logger.debug(f"从缓存命中资产名称: {asset_code} -> {name_cache[asset_code]}")
        return name_cache[asset_code]

    logger.info(f"缓存未命中，尝试获取资产名称: {asset_code}")
    if MARKET_DATA_PROVIDER == "hithink":
        name = await hithink_provider.fetch_ticker_name(asset_code)
        bot = getattr(context, "bot", None)
        if bot is not None:
            await hithink_provider.notify_hithink_daily_limit(bot)
        if not name:
            name = f"资产_{asset_code}"
        name_cache[asset_code] = name
        return name

    await asyncio.sleep(REQUEST_INTERVAL_SECONDS)

    async def fetch_name():
        if asset_code.startswith(STOCK_PREFIXES):
            if ENABLE_AKSHARE_PROXY_PATCH:
                if not proxy_patch_active():
                    logger.info("proxy 未激活，跳过股票名称 EastMoney 请求")
                    return None
                balance_status = await check_proxy_balance_async()
                if balance_status.state != POSITIVE:
                    logger.info(
                        "proxy 不可用，跳过股票名称 EastMoney 请求 balance_status=%s",
                        balance_status.state,
                    )
                    return None
            info_df = await _call_akshare(
                ak.stock_individual_info_em,
                symbol=asset_code,
                timeout_seconds=AKSHARE_PROXY_CALL_TIMEOUT_SECONDS if ENABLE_AKSHARE_PROXY_PATCH else None,
            )
            if info_df is not None and not info_df.empty and 'value' in info_df.columns:
                match = info_df.loc[info_df['item'] == '股票简称', 'value']
                if not match.empty:
                    return match.iloc[0]
        if asset_code.startswith(ETF_PREFIXES):
            if ENABLE_AKSHARE_PROXY_PATCH:
                # akshare-proxy-patch deliberately bypasses .js/.html URLs;
                # fund_name_em would therefore hit EastMoney directly.
                logger.info("proxy 模式跳过 fund_name_em(.js)，使用代码作为 ETF 名称回退")
                return None
            name_df = await _call_akshare(
                ak.fund_name_em,
                timeout_seconds=AKSHARE_PROXY_CALL_TIMEOUT_SECONDS if ENABLE_AKSHARE_PROXY_PATCH else None,
            )
            if name_df is not None and not name_df.empty:
                match = name_df.loc[name_df['基金代码'] == asset_code, '基金简称']
                if not match.empty:
                    return match.iloc[0]
        return None

    async def safe_fetch_name():
        try:
            return await fetch_name()
        except Exception as exc:
            logger.warning("获取资产名称失败(%s) error_type=%s", asset_code, type(exc).__name__)
            return None

    name = await _run_with_retries(
        safe_fetch_name,
        f"获取资产名称({asset_code})",
        attempts=_em_retry_attempts(),
    )
    if not name:
        name = f"资产_{asset_code}"

    name_cache[asset_code] = name
    logger.debug(f"已将新资产名称存入缓存: {asset_code} -> {name}")
    return name


# --- 历史数据获取 ---

async def get_history_data(
    asset_code: str,
    days: int,
    price_adjust: str = PRICE_ADJUSTMENT,
) -> Union[pd.DataFrame, None]:
    """获取单个资产的历史日线数据。"""
    if price_adjust not in {"qfq", "hfq"}:
        raise ValueError("price_adjust must be 'qfq' or 'hfq'")
    try:
        today = datetime.now(SHANGHAI_TZ)
        if MARKET_DATA_PROVIDER == "hithink":
            df, was_clamped = await hithink_provider.fetch_history_dataframe(
                asset_code, days, price_adjust=price_adjust, now=today
            )
            if df is None or df.empty or "日期" not in df.columns:
                return None
            df = normalize_hist_df(df)
            if df is None or df.empty or "日期" not in df.columns:
                return None
            df = df.set_index("日期").sort_index()
            return _attach_history_metadata(
                df,
                asset_code=asset_code,
                days=days,
                provider="hithink",
                source="hithink",
                price_adjust=price_adjust,
                today=today,
                window_clamped=was_clamped,
            )

        start_date = (today - timedelta(days=days)).strftime('%Y%m%d')
        end_date = today.strftime('%Y%m%d')
        adjust = price_adjust

        async def fetch_hist_em():
            try:
                if ENABLE_AKSHARE_PROXY_PATCH:
                    balance_status = await check_proxy_balance_async()
                    if not proxy_patch_active() or balance_status.state != POSITIVE:
                        logger.warning(
                            "[AKSHARE] paid history skipped balance_status=%s patch_active=%s",
                            balance_status.state,
                            proxy_patch_active(),
                        )
                        return None
                if asset_code.startswith(STOCK_PREFIXES):
                    return await _call_akshare(
                        ak.stock_zh_a_hist_em,
                        symbol=asset_code,
                        period="daily",
                        start_date=start_date,
                        end_date=end_date,
                        adjust=adjust,
                        timeout_seconds=(
                            AKSHARE_PROXY_CALL_TIMEOUT_SECONDS
                            if ENABLE_AKSHARE_PROXY_PATCH else None
                        ),
                    )
                if asset_code.startswith(ETF_PREFIXES):
                    return await _call_akshare(
                        ak.fund_etf_hist_em,
                        symbol=asset_code,
                        period="daily",
                        start_date=start_date,
                        end_date=end_date,
                        adjust=adjust,
                        timeout_seconds=(
                            AKSHARE_PROXY_CALL_TIMEOUT_SECONDS
                            if ENABLE_AKSHARE_PROXY_PATCH else None
                        ),
                    )
            except Exception as exc:
                if ENABLE_AKSHARE_PROXY_PATCH:
                    logger.warning(
                        "东方财富接口获取历史数据失败(%s) error_type=%s",
                        asset_code,
                        type(exc).__name__,
                    )
                else:
                    logger.warning("东方财富接口获取历史数据失败(%s): %s", asset_code, exc)
            return None

        async def fetch_hist_sina():
            try:
                sina_symbol = get_sina_symbol(asset_code)
                if asset_code.startswith(STOCK_PREFIXES):
                    return await _call_akshare(
                        ak.stock_zh_a_hist_sina,
                        symbol=sina_symbol,
                        start_date=start_date,
                        end_date=end_date,
                        adjust=adjust,
                    )
                if asset_code.startswith(ETF_PREFIXES):
                    return await _call_akshare(
                        ak.fund_etf_hist_sina,
                        symbol=sina_symbol,
                    )
            except Exception as e:
                logger.warning(f"新浪接口获取历史数据失败({asset_code}): {e}")
            return None

        df = None
        source = "sina"
        is_etf = asset_code.startswith(ETF_PREFIXES)
        proxy_can_use_free_history = not is_etf
        if ENABLE_AKSHARE_PROXY_PATCH and proxy_can_use_free_history:
            # Sina is not in the proxy hook list. Use it first and pay for
            # EastMoney only when Sina is unavailable or too short. Adjusted
            # ETF history is the exception because Sina only supplies raw data.
            df = await _run_with_retries(fetch_hist_sina, f"获取历史数据-新浪({asset_code})")
            if not history_is_sufficient(df, days):
                logger.info(f"新浪历史数据不足，才尝试东方财富({asset_code})。")
                em_df = await _run_with_retries(
                    fetch_hist_em,
                    f"获取历史数据({asset_code})",
                    attempts=_em_retry_attempts(),
                )
                if em_df is not None and (
                    df is None or _valid_close_count(em_df) >= _valid_close_count(df)
                ):
                    df = em_df
                    source = "em"
        else:
            df = await _run_with_retries(
                fetch_hist_em,
                f"获取历史数据({asset_code})",
                attempts=_em_retry_attempts(),
            )
            source = "em"
            # For ETFs, Sina only supplies unadjusted history, so never replace
            # non-empty adjusted EastMoney data with an unadjusted fallback.
            should_try_sina = (
                _valid_close_count(df) == 0 if is_etf else not history_is_sufficient(df, days)
            )
            if should_try_sina:
                logger.info(f"尝试使用新浪接口获取历史数据({asset_code})。")
                sina_df = await _run_with_retries(fetch_hist_sina, f"获取历史数据-新浪({asset_code})")
                if sina_df is not None and (
                    df is None or _valid_close_count(sina_df) >= _valid_close_count(df)
                ):
                    df = sina_df
                    source = "sina"
        if df is None or df.empty:
            return None
        df = normalize_hist_df(df)
        if df is None or df.empty or "日期" not in df.columns:
            return None
        df = df.set_index("日期")
        return _attach_history_metadata(
            df,
            asset_code=asset_code,
            days=days,
            provider="akshare",
            source=source,
            price_adjust=price_adjust,
            today=today,
        )
    except Exception as exc:
        if ENABLE_AKSHARE_PROXY_PATCH:
            logger.error(
                "获取 %s 历史数据失败 error_type=%s",
                asset_code,
                type(exc).__name__,
            )
        else:
            logger.error("获取 %s 历史数据失败: %s", asset_code, exc)
        return None


async def get_history_data_cached(
    context: ContextTypes.DEFAULT_TYPE,
    asset_code: str,
    days: int,
    now: datetime = None,
) -> Union[pd.DataFrame, None]:
    """Share one daily history attempt across jobs and commands."""
    current = now or datetime.now(SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    else:
        current = current.astimezone(SHANGHAI_TZ)
    provider = MARKET_DATA_PROVIDER
    locks = context.bot_data.setdefault("hist_data_locks", {})
    lock = locks.setdefault(asset_code, asyncio.Lock())
    async with lock:
        # Re-check after waiting: another caller may have populated the cache.
        cache = ensure_daily_history_cache(context, current)
        cached = cache.get(asset_code)
        if not _frame_matches_provider(cached, provider):
            cached = None
        if history_cache_is_fresh(cached, days, current):
            return cached

        refreshed_at = context.bot_data.get(KEY_CACHE_REFRESHED_AT)
        persisted_hit, persisted_existing = _load_persisted_history(
            asset_code, provider, "short", refreshed_at=refreshed_at
        )
        if persisted_hit is None and persisted_existing is None:
            long_hit, long_existing = _load_persisted_history(
                asset_code, provider, "long", refreshed_at=refreshed_at
            )
            if long_hit is not None and runtime_history_is_usable(long_hit, days, current):
                persisted_hit = long_hit
            if persisted_existing is None:
                persisted_existing = long_existing

        if persisted_hit is not None and history_cache_is_fresh(persisted_hit, days, current):
            cache[asset_code] = persisted_hit
            context.bot_data.setdefault(KEY_HIST_FAILURE_CACHE, {}).pop(asset_code, None)
            return persisted_hit

        fallback_cached = (
            cached
            if runtime_history_is_usable(cached, days, current)
            else persisted_hit
            if runtime_history_is_usable(persisted_hit, days, current)
            else cached
        )

        if history_failure_is_fresh(context, asset_code, current):
            return fallback_cached

        fetched = await get_history_data(asset_code, days)
        bot = getattr(context, "bot", None)
        if bot is not None:
            if provider == "hithink":
                await hithink_provider.notify_hithink_daily_limit(bot)
            else:
                await notify_proxy_health(bot)
        # Re-read the active cache dict in case /refresh or midnight rollover
        # replaced it while the provider call was awaiting.
        cache = ensure_daily_history_cache(context, current)
        failures = context.bot_data.setdefault(KEY_HIST_FAILURE_CACHE, {})
        existing_valid = persisted_existing if persisted_existing is not None else (
            fallback_cached if runtime_history_is_usable(fallback_cached, days, current) else None
        )
        if fetched is None or fetched.empty:
            failures[asset_code] = current
            return fallback_cached

        if runtime_history_is_usable(fetched, days, current):
            valid_for_replace, reason = validate_history_for_cache_replacement(
                fetched,
                asset_code=asset_code,
                provider=provider,
                days=days,
                now=current,
                existing=existing_valid,
            )
            if not valid_for_replace:
                logger.warning(
                    "历史行情未通过覆盖完整性校验(%s, provider=%s, reason=%s)，保留原缓存。",
                    asset_code,
                    provider,
                    reason,
                )
                failures[asset_code] = current
                return fallback_cached
            _persist_validated_history(
                asset_code, provider, "short", fetched, days, current, existing=persisted_existing
            )
            cache[asset_code] = fetched
            failures.pop(asset_code, None)
            return fetched

        # Retain degraded history for display only when no usable same-provider
        # frame is already cached, and avoid another attempt until cooldown expires.
        failures[asset_code] = current
        if fallback_cached is not None and runtime_history_is_usable(fallback_cached, days, current):
            return fallback_cached
        cache[asset_code] = fetched
        return fetched


async def get_long_history_data_cached(
    context: ContextTypes.DEFAULT_TYPE,
    asset_code: str,
    days: int = DRAWDOWN_HISTORY_DAYS,
    now: Optional[datetime] = None,
) -> Union[pd.DataFrame, None]:
    """Share one daily extended qfq history fetch per pricing asset with bounded extension."""
    current = now or datetime.now(SHANGHAI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI_TZ)
    else:
        current = current.astimezone(SHANGHAI_TZ)
    provider = MARKET_DATA_PROVIDER

    locks = context.bot_data.setdefault("long_hist_data_locks", {})
    lock = locks.setdefault(asset_code, asyncio.Lock())
    async with lock:
        ensure_daily_history_cache(context, current)
        long_cache = context.bot_data.setdefault(KEY_LONG_HIST_CACHE, {})
        cached = long_cache.get(asset_code)
        if not _frame_matches_provider(cached, provider):
            cached = None
        if history_cache_is_fresh(cached, days, current, is_long=True):
            return cached

        short_cache = context.bot_data.setdefault(KEY_HIST_CACHE, {})
        cached_short = short_cache.get(asset_code)
        if _frame_matches_provider(cached_short, provider) and history_cache_is_fresh(
            cached_short, days, current, is_long=True
        ):
            long_cache[asset_code] = cached_short
            context.bot_data.setdefault(KEY_LONG_HIST_FAILURE_CACHE, {}).pop(asset_code, None)
            return cached_short

        refreshed_at = context.bot_data.get(KEY_CACHE_REFRESHED_AT)
        persisted_hit, persisted_existing = _load_persisted_history(
            asset_code, provider, "long", refreshed_at=refreshed_at
        )
        if persisted_hit is not None and history_cache_is_fresh(
            persisted_hit, days, current, is_long=True
        ):
            long_cache[asset_code] = persisted_hit
            context.bot_data.setdefault(KEY_LONG_HIST_FAILURE_CACHE, {}).pop(asset_code, None)
            short_cache = context.bot_data.setdefault(KEY_HIST_CACHE, {})
            if not history_cache_is_fresh(short_cache.get(asset_code), TECHNICAL_HISTORY_DAYS, current):
                if runtime_history_is_usable(persisted_hit, TECHNICAL_HISTORY_DAYS, current):
                    short_cache[asset_code] = persisted_hit
                    context.bot_data.setdefault(KEY_HIST_FAILURE_CACHE, {}).pop(asset_code, None)
            return persisted_hit

        fallback_cached = (
            cached
            if long_history_is_usable(cached, days, current)
            else persisted_hit
            if long_history_is_usable(persisted_hit, days, current)
            else cached
        )

        if long_history_failure_is_fresh(context, asset_code, current):
            return fallback_cached

        fetched = await get_history_data(asset_code, days, price_adjust=PRICE_ADJUSTMENT)
        bot = getattr(context, "bot", None)
        if bot is not None:
            if provider == "hithink":
                await hithink_provider.notify_hithink_daily_limit(bot)
            else:
                await notify_proxy_health(bot)

        # Bounded single extension if valid qfq returned fewer than 1008 bars and
        # earliest returned bar sits near the requested window start (asset older than window).
        is_hithink_etf = provider == "hithink" and asset_code.startswith(ETF_PREFIXES)
        already_at_vendor_cap = is_hithink_etf and (
            bool(fetched is not None and fetched.attrs.get("window_clamped"))
            or days >= HITHINK_ETF_MAX_SAFE_DAYS
        )
        if (
            not already_at_vendor_cap
            and fetched is not None
            and not fetched.empty
            and long_history_is_usable(fetched, days, current)
            and _valid_close_count(fetched) < 1008
        ):
            try:
                earliest_d = pd.to_datetime(fetched.index, errors="coerce").min().date()
                requested_start_d = (current - timedelta(days=days)).date()
                cap_days = HITHINK_ETF_MAX_SAFE_DAYS if is_hithink_etf else 2600
                extended_days = min(days + 365, cap_days)
                if extended_days > days and (earliest_d - requested_start_d).days <= 30:
                    extended = await get_history_data(
                        asset_code, extended_days, price_adjust=PRICE_ADJUSTMENT
                    )
                    if (
                        extended is not None
                        and not extended.empty
                        and long_history_is_usable(extended, days, current)
                        and _valid_close_count(extended) >= _valid_close_count(fetched)
                    ):
                        fetched = extended
            except Exception as exc:
                logger.warning("扩展长历史窗口检查失败(%s): %s", asset_code, exc)

        ensure_daily_history_cache(context, current)
        long_cache = context.bot_data.setdefault(KEY_LONG_HIST_CACHE, {})
        long_failures = context.bot_data.setdefault(KEY_LONG_HIST_FAILURE_CACHE, {})
        existing_valid = persisted_existing if persisted_existing is not None else (
            fallback_cached if long_history_is_usable(fallback_cached, days, current) else None
        )

        if fetched is None or fetched.empty or not long_history_is_usable(fetched, days, current):
            long_failures[asset_code] = current
            if fetched is not None and not fetched.empty:
                logger.warning(
                    "长历史数据未通过 qfq/新鲜度校验(%s)，已记录冷却且不覆盖短历史缓存。",
                    asset_code,
                )
            return fallback_cached

        valid_for_replace, reason = validate_history_for_cache_replacement(
            fetched,
            asset_code=asset_code,
            provider=provider,
            days=days,
            now=current,
            existing=existing_valid,
        )
        if not valid_for_replace:
            long_failures[asset_code] = current
            logger.warning(
                "长历史数据未通过覆盖完整性校验(%s, provider=%s, reason=%s)，保留原缓存。",
                asset_code,
                provider,
                reason,
            )
            return fallback_cached

        _persist_validated_history(
            asset_code, provider, "long", fetched, days, current, existing=persisted_existing
        )
        long_cache[asset_code] = fetched
        long_failures.pop(asset_code, None)

        # Reuse valid long qfq frame for normal V2 short-history path only when
        # short cache does not already hold a fresh same-provider frame.
        short_cache = context.bot_data.setdefault(KEY_HIST_CACHE, {})
        if not history_cache_is_fresh(short_cache.get(asset_code), TECHNICAL_HISTORY_DAYS, current):
            if runtime_history_is_usable(fetched, TECHNICAL_HISTORY_DAYS, current):
                short_cache[asset_code] = fetched
                context.bot_data.setdefault(KEY_HIST_FAILURE_CACHE, {}).pop(asset_code, None)

        return fetched


# --- 实时价格获取 ---

async def _fetch_single_realtime_quote(code: str) -> Optional[RealtimeQuote]:
    """优先通过腾讯 qt.gtimg.cn 获取最新报价及其真实交易所时间戳。"""
    sina_symbol = get_sina_symbol(code)

    async def fetch_quote():
        try:
            payload = await _call_akshare(
                fetch_tencent_realtime_quote_sync, code, use_proxy=False
            )
            if isinstance(payload, str):
                parsed = parse_tencent_realtime_quote(payload, code)
                if parsed is not None:
                    return RealtimeQuote(
                        price=parsed["price"],
                        timestamp=parsed["timestamp"],
                        prev_close=parsed.get("prev_close"),
                        volume=parsed.get("volume"),
                        turnover=parsed.get("turnover"),
                        source="tencent",
                    )
        except asyncio.TimeoutError:
            logger.warning("获取 %s 腾讯实时价格超时", code)
        except Exception as exc:
            logger.warning("获取 %s 腾讯实时价格失败: %s", code, exc)

        if MARKET_DATA_PROVIDER == "hithink":
            # In hithink mode never fall back to Sina (HTTP 403 on overseas VPS).
            return None

        try:
            df = await _call_akshare(ak.stock_zh_a_hist_min_sina, symbol=sina_symbol, period='1')
            if df is not None and not df.empty:
                row = df.iloc[-1]
                close_column = next(
                    (column for column in ("close", "收盘") if column in df.columns),
                    None,
                )
                if close_column is None:
                    return None
                price = float(row[close_column])
                if not math.isfinite(price) or price <= 0:
                    return None
                return RealtimeQuote(
                    price,
                    _extract_realtime_timestamp(df, row),
                    source="sina",
                )
        except asyncio.TimeoutError:
            logger.warning(f"获取 {code} 实时价格超时")
        except Exception as e:
            logger.warning(f"获取 {code} 实时价格失败: {e}")
        return None

    return await _run_with_retries(fetch_quote, f"获取实时价格({code})")


async def _fetch_all_realtime_quotes(
    context: ContextTypes.DEFAULT_TYPE,
    codes: List[str],
) -> Tuple[Dict[str, RealtimeQuote], bool]:
    """Fetch timestamp-preserving quotes while retaining existing failure state."""
    # ponytail: one bot-wide lock; use per-asset locks only if quote throughput matters.
    fetch_lock = context.bot_data.setdefault("quote_fetch_lock", asyncio.Lock())
    async with fetch_lock:
        quote_dict: Dict[str, RealtimeQuote] = {}
        for code in codes:
            await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
            quote = await _fetch_single_realtime_quote(code)
            if quote is not None:
                quote_dict[code] = quote

        if not quote_dict and codes:
            logger.warning("本次未获取到任何有效价格。")
        failure_counts = context.bot_data.setdefault(KEY_QUOTE_FAILURE_COUNTS, {})
        failure_notified = context.bot_data.setdefault(KEY_QUOTE_FAILURE_NOTIFIED, {})
        for code in codes:
            if code in quote_dict:
                if code in failure_counts:
                    logger.info("数据获取成功，重置 %s 失败计数器。", code)
                    failure_counts.pop(code, None)
                failure_notified.pop(code, None)
            else:
                failure_counts[code] = failure_counts.get(code, 0) + 1

        if ADMIN_USER_ID:
            pending = {
                code: failure_counts[code]
                for code in codes
                if failure_counts.get(code, 0) >= FETCH_FAILURE_THRESHOLD
                and not failure_notified.get(code, False)
            }
            if pending:
                try:
                    pending_items = list(pending.items())
                    # ponytail: 50 six-digit codes stay well below Telegram's limit.
                    for offset in range(0, len(pending_items), 50):
                        batch = dict(pending_items[offset:offset + 50])
                        details = "\n".join(
                            f"- <code>{code}</code>：连续失败 {count} 次"
                            for code, count in batch.items()
                        )
                        admin_message = (
                            "🚨 <b>机器人警报</b> 🚨\n\n"
                            "以下资产连续获取报价失败已达到阈值：\n"
                            f"{details}\n\n请检查行情接口连通性。"
                        )
                        await context.bot.send_message(
                            chat_id=ADMIN_USER_ID,
                            text=admin_message,
                            parse_mode=ParseMode.HTML,
                        )
                        for code, count in batch.items():
                            if failure_counts.get(code, 0) >= count:
                                failure_notified[code] = True
                    logger.warning(
                        "已向管理员发送数据获取失败的警报通知：%s",
                        ", ".join(pending),
                    )
                except Exception as e:
                    logger.error(f"向管理员发送数据获取失败告警时出错: {e}")

        if not quote_dict and codes:
            return {}, False
        return quote_dict, True


# --- RSI 计算 ---

def calculate_rsi_wilder(prices: pd.Series, period: int = 6) -> Union[float, None]:
    """Calculate RSI with recursive Wilder (Chinese ``SMA(X,N,1)``) smoothing."""
    try:
        if period <= 0 or prices is None:
            return None
        values = pd.to_numeric(pd.Series(prices), errors="coerce").dropna()
        if len(values) < period + 1:
            return None
        delta = values.diff()
        gain = delta.clip(lower=0)
        loss = -1 * delta.clip(upper=0)
        avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean().iloc[-1]
        avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean().iloc[-1]
        if pd.isna(avg_gain) or pd.isna(avg_loss):
            return None
        if avg_gain == 0 and avg_loss == 0:
            return 50.0
        if avg_loss == 0:
            return 100.0
        if avg_gain == 0:
            return 0.0
        result = 100 - (100 / (1 + avg_gain / avg_loss))
        return round(float(result), 2) if math.isfinite(result) else None
    except Exception as e:
        logger.error(f"RSI计算出错: {e}")
        return None


def calculate_rsi(prices: pd.Series) -> Union[float, None]:
    return calculate_rsi_wilder(prices, period=RSI_PERIOD)
