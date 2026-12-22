# -*- coding: utf-8 -*-

import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import requests

from src import config, hithink_provider
from src.provider_calls import ProviderCallError

TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def _reset_hithink_state(monkeypatch):
    hithink_provider.reset_runtime_state()
    monkeypatch.setattr(config, "HITHINK_MAX_RETRIES", 3)
    monkeypatch.setattr(config, "HITHINK_RETRY_BASE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "HITHINK_MAX_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "HITHINK_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(config, "HITHINK_BASE_URL", "https://fuyao.aicubes.cn")
    monkeypatch.setattr(config, "ADMIN_USER_ID", 12345)
    yield
    hithink_provider.reset_runtime_state()


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("510300", "510300.SH"),
        ("600000", "600000.SH"),
        ("159905", "159905.SZ"),
        ("000001", "000001.SZ"),
        ("300750", "300750.SZ"),
        ("832566", "832566.BJ"),
        ("920001", "920001.BJ"),
        ("515180.sh", "515180.SH"),
        ("invalid", None),
        ("12345", None),
    ],
)
def test_to_hithink_code(code, expected):
    assert hithink_provider.to_hithink_code(code) == expected


@pytest.mark.parametrize(
    ("end_iso", "days", "is_etf", "expected_start", "expected_clamped"),
    [
        ("2026-12-22T16:40:00+08:00", 550, True, date(2025, 6, 20), False),
        ("2026-12-22T16:40:00+08:00", 1800, True, date(2022, 1, 17), False),
        ("2026-12-22T16:40:00+08:00", 1850, True, date(2021, 12, 23), True),
        ("2026-12-22T16:40:00+08:00", 2165, True, date(2021, 12, 23), True),
        ("2026-12-22T16:40:00+08:00", 2600, True, date(2021, 12, 23), True),
        # Leap-day boundary (5Y ETF and 10Y A-share)
        ("2024-02-29T15:00:00+08:00", 2000, True, date(2019, 3, 1), True),
        ("2024-02-29T15:00:00+08:00", 4000, False, date(2014, 3, 1), True),
        ("2026-12-22T16:40:00+08:00", 2600, False, date(2019, 11, 9), False),
    ],
)
def test_clamp_history_window(end_iso, days, is_etf, expected_start, expected_clamped):
    end_dt = datetime.fromisoformat(end_iso)
    start_dt, returned_end, clamped = hithink_provider.clamp_history_window(
        end_dt, days, is_etf=is_etf
    )
    assert start_dt.date() == expected_start
    assert clamped is expected_clamped
    assert start_dt.tzinfo == TZ
    assert returned_end == end_dt
    max_years = 5 if is_etf else 10
    assert start_dt.date() > hithink_provider._subtract_calendar_years(end_dt.date(), max_years)


def test_parse_historical_items_etf_and_ashare():
    etf_payload = {
        "code": 0,
        "data": {
            "adjust": None,
            "item": [
                {
                    "date_ms": int(datetime(2026, 12, 22, 0, 0, tzinfo=TZ).timestamp() * 1000),
                    "open_price": 4.06,
                    "high_price": 4.072,
                    "low_price": 4.027,
                    "close_price": 4.032,
                    "volume": 4840924500,
                    "turnover": 19559192000,
                },
                {
                    "date_ms": int(datetime(2026, 12, 21, 0, 0, tzinfo=TZ).timestamp() * 1000),
                    "open_price": 4.01,
                    "high_price": 4.08,
                    "low_price": 4.00,
                    "close_price": 4.065,
                    "volume": 3000000000,
                    "turnover": 12000000000,
                },
            ],
        },
    }
    df = hithink_provider.parse_historical_items(etf_payload, is_etf=True, expected_adjust="qfq")
    assert df is not None
    assert list(df.columns) == ["日期", "开盘", "最高", "最低", "收盘", "成交量", "成交额"]
    assert list(df["收盘"]) == [4.065, 4.032]
    assert hithink_provider.parse_historical_items(etf_payload, is_etf=True, expected_adjust="hfq") is None

    # A-share verifies exact adjust match
    ashare_payload = {
        "code": 0,
        "data": {
            "adjust": "forward",
            "item": etf_payload["data"]["item"],
        },
    }
    assert hithink_provider.parse_historical_items(ashare_payload, is_etf=False, expected_adjust="qfq") is not None
    assert hithink_provider.parse_historical_items(ashare_payload, is_etf=False, expected_adjust="hfq") is None

    # Duplicate dates are rejected
    dup_payload = {
        "code": 0,
        "data": {
            "adjust": None,
            "item": [etf_payload["data"]["item"][0], etf_payload["data"]["item"][0]],
        },
    }
    assert hithink_provider.parse_historical_items(dup_payload, is_etf=True, expected_adjust="qfq") is None

    # Non-positive close rejected
    bad_close = {
        "code": 0,
        "data": {
            "adjust": None,
            "item": [{**etf_payload["data"]["item"][0], "close_price": 0}],
        },
    }
    assert hithink_provider.parse_historical_items(bad_close, is_etf=True, expected_adjust="qfq") is None


def test_parse_ticker_search_name_disambiguates_000001_and_etf():
    payload_000001 = {
        "code": 0,
        "data": {
            "item": [
                {"thscode": "000001.CCI", "ticker": "000001", "name": "中证商品价格", "asset_type": "futures-commodity-index"},
                {"thscode": "000001.OF", "ticker": "000001", "name": "华夏成长", "asset_type": "fund-otc"},
                {"thscode": "000001.SZ", "ticker": "000001", "name": "平安银行", "asset_type": "a-share"},
            ]
        },
    }
    assert hithink_provider.parse_ticker_search_name(
        payload_000001, asset_code="000001", expected_thscode="000001.SZ", is_etf=False
    ) == "平安银行"

    payload_510300 = {
        "code": 0,
        "data": {
            "item": [
                {"thscode": "510300.SH", "ticker": "510300", "name": "沪深300ETF华泰柏瑞", "asset_type": "fund-etf"}
            ]
        },
    }
    assert hithink_provider.parse_ticker_search_name(
        payload_510300, asset_code="510300", expected_thscode="510300.SH", is_etf=True
    ) == "沪深300ETF华泰柏瑞"


@pytest.mark.parametrize(
    ("http_status", "payload", "headers", "expected_status"),
    [
        (429, {"code": 4001, "message": "Rate limit exceeded"}, {"Retry-After": "2"}, "rate_limited"),
        (200, {"code": 4001, "message": "Too many requests per second"}, None, "rate_limited"),
        (429, {"code": 4001, "message": "Daily quota exceeded"}, None, "daily_limited"),
        (200, {"code": 4001, "message": "已达当日请求上限"}, None, "daily_limited"),
        (429, {"code": 4001, "message": "limit"}, {"X-RateLimit-Remaining-Day": "0"}, "daily_limited"),
        (200, {"code": 3002, "message": "Data not ready"}, None, "data_not_ready"),
        (200, {"code": 1003, "message": "Parameter out of range"}, None, "client_error"),
        (200, {"code": 2001, "message": "Invalid key"}, None, "auth_error"),
        (401, {"code": 2002, "message": "Unauthorized"}, None, "auth_error"),
        (200, {"code": 3001, "message": "No permission"}, None, "client_error"),
        (200, {"code": 3004, "message": "Unsupported"}, None, "client_error"),
        (502, {"code": 5000, "message": "Bad gateway"}, None, "server_error"),
        (200, {"code": 5001, "message": "Internal error"}, None, "server_error"),
        (200, {"code": 0, "data": {}}, None, "ok"),
    ],
)
def test_classify_hithink_error_matrix(http_status, payload, headers, expected_status):
    status, _code, _retry = hithink_provider.classify_hithink_error(http_status, payload, headers)
    assert status == expected_status


def test_rate_limited_retries_with_bounded_backoff_and_succeeds(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(config, "HITHINK_MAX_RETRIES", 3)
    monkeypatch.setattr(config, "HITHINK_RETRY_BASE_DELAY_SECONDS", 1.0)
    monkeypatch.setattr(config, "HITHINK_MAX_RETRY_DELAY_SECONDS", 2.0)
    monkeypatch.setattr(hithink_provider.asyncio, "sleep", fake_sleep)

    results = iter([
        hithink_provider.HiThinkCallResult(
            ok=False, status="rate_limited", api_code=4001, http_status=429, retry_after_seconds=99.0
        ),
        hithink_provider.HiThinkCallResult(ok=True, status="ok", api_code=0, http_status=200, data="平安银行"),
    ])
    calls = []

    async def fake_run(fn, *args, timeout, proxy_active=False, hithink_active=False, **kwargs):
        calls.append((fn.__name__, proxy_active, hithink_active))
        return next(results)

    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)
    name = asyncio.run(hithink_provider.fetch_ticker_name("000001"))
    assert name == "平安银行"
    assert calls == [
        ("search_ticker_name_sync", False, True),
        ("search_ticker_name_sync", False, True),
    ]
    assert sleeps == [2.0]  # Retry-After=99 capped to max_delay=2.0


def test_daily_limited_stops_immediately_suppresses_until_next_day_and_alerts_once(monkeypatch, caplog):
    now = datetime(2026, 12, 22, 10, 0, tzinfo=TZ)
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(args)
        return hithink_provider.HiThinkCallResult(
            ok=False, status="daily_limited", api_code=4001, http_status=429
        )

    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)
    monkeypatch.setenv("HITHINK_API_KEY", "super-secret-hithink-key")

    assert asyncio.run(hithink_provider.fetch_ticker_name("510300", now=now)) is None
    assert len(calls) == 1
    assert hithink_provider.is_daily_limited(now)
    assert hithink_provider.get_daily_limit_until() == datetime(2026, 12, 23, 0, 0, tzinfo=TZ)

    # Subsequent same-day call is suppressed without spawning any worker.
    assert asyncio.run(hithink_provider.fetch_ticker_name("515180", now=datetime(2026, 12, 22, 23, 59, tzinfo=TZ))) is None
    assert len(calls) == 1

    # Admin notification deduped once per Shanghai day and contains no secret.
    sent = []
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: sent.append(kw["text"])))
    assert asyncio.run(hithink_provider.notify_hithink_daily_limit(bot, now=now)) is True
    assert asyncio.run(hithink_provider.notify_hithink_daily_limit(bot, now=now)) is False
    assert len(sent) == 1
    assert "super-secret-hithink-key" not in sent[0]
    assert "super-secret-hithink-key" not in caplog.text

    # Next Shanghai day after 00:00 resumes automatically.
    next_day = datetime(2026, 12, 23, 0, 0, tzinfo=TZ)
    assert not hithink_provider.is_daily_limited(next_day)
    asyncio.run(hithink_provider.fetch_ticker_name("510300", now=next_day))
    assert len(calls) == 2


@pytest.mark.parametrize("status", ["data_not_ready", "client_error", "auth_error", "invalid_response", "missing_key"])
def test_non_retryable_errors_stop_after_single_attempt(monkeypatch, status):
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(1)
        return hithink_provider.HiThinkCallResult(ok=False, status=status, api_code=3002, http_status=200)

    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)
    assert asyncio.run(hithink_provider.fetch_ticker_name("510300")) is None
    assert len(calls) == 1


@pytest.mark.parametrize("error_mode", ["server_error", "network_error", "timeout", "provider_error"])
def test_retryable_errors_respect_max_retries(monkeypatch, error_mode):
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(1)
        if error_mode == "timeout":
            raise asyncio.TimeoutError()
        if error_mode == "provider_error":
            raise ProviderCallError("数据源调用失败: ConnectionError")
        return hithink_provider.HiThinkCallResult(ok=False, status=error_mode, api_code=5000, http_status=503)

    monkeypatch.setattr(config, "HITHINK_MAX_RETRIES", 3)
    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)
    assert asyncio.run(hithink_provider.fetch_ticker_name("510300")) is None
    assert len(calls) == 3


def test_request_hithink_sync_never_leaks_api_key_on_error(monkeypatch):
    secret = "fuyao-ultra-secret-value-123"
    monkeypatch.setenv("HITHINK_API_KEY", secret)

    def boom(*args, **kwargs):
        raise requests.RequestException(f"failed with header X-api-key={secret}")

    monkeypatch.setattr(hithink_provider.requests, "get", boom)
    result = hithink_provider.search_ticker_name_sync("510300")
    assert not result.ok
    assert result.status == "network_error"
    assert secret not in repr(result)


def test_request_hithink_sync_missing_key(monkeypatch):
    monkeypatch.delenv("HITHINK_API_KEY", raising=False)
    monkeypatch.delenv("HITHINK_API_KEY_FILE", raising=False)
    result = hithink_provider.search_ticker_name_sync("510300")
    assert not result.ok
    assert result.status == "missing_key"


def test_late_concurrent_success_does_not_clear_active_daily_limit(monkeypatch):
    now = datetime(2026, 12, 22, 10, 0, tzinfo=TZ)
    started = asyncio.Event()
    release_b = asyncio.Event()
    calls = []

    async def fake_run(fn, code, *args, **kwargs):
        calls.append(code)
        if code == "510300":
            started.set()
            await release_b.wait()
            return hithink_provider.HiThinkCallResult(
                ok=True, status="ok", api_code=0, http_status=200, data="沪深300ETF"
            )
        return hithink_provider.HiThinkCallResult(
            ok=False, status="daily_limited", api_code=4001, http_status=429
        )

    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)

    async def exercise():
        task_b = asyncio.create_task(hithink_provider.fetch_ticker_name("510300", now=now))
        await started.wait()
        res_a = await hithink_provider.fetch_ticker_name("515180", now=now)
        assert res_a is None
        assert hithink_provider.is_daily_limited(now) is True
        release_b.set()
        res_b = await task_b
        assert res_b == "沪深300ETF"

    asyncio.run(exercise())
    assert hithink_provider.is_daily_limited(now) is True
    assert hithink_provider.get_runtime_status(now)["daily_limited"] is True


def test_retry_loop_rechecks_daily_limit_before_next_attempt(monkeypatch):
    now = datetime(2026, 12, 22, 10, 0, tzinfo=TZ)
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(1)
        return hithink_provider.HiThinkCallResult(
            ok=False, status="server_error", api_code=5000, http_status=503
        )

    async def fake_sleep(_delay):
        # Concurrent request triggers daily limit while this call backs off.
        hithink_provider.mark_daily_limited(now)

    monkeypatch.setattr(config, "HITHINK_MAX_RETRIES", 3)
    monkeypatch.setattr(hithink_provider, "run_provider_call", fake_run)
    monkeypatch.setattr(hithink_provider.asyncio, "sleep", fake_sleep)

    assert asyncio.run(hithink_provider.fetch_ticker_name("510300", now=now)) is None
    assert len(calls) == 1
    assert hithink_provider.is_daily_limited(now) is True


@pytest.mark.parametrize(
    ("status_code", "headers", "expected_status", "expected_retry_after"),
    [
        (429, {"x-ratelimit-remaining-day": "0"}, "daily_limited", None),
        (429, {"retry-after": "3"}, "rate_limited", 3.0),
        (502, {}, "server_error", None),
        (503, {"Retry-After": "2"}, "server_error", 2.0),
        (401, {}, "auth_error", None),
        (404, {}, "client_error", None),
        (200, {}, "invalid_response", None),
    ],
)
def test_non_json_http_responses_are_classified_by_status_and_headers(
    monkeypatch, status_code, headers, expected_status, expected_retry_after
):
    monkeypatch.setenv("HITHINK_API_KEY", "dummy-key")

    class FakeResponse:
        def __init__(self):
            self.status_code = status_code
            self.headers = headers

        def json(self):
            raise ValueError("not JSON")

    monkeypatch.setattr(hithink_provider.requests, "get", lambda *a, **kw: FakeResponse())
    result = hithink_provider.search_ticker_name_sync("510300")
    assert not result.ok
    assert result.status == expected_status
    assert result.http_status == status_code
    assert result.retry_after_seconds == expected_retry_after
