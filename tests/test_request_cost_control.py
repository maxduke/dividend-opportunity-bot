import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd


def _enable_paid_proxy(monkeypatch, data_fetcher):
    """Keep request-cost tests focused on routing, not global health state."""
    monkeypatch.setattr(data_fetcher, "check_proxy_balance_async", AsyncMock(
        return_value=SimpleNamespace(state="POSITIVE")
    ))
    monkeypatch.setattr(data_fetcher, "proxy_patch_active", lambda: True)


def test_proxy_disables_application_level_eastmoney_retries(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    assert data_fetcher._em_retry_attempts() == 1


def test_proxy_history_prefers_sina_and_skips_eastmoney(monkeypatch):
    from src import data_fetcher

    calls = []
    history = pd.DataFrame(
        {
            "日期": pd.date_range("2025-01-01", periods=300),
            "收盘": [100.0] * 300,
        }
    )

    async def fake_call(function, *args, **kwargs):
        calls.append(function.__name__)
        return history.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    _enable_paid_proxy(monkeypatch, data_fetcher)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("000001", 550))

    assert result is not None
    assert "stock_zh_a_hist_sina" in calls
    assert "stock_zh_a_hist_em" not in calls


def test_adjusted_etf_history_uses_one_eastmoney_call(monkeypatch):
    from src import data_fetcher

    calls = []
    history = pd.DataFrame(
        {
            "日期": pd.date_range("2025-01-01", periods=300),
            "收盘": [100.0] * 300,
        }
    )

    async def fake_call(function, *args, **kwargs):
        calls.append(function.__name__)
        return history.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    _enable_paid_proxy(monkeypatch, data_fetcher)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("510300", 550))

    assert result is not None
    assert calls.count("fund_etf_hist_em") == 1
    assert calls.count("fund_etf_hist_sina") == 0
    assert result.attrs["price_basis"] == "qfq"
    assert result.attrs["price_basis_asof"] == datetime.now(
        data_fetcher.SHANGHAI_TZ
    ).date().isoformat()


def test_history_price_adjust_is_forwarded_and_tagged(monkeypatch):
    from src import data_fetcher

    calls = []
    history = pd.DataFrame(
        {
            "日期": pd.date_range("2025-01-01", periods=300),
            "收盘": [100.0] * 300,
        }
    )

    async def fake_call(function, *args, **kwargs):
        calls.append((function.__name__, kwargs))
        return history.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    _enable_paid_proxy(monkeypatch, data_fetcher)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("510300", 550, price_adjust="hfq"))

    assert result.attrs["price_basis"] == "hfq"
    assert calls == [("fund_etf_hist_em", {
        "symbol": "510300",
        "period": "daily",
        "start_date": calls[0][1]["start_date"],
        "end_date": calls[0][1]["end_date"],
        "adjust": "hfq",
        "timeout_seconds": data_fetcher.AKSHARE_PROXY_CALL_TIMEOUT_SECONDS,
    })]


def test_adjusted_etf_sina_fallback_is_marked_unadjusted(monkeypatch):
    from src import data_fetcher

    history = pd.DataFrame(
        {
            "日期": pd.date_range("2025-01-01", periods=300),
            "收盘": [100.0] * 300,
        }
    )

    async def fake_call(function, *args, **kwargs):
        if function.__name__ == "fund_etf_hist_em":
            return None
        return history.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    _enable_paid_proxy(monkeypatch, data_fetcher)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("510300", 550))

    assert result.attrs["price_basis"] == "unadjusted_fallback"
    assert result.attrs["price_basis_asof"] == datetime.now(
        data_fetcher.SHANGHAI_TZ
    ).date().isoformat()


def test_runtime_zero_balance_skips_paid_etf_request(monkeypatch):
    from src import data_fetcher

    calls = []
    raw = pd.DataFrame(
        {
            "日期": pd.date_range("2025-01-01", periods=300),
            "收盘": [100.0] * 300,
        }
    )

    async def fake_call(function, *args, **kwargs):
        calls.append(function.__name__)
        return raw.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    monkeypatch.setattr(
        data_fetcher,
        "check_proxy_balance_async",
        AsyncMock(return_value=SimpleNamespace(state="NO_BALANCE_OR_INVALID")),
    )
    monkeypatch.setattr(data_fetcher, "proxy_patch_active", lambda: True)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("510300", 550))

    assert "fund_etf_hist_em" not in calls
    assert calls == ["fund_etf_hist_sina"]
    assert result.attrs["price_basis"] == "unadjusted_fallback"


def _history_frame(*, basis, asof, rows=369):
    frame = pd.DataFrame(
        {
            "收盘": [100.0] * rows,
        },
        index=pd.bdate_range(end="2026-08-21", periods=rows),
    )
    frame.attrs.update(
        technical_history_days=550,
        price_basis=basis,
        price_basis_asof=asof,
    )
    return frame


def test_runtime_history_requires_current_qfq_basis():
    from src import data_fetcher

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    raw = _history_frame(basis="unadjusted_fallback", asof="2026-08-24")
    stale_qfq = _history_frame(basis="qfq", asof="2026-08-23")
    current_qfq = _history_frame(basis="qfq", asof="2026-08-24")

    assert not data_fetcher.runtime_history_is_usable(raw, 550, now)
    assert not data_fetcher.runtime_history_is_usable(stale_qfq, 550, now)
    assert data_fetcher.runtime_history_is_usable(current_qfq, 550, now)


def test_raw_fallback_is_retained_but_marks_history_failure(monkeypatch):
    from src import data_fetcher

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    raw = _history_frame(basis="unadjusted_fallback", asof="2026-08-24")
    fetch = AsyncMock(return_value=raw)
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch)
    context = SimpleNamespace(bot_data={})

    result = asyncio.run(data_fetcher.get_history_data_cached(context, "510300", 550, now))

    assert result is raw
    assert context.bot_data[data_fetcher.KEY_HIST_CACHE]["510300"] is raw
    assert context.bot_data[data_fetcher.KEY_HIST_FAILURE_CACHE]["510300"] == now


def test_raw_fallback_cooldown_skips_provider_call(monkeypatch):
    from src import data_fetcher

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    raw = _history_frame(basis="unadjusted_fallback", asof="2026-08-24")
    fetch = AsyncMock(return_value=raw)
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch)
    monkeypatch.setattr(data_fetcher, "HISTORY_FAILURE_COOLDOWN_MINUTES", 30)
    context = SimpleNamespace(bot_data={})

    asyncio.run(data_fetcher.get_history_data_cached(context, "510300", 550, now))
    result = asyncio.run(
        data_fetcher.get_history_data_cached(
            context, "510300", 550, now + timedelta(minutes=5)
        )
    )

    assert result is raw
    fetch.assert_awaited_once()


def test_history_cache_single_flight_for_same_asset(monkeypatch):
    from src import data_fetcher

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    history = pd.DataFrame(
        {"收盘": [100.0] * 300},
        index=pd.date_range("2025-01-01", periods=300),
    )
    history.attrs.update(
        technical_history_days=550,
        price_basis="qfq",
        price_basis_asof="2026-08-24",
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(*args, **kwargs):
        entered.set()
        await release.wait()
        return history

    fetch_mock = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch_mock)
    context = SimpleNamespace(bot_data={})

    async def exercise():
        first = asyncio.create_task(
            data_fetcher.get_history_data_cached(context, "510300", 550, now)
        )
        await entered.wait()
        second = asyncio.create_task(
            data_fetcher.get_history_data_cached(context, "510300", 550, now)
        )
        release.set()
        return await asyncio.gather(first, second)

    first, second = asyncio.run(exercise())
    assert first is history and second is history
    fetch_mock.assert_awaited_once()


def test_realtime_quote_failures_are_tracked_per_asset_and_notified_once(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", 12345)
    quote = data_fetcher.RealtimeQuote(1.0)
    fetch = AsyncMock(side_effect=[None, None, None, quote, None, quote, None, None])
    monkeypatch.setattr(data_fetcher, "_fetch_single_realtime_quote", fetch)
    send_message = AsyncMock(side_effect=[RuntimeError("telegram down"), None, None])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})

    async def exercise():
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300", "000922"])
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300", "000922"])
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])

    asyncio.run(exercise())

    assert send_message.await_count == 3
    assert "510300" in send_message.await_args.kwargs["text"]
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_COUNTS] == {"510300": 2}
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED] == {"510300": True}


def test_realtime_quote_failure_alert_is_sent_in_bounded_batches(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", 12345)
    monkeypatch.setattr(
        data_fetcher, "_fetch_single_realtime_quote", AsyncMock(return_value=None)
    )
    send_message = AsyncMock()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    codes = [f"{code:06d}" for code in range(200)]

    asyncio.run(data_fetcher._fetch_all_realtime_quotes(context, codes))

    assert send_message.await_count > 1
    assert all(
        len(call.kwargs["text"]) <= 3800 for call in send_message.await_args_list
    )


def test_realtime_quote_failure_alert_resumes_after_partial_delivery(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", 12345)
    monkeypatch.setattr(
        data_fetcher, "_fetch_single_realtime_quote", AsyncMock(return_value=None)
    )
    send_message = AsyncMock(side_effect=[None, RuntimeError("telegram down"), None])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    codes = [f"{code:06d}" for code in range(75)]

    async def exercise():
        await data_fetcher._fetch_all_realtime_quotes(context, codes)
        assert len(context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED]) == 50
        await data_fetcher._fetch_all_realtime_quotes(context, codes)

    asyncio.run(exercise())

    assert send_message.await_count == 3
    assert len(context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED]) == 75


def test_recovered_quote_is_not_remarked_notified_after_alert_send(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", 12345)
    monkeypatch.setattr(
        data_fetcher, "_fetch_single_realtime_quote", AsyncMock(return_value=None)
    )
    context = SimpleNamespace(bot_data={})

    async def recover_during_send(*args, **kwargs):
        if send_message.await_count == 1:
            context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_COUNTS].pop("510300")
            context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED].pop("510300", None)

    send_message = AsyncMock(side_effect=recover_during_send)
    context.bot = SimpleNamespace(send_message=send_message)

    async def exercise():
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        assert "510300" not in context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED]
        await data_fetcher._fetch_all_realtime_quotes(context, ["510300"])

    asyncio.run(exercise())

    assert send_message.await_count == 2
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED] == {"510300": True}


def test_concurrent_quote_failures_send_one_admin_alert(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", 12345)
    monkeypatch.setattr(
        data_fetcher, "_fetch_single_realtime_quote", AsyncMock(return_value=None)
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_send(*args, **kwargs):
        entered.set()
        await release.wait()

    send_message = AsyncMock(side_effect=blocking_send)
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})

    async def exercise():
        first = asyncio.create_task(
            data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        )
        await entered.wait()
        second = asyncio.create_task(
            data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(exercise())

    send_message.assert_awaited_once()
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_COUNTS] == {"510300": 2}
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED] == {"510300": True}


def test_overlapping_quote_fetches_preserve_observation_order(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(data_fetcher, "FETCH_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(data_fetcher, "ADMIN_USER_ID", None)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch_quote(code):
        if not entered.is_set():
            entered.set()
            await release.wait()
            return None
        return data_fetcher.RealtimeQuote(1.0)

    monkeypatch.setattr(data_fetcher, "_fetch_single_realtime_quote", fetch_quote)
    context = SimpleNamespace(bot_data={})

    async def exercise():
        first = asyncio.create_task(
            data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        )
        await entered.wait()
        second = asyncio.create_task(
            data_fetcher._fetch_all_realtime_quotes(context, ["510300"])
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(exercise())

    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_COUNTS] == {}
    assert context.bot_data[data_fetcher.KEY_QUOTE_FAILURE_NOTIFIED] == {}


def test_qfq_retry_replaces_raw_fallback_and_clears_failure(monkeypatch):
    from src import data_fetcher

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    raw = _history_frame(basis="unadjusted_fallback", asof="2026-08-24")
    qfq = _history_frame(basis="qfq", asof="2026-08-24")
    fetch = AsyncMock(side_effect=[raw, qfq])
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch)
    monkeypatch.setattr(data_fetcher, "HISTORY_FAILURE_COOLDOWN_MINUTES", 30)
    context = SimpleNamespace(bot_data={})

    asyncio.run(data_fetcher.get_history_data_cached(context, "510300", 550, now))
    result = asyncio.run(
        data_fetcher.get_history_data_cached(
            context, "510300", 550, now + timedelta(minutes=31)
        )
    )

    assert result is qfq
    assert context.bot_data[data_fetcher.KEY_HIST_CACHE]["510300"] is qfq
    assert "510300" not in context.bot_data[data_fetcher.KEY_HIST_FAILURE_CACHE]
    assert fetch.await_count == 2


def test_failed_history_is_not_retried_during_cooldown(monkeypatch):
    from src import data_fetcher

    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch)
    monkeypatch.setattr(data_fetcher, "HISTORY_FAILURE_COOLDOWN_MINUTES", 30)
    context = SimpleNamespace(bot_data={})
    now = datetime.fromisoformat("2026-08-13T10:00:00+08:00")

    first = asyncio.run(data_fetcher.get_history_data_cached(context, "510300", 550, now))
    second = asyncio.run(
        data_fetcher.get_history_data_cached(
            context,
            "510300",
            550,
            datetime.fromisoformat("2026-08-13T10:05:00+08:00"),
        )
    )

    assert first is None and second is None
    fetch.assert_awaited_once()


def test_proxy_mode_does_not_call_unproxyable_etf_name_endpoint(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(
        data_fetcher,
        "_call_akshare",
        AsyncMock(side_effect=AssertionError("fund_name_em must not be called")),
    )
    context = SimpleNamespace(bot_data={})

    name = asyncio.run(data_fetcher.get_asset_name_with_cache("510300", context))

    assert name == "资产_510300"


def test_unusable_proxy_does_not_call_stock_name_endpoint(monkeypatch):
    from src import data_fetcher

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    monkeypatch.setattr(data_fetcher, "REQUEST_INTERVAL_SECONDS", 0)
    active = False
    monkeypatch.setattr(data_fetcher, "proxy_patch_active", lambda: active)
    balance_check = AsyncMock(
        return_value=SimpleNamespace(state="NO_BALANCE_OR_INVALID")
    )
    monkeypatch.setattr(data_fetcher, "check_proxy_balance_async", balance_check)
    monkeypatch.setattr(
        data_fetcher,
        "_call_akshare",
        AsyncMock(side_effect=AssertionError("stock name endpoint must not be called")),
    )

    name = asyncio.run(
        data_fetcher.get_asset_name_with_cache(
            "600000", SimpleNamespace(bot_data={})
        )
    )

    assert name == "资产_600000"
    balance_check.assert_not_awaited()

    active = True
    name = asyncio.run(
        data_fetcher.get_asset_name_with_cache(
            "600001", SimpleNamespace(bot_data={})
        )
    )

    assert name == "资产_600001"
    balance_check.assert_awaited_once()


def test_fresh_persisted_valuation_skips_network(monkeypatch):
    from src import valuation_fetcher

    latest = {
        "benchmark_code": "000922",
        "valuation_date": "2026-08-13",
        "fetched_at": datetime.now(valuation_fetcher.SHANGHAI_TZ).isoformat(),
        "dividend_yield1": 5.0,
        "dividend_yield2": 5.2,
    }
    fetch = AsyncMock(side_effect=AssertionError("network fetch should be skipped"))
    monkeypatch.setattr(valuation_fetcher, "get_latest_valuation", lambda code: latest)
    monkeypatch.setattr(valuation_fetcher, "fetch_csi_valuation", fetch)

    result = asyncio.run(valuation_fetcher.get_cached_valuation("000922", {}))

    assert result == latest
    fetch.assert_not_awaited()


def test_failed_valuation_refresh_is_not_repeated_during_cooldown(monkeypatch):
    from src import valuation_fetcher

    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(valuation_fetcher, "get_latest_valuation", lambda code: None)
    monkeypatch.setattr(valuation_fetcher, "fetch_csi_valuation", fetch)
    bot_data = {}

    assert asyncio.run(valuation_fetcher.get_cached_valuation("000922", bot_data)) is None
    assert asyncio.run(valuation_fetcher.get_cached_valuation("000922", bot_data)) is None
    fetch.assert_awaited_once()


def test_failed_valuation_refresh_retries_after_failure_cooldown(monkeypatch):
    from src import valuation_fetcher

    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(valuation_fetcher, "get_latest_valuation", lambda code: None)
    monkeypatch.setattr(valuation_fetcher, "fetch_csi_valuation", fetch)
    first_now = datetime(2026, 8, 24, 10, 0, tzinfo=valuation_fetcher.SHANGHAI_TZ)
    monkeypatch.setattr(valuation_fetcher, "_now", lambda: first_now)
    bot_data = {}

    assert asyncio.run(valuation_fetcher.get_cached_valuation("000922", bot_data)) is None
    monkeypatch.setattr(
        valuation_fetcher,
        "_now",
        lambda: first_now + valuation_fetcher.PROVIDER_FAILURE_COOLDOWN + timedelta(seconds=1),
    )
    assert asyncio.run(valuation_fetcher.get_cached_valuation("000922", bot_data)) is None
    assert fetch.await_count == 2


def test_fresh_persisted_bond_skips_network(monkeypatch):
    from src import valuation_fetcher

    latest = {
        "yield_date": datetime.now(valuation_fetcher.SHANGHAI_TZ).date().isoformat(),
        "fetched_at": datetime.now(valuation_fetcher.SHANGHAI_TZ).isoformat(),
        "cn10y": 1.82,
        "source": "chinabond",
    }
    fetch = AsyncMock(side_effect=AssertionError("network fetch should be skipped"))
    monkeypatch.setattr(
        valuation_fetcher,
        "latest_bond_on_or_before",
        lambda target_date, max_gap_days: latest,
    )
    monkeypatch.setattr(valuation_fetcher, "fetch_cn10y", fetch)

    result = asyncio.run(valuation_fetcher.get_cached_cn10y({}))

    assert result == latest
    fetch.assert_not_awaited()


def test_failed_bond_refresh_retries_after_failure_cooldown(monkeypatch):
    from src import valuation_fetcher

    fetch = AsyncMock(return_value=(None, "sina"))
    monkeypatch.setattr(valuation_fetcher, "latest_bond_on_or_before", lambda *args, **kwargs: None)
    monkeypatch.setattr(valuation_fetcher, "fetch_cn10y", fetch)
    first_now = datetime(2026, 8, 24, 10, 0, tzinfo=valuation_fetcher.SHANGHAI_TZ)
    monkeypatch.setattr(valuation_fetcher, "_now", lambda: first_now)
    bot_data = {}

    assert asyncio.run(valuation_fetcher.get_cached_cn10y(bot_data)) is None
    assert asyncio.run(valuation_fetcher.get_cached_cn10y(bot_data)) is None
    assert fetch.await_count == 1

    monkeypatch.setattr(
        valuation_fetcher,
        "_now",
        lambda: first_now + valuation_fetcher.PROVIDER_FAILURE_COOLDOWN + timedelta(seconds=1),
    )
    assert asyncio.run(valuation_fetcher.get_cached_cn10y(bot_data)) is None
    assert fetch.await_count == 2


def test_name_provider_exception_retries_then_uses_code(monkeypatch):
    from src import data_fetcher
    monkeypatch.setattr(data_fetcher, 'ENABLE_AKSHARE_PROXY_PATCH', False)
    monkeypatch.setattr(data_fetcher, 'REQUEST_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(data_fetcher, 'FETCH_RETRY_DELAY_SECONDS', 0)
    monkeypatch.setattr(data_fetcher, 'FETCH_RETRY_ATTEMPTS', 2)
    provider = AsyncMock(side_effect=ConnectionError('name unavailable'))
    monkeypatch.setattr(data_fetcher, '_call_akshare', provider)
    context = SimpleNamespace(bot_data={})
    assert asyncio.run(data_fetcher.get_asset_name_with_cache('515180', context)) == '资产_515180'
    assert provider.await_count == 2
    assert asyncio.run(data_fetcher.get_asset_name_with_cache('515180', context)) == '资产_515180'
    assert provider.await_count == 2


def test_proxy_stock_short_history_does_not_retry_sina_twice(monkeypatch):
    from src import data_fetcher

    calls = []
    short_history = pd.DataFrame(
        {"日期": pd.date_range("2026-01-01", periods=100), "收盘": [10.0] * 100}
    )

    async def fake_call(function, *args, **kwargs):
        calls.append(function.__name__)
        return short_history.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", True)
    monkeypatch.setattr(data_fetcher, "FETCH_RETRY_DELAY_SECONDS", 0)
    _enable_paid_proxy(monkeypatch, data_fetcher)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("600000", 550))

    assert result is not None
    assert calls == ["stock_zh_a_hist_sina", "stock_zh_a_hist_em"]


def test_partial_qfq_etf_history_is_not_overwritten_by_unadjusted_sina(monkeypatch):
    from src import data_fetcher

    calls = []
    partial_qfq = pd.DataFrame(
        {"日期": pd.date_range("2025-10-01", periods=210), "收盘": [1.5] * 210}
    )

    async def fake_call(function, *args, **kwargs):
        calls.append(function.__name__)
        return partial_qfq.copy()

    monkeypatch.setattr(data_fetcher, "ENABLE_AKSHARE_PROXY_PATCH", False)
    monkeypatch.setattr(data_fetcher, "_call_akshare", fake_call)

    result = asyncio.run(data_fetcher.get_history_data("515180", 550))

    assert result is not None
    assert calls == ["fund_etf_hist_em"]
    assert result.attrs["price_basis"] == "qfq"


def test_bond_cache_avoids_refetch_during_long_holiday_window(monkeypatch):
    from src import valuation_fetcher

    now = datetime(2026, 10, 8, 10, 0, tzinfo=valuation_fetcher.SHANGHAI_TZ)
    old_row = {
        "yield_date": "2026-09-29",
        "fetched_at": now.isoformat(),
        "cn10y": 1.80,
        "source": "chinabond",
    }
    frame = pd.DataFrame({"日期": [pd.Timestamp("2026-09-29").date()], "cn10y": [1.80]})
    fetch = AsyncMock(return_value=(frame, "chinabond"))
    monkeypatch.setattr(valuation_fetcher, "_now", lambda: now)
    monkeypatch.setattr(valuation_fetcher, "fetch_cn10y", fetch)
    monkeypatch.setattr(valuation_fetcher, "persist_bond_rows", lambda *args, **kwargs: 1)
    monkeypatch.setattr(
        valuation_fetcher,
        "latest_bond_on_or_before",
        lambda target_date, max_gap_days=7: None if max_gap_days <= 7 else old_row,
    )
    bot_data = {}

    first = asyncio.run(valuation_fetcher.get_cached_cn10y(bot_data))
    second = asyncio.run(valuation_fetcher.get_cached_cn10y(bot_data))

    assert first == old_row and second == old_row
    fetch.assert_awaited_once()


def test_long_history_single_flight_and_bounded_extension_and_short_cache_protection(monkeypatch):
    from src import data_fetcher
    from src.market import CHINA_CALENDAR

    now = datetime.fromisoformat("2026-12-04T14:50:00+08:00")
    dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2020-01-01", end_date="2026-12-04")]

    # 1. Single-flight + bounded extension once when <1008 bars near start date.
    short_df = pd.DataFrame({"收盘": [1.5] * 800}, index=pd.DatetimeIndex(dates[-800:]))
    short_df.attrs.update(
        technical_history_days=1800,
        price_basis="qfq",
        price_basis_asof="2026-12-04",
    )
    long_df = pd.DataFrame({"收盘": [1.5] * 1100}, index=pd.DatetimeIndex(dates[-1100:]))
    long_df.attrs.update(
        technical_history_days=2165,
        price_basis="qfq",
        price_basis_asof="2026-12-04",
    )
    # Force earliest_d within 30 days of (now - 1800 days) on first call to trigger single extension.
    first_df = pd.DataFrame({"收盘": [1.5] * 800}, index=pd.DatetimeIndex(dates[-1150:-350]))
    first_df.attrs.update(
        technical_history_days=1800,
        price_basis="qfq",
        price_basis_asof="2026-12-04",
    )
    # Replace end date with current date while keeping start near -1800d (e.g. gapless recent 800? use exact 800 bars starting 2022-01-04)
    # Actually just ensure history_dates_are_current is True on first_df by taking dates[-800:] and days=1200!
    calls = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_get_history(asset_code, days, price_adjust="qfq"):
        calls.append((asset_code, days, price_adjust))
        if len(calls) == 1:
            entered.set()
            await release.wait()
            df = short_df.copy()
            df.attrs.update(technical_history_days=days, price_basis="qfq", price_basis_asof="2026-12-04")
            return df
        df = long_df.copy()
        df.attrs.update(technical_history_days=days, price_basis="qfq", price_basis_asof="2026-12-04")
        return df

    monkeypatch.setattr(data_fetcher, "TECHNICAL_HISTORY_DAYS", 550)
    monkeypatch.setattr(data_fetcher, "get_history_data", fake_get_history)
    context = SimpleNamespace(bot_data={})

    async def run_concurrent():
        # Set days matching earliest date of short_df so bounded extension triggers once.
        span_days = (now.date() - dates[-800]).days + 5
        t1 = asyncio.create_task(data_fetcher.get_long_history_data_cached(context, "515450", span_days, now))
        await entered.wait()
        t2 = asyncio.create_task(data_fetcher.get_long_history_data_cached(context, "515450", span_days, now))
        release.set()
        return await asyncio.gather(t1, t2)

    r1, r2 = asyncio.run(run_concurrent())
    assert len(calls) == 2
    assert r1 is r2
    assert len(r1) == 1100
    # Valid long qfq populates short cache as well so normal V2 doesn't refetch.
    assert context.bot_data[data_fetcher.KEY_HIST_CACHE]["515450"] is r1

    # 2. Failed/invalid extended history must NOT overwrite valid short cache and enters cooldown.
    valid_short = pd.DataFrame({"收盘": [1.5] * 300}, index=pd.DatetimeIndex(dates[-300:]))
    valid_short.attrs.update(technical_history_days=550, price_basis="qfq", price_basis_asof="2026-12-04")
    ctx2 = SimpleNamespace(bot_data={
        data_fetcher.KEY_CACHE_DATE: "2026-12-04",
        data_fetcher.KEY_HIST_CACHE: {"515180": valid_short},
    })
    bad_long = pd.DataFrame({"收盘": [1.5] * 300}, index=pd.DatetimeIndex(dates[-300:]))
    bad_long.attrs.update(technical_history_days=1800, price_basis="unadjusted_fallback", price_basis_asof="2026-12-04")
    fail_fetch = AsyncMock(return_value=bad_long)
    monkeypatch.setattr(data_fetcher, "get_history_data", fail_fetch)

    res_fail = asyncio.run(data_fetcher.get_long_history_data_cached(ctx2, "515180", 1800, now))
    assert res_fail is None
    assert ctx2.bot_data[data_fetcher.KEY_HIST_CACHE]["515180"] is valid_short
    assert "515180" in ctx2.bot_data[data_fetcher.KEY_LONG_HIST_FAILURE_CACHE]
    # Cooldown prevents immediate retry
    res_cd = asyncio.run(data_fetcher.get_long_history_data_cached(ctx2, "515180", 1800, now + timedelta(minutes=5)))
    assert res_cd is None
    fail_fetch.assert_awaited_once()


def test_history_cache_isolates_providers_and_rejects_partial_replacement(monkeypatch, tmp_path):
    from src import data_fetcher, database
    from src.market import CHINA_CALENDAR

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "provider_iso.db"))
    database.db_init()
    try:
        now = datetime.fromisoformat("2026-12-22T16:40:00+08:00")
        dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2024-01-01", end_date="2026-12-22")]

        def _make_df(count, provider, price=4.0):
            df = pd.DataFrame(
                {"收盘": [price] * count, "开盘": [price] * count, "最高": [price] * count, "最低": [price] * count},
                index=pd.DatetimeIndex(dates[-count:]),
            )
            df.attrs.update(
                technical_history_days=550,
                requested_history_days=550,
                price_basis="qfq",
                price_basis_asof="2026-12-22",
                provider=provider,
                source=provider,
                fetched_at=now.isoformat(),
                series_fingerprint=f"fp_{provider}_{count}",
            )
            return df

        full_ak = _make_df(350, "akshare", price=4.0)
        full_ht = _make_df(350, "hithink", price=4.1)
        partial_ht = _make_df(260, "hithink", price=4.2)  # < 90% of 350 -> rejected

        # 1. Populate akshare cache
        monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "akshare")
        monkeypatch.setattr(data_fetcher, "get_history_data", AsyncMock(return_value=full_ak))
        ctx = SimpleNamespace(bot_data={})
        res_ak = asyncio.run(data_fetcher.get_history_data_cached(ctx, "510300", 550, now))
        assert res_ak.attrs["provider"] == "akshare"

        # 2. Switch to hithink: must NOT reuse akshare memory or SQLite cache!
        monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "hithink")
        ht_fetch = AsyncMock(return_value=full_ht)
        monkeypatch.setattr(data_fetcher, "get_history_data", ht_fetch)
        monkeypatch.setattr(data_fetcher.hithink_provider, "notify_hithink_daily_limit", AsyncMock())
        res_ht = asyncio.run(data_fetcher.get_history_data_cached(ctx, "510300", 550, now))
        assert res_ht.attrs["provider"] == "hithink"
        ht_fetch.assert_awaited_once()

        # 3. Force /refresh and simulate partial/truncated return: old SQLite & memory cache must stay intact!
        ctx.bot_data[data_fetcher.KEY_CACHE_REFRESHED_AT] = now + timedelta(minutes=1)
        ctx.bot_data[data_fetcher.KEY_HIST_CACHE] = {}
        monkeypatch.setattr(data_fetcher, "get_history_data", AsyncMock(return_value=partial_ht))
        res_after_partial = asyncio.run(
            data_fetcher.get_history_data_cached(ctx, "510300", 550, now + timedelta(minutes=2))
        )
        assert res_after_partial is None
        meta, bars = database.load_price_history_cache("510300", "hithink", "short")
        assert meta["obs_count"] == 350
        assert len(bars) == 350

        # 4. Restart with clean memory (same day, no refresh marker) loads validated hithink cache from SQLite.
        fresh_ctx = SimpleNamespace(bot_data={})
        no_call = AsyncMock(side_effect=AssertionError("must hit persisted SQLite cache"))
        monkeypatch.setattr(data_fetcher, "get_history_data", no_call)
        res_reloaded = asyncio.run(data_fetcher.get_history_data_cached(fresh_ctx, "510300", 550, now + timedelta(minutes=3)))
        assert res_reloaded is not None
        assert res_reloaded.attrs["provider"] == "hithink"
        assert len(res_reloaded) == 350
    finally:
        database.db_close()


def test_hithink_etf_long_history_skips_redundant_extension_and_no_akshare_fallback(monkeypatch):
    from src import data_fetcher
    from src.market import CHINA_CALENDAR

    now = datetime.fromisoformat("2026-12-22T16:40:00+08:00")
    dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2022-01-01", end_date="2026-12-22")]
    df_900 = pd.DataFrame({"收盘": [1.5] * 900}, index=pd.DatetimeIndex(dates[-900:]))
    df_900.attrs.update(
        technical_history_days=1800,
        requested_history_days=1800,
        window_clamped=True,
        price_basis="qfq",
        price_basis_asof="2026-12-22",
        provider="hithink",
        source="hithink",
        fetched_at=now.isoformat(),
    )
    calls = []

    async def fake_hist(code, days, price_adjust="qfq"):
        calls.append((code, days))
        return df_900

    monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "hithink")
    with monkeypatch.context() as m:
        m.setattr(data_fetcher, "get_history_data", fake_hist)
        m.setattr(data_fetcher.hithink_provider, "notify_hithink_daily_limit", AsyncMock())
        ctx = SimpleNamespace(bot_data={})
        res = asyncio.run(data_fetcher.get_long_history_data_cached(ctx, "515450", 1800, now))
    assert res is not None
    assert len(calls) == 1  # window_clamped=True skips redundant second call

    # Fail-closed: hithink history & name failure never fall back to AKShare/Sina.
    with monkeypatch.context() as m:
        m.setattr(
            data_fetcher,
            "_call_akshare",
            AsyncMock(side_effect=AssertionError("must never call AKShare in hithink mode")),
        )
        m.setattr(
            data_fetcher.hithink_provider,
            "fetch_history_dataframe",
            AsyncMock(return_value=(None, False)),
        )
        m.setattr(
            data_fetcher.hithink_provider,
            "fetch_ticker_name",
            AsyncMock(return_value=None),
        )
        m.setattr(data_fetcher.hithink_provider, "notify_hithink_daily_limit", AsyncMock())
        assert asyncio.run(data_fetcher.get_history_data("510300", 550)) is None
        assert asyncio.run(data_fetcher.get_asset_name_with_cache("510300", SimpleNamespace(bot_data={}))) == "资产_510300"


def test_post_close_refreshes_intraday_cached_short_and_long_history(monkeypatch, tmp_path):
    from src import data_fetcher, database, jobs, opportunity
    from src.market import CHINA_CALENDAR

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "post_close.db"))
    database.db_init()
    try:
        intraday_now = datetime.fromisoformat("2026-12-22T10:00:00+08:00")
        post_close_now = datetime.fromisoformat("2026-12-22T17:00:00+08:00")
        dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2021-01-01", end_date="2026-12-22")]

        def _frame(count, close_val, fetched_at, days):
            df = pd.DataFrame(
                {
                    "收盘": [close_val] * count,
                    "开盘": [close_val] * count,
                    "最高": [close_val] * count,
                    "最低": [close_val] * count,
                },
                index=pd.DatetimeIndex(dates[-count:]),
            )
            df.attrs.update(
                technical_history_days=days,
                requested_history_days=days,
                price_basis="qfq",
                price_basis_asof="2026-12-22",
                provider="hithink",
                source="hithink",
                fetched_at=fetched_at.isoformat(),
                series_fingerprint=f"fp_{count}_{close_val}_{fetched_at.hour}",
            )
            return df

        monkeypatch.setattr(data_fetcher, "MARKET_DATA_PROVIDER", "hithink")
        monkeypatch.setattr(data_fetcher.hithink_provider, "notify_hithink_daily_limit", AsyncMock())
        monkeypatch.setattr(data_fetcher, "is_trading_day", lambda _: True)

        # 1. Short history cached intraday at 10:00 (2.0), refreshed post-close at 17:00 (2.1)
        fetch_calls = []

        async def fake_short_fetch(code, days, price_adjust="qfq"):
            fetch_calls.append((code, days))
            if len(fetch_calls) == 1:
                return _frame(350, 2.0, intraday_now, days)
            return _frame(350, 2.1, post_close_now, days)

        monkeypatch.setattr(data_fetcher, "get_history_data", fake_short_fetch)
        ctx = SimpleNamespace(bot_data={})
        res_morning = asyncio.run(data_fetcher.get_history_data_cached(ctx, "510300", 550, intraday_now))
        assert float(res_morning["收盘"].iloc[-1]) == 2.0

        # Same intraday memory & SQLite cache MUST refresh after 15:00
        res_post = asyncio.run(data_fetcher.get_history_data_cached(ctx, "510300", 550, post_close_now))
        assert len(fetch_calls) == 2
        assert float(res_post["收盘"].iloc[-1]) == 2.1

        # Subsequent post-close call at 17:10 hits cache without refetching
        res_again = asyncio.run(
            data_fetcher.get_history_data_cached(ctx, "510300", 550, post_close_now + timedelta(minutes=10))
        )
        assert len(fetch_calls) == 2
        assert float(res_again["收盘"].iloc[-1]) == 2.1

        # Combined with Tencent 16:14 settlement quote, result uses 2.1 and degraded=False
        settlement_quote = data_fetcher.RealtimeQuote(2.1, datetime.fromisoformat("2026-12-22T16:14:49+08:00"))
        series = data_fetcher.build_indicator_close_series(res_post, settlement_quote, post_close_now)
        assert series.current_price == 2.1
        assert series.degraded is False

        # 2. Fresh process with SQLite intraday-only cache (10:00) also refreshes at 17:00
        long_calls = []

        async def fake_long_fetch(code, days, price_adjust="qfq"):
            long_calls.append((code, days))
            if len(long_calls) == 1:
                return _frame(1100, 2.0, intraday_now, days)
            return _frame(1100, 2.1, post_close_now, days)

        monkeypatch.setattr(data_fetcher, "get_history_data", fake_long_fetch)
        ctx_long = SimpleNamespace(bot_data={})
        long_am = asyncio.run(data_fetcher.get_long_history_data_cached(ctx_long, "515180", 1800, intraday_now))
        assert float(long_am["收盘"].iloc[-1]) == 2.0

        # Simulate restart with empty memory cache at 17:00 -> SQLite intraday row triggers refresh
        ctx_restart = SimpleNamespace(bot_data={})
        long_pm = asyncio.run(data_fetcher.get_long_history_data_cached(ctx_restart, "515180", 1800, post_close_now))
        assert len(long_calls) == 2
        assert float(long_pm["收盘"].iloc[-1]) == 2.1
        assert float(ctx_restart.bot_data[data_fetcher.KEY_HIST_CACHE]["515180"]["收盘"].iloc[-1]) == 2.1

        # 3. jobs._load_opportunity_history triggers refresh when cached frame is intraday
        jobs_ctx = SimpleNamespace(
            bot_data={
                data_fetcher.KEY_CACHE_DATE: "2026-12-22",
                data_fetcher.KEY_CACHE_PROVIDER: "hithink",
                data_fetcher.KEY_HIST_CACHE: {"510300": _frame(350, 2.0, intraday_now, data_fetcher.TECHNICAL_HISTORY_DAYS)},
                data_fetcher.KEY_LONG_HIST_CACHE: {"510300": _frame(1100, 2.0, intraday_now, 1800)},
            }
        )
        short_mock = AsyncMock(return_value=_frame(350, 2.1, post_close_now, data_fetcher.TECHNICAL_HISTORY_DAYS))
        long_mock = AsyncMock(return_value=_frame(1100, 2.1, post_close_now, 1800))
        monkeypatch.setattr(jobs, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
        monkeypatch.setattr(jobs, "get_history_data_cached", short_mock)
        monkeypatch.setattr(jobs, "get_long_history_data_cached", long_mock)
        asyncio.run(jobs._load_opportunity_history(jobs_ctx, ["510300"], post_close_now))
        long_mock.assert_awaited_once()
        short_mock.assert_awaited_once()

        # 4. If post-close refresh fails, evaluate_opportunity retains intraday qfq frame (no zeroed technical score)
        fail_ctx = SimpleNamespace(
            bot_data={
                data_fetcher.KEY_CACHE_DATE: "2026-12-22",
                data_fetcher.KEY_CACHE_PROVIDER: "hithink",
                data_fetcher.KEY_HIST_CACHE: {"510880": _frame(350, 2.0, intraday_now, data_fetcher.TECHNICAL_HISTORY_DAYS)},
            }
        )
        fail_fetch = AsyncMock(return_value=None)
        monkeypatch.setattr(opportunity, "_now", lambda: post_close_now)
        monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", False)
        monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=None))
        monkeypatch.setattr(data_fetcher, "get_history_data", fail_fetch)
        rule = {
            "id": 1,
            "asset_code": "510880",
            "asset_name": "红利ETF",
            "benchmark_code": "000922",
            "benchmark_name": "中证红利",
            "min_score": 60,
        }
        snap = asyncio.run(
            opportunity.evaluate_opportunity(rule, fail_ctx, quote=settlement_quote, fetch_quote=False)
        )
        fail_fetch.assert_awaited_once()
        assert snap.price == 2.0
        assert snap.ma200 is not None
    finally:
        database.db_close()


def test_long_history_cache_reuses_fresh_1800d_short_cache_without_extra_fetch(monkeypatch):
    from zoneinfo import ZoneInfo
    from src import data_fetcher
    from src.market import CHINA_CALENDAR

    now = datetime(2026, 12, 4, 15, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2020-01-01", end_date="2026-12-04")]
    frame = pd.DataFrame({"收盘": [1.5] * 1100}, index=pd.DatetimeIndex(dates[-1100:]))
    frame.attrs.update(
        technical_history_days=1800,
        requested_history_days=1800,
        price_basis="qfq",
        price_basis_asof="2026-12-04",
        provider=data_fetcher.MARKET_DATA_PROVIDER,
        fetched_at=now.isoformat(),
    )
    ctx = SimpleNamespace(
        bot_data={
            data_fetcher.KEY_CACHE_DATE: "2026-12-04",
            data_fetcher.KEY_CACHE_PROVIDER: data_fetcher.MARKET_DATA_PROVIDER,
            data_fetcher.KEY_HIST_CACHE: {"515180": frame},
            data_fetcher.KEY_LONG_HIST_CACHE: {},
        }
    )
    fetch_mock = AsyncMock(side_effect=AssertionError("should reuse fresh 1800d KEY_HIST_CACHE"))
    monkeypatch.setattr(data_fetcher, "get_history_data", fetch_mock)

    result = asyncio.run(data_fetcher.get_long_history_data_cached(ctx, "515180", 1800, now))
    assert result is frame
    assert ctx.bot_data[data_fetcher.KEY_LONG_HIST_CACHE]["515180"] is frame
    fetch_mock.assert_not_awaited()
