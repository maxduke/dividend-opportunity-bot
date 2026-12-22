# -*- coding: utf-8 -*-

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src import data_fetcher
from src.opportunity import _parse_datetime

TZ = ZoneInfo("Asia/Shanghai")


def _history(dates, closes, *, basis="qfq", asof="2026-08-24"):
    frame = pd.DataFrame({"收盘": closes}, index=pd.to_datetime(dates))
    frame.attrs["price_basis"] = basis
    frame.attrs["price_basis_asof"] = asof
    return frame


def _trading_day(monkeypatch):
    monkeypatch.setattr(data_fetcher, "is_trading_day", lambda now: now.weekday() < 5)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-08-24T10:00:00+08:00", datetime(2026, 8, 24, 10, tzinfo=TZ)),
        ("2026-08-24T10:00:00", datetime(2026, 8, 24, 10, tzinfo=TZ)),
        ("2026-08-24T02:00:00+00:00", datetime(2026, 8, 24, 10, tzinfo=TZ)),
        ("not-a-date", None),
        (None, None),
    ],
)
def test_parse_datetime_is_zoneinfo_safe(value, expected):
    assert _parse_datetime(value) == expected


@pytest.mark.parametrize(
    "frame, expected",
    [
        (pd.DataFrame({"close": [10], "day": ["2026-08-24 10:00:00"]}), datetime(2026, 8, 24, 10, tzinfo=TZ)),
        (pd.DataFrame({"close": [10], "datetime": ["2026-08-24T10:00:00+00:00"]}), datetime(2026, 8, 24, 18, tzinfo=TZ)),
        (pd.DataFrame({"close": [10], "日期时间": ["2026-08-24 10:00:00"]}), datetime(2026, 8, 24, 10, tzinfo=TZ)),
        (pd.DataFrame({"close": [10]}, index=["2026-08-24 10:00:00"]), datetime(2026, 8, 24, 10, tzinfo=TZ)),
        (pd.DataFrame({"close": [10], "unknown": ["yesterday"]}), None),
    ],
)
def test_realtime_timestamp_extraction_supports_provider_variants(frame, expected):
    assert data_fetcher._extract_realtime_timestamp(frame, frame.iloc[-1]) == expected


def test_realtime_quote_fetch_preserves_provider_timestamp(monkeypatch):
    frame = pd.DataFrame({"close": [101.5], "day": ["2026-08-24 10:00:00"]})

    async def fake_call(*args, **kwargs):
        return frame

    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)
    quote = asyncio.run(data_fetcher._fetch_single_realtime_quote("510300"))
    assert quote == data_fetcher.RealtimeQuote(101.5, datetime(2026, 8, 24, 10, tzinfo=TZ))


def test_friday_history_saturday_query_does_not_create_bar(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 21, 15, tzinfo=TZ)),
        datetime(2026, 8, 22, 10, tzinfo=TZ),
    )
    assert list(result.closes.index.date) == [pd.Timestamp("2026-08-21").date()]
    assert not result.spot_used
    assert result.price_date.isoformat() == "2026-08-21"


def test_monday_preopen_does_not_create_bar_from_stale_quote(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 21, 15, tzinfo=TZ)),
        datetime(2026, 8, 24, 8, 30, tzinfo=TZ),
    )
    assert len(result.closes) == 1
    assert not result.spot_used


def test_current_day_quote_appends_after_market_open(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, 1, tzinfo=TZ),
    )
    assert list(result.closes) == [100, 101]
    assert result.spot_used and result.price_date.isoformat() == "2026-08-24"


def test_same_day_quote_before_0930_is_rejected(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 24, 9, 25, tzinfo=TZ)),
        datetime(2026, 8, 24, 9, 26, tzinfo=TZ),
    )
    assert list(result.closes) == [100]
    assert not result.spot_used
    assert result.degraded
    assert "早于开盘时间" in result.note


def test_current_day_history_is_replaced_without_duplicate(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-24"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, 1, tzinfo=TZ),
    )
    assert len(result.closes) == 1
    assert result.closes.iloc[0] == 101


def test_stale_previous_day_quote_is_not_treated_as_today(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 21, 15, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, tzinfo=TZ),
    )
    assert len(result.closes) == 1
    assert result.closes.iloc[0] == 100
    assert not result.spot_used


def test_timestamp_less_quote_is_rejected_after_market_open(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100]),
        data_fetcher.RealtimeQuote(101, None),
        datetime(2026, 8, 24, 9, 30, tzinfo=TZ),
    )
    assert not result.spot_used
    assert result.closes.iloc[-1] == 100
    assert result.degraded


def test_stale_qfq_basis_keeps_confirmed_qfq_close(monkeypatch):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(["2026-08-21"], [100], asof="2026-08-21"),
        data_fetcher.RealtimeQuote(101, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, tzinfo=TZ),
    )
    assert list(result.closes) == [100]
    assert not result.spot_used
    assert result.degraded
    assert "基准尚未确认" in result.note


def test_today_history_row_confirms_qfq_basis_when_asof_is_missing(monkeypatch):
    _trading_day(monkeypatch)
    history = _history(["2026-08-24"], [99], asof=None)
    result = data_fetcher.build_indicator_close_series(
        history,
        data_fetcher.RealtimeQuote(100, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, 1, tzinfo=TZ),
    )
    assert result.spot_used
    assert list(result.closes) == [100]


def test_current_raw_quote_is_not_multiplied_by_historical_ratio(monkeypatch):
    _trading_day(monkeypatch)
    history = _history(["2026-08-21", "2026-08-24"], [95, 100])
    history.attrs["adjust_factor"] = 0.95
    result = data_fetcher.build_indicator_close_series(
        history,
        data_fetcher.RealtimeQuote(100, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, 1, tzinfo=TZ),
    )
    assert result.spot_used
    assert result.current_price == 100
    assert result.closes.iloc[-1] == 100


def test_adjustment_factor_helper_was_removed():
    assert not hasattr(data_fetcher, "_get_adjust_factor")


def test_unadjusted_fallback_disables_all_technical_scores(monkeypatch):
    from src.opportunity import evaluate_opportunity

    history = _history(pd.date_range("2025-01-01", periods=300), [100] * 300, basis="unadjusted_fallback")
    monkeypatch.setattr(
        "src.opportunity.get_cached_valuation", AsyncMock(return_value=None)
    )
    snapshot = asyncio.run(
        evaluate_opportunity(
            {"id": 1, "asset_code": "510300", "asset_name": "ETF", "benchmark_code": "000922", "benchmark_name": "红利", "min_score": 60},
            SimpleNamespace(bot_data={}),
            spot_price=101,
            hist_df=history,
        )
    )
    assert snapshot.ma200 is None and snapshot.high_52w is None and snapshot.rsi6 is None
    assert snapshot.long_term_score == snapshot.tactical_score == 0


@pytest.mark.parametrize('quote_time,now_time,accepted', [
    ('09:31', '14:50', False),
    ('14:45', '14:50', True),
    ('14:44', '14:50', False),
    ('11:30', '12:30', True),
    ('11:00', '12:30', False),
    ('12:20', '12:30', False),
    ('11:30', '13:01', False),
    ('13:00', '13:01', True),
    ('15:00', '20:00', True),
    ('14:30', '20:00', False),
    ('15:10', '20:00', False),
])
def test_quote_freshness_respects_sessions(monkeypatch, quote_time, now_time, accepted):
    _trading_day(monkeypatch)
    result = data_fetcher.build_indicator_close_series(
        _history(['2026-08-21'], [100]),
        data_fetcher.RealtimeQuote(80, datetime.fromisoformat(f'2026-08-24T{quote_time}:00+08:00')),
        datetime.fromisoformat(f'2026-08-24T{now_time}:00+08:00'),
    )
    assert result.spot_used is accepted
    assert result.current_price == (80 if accepted else 100)
    if not accepted:
        assert result.degraded
        assert quote_time in result.note


def test_fresh_fetch_with_month_old_bars_cannot_score_or_append_quote(monkeypatch):
    now = datetime(2026, 8, 24, 10, tzinfo=TZ)
    frame = _history(pd.bdate_range(end='2026-07-24', periods=300), [100.] * 300)
    frame.attrs['technical_history_days'] = 550
    monkeypatch.setattr(data_fetcher, 'is_trading_day', lambda _: True)
    monkeypatch.setattr(data_fetcher, 'trading_sessions_elapsed', lambda *args: 20)
    assert not data_fetcher.runtime_history_is_usable(frame, 550, now)
    result = data_fetcher.build_indicator_close_series(frame, data_fetcher.RealtimeQuote(90, now), now)
    assert result.closes.empty and result.degraded and not result.spot_used
    assert '历史行情日期' in result.note


def test_holiday_gap_keeps_last_confirmed_history_usable():
    now = datetime(2024, 10, 8, 10, tzinfo=TZ)
    frame = _history(['2024-09-30'], [100], asof='2024-10-08')
    assert data_fetcher.history_dates_are_current(frame, now)
    result = data_fetcher.build_indicator_close_series(frame, data_fetcher.RealtimeQuote(90, now), now)
    assert result.spot_used


@pytest.mark.parametrize('dates', [['2026-08-25'], ['2026-08-21', '2026-08-21']])
def test_invalid_history_dates_disable_technical_scoring(dates):
    now = datetime(2026, 8, 24, 10, tzinfo=TZ)
    frame = _history(dates, [100] * len(dates))
    assert not data_fetcher.history_dates_are_current(frame, now)
    assert data_fetcher.build_indicator_close_series(frame, None, now).closes.empty


def test_unavailable_calendar_disables_stale_history(monkeypatch):
    now = datetime(2026, 8, 24, 10, tzinfo=TZ)
    monkeypatch.setattr(data_fetcher, 'trading_sessions_elapsed', lambda *args: None)
    frame = _history(['2026-08-20'], [100])
    assert not data_fetcher.history_dates_are_current(frame, now)


def test_supplied_stale_history_cannot_bypass_evaluation_gate(monkeypatch):
    from src import opportunity
    now = datetime(2026, 8, 24, 10, tzinfo=TZ)
    frame = _history(pd.bdate_range(end='2026-07-24', periods=300), [100.] * 300)
    frame.attrs['technical_history_days'] = 550
    monkeypatch.setattr(opportunity, '_now', lambda: now)
    monkeypatch.setattr(opportunity, 'get_cached_valuation', AsyncMock(return_value=None))
    monkeypatch.setattr(data_fetcher, 'trading_sessions_elapsed', lambda *args: 20)
    rule = dict(id=1, asset_code='515180', asset_name='ETF', benchmark_code='000922', benchmark_name='index')
    result = asyncio.run(opportunity.evaluate_opportunity(
        rule, SimpleNamespace(bot_data={}), hist_df=frame,
        quote=data_fetcher.RealtimeQuote(90, now),
    ))
    assert result.technical_price_basis == 'unavailable'
    assert result.ma200 is None and result.high_52w is None and result.rsi6 is None
    assert result.long_term_score == result.tactical_score == 0


def test_tz_aware_history_index_appends_today_quote_without_type_error(monkeypatch):
    _trading_day(monkeypatch)
    frame = pd.DataFrame(
        {"收盘": [100.0]},
        index=pd.DatetimeIndex(["2026-08-21"], tz="Asia/Shanghai"),
    )
    frame.attrs["price_basis"] = "qfq"
    frame.attrs["price_basis_asof"] = "2026-08-24"

    result = data_fetcher.build_indicator_close_series(
        frame,
        data_fetcher.RealtimeQuote(101.0, datetime(2026, 8, 24, 10, tzinfo=TZ)),
        datetime(2026, 8, 24, 10, 1, tzinfo=TZ),
    )

    assert result.spot_used
    assert list(result.closes) == [100.0, 101.0]


def test_parse_tencent_realtime_quote_extracts_fields_and_turnover_fallback():
    from src.tencent_quote import parse_tencent_realtime_quote

    # Build a 40-field payload matching live qt.gtimg.cn layout.
    fields = [""] * 40
    fields[1] = "沪深300ETF华泰柏瑞"
    fields[2] = "510300"
    fields[3] = "4.032"
    fields[4] = "4.065"
    fields[6] = "48409245"
    fields[30] = "20261222145005"
    fields[35] = "4.032/48409245/19559191869"
    fields[37] = "1955919"
    payload = f'v_sh510300="{"~".join(fields)}";'

    parsed = parse_tencent_realtime_quote(payload, "510300")
    assert parsed == {
        "price": 4.032,
        "timestamp": datetime(2026, 12, 22, 14, 50, 5, tzinfo=TZ),
        "prev_close": 4.065,
        "volume": 4840924500.0,
        "turnover": 19559191869.0,
        "source": "tencent",
    }

    # Missing exact turnover segment in field 35 falls back to field 37 (万元 * 10000).
    fields[35] = ""
    payload_fallback = f'v_sh510300="{"~".join(fields)}";'
    parsed_fb = parse_tencent_realtime_quote(payload_fallback, "510300")
    assert parsed_fb["turnover"] == 19559190000.0

    # Code mismatch rejected.
    assert parse_tencent_realtime_quote(payload, "515180") is None

    # Invalid / short timestamp yields None instead of synthesizing wall-clock time.
    fields[30] = "20261222"
    assert parse_tencent_realtime_quote(f'v_sh510300="{"~".join(fields)}";', "510300")["timestamp"] is None

    # Trailing junk or non-ASCII digits must be rejected strictly.
    fields[30] = "20261222141414junk"
    assert parse_tencent_realtime_quote(f'v_sh510300="{"~".join(fields)}";', "510300")["timestamp"] is None
    fields[30] = "２０２６１２２２１４１４１４"
    assert parse_tencent_realtime_quote(f'v_sh510300="{"~".join(fields)}";', "510300")["timestamp"] is None


def test_parse_tencent_realtime_quote_requires_exact_exchange_symbol():
    from src.tencent_quote import parse_tencent_realtime_quote

    fields = [""] * 40
    fields[1] = "上证指数"
    fields[2] = "000001"
    fields[3] = "3300.12"
    fields[4] = "3290.00"
    fields[6] = "100000"
    fields[30] = "20261222145000"
    fields[35] = "3300.12/100000/100000000"
    fields[37] = "10000"
    sh_index_payload = f'v_sh000001="{"~".join(fields)}";'

    # Querying SZ stock 000001 must NOT accept SH index sh000001.
    assert parse_tencent_realtime_quote(sh_index_payload, "000001") is None

    fields[1] = "平安银行"
    fields[3] = "11.50"
    sz_stock_payload = sh_index_payload + "\n" + f'v_sz000001="{"~".join(fields)}";'
    parsed = parse_tencent_realtime_quote(sz_stock_payload, "000001")
    assert parsed is not None
    assert parsed["price"] == 11.50


def test_realtime_quote_prefers_tencent_and_hithink_never_falls_back_to_sina(monkeypatch):
    fields = [""] * 40
    fields[2] = "510300"
    fields[3] = "4.032"
    fields[4] = "4.065"
    fields[6] = "1000"
    fields[30] = "20261222145000"
    fields[35] = "4.032/1000/403200"
    fields[37] = "40.32"
    tencent_text = f'v_sh510300="{"~".join(fields)}";'

    calls = []

    async def fake_tencent_ok(fn, *args, **kwargs):
        calls.append(fn.__name__)
        return tencent_text

    monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "hithink")
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_tencent_ok)
    quote = asyncio.run(data_fetcher._fetch_single_realtime_quote("510300"))
    assert quote == data_fetcher.RealtimeQuote(4.032, datetime(2026, 12, 22, 14, 50, tzinfo=TZ))
    assert quote.volume == 100000.0
    assert quote.turnover == 403200.0
    assert quote.source == "tencent"
    assert calls == ["fetch_tencent_realtime_quote_sync"]

    # When Tencent fails in hithink mode, Sina must never be called.
    calls.clear()

    async def fake_tencent_fail(fn, *args, **kwargs):
        calls.append(fn.__name__)
        return None

    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_tencent_fail)
    monkeypatch.setattr(data_fetcher, "FETCH_RETRY_ATTEMPTS", 1)
    assert asyncio.run(data_fetcher._fetch_single_realtime_quote("510300")) is None
    assert calls == ["fetch_tencent_realtime_quote_sync"]

    # In akshare mode, Tencent failure falls back to Sina.
    calls.clear()
    sina_df = pd.DataFrame({"close": [4.05], "day": ["2026-12-22 14:50:00"]})

    async def fake_fallback(fn, *args, **kwargs):
        calls.append(fn.__name__)
        if fn.__name__ == "fetch_tencent_realtime_quote_sync":
            return None
        return sina_df

    monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "akshare")
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_fallback)
    fallback_quote = asyncio.run(data_fetcher._fetch_single_realtime_quote("510300"))
    assert fallback_quote == data_fetcher.RealtimeQuote(4.05, datetime(2026, 12, 22, 14, 50, tzinfo=TZ))
    assert fallback_quote.source == "sina"
    assert calls == ["fetch_tencent_realtime_quote_sync", "stock_zh_a_hist_min_sina"]


def test_post_close_confirmed_bar_avoids_false_degraded_from_settlement_quote(monkeypatch):
    _trading_day(monkeypatch)
    now = datetime(2026, 12, 22, 16, 40, tzinfo=TZ)
    settlement_quote = data_fetcher.RealtimeQuote(4.032, datetime(2026, 12, 22, 16, 14, 49, tzinfo=TZ))

    # Confirmed post-close bar fetched >= 15:00 -> OK (not degraded)
    confirmed = _history(["2026-12-21", "2026-12-22"], [4.065, 4.032], asof="2026-12-22")
    confirmed.attrs["fetched_at"] = "2026-12-22T16:35:00+08:00"
    res_ok = data_fetcher.build_indicator_close_series(confirmed, settlement_quote, now)
    assert not res_ok.degraded
    assert not res_ok.spot_used
    assert res_ok.current_price == 4.032
    assert res_ok.price_date.isoformat() == "2026-12-22"

    # Partial intraday bar fetched < 15:00 -> stays degraded
    partial = _history(["2026-12-21", "2026-12-22"], [4.065, 4.050], asof="2026-12-22")
    partial.attrs["fetched_at"] = "2026-12-22T14:55:00+08:00"
    res_partial = data_fetcher.build_indicator_close_series(partial, settlement_quote, now)
    assert res_partial.degraded
    assert not res_partial.spot_used

    # Missing today bar with 16:14 quote -> stays degraded
    yesterday = _history(["2026-12-21"], [4.065], asof="2026-12-22")
    yesterday.attrs["fetched_at"] = "2026-12-22T16:35:00+08:00"
    res_yday = data_fetcher.build_indicator_close_series(yesterday, settlement_quote, now)
    assert res_yday.degraded
    assert not res_yday.spot_used
    assert res_yday.current_price == 4.065
