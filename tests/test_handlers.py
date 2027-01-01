import asyncio
import sqlite3
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest


def test_refresh_clears_history_cache_failure_state_and_date():
    from src import handlers
    from src.config import KEY_CACHE_DATE, KEY_HIST_CACHE, KEY_HIST_FAILURE_CACHE
    from src.valuation_fetcher import (
        BOND_FAILURE_CACHE_KEY,
        BOND_LAST_FETCH_KEY,
        VALUATION_FAILURE_CACHE_KEY,
    )

    context = SimpleNamespace(
        bot_data={
            KEY_HIST_CACHE: {"510300": object()},
            KEY_HIST_FAILURE_CACHE: {"510300": object()},
            KEY_CACHE_DATE: "2026-08-24",
            VALUATION_FAILURE_CACHE_KEY: {"000922": object()},
            BOND_FAILURE_CACHE_KEY: object(),
            BOND_LAST_FETCH_KEY: object(),
        }
    )
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))

    asyncio.run(handlers.refresh_cache_command.__wrapped__(update, context))

    assert context.bot_data[KEY_HIST_CACHE] == {}
    assert context.bot_data[KEY_HIST_FAILURE_CACHE] == {}
    assert context.bot_data[KEY_CACHE_DATE] is None
    assert VALUATION_FAILURE_CACHE_KEY not in context.bot_data
    assert BOND_FAILURE_CACHE_KEY not in context.bot_data
    assert BOND_LAST_FETCH_KEY not in context.bot_data


def test_addop_rejects_unsupported_asset_before_network(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    quote = AsyncMock(side_effect=AssertionError("unsupported asset must stop first"))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    context = SimpleNamespace(args=["900001", "000922", "60"], bot_data={})
    monkeypatch.setattr(handlers, "_fetch_single_realtime_quote", quote)

    asyncio.run(handlers._add_opportunity_rule(update, context, tuple(context.args)))

    assert "不支持资产代码 900001" in reply.await_args.args[0]
    quote.assert_not_awaited()


def test_proxy_status_refresh_requires_restart_without_hot_install(monkeypatch):
    from src import handlers
    from src.proxy_health import LOW_BALANCE, POSITIVE, ProxyBalanceStatus

    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(
        args=["refresh"],
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    status = ProxyBalanceStatus(
        POSITIVE,
        382.0,
        datetime(2026, 8, 24, 20, 15, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    monkeypatch.setattr(handlers, "ENABLE_AKSHARE_PROXY_PATCH", True)
    monkeypatch.setattr(handlers, "check_proxy_balance_async", AsyncMock(return_value=status))
    monkeypatch.setattr(handlers, "notify_proxy_health", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "proxy_health_category", lambda _: LOW_BALANCE)
    monkeypatch.setattr(handlers, "proxy_patch_active", lambda: False)

    asyncio.run(handlers._proxy_status_command(update, context, tuple(context.args)))

    handlers.check_proxy_balance_async.assert_awaited_once_with(force=True)
    text = reply.await_args.args[0]
    assert "余额：382" in text
    assert "余额状态：余额偏低" in text
    assert "补丁已启用：否" in text
    assert "请重启 Bot 以安全启用。" in text
    assert "secret-token" not in text


def test_briefing_write_propagates_database_failure(monkeypatch):
    from src import handlers

    def fail(*args, **kwargs):
        assert kwargs["swallow_errors"] is False
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(handlers, "db_execute", fail)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    context = SimpleNamespace(args=["on"])

    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        asyncio.run(handlers.briefing_command.__wrapped__(update, context))
    update.message.reply_text.assert_not_awaited()


def test_addop_initial_snapshot_is_critical(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    sent_message = SimpleNamespace(edit_text=AsyncMock())
    reply.return_value = sent_message
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    context = SimpleNamespace(
        args=["510300", "000922"],
        bot_data={
            "quote_failure_counts": {"510300": 2},
            "quote_failure_notification_sent": {"510300": True},
        },
    )
    db_results = iter([None, {"daily_briefing_enabled": 0}])
    snapshot = SimpleNamespace(total_score=72, level="STRONG", snapshot_at="2026-08-24T10:00:00+08:00")
    save = Mock()
    writes = []

    def fake_db_execute(query, *args, **kwargs):
        if query.lstrip().startswith("SELECT"):
            return next(db_results)
        writes.append((query, args[0]))
        return 7 if kwargs.get("return_lastrowid") else None

    monkeypatch.setattr(handlers, "db_execute", fake_db_execute)
    monkeypatch.setattr(
        handlers,
        "_fetch_single_realtime_quote",
        AsyncMock(return_value=SimpleNamespace(price=100)),
    )
    monkeypatch.setattr(
        handlers,
        "get_cached_valuation",
        AsyncMock(
            return_value={"dividend_yield2": 5, "benchmark_name": "中证红利"}
        ),
    )
    monkeypatch.setattr(handlers, "backfill_cn10y", AsyncMock())
    monkeypatch.setattr(handlers, "get_asset_name_with_cache", AsyncMock(return_value="红利ETF"))
    monkeypatch.setattr(handlers, "evaluate_opportunity", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(handlers, "save_opportunity_snapshot", save)
    monkeypatch.setattr(handlers, "is_whitelisted", lambda uid: True)

    asyncio.run(handlers._add_opportunity_rule(update, context, tuple(context.args)))

    save.assert_called_once_with(snapshot, critical=True)
    assert "last_monitor_score, last_monitor_level, last_monitor_model" in writes[0][0]
    assert writes[0][1][-8:-2] == (72, "STRONG", snapshot.snapshot_at, 72, "STRONG", "v2")
    assert "监控已创建" in sent_message.edit_text.await_args.args[0]
    assert "盘中自动告警" in sent_message.edit_text.await_args.args[0]
    assert context.bot_data["quote_failure_counts"] == {}
    assert context.bot_data["quote_failure_notification_sent"] == {}


def test_opon_group_suffix_is_idempotent(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply, text="/opon@dividend_bot 7"),
    )
    context = SimpleNamespace(args=["7"], bot_data={})
    db = Mock(return_value={"id": 7, "is_active": 1})
    monkeypatch.setattr(handlers, "db_execute", db)

    asyncio.run(handlers.toggle_opportunity_rule_command.__wrapped__(update, context))

    db.assert_called_once()
    assert "已开启" in reply.await_args.args[0]


def test_opon_evaluates_and_stores_immediate_baseline(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply, text="/opon 7"),
    )
    context = SimpleNamespace(args=["7"], bot_data={})
    rule = {"id": 7, "is_active": 0}
    snapshot = SimpleNamespace(total_score=73, level="STRONG", snapshot_at="2026-08-24T10:00:00+08:00")
    db = Mock(return_value=rule)
    evaluate = AsyncMock(return_value=snapshot)
    save = Mock()
    monkeypatch.setattr(handlers, "db_execute", db)
    monkeypatch.setattr(handlers, "evaluate_opportunity", evaluate)
    monkeypatch.setattr(handlers, "save_opportunity_snapshot", save)

    monkeypatch.setattr(handlers, "rule_is_current", lambda rule: True)
    asyncio.run(handlers.set_rule_active(rule, 9, context, True))

    evaluate.assert_awaited_once_with(rule, context)
    save.assert_called_once_with(snapshot, critical=True)
    assert db.call_count == 1
    assert "SET is_active = 1" in db.call_args_list[0].args[0]
    assert "last_monitor_score = ?, last_monitor_level = ?" in db.call_args_list[0].args[0]
    assert "last_monitor_model = ?" in db.call_args_list[0].args[0]
    assert "last_score = NULL" not in db.call_args_list[0].args[0]
    assert db.call_args_list[0].args[1][:2] == (73, "STRONG")
    assert db.call_args_list[0].args[1][2:6] == (snapshot.snapshot_at, 73, "STRONG", "v2")


@pytest.mark.parametrize('intraday,subscribed,times,manual,button', [
    (False, False, '14:50', True, True),
    (True, False, '14:50', False, True),
    (False, True, '14:50', False, False),
    (False, True, '', True, False),
    (False, False, 'invalid,25:00', True, False),
])
def test_delivery_guidance_reflects_actual_push_configuration(monkeypatch, intraday, subscribed, times, manual, button):
    from src import handlers
    monkeypatch.setattr(handlers, 'ENABLE_INTRADAY_MONITOR', intraday)
    monkeypatch.setattr(handlers, 'BRIEFING_TIMES_STR', times)
    monkeypatch.setattr(handlers, 'db_execute', Mock(return_value={'daily_briefing_enabled':subscribed}))
    text, markup = handlers._delivery_guidance(9)
    assert ('当前仅支持手动查询' in text) is manual
    assert (markup is not None) is button
    if button:
        assert markup.inline_keyboard[0][0].callback_data == 'briefing_on:9'


@pytest.mark.parametrize('owner,whitelisted,configured,allowed', [
    (9, True, True, True), (8, True, True, False),
    (9, False, True, False), (9, True, False, False),
])
def test_briefing_button_checks_owner_and_permissions(monkeypatch, owner, whitelisted, configured, allowed):
    from src import handlers
    query = SimpleNamespace(data=f'briefing_on:{owner}', answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), callback_query=query)
    monkeypatch.setattr(handlers, 'is_whitelisted', lambda uid: whitelisted)
    monkeypatch.setattr(handlers, 'BRIEFING_TIMES_STR', '14:50' if configured else '')
    db = Mock(return_value={'daily_briefing_enabled':1})
    monkeypatch.setattr(handlers, 'db_execute', db)
    asyncio.run(handlers.enable_briefing_callback(update, SimpleNamespace()))
    writes = [call for call in db.call_args_list if call.args[0].startswith('UPDATE')]
    assert len(writes) == int(allowed)
    if allowed:
        assert writes[0].args[1] == (9,)
        assert '已开启' in query.message.reply_text.await_args.args[0]
    else:
        query.message.reply_text.assert_not_awaited()


def _command_update(text, edited=False):
    from telegram import Chat, Message, MessageEntity, Update, User

    message = Message(
        message_id=1,
        date=datetime(2026, 9, 28, tzinfo=ZoneInfo("Asia/Shanghai")),
        chat=Chat(id=9, type="private"),
        from_user=User(id=9, first_name="u", is_bot=False),
        text=text,
        entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))],
    )
    message.set_bot(SimpleNamespace(username="dividend_bot"))
    return Update(1, edited_message=message) if edited else Update(1, message=message)


def test_commands_ignore_edited_messages():
    from src.main import _command

    handler = _command("opcheck", AsyncMock())

    assert handler.check_update(_command_update("/opcheck 1"))
    assert not handler.check_update(_command_update("/opcheck 1", edited=True))


@pytest.mark.parametrize("args", [[], ["1", "2"], ["0"], ["-3"], ["x"], [str(2**63)], ["١٢"], ["1_000"], ["+5"], [" 5"]])
def test_positive_id_rejects_invalid_or_unbindable_values(args):
    from src.handlers import _positive_id

    with pytest.raises(ValueError):
        _positive_id(args)


@pytest.mark.parametrize("command", ["/opon", "/opoff"])
def test_toggle_rejects_oversized_id_before_database(monkeypatch, command):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply, text=f"{command} {2**64}"),
    )
    db = Mock(side_effect=AssertionError("invalid ID must not reach SQLite"))
    monkeypatch.setattr(handlers, "db_execute", db)

    asyncio.run(handlers.toggle_opportunity_rule_command.__wrapped__(
        update, SimpleNamespace(args=[str(2**64)], bot_data={})
    ))

    assert reply.await_args.args[0] == f"正确格式：{command} <规则 ID>"


@pytest.mark.parametrize("command", ["add_whitelist_command", "del_whitelist_command"])
def test_whitelist_commands_validate_user_id(monkeypatch, command):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    monkeypatch.setattr(handlers, "add_to_whitelist", Mock(side_effect=AssertionError))
    monkeypatch.setattr(handlers, "remove_from_whitelist", Mock(side_effect=AssertionError))

    asyncio.run(getattr(handlers, command).__wrapped__(
        update, SimpleNamespace(args=[str(2**64)], bot_data={})
    ))

    assert "命令格式错误" in reply.await_args.args[0]


def test_addop_rejects_non_ascii_digit_codes_before_network(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    monkeypatch.setattr(
        handlers, "_fetch_single_realtime_quote",
        AsyncMock(side_effect=AssertionError("must validate first")),
    )
    monkeypatch.setattr(handlers, "db_execute", Mock(return_value=None))

    asyncio.run(handlers._add_opportunity_rule(update, SimpleNamespace(bot_data={}), ("510300", "٠٠٠٩٢٢")))

    assert "6 位数字" in reply.await_args.args[0]


def test_addop_internal_value_error_is_not_reported_as_bad_score(monkeypatch):
    from src import handlers
    from src.data_fetcher import RealtimeQuote

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=reply))),
    )
    monkeypatch.setattr(handlers, "db_execute", Mock(return_value=None))
    monkeypatch.setattr(
        handlers, "_fetch_single_realtime_quote", AsyncMock(return_value=RealtimeQuote(1.0))
    )
    monkeypatch.setattr(
        handlers, "get_cached_valuation",
        AsyncMock(side_effect=ValueError("provider parse failure")),
    )

    asyncio.run(handlers._add_opportunity_rule(update, SimpleNamespace(bot_data={}), ("510300", "000922", "60")))

    assert reply.await_args.args[0] == "添加红利机会监控规则时发生内部错误。"


def test_opthreshold_storage_error_is_not_reported_as_format_error(monkeypatch):
    from src import handlers, rule_ui

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    monkeypatch.setattr(handlers, "is_whitelisted", lambda user_id: True)
    monkeypatch.setattr(rule_ui, "owned_rule", Mock(side_effect=ValueError("row decode failure")))

    with pytest.raises(ValueError, match="row decode failure"):
        asyncio.run(handlers.threshold_opportunity_command.__wrapped__(
            update, SimpleNamespace(args=["7", "70"], bot_data={})
        ))

    reply.assert_not_awaited()


def test_proxy_status_invalid_args_does_not_submit_background_task(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=12345),
        message=SimpleNamespace(reply_text=reply),
    )
    context = SimpleNamespace(args=["unexpected"], bot_data={})
    submit = AsyncMock(side_effect=AssertionError("invalid args must not create a task"))
    monkeypatch.setattr(handlers, "task_manager", lambda ctx: SimpleNamespace(submit=submit))

    asyncio.run(handlers.proxy_status_command.__wrapped__(update, context))

    assert "正确格式" in reply.await_args.args[0]
    submit.assert_not_awaited()


def test_enable_briefing_callback_ignores_message_not_modified(monkeypatch):
    from telegram.error import BadRequest
    from src import handlers

    query = SimpleNamespace(
        data="briefing_on:9",
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(side_effect=BadRequest("Message is not modified")),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), callback_query=query)
    monkeypatch.setattr(handlers, "is_whitelisted", lambda uid: True)
    monkeypatch.setattr(handlers, "BRIEFING_TIMES_STR", "14:50")
    monkeypatch.setattr(handlers, "db_execute", Mock(return_value={"daily_briefing_enabled": 1}))

    asyncio.run(handlers.enable_briefing_callback(update, SimpleNamespace()))

    assert "已开启每日简报" in query.message.reply_text.await_args.args[0]


def test_addop_invalid_args_reply_immediately_without_background_task(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    context = SimpleNamespace(args=["510300"], bot_data={})
    submit = AsyncMock(side_effect=AssertionError("invalid args must not create a task"))
    monkeypatch.setattr(handlers, "task_manager", lambda ctx: SimpleNamespace(submit=submit))

    asyncio.run(handlers.add_opportunity_rule_command.__wrapped__(update, context))

    assert "命令格式错误" in reply.await_args.args[0]
    submit.assert_not_awaited()


def test_addop_preset_008163_shorthand_uses_515450_proxy_and_spcllhcp_benchmark(monkeypatch):
    from src import handlers

    reply = AsyncMock()
    sent_message = SimpleNamespace(edit_text=AsyncMock())
    reply.return_value = sent_message
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply),
    )
    context = SimpleNamespace(args=["008163", "70"], bot_data={})
    db_results = iter([None, {"daily_briefing_enabled": 1}])
    snapshot = SimpleNamespace(total_score=68, level="MODERATE", snapshot_at="2026-11-30T14:50:00+08:00")
    save = Mock()
    writes = []

    def fake_db_execute(query, *args, **kwargs):
        if query.lstrip().startswith("SELECT"):
            return next(db_results)
        writes.append((query, args[0]))
        return 11 if kwargs.get("return_lastrowid") else None

    quote_mock = AsyncMock(return_value=SimpleNamespace(price=1.49))
    val_mock = AsyncMock(return_value={"dividend_yield2": 4.68, "benchmark_name": "标普中国A股大盘红利低波50"})
    eval_mock = AsyncMock(return_value=snapshot)

    monkeypatch.setattr(handlers, "db_execute", fake_db_execute)
    monkeypatch.setattr(handlers, "_fetch_single_realtime_quote", quote_mock)
    monkeypatch.setattr(handlers, "get_cached_valuation", val_mock)
    monkeypatch.setattr(handlers, "backfill_cn10y", AsyncMock())
    monkeypatch.setattr(handlers, "evaluate_opportunity", eval_mock)
    monkeypatch.setattr(handlers, "save_opportunity_snapshot", save)
    monkeypatch.setattr(handlers, "is_whitelisted", lambda uid: True)

    asyncio.run(handlers._add_opportunity_rule(update, context, tuple(context.args)))

    quote_mock.assert_awaited_once_with("515450")
    val_mock.assert_awaited_once_with("SPCLLHCP", context.bot_data)
    draft = eval_mock.await_args.args[0]
    assert draft["asset_code"] == "008163"
    assert draft["pricing_asset_code"] == "515450"
    assert draft["benchmark_code"] == "SPCLLHCP"
    assert draft["min_score"] == 70.0
    insert_params = writes[0][1]
    assert insert_params[1] == "008163"
    assert insert_params[2] == "南方标普红利低波50ETF联接A"
    assert insert_params[3] == "515450"
    assert insert_params[4] == "SPCLLHCP"
    assert insert_params[6] == 70.0
    text = sent_message.edit_text.await_args.args[0]
    assert "008163" in text and "515450" in text and "SPCLLHCP" in text
    assert "预设资产—估值基准配对" in text


def test_addop_accepts_alphanumeric_csi_benchmark_code(monkeypatch):
    from src import handlers

    monkeypatch.setattr(handlers, "db_execute", Mock(return_value=None))
    validated = handlers._validate_addop_args(9, ("512890", "h30269", "65"))
    assert not isinstance(validated, str)
    assert validated[:4] == ("512890", "512890", "H30269", 65.0)

    validated_preset = handlers._validate_addop_args(9, ("008163",))
    assert not isinstance(validated_preset, str)
    assert validated_preset[:3] == ("008163", "515450", "SPCLLHCP")


def test_briefing_smart_mode_command_and_guidance(monkeypatch):
    from src import handlers
    from src.config import BRIEFING_SMART

    db = Mock(return_value={"daily_briefing_enabled": BRIEFING_SMART})
    monkeypatch.setattr(handlers, "db_execute", db)
    monkeypatch.setattr(handlers, "ENABLE_INTRADAY_MONITOR", False)
    monkeypatch.setattr(handlers, "BRIEFING_TIMES_STR", "14:50")

    reply_text = AsyncMock()
    reply_html = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=9),
        message=SimpleNamespace(reply_text=reply_text, reply_html=reply_html),
    )

    monkeypatch.setattr(handlers, "BRIEFING_TIMES_STR", "15:05,invalid, 14:50,15:05")
    # Set smart mode
    asyncio.run(handlers.briefing_command.__wrapped__(update, SimpleNamespace(args=["smart"])))
    assert db.call_args.args[1] == (BRIEFING_SMART, 9)
    assert "静默巡检" in reply_text.await_args.args[0]

    assert "14:50, 15:05" in reply_text.await_args.args[0]
    assert "invalid" not in reply_text.await_args.args[0]
    monkeypatch.setattr(handlers, "BRIEFING_TIMES_STR", "14:50")
    # Query current status without args
    asyncio.run(handlers.briefing_command.__wrapped__(update, SimpleNamespace(args=[])))
    assert "静默巡检（达标/异常才推）" in reply_html.await_args.args[0]

    # _delivery_guidance considers smart mode enabled (no "开启每日简报" prompt or manual-only fallback)
    text, markup = handlers._delivery_guidance(9)
    assert "静默巡检（达标/异常才推）" in text
    assert "当前仅支持手动查询" not in text
    assert markup is None


def test_proxy_status_in_hithink_mode_reports_provider_without_proxy_check(monkeypatch):
    from src import handlers, hithink_provider

    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(args=[], bot=SimpleNamespace(send_message=AsyncMock()))
    monkeypatch.setattr(handlers, "MARKET_DATA_PROVIDER", "hithink")
    monkeypatch.setattr(
        handlers,
        "check_proxy_balance_async",
        AsyncMock(side_effect=AssertionError("must not call proxy balance in hithink mode")),
    )
    monkeypatch.setattr(
        handlers,
        "notify_proxy_health",
        AsyncMock(side_effect=AssertionError("must not notify proxy health in hithink mode")),
    )
    monkeypatch.setattr(
        hithink_provider,
        "get_runtime_status",
        lambda: {"state": "OK", "daily_limited": False, "suppressed_until": None, "last_error_status": None},
    )

    asyncio.run(handlers._proxy_status_command(update, context, ()))
    text = reply.await_args.args[0]
    assert "同花顺官方 API (hithink)" in text
    assert "腾讯行情 (qt.gtimg.cn)" in text
    assert "已跳过" in text
    assert "正常" in text

    # Daily-limited state
    monkeypatch.setattr(
        hithink_provider,
        "get_runtime_status",
        lambda: {
            "state": "DAILY_LIMITED",
            "daily_limited": True,
            "suppressed_until": datetime(2026, 12, 23, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
            "last_error_status": "daily_limited",
        },
    )
    asyncio.run(handlers._proxy_status_command(update, context, ()))
    limited_text = reply.await_args.args[0]
    assert "当日限额" in limited_text
    assert "2026-12-23 00:00 (+08:00)" in limited_text
    assert "保留本地缓存" in limited_text


def test_refresh_cache_sets_refreshed_at_marker(monkeypatch):
    from src import handlers
    from src.config import KEY_CACHE_REFRESHED_AT

    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(bot_data={})
    asyncio.run(handlers.refresh_cache_command.__wrapped__(update, context))
    assert isinstance(context.bot_data[KEY_CACHE_REFRESHED_AT], datetime)
