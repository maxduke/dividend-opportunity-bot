import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
from telegram.error import Forbidden, RetryAfter


def _raw_history():
    frame = pd.DataFrame(
        {"收盘": [100.0] * 369},
        index=pd.date_range("2025-01-01", periods=369),
    )
    frame.attrs.update(
        technical_history_days=550,
        price_basis="unadjusted_fallback",
        price_basis_asof="2026-08-24",
    )
    return frame


def test_check_job_skips_overlapping_run(monkeypatch):
    from src import jobs

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_run(context):
        entered.set()
        await release.wait()

    runner = AsyncMock(side_effect=blocking_run)
    monkeypatch.setattr(jobs, "_check_opportunity_job", runner)

    async def exercise():
        context = SimpleNamespace(bot_data={})
        first = asyncio.create_task(jobs.check_opportunity_job(context))
        await entered.wait()
        await jobs.check_opportunity_job(context)
        release.set()
        await first

    asyncio.run(exercise())
    runner.assert_awaited_once()


def test_daily_briefing_stops_before_provider_access_without_subscribers(
    monkeypatch, mock_calendar_preload
):
    from src import jobs

    monkeypatch.setattr(jobs, "is_trading_day", lambda now: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda day: True)
    monkeypatch.setattr(jobs, "db_execute", lambda *args, **kwargs: [])
    provider = AsyncMock(side_effect=AssertionError("provider should not run"))
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", provider)

    asyncio.run(jobs.daily_briefing_job(SimpleNamespace(bot_data={})))
    mock_calendar_preload.assert_awaited_once()
    provider.assert_not_awaited()


def test_opportunity_loader_keeps_degraded_cache_in_cooldown(monkeypatch):
    from src import jobs

    now = datetime.fromisoformat("2026-08-24T10:05:00+08:00")
    raw = _raw_history()
    context = SimpleNamespace(
        bot_data={
            "hist_data_cache": {"510300": raw},
            "hist_failure_cache": {"510300": datetime.fromisoformat("2026-08-24T10:00:00+08:00")},
            "cache_date": "2026-08-24",
        }
    )
    provider = AsyncMock(side_effect=AssertionError("cooldown must skip provider"))
    monkeypatch.setattr(jobs, "get_history_data_cached", provider)
    monkeypatch.setattr(jobs, "history_failure_is_fresh", lambda *args, **kwargs: True)

    history = asyncio.run(jobs._load_opportunity_history(context, ["510300"], now))

    assert history["510300"] is raw
    provider.assert_not_awaited()


def test_intraday_job_only_loads_active_rules_for_whitelisted_users(monkeypatch):
    from src import jobs

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE whitelist (user_id INTEGER PRIMARY KEY);
        CREATE TABLE opportunity_rules (
            id INTEGER PRIMARY KEY, user_id INTEGER, asset_code TEXT, is_active INTEGER
        );
        INSERT INTO whitelist VALUES (1);
        INSERT INTO opportunity_rules VALUES (1, 1, '510300', 1);
        INSERT INTO opportunity_rules VALUES (2, 2, '159915', 1);
        INSERT INTO opportunity_rules VALUES (3, 1, '512000', 0);
        """
    )
    queries = []

    def fake_db_execute(query, params=(), fetchone=False, fetchall=False, **kwargs):
        queries.append(query)
        cursor = connection.execute(query, params)
        return cursor.fetchall() if fetchall else cursor.fetchone() if fetchone else None

    evaluator = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "ENABLE_INTRADAY_MONITOR", True)
    monkeypatch.setattr(jobs, "is_market_hours", lambda: True)
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(
        jobs,
        "_fetch_all_realtime_quotes",
        AsyncMock(return_value=({}, True)),
    )
    monkeypatch.setattr(jobs, "_evaluate_opportunity_rules", evaluator)

    asyncio.run(jobs._check_opportunity_job(SimpleNamespace(bot_data={})))

    assert len(queries) == 1
    assert "join whitelist" in queries[0].lower()
    rules = evaluator.await_args.args[1]
    assert [rule["id"] for rule in rules] == [1]


def test_opportunity_alert_deactivates_user_rules_when_forbidden(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)

    send_message = AsyncMock(side_effect=Forbidden("blocked"))
    db_execute = Mock()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    monkeypatch.setattr(jobs, "db_execute", db_execute)
    monkeypatch.setattr(jobs, "format_opportunity_alert", lambda *args, **kwargs: "alert")

    result = asyncio.run(
        jobs._send_opportunity_alert(
            context, {"user_id": 9}, SimpleNamespace(), "new"
        )
    )

    assert result is False
    db_execute.assert_called_once()
    query, params = db_execute.call_args.args[:2]
    assert query.startswith("UPDATE opportunity_rules SET is_active = 0")
    assert params[1] == 9
    assert db_execute.call_args.kwargs == {"swallow_errors": False}


def test_production_evaluator_does_not_pass_degraded_history(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)

    now = datetime.fromisoformat("2026-08-24T10:00:00+08:00")
    calls = []
    snapshot = SimpleNamespace(technical_price_basis="unavailable")
    rule = {"id": 1, "asset_code": "510300", "user_id": 9}

    async def fake_evaluate(*args, **kwargs):
        calls.append(kwargs)
        return snapshot

    monkeypatch.setattr(jobs, "evaluate_opportunity", fake_evaluate)
    monkeypatch.setattr(jobs, "should_send_opportunity_alert", lambda *args, **kwargs: (False, ""))
    monkeypatch.setattr(jobs, "snapshot_should_persist", lambda *args, **kwargs: False)
    monkeypatch.setattr(jobs, "record_rule_evaluation", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "_opportunity_alerts_today", lambda *args, **kwargs: 0)

    asyncio.run(
        jobs._evaluate_opportunity_rules(
            SimpleNamespace(bot_data={}),
            [rule],
            {"510300": SimpleNamespace(price=1.453)},
            {"510300": _raw_history()},
            now,
        )
    )

    assert calls and calls[0]["hist_df"] is None


def test_opportunity_alert_retries_after_timedelta_retry_after(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)

    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    send_message = AsyncMock(side_effect=[RetryAfter(timedelta(seconds=2)), None])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    sleep = AsyncMock()
    monkeypatch.setattr(jobs.asyncio, "sleep", sleep)
    monkeypatch.setattr(jobs, "format_opportunity_alert", lambda *args, **kwargs: "alert")

    result = asyncio.run(
        jobs._send_opportunity_alert(
            context, {"user_id": 9}, SimpleNamespace(), "new"
        )
    )

    assert result is True
    assert send_message.await_count == 2
    sleep.assert_awaited_once_with(3)


def test_daily_briefing_keeps_degraded_banner_and_rule_details(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)
    from src.opportunity import OpportunitySnapshot

    rule = {
        "id": 1,
        "user_id": 9,
        "asset_code": "510300",
        "asset_name": "红利ETF",
        "benchmark_code": "000922",
        "benchmark_name": "中证红利",
    }
    snapshot = OpportunitySnapshot(
        rule_id=1,
        asset_code="510300",
        asset_name="红利ETF",
        benchmark_code="000922",
        benchmark_name="中证红利",
        snapshot_at="2026-08-24T10:00:00+08:00",
        total_score=42,
        level="WATCH",
        data_quality="DEGRADED",
        technical_price_basis="unavailable",
    )
    send_message = AsyncMock()
    context = SimpleNamespace(
        bot=SimpleNamespace(send_message=send_message),
        bot_data={},
    )
    monkeypatch.setattr(jobs, "is_trading_day", lambda now: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda day: True)
    monkeypatch.setattr(
        jobs,
        "db_execute",
        Mock(side_effect=[[{"user_id": 9}], [rule]]),
    )
    monkeypatch.setattr(
        jobs,
        "_fetch_all_realtime_quotes",
        AsyncMock(return_value=({"510300": SimpleNamespace(price=1.453)}, True)),
    )
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={"510300": _raw_history()}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "record_rule_evaluation", lambda *args, **kwargs: None)

    asyncio.run(jobs.daily_briefing_job(context))

    text = send_message.await_args.kwargs["text"]
    assert "一个或多个资产的技术数据已降级" in text
    assert "数据：<code>降级</code>" in text
    assert "技术数据：不可用" in text


def test_daily_briefing_retries_each_chunk_only_once(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)
    from src.opportunity import OpportunitySnapshot

    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    rule = {
        "id": 1,
        "user_id": 9,
        "asset_code": "510300",
        "asset_name": "红利ETF",
        "benchmark_code": "000922",
        "benchmark_name": "中证红利",
    }
    snapshot = OpportunitySnapshot(
        rule_id=1,
        asset_code="510300",
        asset_name="红利ETF",
        benchmark_code="000922",
        benchmark_name="中证红利",
        snapshot_at="2026-08-24T10:00:00+08:00",
        total_score=42,
        level="WATCH",
        data_quality="OK",
        technical_price_basis="qfq_realtime",
    )
    send_message = AsyncMock(
        side_effect=[RetryAfter(timedelta(seconds=2)), RetryAfter(timedelta(seconds=2))]
    )
    context = SimpleNamespace(
        bot=SimpleNamespace(send_message=send_message), bot_data={}
    )
    monkeypatch.setattr(jobs, "is_trading_day", lambda now: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda day: True)
    monkeypatch.setattr(jobs, "db_execute", Mock(side_effect=[[{"user_id": 9}], [rule]]))
    monkeypatch.setattr(
        jobs,
        "_fetch_all_realtime_quotes",
        AsyncMock(return_value=({"510300": SimpleNamespace(price=1.453)}, True)),
    )
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "record_rule_evaluation", lambda *args, **kwargs: None)
    sleep = AsyncMock()
    monkeypatch.setattr(jobs.asyncio, "sleep", sleep)

    asyncio.run(jobs.daily_briefing_job(context))

    assert send_message.await_count == 2
    sleep.assert_awaited_once_with(3)


def test_intraday_registration_disabled():
    from src.main import _register_intraday_job

    queue = Mock()
    _register_intraday_job(queue, object(), enabled=False)
    queue.run_repeating.assert_not_called()


def test_intraday_registration_enabled_once():
    from src import main

    queue = Mock()
    job = object()
    main._register_intraday_job(queue, job, enabled=True)
    queue.run_repeating.assert_called_once_with(
        job, interval=main.CHECK_INTERVAL_SECONDS, first=10
    )


def test_command_menu_has_only_opportunity_product_surface(monkeypatch):
    from src import main
    from src.config import KEY_HIST_FAILURE_CACHE

    bot = SimpleNamespace(set_my_commands=AsyncMock())
    application = SimpleNamespace(bot=bot, bot_data={})
    monkeypatch.setattr(main, "db_execute", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "notify_proxy_health", AsyncMock(return_value=False))

    asyncio.run(main.post_init(application))

    commands = {item.command for item in bot.set_my_commands.await_args.args[0]}
    assert {
        "start", "help", "briefing", "addop", "delop", "oplist", "opon", "opoff",
        "opcheck", "opchart", "opthreshold", "proxy_status", "task", "cancel",
    } == commands
    assert application.bot_data[KEY_HIST_FAILURE_CACHE] == {}
    assert not {"add", "del", "list", "on", "off", "check"} & commands


def test_briefing_quote_outage_still_delivers_and_isolates_failed_rule(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)
    from src.opportunity import OpportunitySnapshot
    rules = [dict(id=i, user_id=9, asset_code=str(510300+i), asset_name='ETF') for i in (1, 2)]
    context = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()))
    snapshot = OpportunitySnapshot(2, '510302', 'ETF', '000922', '红利', '2026-08-24T14:50:00+08:00',
        technical_price_basis='qfq_history_close', technical_price_date='2026-08-21',
        data_notes=['实时行情不可用，使用最近确认的 qfq 收盘价'])
    monkeypatch.setattr(jobs, 'is_trading_day', lambda now: True)
    monkeypatch.setattr(jobs, 'calendar_covers', lambda day: True)
    monkeypatch.setattr(jobs, 'db_execute', Mock(side_effect=[[{'user_id':9}], rules]))
    quotes = AsyncMock(return_value=({}, False))
    monkeypatch.setattr(jobs, '_fetch_all_realtime_quotes', quotes)
    history = AsyncMock(return_value={})
    monkeypatch.setattr(jobs, '_load_opportunity_history', history)
    evaluate = AsyncMock(side_effect=[RuntimeError('provider failed'), snapshot])
    monkeypatch.setattr(jobs, 'evaluate_opportunity', evaluate)
    monkeypatch.setattr(jobs, 'save_opportunity_snapshot', Mock())
    monkeypatch.setattr(jobs, 'record_rule_evaluation', Mock())
    asyncio.run(jobs.daily_briefing_job(context))
    assert evaluate.await_count == 2
    assert all(call.kwargs['fetch_quote'] is False for call in evaluate.await_args_list)
    quotes.assert_awaited_once()
    history.assert_awaited_once()
    message = context.bot.send_message.await_args.kwargs['text']
    assert '查询失败' in message and '/opcheck 1' in message
    assert '历史收盘价' in message and '2026-08-21' in message


def test_monitor_uses_persisted_daily_high_for_upgrade_deduplication(monkeypatch):
    from src import jobs
    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)
    from src.opportunity import OpportunitySnapshot
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE opportunity_snapshots (rule_id INTEGER, snapshot_at TEXT, alert_sent INTEGER, level TEXT)')
    conn.executemany('INSERT INTO opportunity_snapshots VALUES (1, ?, ?, ?)', [
        ('2026-08-23T14:00:00+08:00', 1, 'RARE'),
        ('2026-08-24T10:00:00+08:00', 1, 'STRONG'),
        ('2026-08-24T11:00:00+08:00', 1, 'MODERATE'),
        ('2026-08-24T12:00:00+08:00', 0, 'RARE'),
    ])

    def query(sql, params=(), fetchone=False, fetchall=False, **kwargs):
        cursor = conn.execute(sql, params)
        return cursor.fetchone() if fetchone else cursor.fetchall()

    monkeypatch.setattr(jobs, 'db_execute', query)
    now = datetime.fromisoformat('2026-08-24T14:00:00+08:00')
    assert jobs._opportunity_alerts_today(1, now) == 2
    snapshot = OpportunitySnapshot(1, '510300', 'ETF', '000922', '红利', now.isoformat(),
        total_score=77, level='STRONG', technical_price_basis='qfq_realtime')
    rule = dict(id=1, user_id=9, asset_code='510300', min_score=60,
        last_score=69, last_level='MODERATE', last_alert_level='MODERATE',
        last_monitor_score=69, last_monitor_level='MODERATE', last_monitor_model='v2',
        last_alert_at='2026-08-24T11:00:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(return_value=snapshot))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, '_send_opportunity_alert', send)
    monkeypatch.setattr(jobs, 'snapshot_should_persist', lambda *args, **kwargs: False)
    monkeypatch.setattr(jobs, 'record_rule_evaluation', Mock())
    monkeypatch.setattr(jobs, 'record_rule_alert', Mock())
    context = SimpleNamespace(bot_data={})
    asyncio.run(jobs._evaluate_opportunity_rules(context, [rule], {'510300': object()}, {}, now))
    send.assert_not_awaited()
    snapshot.level, snapshot.total_score = 'RARE', 86
    asyncio.run(jobs._evaluate_opportunity_rules(context, [rule], {'510300': object()}, {}, now))
    send.assert_awaited_once()
    conn.close()


def test_calendar_outage_alerts_admin_once_per_weekday(monkeypatch):
    from src import jobs

    covered = Mock(return_value=False)
    monkeypatch.setattr(jobs, "calendar_covers", covered)
    monkeypatch.setattr(jobs, "ADMIN_USER_ID", 1)
    send_message = AsyncMock()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    friday = datetime.fromisoformat("2026-10-09T14:50:00+08:00")

    async def exercise():
        await jobs._warn_if_calendar_unavailable(context, friday)
        await jobs._warn_if_calendar_unavailable(context, friday + timedelta(minutes=1))
        await jobs._warn_if_calendar_unavailable(context, friday + timedelta(days=1))  # Saturday

    asyncio.run(exercise())

    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["chat_id"] == 1
    assert "2026-10-09" in send_message.await_args.kwargs["text"]

    covered.return_value = True
    asyncio.run(jobs._warn_if_calendar_unavailable(context, friday + timedelta(days=3)))
    send_message.assert_awaited_once()


def test_briefing_reports_calendar_outage_and_still_skips(monkeypatch):
    from src import jobs

    warn = AsyncMock()
    rules = Mock(side_effect=AssertionError("unknown session must not run the briefing"))
    monkeypatch.setattr(jobs, "ensure_trade_days_loaded", AsyncMock())
    monkeypatch.setattr(jobs, "_warn_if_calendar_unavailable", warn)
    monkeypatch.setattr(jobs, "is_trading_day", lambda now: False)
    monkeypatch.setattr(jobs, "db_execute", rules)

    asyncio.run(jobs.daily_briefing_job(SimpleNamespace(bot_data={})))

    warn.assert_awaited_once()


def test_calendar_alert_waits_for_grace_and_retries_failed_send(monkeypatch):
    from src import jobs

    monkeypatch.setattr(jobs, "calendar_covers", lambda day: False)
    monkeypatch.setattr(jobs, "ADMIN_USER_ID", 1)
    send_message = AsyncMock(side_effect=[RuntimeError("telegram down"), None])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    start = datetime.fromisoformat("2026-10-09T09:31:00+08:00")
    grace = jobs.CALENDAR_ALERT_GRACE

    async def exercise():
        await jobs._warn_if_calendar_unavailable(context, start, grace=grace)
        assert send_message.await_count == 0  # a single startup failure stays quiet
        await jobs._warn_if_calendar_unavailable(context, start + grace, grace=grace)
        await jobs._warn_if_calendar_unavailable(context, start + grace * 2, grace=grace)
        await jobs._warn_if_calendar_unavailable(context, start + grace * 3, grace=grace)

    asyncio.run(exercise())

    # First send failed and left the day unmarked; the retry succeeded once.
    assert send_message.await_count == 2


def test_calendar_recovery_resets_grace_window(monkeypatch):
    from src import jobs

    covered = Mock(return_value=False)
    monkeypatch.setattr(jobs, "calendar_covers", covered)
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), bot_data={})
    now = datetime.fromisoformat("2026-10-09T09:31:00+08:00")

    asyncio.run(jobs._warn_if_calendar_unavailable(context, now, grace=jobs.CALENDAR_ALERT_GRACE))
    covered.return_value = True
    asyncio.run(jobs._warn_if_calendar_unavailable(context, now, grace=jobs.CALENDAR_ALERT_GRACE))

    assert jobs.CALENDAR_UNKNOWN_SINCE_KEY not in context.bot_data


def test_intraday_job_checks_calendar_only_during_session_time(monkeypatch):
    from src import jobs

    warn = AsyncMock()
    monkeypatch.setattr(jobs, "ENABLE_INTRADAY_MONITOR", True)
    monkeypatch.setattr(jobs, "ensure_trade_days_loaded", AsyncMock())
    monkeypatch.setattr(jobs, "_warn_if_calendar_unavailable", warn)
    monkeypatch.setattr(jobs, "is_market_hours", lambda: False)
    session = Mock(return_value=False)
    monkeypatch.setattr(jobs, "is_session_time", session)

    asyncio.run(jobs._check_opportunity_job(SimpleNamespace(bot_data={})))
    warn.assert_not_awaited()

    session.return_value = True
    asyncio.run(jobs._check_opportunity_job(SimpleNamespace(bot_data={})))
    assert warn.await_args.kwargs == {"grace": jobs.CALENDAR_ALERT_GRACE}


def test_daily_briefing_skips_overlapping_run(monkeypatch):
    from src import jobs

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_run(context):
        entered.set()
        await release.wait()

    runner = AsyncMock(side_effect=blocking_run)
    monkeypatch.setattr(jobs, "_daily_briefing_job", runner)

    async def exercise():
        context = SimpleNamespace(bot_data={})
        first = asyncio.create_task(jobs.daily_briefing_job(context))
        await entered.wait()
        await jobs.daily_briefing_job(context)
        release.set()
        await first

    asyncio.run(exercise())
    runner.assert_awaited_once()


def test_daily_briefing_disables_subscription_on_forbidden_and_handles_missing_name(monkeypatch):
    from src import jobs

    monkeypatch.setattr(jobs, "rule_is_current", lambda rule: True)
    monkeypatch.setattr(jobs, "is_trading_day", lambda now: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda day: True)
    rule = {"id": 1, "user_id": 9, "asset_code": "510300", "asset_name": None}
    db_mock = Mock(side_effect=[[{"user_id": 9}], [rule], None])
    send_message = AsyncMock(side_effect=Forbidden("blocked"))
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    monkeypatch.setattr(jobs, "db_execute", db_mock)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({}, False)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(side_effect=RuntimeError("boom")))

    asyncio.run(jobs.daily_briefing_job(context))

    sent_text = send_message.await_args.kwargs["text"]
    assert "None" not in sent_text
    assert "510300" in sent_text
    assert db_mock.call_count == 3
    assert "daily_briefing_enabled = 0" in db_mock.call_args_list[2].args[0]
    assert db_mock.call_args_list[2].args[1] == (9,)


def test_sent_alert_still_records_audit_when_rule_edited_mid_delivery(monkeypatch):
    from src import jobs
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-08-24T14:00:00+08:00")
    snapshot = OpportunitySnapshot(
        1, "510300", "ETF", "000922", "红利", now.isoformat(),
        total_score=77, level="STRONG", technical_price_basis="qfq_realtime",
    )
    rule = dict(
        id=1, user_id=9, asset_code="510300", min_score=60,
        last_score=55, last_level="WATCH", last_monitor_score=55,
        last_monitor_level="WATCH", last_monitor_model="v2",
        last_alert_at=None, last_alert_level=None,
    )
    # Current before and after evaluation, then edited during send_message.
    current_states = iter([True, True, False])
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: next(current_states))
    monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(jobs, "_opportunity_alerts_today", lambda *args: 0)
    monkeypatch.setattr(jobs, "_send_opportunity_alert", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "db_execute", Mock(return_value={"1": 1}))
    save_snap = Mock()
    rec_eval = Mock()
    rec_alert = Mock()
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", save_snap)
    monkeypatch.setattr(jobs, "record_rule_evaluation", rec_eval)
    monkeypatch.setattr(jobs, "record_rule_alert", rec_alert)

    asyncio.run(jobs._evaluate_opportunity_rules(SimpleNamespace(bot_data={}), [rule], {"510300": object()}, {}, now))

    save_snap.assert_called_once_with(snapshot, alert_sent=True)
    rec_alert.assert_called_once_with(1, snapshot, now)
    rec_eval.assert_not_called()


def test_daily_briefing_fetches_deduplicated_pricing_proxy_codes(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-11-30T14:50:00+08:00")
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(jobs, "is_trading_day", lambda *a: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda *a: True)

    rules = [
        {
            "id": 1,
            "user_id": 9,
            "asset_code": "008163",
            "asset_name": "南方标普红利低波50ETF联接A",
            "pricing_asset_code": "515450",
            "benchmark_code": "SPCLLHCP",
        },
        {
            "id": 2,
            "user_id": 9,
            "asset_code": "515450",
            "asset_name": "红利低波50ETF南方",
            "pricing_asset_code": None,
            "benchmark_code": "SPCLLHCP",
        },
    ]

    def fake_db_execute(query, *args, **kwargs):
        if "FROM whitelist" in query:
            return [{"user_id": 9}]
        if "FROM opportunity_rules" in query:
            return rules
        return []

    quote_fetch = AsyncMock(return_value=({"515450": object()}, True))
    hist_load = AsyncMock(return_value={})
    eval_calls = []

    async def fake_eval(rule, context, **kwargs):
        eval_calls.append((rule["id"], kwargs["quote"]))
        return OpportunitySnapshot(
            rule["id"],
            rule["asset_code"],
            rule["asset_name"],
            rule["benchmark_code"],
            "标普红利低波50",
            now.isoformat(),
            total_score=70,
            level="MODERATE",
            technical_price_basis="qfq_realtime",
            pricing_asset_code=rule.get("pricing_asset_code") or rule["asset_code"],
        )

    send_msg = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", quote_fetch)
    monkeypatch.setattr(jobs, "_load_opportunity_history", hist_load)
    monkeypatch.setattr(jobs, "evaluate_opportunity", fake_eval)
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", Mock())
    monkeypatch.setattr(jobs, "record_rule_evaluation", Mock())

    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send_msg))
    asyncio.run(jobs._daily_briefing_job(ctx))

    quote_fetch.assert_awaited_once_with(ctx, ["515450"])
    hist_load.assert_awaited_once_with(ctx, ["515450"], now)
    assert len(eval_calls) == 2
    assert all(q is not None for _, q in eval_calls)
    briefing_text = send_msg.await_args.kwargs["text"]
    assert "[代理 515450]" in briefing_text
    assert "参考价不代表申购净值" in briefing_text


def test_daily_briefing_orders_priority_overview_and_shows_dca_and_risk(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.config import HIGH_RISK_WARNING_LABELS
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-12-01T14:50:00+08:00")
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(jobs, "is_trading_day", lambda *a: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda *a: True)

    rules = [
        {"id": 1, "user_id": 9, "asset_code": "515180", "asset_name": "中证红利ETF", "pricing_asset_code": None, "benchmark_code": "000922"},
        {"id": 2, "user_id": 9, "asset_code": "008163", "asset_name": "南方标普红利低波50ETF联接A", "pricing_asset_code": "515450", "benchmark_code": "SPCLLHCP"},
        {"id": 3, "user_id": 9, "asset_code": "515100", "asset_name": "红利低波100ETF", "pricing_asset_code": None, "benchmark_code": "930955"},
    ]

    def fake_db_execute(query, *args, **kwargs):
        if "FROM whitelist" in query:
            return [{"user_id": 9}]
        if "FROM opportunity_rules" in query:
            return rules
        return []

    snapshots_by_id = {
        1: OpportunitySnapshot(
            1, "515180", "中证红利ETF", "000922", "中证红利", now.isoformat(),
            valuation_score=8, ma200_deviation=0.14, crowding_ratio=1.72, crowding_level="OVERHEATED",
            total_score=16, level="NEUTRAL", scoring_model="v2", scoring_mode="PERCENTILE",
            data_quality="OK", technical_price_basis="qfq_realtime",
        ),
        2: OpportunitySnapshot(
            2, "008163", "南方标普红利低波50ETF联接A", "SPCLLHCP", "标普红利低波50", now.isoformat(),
            valuation_score=32, total_score=68, level="MODERATE", scoring_model="v2",
            scoring_mode="PERCENTILE", data_quality="OK", technical_price_basis="qfq_realtime", pricing_asset_code="515450",
        ),
        3: OpportunitySnapshot(
            3, "515100", "红利低波100ETF", "930955", "红利低波100", now.isoformat(),
            valuation_score=24, total_score=50, level="WATCH", scoring_model="v2",
            scoring_mode="PERCENTILE", data_quality="OK", technical_price_basis="qfq_realtime",
        ),
    }

    async def fake_eval(rule, context, **kwargs):
        return snapshots_by_id[rule["id"]]

    send_msg = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({"515180": object(), "515450": object(), "515100": object()}, True)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", fake_eval)
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", Mock())
    monkeypatch.setattr(jobs, "record_rule_evaluation", Mock())

    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send_msg))
    asyncio.run(jobs._daily_briefing_job(ctx))

    text = send_msg.await_args.kwargs["text"]
    assert "🏆 <b>今日优先级速览</b>" in text
    assert "参考 1.5x" in text
    assert "参考 1x" in text
    assert "暂停定投/评估止盈" in text
    assert HIGH_RISK_WARNING_LABELS["OVERHEATED_HIGH"] in text
    # Detail body should also appear in descending score order: 008163 -> 515100 -> 515180
    detail_part = text.split("🏆 <b>今日优先级速览</b>")[1]
    assert detail_part.index("南方标普红利低波50ETF联接A") < detail_part.index("红利低波100ETF") < detail_part.index("中证红利ETF")


def test_smart_briefing_silent_when_below_threshold_and_healthy_including_cold_start_and_overheat(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-12-02T14:50:00+08:00")
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(jobs, "is_trading_day", lambda *a: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda *a: True)

    rules = [
        {"id": 1, "user_id": 9, "asset_code": "008163", "asset_name": "标普红利50A", "pricing_asset_code": "515450", "benchmark_code": "SPCLLHCP", "min_score": 72},
        {"id": 2, "user_id": 9, "asset_code": "515180", "asset_name": "中证红利ETF", "pricing_asset_code": None, "benchmark_code": "000922", "min_score": 75},
    ]

    def fake_db_execute(query, *args, **kwargs):
        if "FROM whitelist" in query:
            return [{"user_id": 9, "daily_briefing_enabled": 2}]
        if "FROM opportunity_rules" in query:
            return rules
        return []

    snapshots_by_id = {
        1: OpportunitySnapshot(
            1, "008163", "标普红利50A", "SPCLLHCP", "标普红利50", now.isoformat(),
            valuation_score=30, total_score=65, level="MODERATE",
            scoring_mode="ABSOLUTE_FALLBACK", data_quality="INSUFFICIENT_VALUATION_HISTORY",
            technical_price_basis="qfq_realtime", pricing_asset_code="515450",
        ),
        2: OpportunitySnapshot(
            2, "515180", "中证红利ETF", "000922", "中证红利", now.isoformat(),
            valuation_score=8, ma200_deviation=0.14, crowding_ratio=1.72, crowding_level="OVERHEATED",
            total_score=16, level="NEUTRAL", scoring_mode="PERCENTILE", data_quality="OK",
            technical_price_basis="qfq_realtime",
        ),
    }

    async def fake_eval(rule, context, **kwargs):
        return snapshots_by_id[rule["id"]]

    save_snap = Mock()
    record_eval = Mock()
    send_msg = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({"515450": object(), "515180": object()}, True)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", fake_eval)
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", save_snap)
    monkeypatch.setattr(jobs, "record_rule_evaluation", record_eval)

    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send_msg))
    asyncio.run(jobs._daily_briefing_job(ctx))

    # Daily valuation & snapshot persistence still runs, while Telegram stays quiet
    assert save_snap.call_count == 2
    assert record_eval.call_count == 2
    send_msg.assert_not_awaited()


def test_smart_briefing_pushes_on_threshold_hit_or_data_anomaly(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-12-02T14:50:00+08:00")
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(jobs, "is_trading_day", lambda *a: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda *a: True)

    rules = [
        {"id": 1, "user_id": 9, "asset_code": "008163", "asset_name": "标普红利50A", "pricing_asset_code": "515450", "benchmark_code": "SPCLLHCP", "min_score": 72},
        {"id": 2, "user_id": 9, "asset_code": "515180", "asset_name": "中证红利ETF", "pricing_asset_code": None, "benchmark_code": "000922", "min_score": 75},
        {"id": 3, "user_id": 9, "asset_code": "515100", "asset_name": "红利低波100", "pricing_asset_code": None, "benchmark_code": "930955", "min_score": 75},
    ]

    def fake_db_execute(query, *args, **kwargs):
        if "FROM whitelist" in query:
            return [{"user_id": 9, "daily_briefing_enabled": 2}]
        if "FROM opportunity_rules" in query:
            return rules
        return []

    async def fake_eval(rule, context, **kwargs):
        if rule["id"] == 1:
            return OpportunitySnapshot(
                1, "008163", "标普红利50A", "SPCLLHCP", "标普红利50", now.isoformat(),
                valuation_score=34, total_score=74, level="MODERATE",
                scoring_mode="PERCENTILE", data_quality="OK",
                technical_price_basis="qfq_realtime", pricing_asset_code="515450",
            )
        if rule["id"] == 2:
            return OpportunitySnapshot(
                2, "515180", "中证红利ETF", "000922", "中证红利", now.isoformat(),
                valuation_score=20, total_score=40, level="WATCH",
                scoring_mode="PERCENTILE", data_quality="STALE_VALUATION",
                technical_price_basis="qfq_realtime",
            )
        raise RuntimeError("boom")

    send_msg = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({"515450": object(), "515180": object(), "515100": object()}, True)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", fake_eval)
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", Mock())
    monkeypatch.setattr(jobs, "record_rule_evaluation", Mock())

    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send_msg))
    asyncio.run(jobs._daily_briefing_job(ctx))

    send_msg.assert_awaited_once()
    text = send_msg.await_args.kwargs["text"]
    assert "收盘前红利机会提醒" in text
    assert "008163 达到补仓阈值（74 ≥ 72）" in text
    assert "515180 数据异常/降级（估值过期）" in text
    assert "515100 查询失败" in text


def test_load_opportunity_history_cost_control_with_drawdown_flags(monkeypatch):
    from src import jobs
    from src.market import CHINA_CALENDAR

    now = datetime.fromisoformat("2026-12-04T14:50:00+08:00")
    dates = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2020-01-01", end_date="2026-12-04")]
    long_df = pd.DataFrame({"收盘": [1.5] * 1100}, index=pd.DatetimeIndex(dates[-1100:]))
    long_df.attrs.update(technical_history_days=1800, price_basis="qfq", price_basis_asof="2026-12-04")
    short_df = pd.DataFrame({"收盘": [1.5] * 300}, index=pd.DatetimeIndex(dates[-300:]))
    short_df.attrs.update(technical_history_days=jobs.TECHNICAL_HISTORY_DAYS, price_basis="qfq", price_basis_asof="2026-12-04")

    # 1. Diagnostics disabled: zero calls to get_long_history_data_cached.
    long_fetch = AsyncMock(return_value=long_df)
    short_fetch = AsyncMock(return_value=short_df)
    monkeypatch.setattr(jobs, "ENABLE_DRAWDOWN_DIAGNOSTICS", False)
    monkeypatch.setattr(jobs, "get_long_history_data_cached", long_fetch)
    monkeypatch.setattr(jobs, "get_history_data_cached", short_fetch)

    asyncio.run(jobs._load_opportunity_history(SimpleNamespace(bot_data={}), ["515450"], now))
    long_fetch.assert_not_awaited()
    short_fetch.assert_awaited_once()

    # 2. Diagnostics enabled & long fetch succeeds (populating short cache): zero redundant short fetch.
    from src import data_fetcher
    ctx = SimpleNamespace(bot_data={})

    async def fake_long(context, code, days, ts):
        context.bot_data.setdefault(data_fetcher.KEY_LONG_HIST_CACHE, {})[code] = long_df
        context.bot_data.setdefault(data_fetcher.KEY_HIST_CACHE, {})[code] = long_df
        return long_df

    long_fetch2 = AsyncMock(side_effect=fake_long)
    short_fetch2 = AsyncMock(side_effect=AssertionError("short fetch should not run when long populated short cache"))
    monkeypatch.setattr(jobs, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
    monkeypatch.setattr(jobs, "get_long_history_data_cached", long_fetch2)
    monkeypatch.setattr(jobs, "get_history_data_cached", short_fetch2)

    cache = asyncio.run(jobs._load_opportunity_history(ctx, ["515450"], now))
    assert cache["515450"] is long_df
    long_fetch2.assert_awaited_once()
    short_fetch2.assert_not_awaited()


def test_smart_briefing_never_triggers_on_shadow_alone(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.opportunity import OpportunitySnapshot, smart_briefing_triggers

    now = datetime.fromisoformat("2026-12-04T14:50:00+08:00")
    rules = [{"id": 1, "asset_code": "515180", "min_score": 60}]
    # V2 is 55 (< 60), while shadow is 75 (>= 60) and drawdown is mature at 96%.
    snap = OpportunitySnapshot(
        1, "515180", "中证红利ETF", "000922", "中证红利", now.isoformat(),
        valuation_score=30, total_score=55, level="WATCH",
        scoring_mode="PERCENTILE", data_quality="OK",
        technical_price_basis="qfq_realtime",
        drawdown_status="MATURE_FULL", drawdown_percentile_252=0.96,
        shadow_model_id="v2_dd_15_10_v1", shadow_total_score=75.0, shadow_level="STRONG",
    )
    should_send, reasons = smart_briefing_triggers(rules, {1: snap})
    assert should_send is False
    assert reasons == []


def test_smart_briefing_suppresses_initial_model_transition_and_flags_unavailable_candidate():
    from src.opportunity import OpportunitySnapshot, smart_briefing_triggers, sort_briefing_rules

    now = datetime.fromisoformat("2026-12-04T14:50:00+08:00")
    rules = [
        {"id": 1, "asset_code": "515180", "min_score": 60, "last_monitor_model": "v2", "last_monitor_feature_version": None},
        {"id": 2, "asset_code": "515450", "min_score": 60, "last_monitor_model": "v2_dd_15_10_v1", "last_monitor_feature_version": "dd_v1"},
    ]
    # Rule 1 transitioned v2 -> v2_dd_15_10_v1 with score >= 60: must suppress initial transition threshold trigger
    s1 = OpportunitySnapshot(
        1, "515180", "中证红利ETF", "000922", "中证红利", now.isoformat(),
        scoring_model="v2_dd_15_10_v1", drawdown_feature_version="dd_v1",
        active_model_available=True, valuation_score=32, total_score=70, level="MODERATE",
        scoring_mode="PERCENTILE", data_quality="OK", technical_price_basis="qfq_realtime",
    )
    # Rule 2 has active_model_available=False: treated as degraded
    s2 = OpportunitySnapshot(
        2, "515450", "标普红利50ETF", "SPCLLHCP", "标普红利50", now.isoformat(),
        scoring_model="v2_dd_15_10_v1", drawdown_feature_version="dd_v1",
        active_model_available=False, valuation_score=32, total_score=75, level="STRONG",
        scoring_mode="PERCENTILE", data_quality="OK", technical_price_basis="qfq_realtime",
    )
    ordered = sort_briefing_rules(rules, {1: s1, 2: s2})
    assert [r["id"] for r in ordered] == [1, 2]
    should_send, reasons = smart_briefing_triggers(rules, {1: s1, 2: s2})
    assert should_send is True
    assert len(reasons) == 1
    assert "515450 候选模型回撤数据不可用" in reasons[0]


def test_daily_briefing_includes_yield_and_drawdown_distance(monkeypatch, mock_calendar_preload):
    from src import jobs
    from src.opportunity import OpportunitySnapshot

    now = datetime.fromisoformat("2026-12-23T14:50:00+08:00")
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz=None: now, fromisoformat=datetime.fromisoformat))
    monkeypatch.setattr(jobs, "is_trading_day", lambda *_: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda *_: True)

    rules = [
        {"id": 1, "user_id": 9, "asset_code": "515180", "asset_name": "易方达中证红利ETF", "benchmark_code": "000922", "benchmark_name": "中证红利", "is_active": 1},
    ]

    def fake_db_execute(query, *args, **kwargs):
        if "FROM whitelist" in query:
            return [{"user_id": 9, "daily_briefing_enabled": 1}]
        if "FROM opportunity_rules" in query:
            return rules
        return []

    snap = OpportunitySnapshot(
        1, "515180", "易方达中证红利ETF", "000922", "中证红利", now.isoformat(),
        dividend_yield_used=4.77, cn10y=1.52, pb=None, dividend_bond_spread=3.25,
        high_52w=1.5, drawdown_52w=0.02,
        valuation_score=31, long_term_score=7, tactical_score=4, crowding_score=5,
        total_score=47, level="WATCH", scoring_model="v2", scoring_mode="ABSOLUTE_FALLBACK",
        data_quality="INSUFFICIENT_VALUATION_HISTORY", technical_price_basis="qfq_realtime",
        ma200=1.358, ma200_deviation=0.0215, position_52w=0.80, rsi14=57.1,
        crowding_ratio=1.00, crowding_level="NORMAL",
    )

    send_msg = AsyncMock()
    monkeypatch.setattr(jobs, "db_execute", fake_db_execute)
    monkeypatch.setattr(jobs, "rule_is_current", lambda r: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({"515180": object()}, True)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(return_value=snap))
    monkeypatch.setattr(jobs, "save_opportunity_snapshot", Mock())
    monkeypatch.setattr(jobs, "record_rule_evaluation", Mock())

    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send_msg))
    asyncio.run(jobs._daily_briefing_job(ctx))

    text = send_msg.await_args.kwargs["text"]
    assert "重点：看点：估值偏优(31/45)" in text
    assert "股息率 4.77% · 股债利差 +3.25 个百分点" in text
    assert "252日回撤 2.00% · 下档 5% ≈ 1.425（再跌 3.06%）" in text
    assert "PB 缺失" in text and "参考价 MA200" not in text
