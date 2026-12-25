from datetime import date, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from src import market


async def _run_inline(function, *args, **kwargs):
    kwargs.pop('timeout', None)
    return function(*args, **kwargs)


def test_local_xshg_calendar_distinguishes_holiday_and_trading_day():
    tz = ZoneInfo("Asia/Shanghai")
    assert not market.is_trading_day(datetime(2024, 10, 1, tzinfo=tz))
    assert market.is_trading_day(datetime(2024, 10, 8, tzinfo=tz))


def test_dates_beyond_local_calendar_coverage_use_daily_provider_cache(monkeypatch):
    tz = ZoneInfo("Asia/Shanghai")
    check_date = datetime(2026, 8, 24, tzinfo=tz)
    calls = 0

    def load_trade_days():
        nonlocal calls
        calls += 1
        return {check_date.date()}

    monkeypatch.setattr(market, "_load_trade_days_from_ak", load_trade_days)
    monkeypatch.setattr(market, "_trade_day_cache", {"days": None, "loaded_on": None})

    # Force the provider path while keeping the assertion date deterministic.
    monkeypatch.setattr(
        market, "LOCAL_CALENDAR_COVERAGE_END", check_date.date().replace(year=2025)
    )
    assert market.is_trading_day(check_date)
    assert market.is_trading_day(check_date)
    assert calls == 1


def test_calendar_provider_failure_retries_after_short_cooldown(monkeypatch):
    check_date = datetime(2026, 8, 24, tzinfo=ZoneInfo("Asia/Shanghai"))
    responses = iter((None, {check_date.date()}))
    cache = {"days": None, "loaded_on": None, "failed_at": None}

    monkeypatch.setattr(market, "_load_trade_days_from_ak", lambda: next(responses))
    monkeypatch.setattr(market, "_trade_day_cache", cache)
    monkeypatch.setattr(
        market, "LOCAL_CALENDAR_COVERAGE_END", check_date.date().replace(year=2025)
    )

    assert not market.is_trading_day(check_date)
    cache["failed_at"] -= market.CALENDAR_FAILURE_RETRY
    assert market.is_trading_day(check_date)


def test_is_trading_day_does_not_call_provider_inside_event_loop(monkeypatch):
    check_date = datetime(2026, 8, 24, tzinfo=ZoneInfo("Asia/Shanghai"))
    provider = Mock(side_effect=AssertionError("sync provider call"))
    monkeypatch.setattr(market, "_load_trade_days_from_ak", provider)
    monkeypatch.setattr(
        market,
        "_trade_day_cache",
        {"days": None, "loaded_on": None, "failed_at": None},
    )
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))

    async def check():
        assert not market.is_trading_day(check_date)

    import asyncio

    asyncio.run(check())
    provider.assert_not_called()


def test_async_calendar_preload_is_single_flight(monkeypatch):
    import asyncio

    check_date = datetime(2026, 8, 24, tzinfo=ZoneInfo("Asia/Shanghai"))
    calls = 0

    def load_trade_days():
        nonlocal calls
        calls += 1
        return {check_date.date()}

    monkeypatch.setattr(market, "_load_trade_days_from_ak", load_trade_days)
    monkeypatch.setattr(
        market,
        "_trade_day_cache",
        {"days": None, "loaded_on": None, "failed_at": None},
    )
    monkeypatch.setattr(market, "_trade_day_refresh_task", None)
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))

    monkeypatch.setattr(market, "run_provider_call", _run_inline)

    async def check():
        await asyncio.gather(
            market.ensure_trade_days_loaded(check_date),
            market.ensure_trade_days_loaded(check_date),
        )

    asyncio.run(check())
    assert calls == 1


def test_async_calendar_preload_loads_out_of_range_weekend(monkeypatch):
    import asyncio

    check_date = datetime(2026, 8, 23, tzinfo=ZoneInfo("Asia/Shanghai"))
    provider = Mock(return_value={check_date.date()})
    monkeypatch.setattr(market, "_load_trade_days_from_ak", provider)
    monkeypatch.setattr(
        market,
        "_trade_day_cache",
        {"days": None, "loaded_on": None, "failed_at": None},
    )
    monkeypatch.setattr(market, "_trade_day_refresh_task", None)
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))

    monkeypatch.setattr(market, "run_provider_call", _run_inline)

    asyncio.run(market.ensure_trade_days_loaded(check_date))

    provider.assert_called_once()


def test_timed_out_calendar_preload_reuses_in_flight_task(monkeypatch):
    import asyncio

    check_date = datetime(2026, 8, 24, tzinfo=ZoneInfo("Asia/Shanghai"))
    release = asyncio.Event()
    calls = 0

    async def blocked_call(*args, **kwargs):
        nonlocal calls
        calls += 1
        await release.wait()
        return {check_date.date()}

    monkeypatch.setattr(market, "run_provider_call", blocked_call)
    monkeypatch.setattr(market, "AKSHARE_CALL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        market,
        "_trade_day_cache",
        {"days": None, "loaded_on": None, "failed_at": None},
    )
    monkeypatch.setattr(market, "_trade_day_refresh_task", None)
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))

    async def check():
        await market.ensure_trade_days_loaded(check_date)
        market._trade_day_cache["failed_at"] -= market.CALENDAR_FAILURE_RETRY
        await market.ensure_trade_days_loaded(check_date)
        assert calls == 1
        release.set()
        await asyncio.sleep(0)
        market._trade_day_cache["failed_at"] -= market.CALENDAR_FAILURE_RETRY
        await market.ensure_trade_days_loaded(check_date)

    asyncio.run(check())
    assert market._trade_day_cache["days"] == {check_date.date()}
    assert market._trade_day_refresh_task is None


def test_trading_sessions_elapsed_skips_national_day_holiday():
    assert market.trading_sessions_elapsed(date(2024, 9, 30), date(2024, 10, 8)) == 1


def test_trading_sessions_elapsed_counts_four_sessions_after_holiday():
    assert market.trading_sessions_elapsed(date(2024, 10, 8), date(2024, 10, 14)) == 4


def test_trading_sessions_elapsed_returns_none_when_provider_calendar_unavailable(monkeypatch):
    target = date(2026, 8, 24)
    monkeypatch.setattr(market, "_load_trade_days_from_ak", lambda: None)
    monkeypatch.setattr(
        market,
        "_trade_day_cache",
        {"days": None, "loaded_on": None, "failed_at": None},
    )
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))
    assert market.trading_sessions_elapsed(target - timedelta(days=1), target) is None



def _empty_calendar_cache():
    return {
        "days": None, "first": None, "last": None,
        "loaded_on": None, "failed_at": None, "retry_after": market.CALENDAR_FAILURE_RETRY,
    }


def test_calendar_covers_local_range_and_loaded_provider_range(monkeypatch):
    now = datetime(2026, 8, 24, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))
    monkeypatch.setattr(market, "_trade_day_cache", _empty_calendar_cache())
    assert market.calendar_covers(date(2025, 6, 2))
    assert not market.calendar_covers(date(2026, 8, 24))

    market._record_calendar_load({date(2026, 1, 5), date(2026, 12, 31)}, now, now.date())
    assert market.calendar_covers(date(2026, 8, 24))
    # Beyond the provider's published year "not in set" does not mean holiday.
    assert not market.calendar_covers(date(2027, 1, 4))


def test_trading_sessions_elapsed_is_unknown_past_provider_calendar(monkeypatch):
    trade_days = {date(2026, 12, 30), date(2026, 12, 31)}
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))
    monkeypatch.setattr(market, "_trade_day_cache", _empty_calendar_cache())
    # Offline fake provider; ordinary tests must never reach AKShare.
    monkeypatch.setattr(market, "_load_trade_days_from_ak", lambda: set(trade_days))

    assert market.trading_sessions_elapsed(date(2026, 12, 30), date(2026, 12, 31)) == 1
    assert market.trading_sessions_elapsed(date(2026, 12, 31), date(2027, 1, 4)) is None


def test_successful_load_that_misses_today_retries_the_same_day(monkeypatch):
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2027, 1, 4, 9, tzinfo=tz)
    cache = _empty_calendar_cache()
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2026, 12, 31))
    monkeypatch.setattr(market, "_trade_day_cache", cache)

    market._record_calendar_load({date(2026, 12, 31)}, now, now.date())
    assert not market._calendar_refresh_due(now + market.CALENDAR_FAILURE_RETRY)
    assert market._calendar_refresh_due(now + market.CALENDAR_UNCOVERED_RETRY)

    market._record_calendar_load({date(2026, 12, 31), date(2027, 1, 4)}, now, now.date())
    assert cache["failed_at"] is None
    assert not market._calendar_refresh_due(now + market.CALENDAR_UNCOVERED_RETRY)


def test_is_trading_day_converts_utc_to_shanghai_date():
    # 2024-10-07 18:00 UTC is 2024-10-08 02:00 Asia/Shanghai (a trading day after National Day)
    utc_dt = datetime(2024, 10, 7, 18, 0, tzinfo=ZoneInfo("UTC"))
    assert market.is_trading_day(utc_dt) is True
    # 2024-09-30 18:00 UTC is 2024-10-01 02:00 Asia/Shanghai (National Day holiday)
    utc_holiday = datetime(2024, 9, 30, 18, 0, tzinfo=ZoneInfo("UTC"))
    assert market.is_trading_day(utc_holiday) is False


def test_failed_shielded_calendar_task_is_replaced_on_next_retry(monkeypatch):
    import asyncio

    check_date = datetime(2026, 8, 24, tzinfo=ZoneInfo("Asia/Shanghai"))
    attempts = 0
    release = asyncio.Event()

    async def flaky_call(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await release.wait()
            raise RuntimeError("delayed provider failure")
        return {check_date.date()}

    monkeypatch.setattr(market, "run_provider_call", flaky_call)
    monkeypatch.setattr(market, "AKSHARE_CALL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(market, "_trade_day_cache", _empty_calendar_cache())
    monkeypatch.setattr(market, "_trade_day_refresh_task", None)
    monkeypatch.setattr(market, "LOCAL_CALENDAR_COVERAGE_END", date(2025, 12, 31))

    async def exercise():
        await market.ensure_trade_days_loaded(check_date)
        release.set()
        await asyncio.sleep(0)
        market._trade_day_cache["failed_at"] -= market.CALENDAR_FAILURE_RETRY
        await market.ensure_trade_days_loaded(check_date)

    asyncio.run(exercise())
    assert attempts == 2
    assert market._trade_day_cache["days"] == {check_date.date()}


def test_local_xshg_calendar_covers_official_2027_schedule_offline(monkeypatch):
    provider = Mock(side_effect=AssertionError("provider should not be called for 2027"))
    monkeypatch.setattr(market, "_load_trade_days_from_ak", provider)
    tz = ZoneInfo("Asia/Shanghai")

    assert market.LOCAL_CALENDAR_COVERAGE_END >= date(2027, 12, 31)
    assert market.calendar_covers(date(2027, 1, 4))

    holidays_2027 = [
        date(2027, 1, 1),
        date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10),
        date(2027, 2, 11), date(2027, 2, 12),
        date(2027, 4, 5),
        date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
        date(2027, 6, 9),
        date(2027, 9, 15),
        date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),
        date(2027, 10, 6), date(2027, 10, 7),
    ]
    for d in holidays_2027:
        assert market.is_trading_day(datetime(d.year, d.month, d.day, 14, 50, tzinfo=tz)) is False

    reopen_days = [
        date(2027, 1, 4), date(2027, 2, 15), date(2027, 4, 6),
        date(2027, 5, 6), date(2027, 6, 10), date(2027, 9, 16), date(2027, 10, 8),
    ]
    for d in reopen_days:
        assert market.is_trading_day(datetime(d.year, d.month, d.day, 14, 50, tzinfo=tz)) is True

    valid_2027 = market.CHINA_CALENDAR.valid_days(start_date="2027-01-01", end_date="2027-12-31")
    assert len(valid_2027) == 243
    assert market.trading_sessions_elapsed(date(2026, 12, 31), date(2027, 1, 4)) == 1
    assert market.trading_sessions_elapsed(date(2027, 9, 30), date(2027, 10, 8)) == 1
    provider.assert_not_called()


def test_extended_xshg_calendar_yields_to_upstream_when_year_covered():
    import pandas as pd
    from types import SimpleNamespace

    upstream_holidays = pd.DatetimeIndex(["2026-10-01", "2027-10-01"])
    base_cal = SimpleNamespace(
        adhoc_holidays=upstream_holidays,
        regular_holidays=None,
        weekmask="Mon Tue Wed Thu Fri",
        holidays=lambda: "upstream-holidays",
        valid_days=lambda start_date, end_date, tz="UTC": "upstream-valid-days",
    )
    wrapped = market._ExtendedXSHGCalendar(base_cal, ("2027-01-01", "2027-02-05"))
    assert list(wrapped.adhoc_holidays) == list(upstream_holidays)
    assert wrapped.holidays() == "upstream-holidays"
    assert wrapped.valid_days("2027-01-01", "2027-01-10") == "upstream-valid-days"
