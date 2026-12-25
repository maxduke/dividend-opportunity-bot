# -*- coding: utf-8 -*-

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
import pandas_market_calendars as mcal

from .config import AKSHARE_CALL_TIMEOUT_SECONDS
from .provider_calls import run_provider_call

# Official SSE/SZSE weekday closures beyond upstream calendar coverage (上证函〔2026〕4229号).
# Weekends are already excluded by the XSHG weekmask ("Mon Tue Wed Thu Fri").
_SUPPLEMENTAL_XSHG_HOLIDAYS = (
    # 2027 元旦 (Jan 1 Fri - Jan 3 Sun)
    "2027-01-01",
    # 2027 春节 (Feb 5 Fri - Feb 13 Sat)
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    # 2027 清明节 (Apr 3 Sat - Apr 5 Mon)
    "2027-04-05",
    # 2027 劳动节 (May 1 Sat - May 5 Wed)
    "2027-05-03", "2027-05-04", "2027-05-05",
    # 2027 端午节 (Jun 9 Wed)
    "2027-06-09",
    # 2027 中秋节 (Sep 15 Wed)
    "2027-09-15",
    # 2027 国庆节 (Oct 1 Fri - Oct 7 Thu)
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
)


class _ExtendedXSHGCalendar:
    """Wrap XSHG calendar with supplemental holidays for years past upstream coverage."""

    def __init__(self, base_calendar, supplemental_holidays):
        self._base = base_calendar
        base_holidays = pd.DatetimeIndex(base_calendar.adhoc_holidays)
        base_max_year = int(base_holidays.max().year) if len(base_holidays) else 0
        extra_dates = [
            ts for ts in (pd.Timestamp(d) for d in supplemental_holidays)
            if ts.year > base_max_year
        ]
        if extra_dates:
            self._adhoc_holidays = base_holidays.union(pd.DatetimeIndex(extra_dates)).sort_values()
            self._custom_bday = pd.tseries.offsets.CustomBusinessDay(
                holidays=self._adhoc_holidays,
                calendar=base_calendar.regular_holidays,
                weekmask=base_calendar.weekmask,
            )
        else:
            self._adhoc_holidays = base_holidays
            self._custom_bday = None

    @property
    def adhoc_holidays(self) -> pd.DatetimeIndex:
        return self._adhoc_holidays

    def holidays(self):
        return self._custom_bday if self._custom_bday is not None else self._base.holidays()

    def valid_days(self, start_date, end_date, tz="UTC") -> pd.DatetimeIndex:
        if self._custom_bday is None:
            return self._base.valid_days(start_date=start_date, end_date=end_date, tz=tz)
        return pd.date_range(start_date, end_date, freq=self._custom_bday, normalize=True, tz=tz)

    def __getattr__(self, name):
        return getattr(self._base, name)


CHINA_CALENDAR = _ExtendedXSHGCalendar(mcal.get_calendar("XSHG"), _SUPPLEMENTAL_XSHG_HOLIDAYS)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
logger = logging.getLogger(__name__)

_LOCAL_HOLIDAYS = CHINA_CALENDAR.adhoc_holidays
LOCAL_CALENDAR_COVERAGE_START = _LOCAL_HOLIDAYS.min().date()
# XSHG precomputes holidays by calendar year, including sessions after the last holiday.
LOCAL_CALENDAR_COVERAGE_END = date(_LOCAL_HOLIDAYS.max().year, 12, 31)
CALENDAR_FAILURE_RETRY = timedelta(minutes=1)
# A load that succeeds but predates the provider's next-year publication.
CALENDAR_UNCOVERED_RETRY = timedelta(minutes=30)
_trade_day_cache = {
    "days": None, "first": None, "last": None,
    "loaded_on": None, "failed_at": None, "retry_after": CALENDAR_FAILURE_RETRY,
}
_trade_day_refresh_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_trade_day_refresh_task = None


def _get_refresh_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _trade_day_refresh_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _trade_day_refresh_locks[loop] = lock
    return lock


def _consume_task_exception(task: asyncio.Task) -> None:
    """Prevent 'Task exception was never retrieved' on timed-out shielded refreshes."""
    if not task.cancelled():
        task.exception()


def _load_trade_days_from_ak() -> set | None:
    try:
        df = ak.calendar_trade_date_hist_sina()
        if df is None or df.empty:
            return None
        date_col = "trade_date" if "trade_date" in df.columns else "日期"
        if date_col not in df.columns:
            return None
        parsed = pd.to_datetime(df[date_col], errors="coerce").dropna()
        if parsed.empty:
            return None
        return set(parsed.dt.date)
    except Exception as exc:
        logger.warning("从 AKShare 获取交易日历失败: %s", exc)
        return None


def _calendar_refresh_due(now: datetime) -> bool:
    failed_at = _trade_day_cache.get("failed_at")
    if failed_at is not None:
        return now - failed_at >= _trade_day_cache.get("retry_after", CALENDAR_FAILURE_RETRY)
    return _trade_day_cache.get("loaded_on") != now.date()


def _record_calendar_load(trade_days: set | None, now: datetime, target_date: date) -> None:
    """Store a provider result; a load that cannot classify ``target_date`` retries today."""
    if not trade_days:
        _trade_day_cache.update(failed_at=now, retry_after=CALENDAR_FAILURE_RETRY)
        return
    _trade_day_cache.update(
        days=trade_days, first=min(trade_days), last=max(trade_days), loaded_on=now.date(),
    )
    if calendar_covers(target_date):
        _trade_day_cache.update(failed_at=None, retry_after=CALENDAR_FAILURE_RETRY)
    else:
        _trade_day_cache.update(failed_at=now, retry_after=CALENDAR_UNCOVERED_RETRY)


async def ensure_trade_days_loaded(check_date: datetime | None = None) -> None:
    """Refresh the provider calendar without blocking the event loop."""
    global _trade_day_refresh_task

    target = check_date or datetime.now(SHANGHAI_TZ)
    cn_date = target.astimezone(SHANGHAI_TZ).date() if target.tzinfo else target.date()
    if LOCAL_CALENDAR_COVERAGE_START <= cn_date <= LOCAL_CALENDAR_COVERAGE_END:
        return

    now = datetime.now(SHANGHAI_TZ)
    if not _calendar_refresh_due(now):
        return
    async with _get_refresh_lock():
        now = datetime.now(SHANGHAI_TZ)
        if not _calendar_refresh_due(now):
            return
        if _trade_day_refresh_task is not None and _trade_day_refresh_task.done():
            # Reuse a completed successful refresh, but discard a prior failed/cancelled task
            # so this retry actually calls the provider again.
            if _trade_day_refresh_task.cancelled() or _trade_day_refresh_task.exception() is not None:
                _trade_day_refresh_task = None
        if _trade_day_refresh_task is None:
            _trade_day_refresh_task = asyncio.create_task(
                run_provider_call(_load_trade_days_from_ak, timeout=AKSHARE_CALL_TIMEOUT_SECONDS)
            )
            _trade_day_refresh_task.add_done_callback(_consume_task_exception)
        try:
            trade_days = await asyncio.wait_for(
                asyncio.shield(_trade_day_refresh_task),
                timeout=AKSHARE_CALL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("交易日历加载超时(%ss)", AKSHARE_CALL_TIMEOUT_SECONDS)
            trade_days = None
        except Exception as exc:
            logger.warning("异步加载交易日历失败: %s", exc)
            trade_days = None
        if _trade_day_refresh_task is not None and _trade_day_refresh_task.done():
            _trade_day_refresh_task = None
        _record_calendar_load(trade_days, now, cn_date)


def is_trading_day(check_date: datetime) -> bool:
    cn_date = check_date.astimezone(SHANGHAI_TZ).date() if check_date.tzinfo else check_date.date()
    if cn_date.weekday() >= 5:
        return False
    if LOCAL_CALENDAR_COVERAGE_START <= cn_date <= LOCAL_CALENDAR_COVERAGE_END:
        return not CHINA_CALENDAR.valid_days(start_date=cn_date, end_date=cn_date).empty

    now = datetime.now(SHANGHAI_TZ)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        running_async_context = False
    else:
        running_async_context = True
    if not running_async_context and _calendar_refresh_due(now):
        _record_calendar_load(_load_trade_days_from_ak(), now, cn_date)

    trade_days = _trade_day_cache["days"]
    return isinstance(trade_days, set) and cn_date in trade_days


def calendar_covers(cn_date: date) -> bool:
    """Whether the local or loaded provider calendar can classify ``cn_date``.

    Outside coverage ``is_trading_day`` conservatively answers ``False``, which
    is indistinguishable from a holiday unless callers check this first.
    """
    if LOCAL_CALENDAR_COVERAGE_START <= cn_date <= LOCAL_CALENDAR_COVERAGE_END:
        return True
    first, last = _trade_day_cache.get("first"), _trade_day_cache.get("last")
    return first is not None and first <= cn_date <= last


def _count_uncovered_range(range_start: date, range_end: date) -> int | None:
    sessions = 0
    cursor = range_start
    while cursor <= range_end:
        # Weekends are known non-sessions without consulting a provider.
        if cursor.weekday() < 5:
            is_session = is_trading_day(
                datetime.combine(cursor, time.min, tzinfo=SHANGHAI_TZ)
            )
            if not calendar_covers(cursor):
                return None
            if is_session:
                sessions += 1
        cursor += timedelta(days=1)
    return sessions


def trading_sessions_elapsed(start_date: date, end_date: date) -> int | None:
    """Count XSHG sessions after ``start_date`` through ``end_date``.

    ``None`` means that the calendar could not be established for the whole
    interval.  The existing local XSHG calendar and trade-day provider cache
    are deliberately reused; no additional provider/retry loop is introduced.
    """
    if isinstance(start_date, datetime):
        start_date = start_date.astimezone(SHANGHAI_TZ).date() if start_date.tzinfo else start_date.date()
    if isinstance(end_date, datetime):
        end_date = end_date.astimezone(SHANGHAI_TZ).date() if end_date.tzinfo else end_date.date()
    if start_date > end_date:
        return None
    if start_date == end_date:
        return 0

    interval_start = start_date + timedelta(days=1)
    sessions = 0

    if interval_start < LOCAL_CALENDAR_COVERAGE_START:
        before_end = min(end_date, LOCAL_CALENDAR_COVERAGE_START - timedelta(days=1))
        before = _count_uncovered_range(interval_start, before_end)
        if before is None:
            return None
        sessions += before

    local_start = max(interval_start, LOCAL_CALENDAR_COVERAGE_START)
    local_end = min(end_date, LOCAL_CALENDAR_COVERAGE_END)
    if local_start <= local_end:
        sessions += len(CHINA_CALENDAR.valid_days(start_date=local_start, end_date=local_end))

    if end_date > LOCAL_CALENDAR_COVERAGE_END:
        after_start = max(interval_start, LOCAL_CALENDAR_COVERAGE_END + timedelta(days=1))
        after = _count_uncovered_range(after_start, end_date)
        if after is None:
            return None
        sessions += after

    return sessions


def is_session_time(now: datetime) -> bool:
    """Whether the wall-clock time falls in an XSHG continuous-trading session."""
    time_now = now.time()
    return (time(9, 30) <= time_now <= time(11, 30)) or (
        time(13, 0) <= time_now <= time(15, 0)
    )


def is_market_hours() -> bool:
    now = datetime.now(SHANGHAI_TZ)
    return is_trading_day(now) and is_session_time(now)
