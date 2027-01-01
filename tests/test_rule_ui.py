import asyncio
import sqlite3
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import database, handlers, jobs, rule_ui
from src.user_tasks import task_manager
from src.opportunity import OpportunitySnapshot, record_rule_evaluation, save_opportunity_snapshot


@pytest.fixture
def rules_db(monkeypatch):
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    monkeypatch.setattr(database, '_conn', conn)
    database.db_init()
    database.add_to_whitelist(9)
    database.add_to_whitelist(8)
    for rid, owner in [(1, 9), (2, 9), (3, 8)]:
        conn.execute('''INSERT INTO opportunity_rules
            (id, user_id, asset_code, asset_name, benchmark_code, benchmark_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, '000922', '中证红利', '2026-09-10', '2026-09-10')''',
            (rid, owner, str(510300 + rid), '<红利&ETF>',))
    conn.commit()
    yield conn
    conn.close()


def message():
    return SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock(
        return_value=SimpleNamespace(edit_text=AsyncMock())))


def callback(data, uid=9):
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=message())
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid), callback_query=query)


def snapshot(rid=1, score=72):
    return OpportunitySnapshot(rid, str(510300 + rid), '<红利&ETF>', '000922', '中证红利',
        '2026-09-10T14:50:00+08:00', total_score=score, level='MODERATE', price=1.1,
        spot_price=1.2, technical_price_basis='qfq_history_close', technical_price_date='2026-09-09',
        valuation_date='2026-09-09', data_notes=['行情时间不可用'])


def test_rule_cards_paginate_and_clamp_deleted_pages(rules_db):
    text, markup = rule_ui.rule_page(9)
    assert '1/2' in text and 'ID 1' in text
    assert '&lt;红利&amp;ETF&gt;' in text
    assert markup.inline_keyboard[-1][0].callback_data == 'op:9:page:1'
    text, _ = rule_ui.rule_page(9, 10000)
    assert '2/2' in text and 'ID 2' in text
    database.delete_opportunity_rule(9, 2)
    text, _ = rule_ui.rule_page(9, 1)
    assert '1/1' in text and 'ID 1' in text
    database.delete_opportunity_rule(9, 1)
    assert rule_ui.rule_page(9)[1] is None
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_rules WHERE user_id=8').fetchone()[0] == 1


def test_card_size_is_bounded_for_long_provider_names(rules_db):
    rules_db.execute('UPDATE opportunity_rules SET asset_name=?, benchmark_name=?', ('<&>'*3000, '<&>'*3000))
    text, _ = rule_ui.rule_page(9)
    assert len(text) < 3800


@pytest.mark.parametrize('data,uid,revoke', [
    ('op:9:confirm:1', 8, False), ('op:9:confirm:1', 9, True),
    ('op:9:confirm:3', 9, False), ('op:9:set80:3', 9, False),
    ('op:9:page:999999999999999999999999', 9, False),
    ('op:9:confirm:invalid', 9, False),
])
def test_callbacks_reject_wrong_owner_or_invalid_data(rules_db, data, uid, revoke):
    if revoke:
        database.remove_from_whitelist(9)
    update = callback(data, uid)
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_rules').fetchone()[0] == 3
    assert rules_db.execute('SELECT min_score FROM opportunity_rules WHERE id=3').fetchone()[0] == 60


def test_delete_requires_confirmation_and_preserves_other_user(rules_db):
    save_opportunity_snapshot(snapshot(), critical=True)
    update = callback('op:9:delete:1')
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    assert rule_ui.owned_rule(9, 1) is not None
    assert '无法撤销' in update.callback_query.edit_message_text.await_args.args[0]
    update = callback('op:9:confirm:1')
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    assert rule_ui.owned_rule(9, 1) is None
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_snapshots').fetchone()[0] == 0
    assert rule_ui.owned_rule(8, 3) is not None


def test_delete_rolls_back_snapshots_if_rule_delete_fails(rules_db):
    save_opportunity_snapshot(snapshot(), critical=True)
    rules_db.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON opportunity_rules BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    rules_db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        database.delete_opportunity_rule(9, 1)
    assert rule_ui.owned_rule(9, 1) is not None
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_snapshots').fetchone()[0] == 1


@pytest.mark.parametrize('value', ['nan', 'inf', '-inf', '-1', '101', 'oops'])
def test_invalid_threshold_does_not_modify_rule(rules_db, value):
    with pytest.raises(ValueError):
        rule_ui.set_threshold(9, 1, value)
    assert rule_ui.owned_rule(9, 1)['min_score'] == 60


def test_threshold_edit_preserves_paused_state_and_snapshots(rules_db):
    save_opportunity_snapshot(snapshot(), critical=True)
    rules_db.execute("UPDATE opportunity_rules SET is_active=0, last_score=72, last_level='MODERATE' WHERE id=1")
    rules_db.commit()
    assert rule_ui.set_threshold(9, 1, '68.5')
    rule = rule_ui.owned_rule(9, 1)
    assert (rule['min_score'], rule['is_active'], rule['last_score']) == (68.5, 0, 72)
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_snapshots').fetchone()[0] == 1
    assert not rule_ui.set_threshold(8, 1, '80')


def test_details_expand_original_snapshot_without_fetching(rules_db, monkeypatch):
    evaluate = AsyncMock(return_value=snapshot())
    monkeypatch.setattr(rule_ui, 'evaluate_opportunity', evaluate)
    msg = message()
    async def query():
        context = SimpleNamespace(bot_data={})
        await rule_ui.run_query(msg, context, 9, [rule_ui.owned_rule(9, 1)])
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
    asyncio.run(query())
    data = msg.reply_html.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
    save_opportunity_snapshot(snapshot(score=90), critical=True)
    update = callback(data)
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    detail = '\n'.join(call.args[0] for call in update.callback_query.message.reply_html.await_args_list)
    assert '72 / 100' in detail and '90 / 100' not in detail
    assert '现价：1.200' in detail
    evaluate.assert_awaited_once()
    other = callback(data.replace('op:9:', 'op:8:'), uid=8)
    asyncio.run(rule_ui.rule_callback(other, SimpleNamespace()))
    other.callback_query.message.reply_html.assert_not_awaited()


def test_query_isolates_failures_and_returns_retry_button(rules_db, monkeypatch):
    monkeypatch.setattr(rule_ui, 'evaluate_opportunity', AsyncMock(side_effect=[RuntimeError('outage'), snapshot(2)]))
    msg = message()
    async def query():
        context = SimpleNamespace(bot_data={})
        await rule_ui.run_query(msg, context, 9,
            [rule_ui.owned_rule(9, 1), rule_ui.owned_rule(9, 2)])
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
    asyncio.run(query())
    assert '成功 1 条，失败 1 条' in msg.reply_text.return_value.edit_text.await_args.args[0]
    retry = msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
    assert retry.callback_data == 'op:9:check:1'
    msg.reply_html.assert_awaited_once()


def test_paused_rule_is_queryable_by_id(rules_db, monkeypatch):
    rules_db.execute('UPDATE opportunity_rules SET is_active=0 WHERE id=1')
    rules_db.commit()
    query = AsyncMock()
    monkeypatch.setattr(rule_ui, 'run_query', query)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), message=message())
    asyncio.run(handlers.check_opportunity_command(update, SimpleNamespace(args=['1'])))
    assert query.await_args.args[3][0]['id'] == 1
    asyncio.run(handlers.check_opportunity_command(update, SimpleNamespace(args=[])))
    assert [rule['id'] for rule in query.await_args.args[3]] == [2]


def test_on_off_buttons_share_baseline_and_are_idempotent(rules_db, monkeypatch):
    evaluate = AsyncMock(return_value=snapshot())
    monkeypatch.setattr(handlers, 'evaluate_opportunity', evaluate)
    context = SimpleNamespace(bot_data={})
    asyncio.run(rule_ui.rule_callback(callback('op:9:off:1'), context))
    assert rule_ui.owned_rule(9, 1)['is_active'] == 0
    evaluate.assert_not_awaited()
    async def resume():
        await rule_ui.rule_callback(callback('op:9:on:1'), context)
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
        await rule_ui.rule_callback(callback('op:9:on:1'), context)
    asyncio.run(resume())
    rule = rule_ui.owned_rule(9, 1)
    assert rule['is_active'] == 1 and rule['last_score'] == 72
    assert rule['last_monitor_score'] == 72 and rule['last_monitor_level'] == 'MODERATE'
    assert rule['last_monitor_model'] == 'v2'
    evaluate.assert_awaited_once()


def test_manual_query_and_briefing_do_not_consume_intraday_crossing(rules_db, monkeypatch):
    rules_db.execute("""UPDATE opportunity_rules SET min_score=70, last_score=65,
        last_level='MODERATE', last_monitor_score=65, last_monitor_level='MODERATE',
        last_monitor_model='v2', last_observed_at='2026-08-24T09:00:00+08:00' WHERE id=1""")
    rules_db.execute("UPDATE opportunity_rules SET is_active=0 WHERE id=2")
    rules_db.execute("UPDATE whitelist SET daily_briefing_enabled=1 WHERE user_id=9")
    rules_db.commit()

    manual = snapshot(score=75)
    manual.level = 'STRONG'
    manual.snapshot_at = '2026-08-24T10:00:00+08:00'
    monkeypatch.setattr(rule_ui, 'evaluate_opportunity', AsyncMock(return_value=manual))
    async def query():
        context = SimpleNamespace(bot_data={})
        await rule_ui.run_query(message(), context, 9, [rule_ui.owned_rule(9, 1)])
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
    asyncio.run(query())
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_score'], row['last_monitor_score']) == (75, 65)

    briefing = snapshot(score=75)
    briefing.level = 'STRONG'
    briefing.snapshot_at = '2026-08-24T10:30:00+08:00'
    monkeypatch.setattr(jobs, 'is_trading_day', lambda now: True)
    monkeypatch.setattr(jobs, 'calendar_covers', lambda day: True)
    monkeypatch.setattr(jobs, '_fetch_all_realtime_quotes', AsyncMock(
        return_value=({'510301': object()}, True)))
    monkeypatch.setattr(jobs, '_load_opportunity_history', AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(return_value=briefing))
    context = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(jobs.daily_briefing_job(context))
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_score'], row['last_monitor_score']) == (75, 65)

    intraday = snapshot(score=75)
    intraday.level = 'STRONG'
    intraday.snapshot_at = '2026-08-24T11:00:00+08:00'
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(return_value=intraday))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, '_send_opportunity_alert', send)
    now = datetime.fromisoformat(intraday.snapshot_at)
    asyncio.run(jobs._evaluate_opportunity_rules(context, [row], {'510301': object()}, {}, now))
    send.assert_awaited_once()
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_monitor_score'], row['last_monitor_level']) == (75, 'STRONG')
    assert row['last_alert_score'] == 75


def test_failed_intraday_alert_preserves_baseline_for_retry(rules_db, monkeypatch):
    rules_db.execute("""UPDATE opportunity_rules SET min_score=70, last_score=75,
        last_level='STRONG', last_monitor_score=65, last_monitor_level='MODERATE',
        last_monitor_model='v2' WHERE id=1""")
    rules_db.commit()
    intraday = snapshot(score=75)
    intraday.level = 'STRONG'
    intraday.snapshot_at = '2026-08-24T11:00:00+08:00'
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(return_value=intraday))
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(jobs, '_send_opportunity_alert', send)
    context = SimpleNamespace(bot_data={})
    now = datetime.fromisoformat(intraday.snapshot_at)
    for _ in range(2):
        row = rule_ui.owned_rule(9, 1)
        asyncio.run(jobs._evaluate_opportunity_rules(context, [row], {'510301': object()}, {}, now))
        if send.await_count == 1:
            assert rule_ui.owned_rule(9, 1)['last_monitor_score'] == 65
    assert send.await_count == 2
    assert rule_ui.owned_rule(9, 1)['last_monitor_score'] == 75


def test_intraday_monitor_silently_rebaselines_migrated_rule_then_preserves_alerts(rules_db, monkeypatch):
    from src.opportunity import snapshot_should_persist

    rules_db.execute("""UPDATE opportunity_rules SET min_score=60, last_score=52,
        last_level='WATCH', last_monitor_score=52, last_monitor_level='WATCH',
        last_monitor_model=NULL WHERE id=1""")
    rules_db.commit()

    # Old snapshot with v1 model and same score/level still triggers snapshot persistence on model change.
    v1_snap = snapshot(score=78)
    v1_snap.level = 'STRONG'
    v1_snap.scoring_model = 'v1'
    v1_snap.snapshot_at = '2026-08-23T14:50:00+08:00'
    save_opportunity_snapshot(v1_snap, critical=True)
    v2_same = snapshot(score=78)
    v2_same.level = 'STRONG'
    v2_same.scoring_model = 'v2'
    assert snapshot_should_persist(1, v2_same) is True

    # 1. Invalid run (missing technicals) must not reset monitor baseline or alert.
    invalid = snapshot(score=78)
    invalid.level = 'STRONG'
    invalid.technical_price_basis = 'unavailable'
    invalid.snapshot_at = '2026-08-24T10:00:00+08:00'

    # 2. First valid v2 run silently sets new baseline without sending an alert.
    valid1 = snapshot(score=78)
    valid1.level = 'STRONG'
    valid1.technical_price_basis = 'qfq_realtime'
    valid1.data_quality = 'OK'
    valid1.snapshot_at = '2026-08-24T10:05:00+08:00'

    # 3. Subsequent upgrade to RARE fails once then succeeds on retry.
    valid2 = snapshot(score=86)
    valid2.level = 'RARE'
    valid2.technical_price_basis = 'qfq_realtime'
    valid2.data_quality = 'OK'
    valid2.snapshot_at = '2026-08-24T10:10:00+08:00'

    evals = iter([invalid, valid1, valid2, valid2])
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(side_effect=lambda *a, **kw: next(evals)))
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(jobs, '_send_opportunity_alert', send)
    context = SimpleNamespace(bot_data={})

    for ts in (invalid.snapshot_at, valid1.snapshot_at, valid2.snapshot_at, valid2.snapshot_at):
        row = rule_ui.owned_rule(9, 1)
        asyncio.run(jobs._evaluate_opportunity_rules(
            context, [row], {'510301': object()}, {}, datetime.fromisoformat(ts)
        ))
        if ts == invalid.snapshot_at:
            r = rule_ui.owned_rule(9, 1)
            assert (r['last_monitor_score'], r['last_monitor_model']) == (52, None)
            assert send.await_count == 0
        elif ts == valid1.snapshot_at:
            r = rule_ui.owned_rule(9, 1)
            assert (r['last_monitor_score'], r['last_monitor_level'], r['last_monitor_model']) == (78, 'STRONG', 'v2')
            assert send.await_count == 0

    assert send.await_count == 2
    final_row = rule_ui.owned_rule(9, 1)
    assert (final_row['last_monitor_score'], final_row['last_monitor_level'], final_row['last_monitor_model']) == (86, 'RARE', 'v2')
    assert final_row['last_alert_level'] == 'RARE'


def test_stale_valuation_after_upgrade_does_not_set_baseline_or_trigger_spurious_recovery_alert(rules_db, monkeypatch):
    rules_db.execute("""UPDATE opportunity_rules SET min_score=60, last_score=52,
        last_level='WATCH', last_monitor_score=52, last_monitor_level='WATCH',
        last_monitor_model=NULL WHERE id=1""")
    rules_db.commit()

    # 1. First evaluation after upgrade has STALE_VALUATION (68 -> gated to WATCH).
    # Must NOT set last_monitor_model='v2' or alert.
    stale_snap = snapshot(score=68)
    stale_snap.level = 'WATCH'
    stale_snap.technical_price_basis = 'qfq_realtime'
    stale_snap.data_quality = 'STALE_VALUATION'
    stale_snap.snapshot_at = '2026-08-24T10:00:00+08:00'

    # 2. Valuation recovers with exact same 68 score -> MODERATE.
    # Must silently establish the v2 baseline WITHOUT firing a level-upgrade alert!
    fresh_snap = snapshot(score=68)
    fresh_snap.level = 'MODERATE'
    fresh_snap.technical_price_basis = 'qfq_realtime'
    fresh_snap.data_quality = 'OK'
    fresh_snap.snapshot_at = '2026-08-24T10:05:00+08:00'

    # 3. Later rise to 78 STRONG must fire level-upgrade normally.
    strong_snap = snapshot(score=78)
    strong_snap.level = 'STRONG'
    strong_snap.technical_price_basis = 'qfq_realtime'
    strong_snap.data_quality = 'OK'
    strong_snap.snapshot_at = '2026-08-24T10:10:00+08:00'

    evals = iter([stale_snap, fresh_snap, strong_snap])
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(side_effect=lambda *a, **kw: next(evals)))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, '_send_opportunity_alert', send)
    context = SimpleNamespace(bot_data={})

    for snap in (stale_snap, fresh_snap):
        row = rule_ui.owned_rule(9, 1)
        asyncio.run(jobs._evaluate_opportunity_rules(
            context, [row], {'510301': object()}, {}, datetime.fromisoformat(snap.snapshot_at)
        ))
        assert send.await_count == 0

    mid_row = rule_ui.owned_rule(9, 1)
    assert (mid_row['last_monitor_score'], mid_row['last_monitor_level'], mid_row['last_monitor_model']) == (68, 'MODERATE', 'v2')

    row = rule_ui.owned_rule(9, 1)
    asyncio.run(jobs._evaluate_opportunity_rules(
        context, [row], {'510301': object()}, {}, datetime.fromisoformat(strong_snap.snapshot_at)
    ))
    send.assert_awaited_once()
    assert send.await_args.args[3] == 'level-upgrade'


def test_older_evaluation_cannot_replace_newer_display(rules_db):
    newer = snapshot(score=75)
    newer.level = 'STRONG'
    newer.snapshot_at = '2026-08-24T11:00:00+08:00'
    older = snapshot(score=65)
    older.snapshot_at = '2026-08-24T10:00:00+08:00'
    record_rule_evaluation(1, newer)
    record_rule_evaluation(1, older)
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_score'], row['last_level'], row['last_observed_at']) == (
        75, 'STRONG', newer.snapshot_at)


def test_threshold_command_and_button_preserve_history(rules_db):
    save_opportunity_snapshot(snapshot(), critical=True)
    msg = message()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), message=msg)
    asyncio.run(handlers.threshold_opportunity_command(update, SimpleNamespace(args=['1', '69.5'])))
    assert rule_ui.owned_rule(9, 1)['min_score'] == 69.5
    asyncio.run(rule_ui.rule_callback(callback('op:9:set80:1'), SimpleNamespace()))
    assert rule_ui.owned_rule(9, 1)['min_score'] == 80
    assert rules_db.execute('SELECT COUNT(*) FROM opportunity_snapshots').fetchone()[0] == 1


def test_delete_command_only_prompts_and_cancel_keeps_rule(rules_db):
    msg = message()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), message=msg)
    asyncio.run(handlers.delete_opportunity_rule_command(update, SimpleNamespace(args=['1'])))
    assert rule_ui.owned_rule(9, 1) is not None
    assert '确认删除' in msg.reply_text.await_args.args[0]
    markup = msg.reply_text.await_args.kwargs['reply_markup']
    cancel = markup.inline_keyboard[0][1].callback_data
    asyncio.run(rule_ui.rule_callback(callback(cancel), SimpleNamespace()))
    assert rule_ui.owned_rule(9, 1) is not None


def test_deleted_snapshot_details_and_missing_names_are_handled(rules_db):
    sid = save_opportunity_snapshot(snapshot(), critical=True)
    rules_db.execute('UPDATE opportunity_rules SET asset_name=NULL, benchmark_name=NULL WHERE id=1')
    rules_db.commit()
    update = callback(f'op:9:details:{sid}')
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    update.callback_query.message.reply_html.assert_awaited()
    database.delete_opportunity_rule(9, 1)
    update = callback(f'op:9:details:{sid}')
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    assert '已删除' in update.callback_query.edit_message_text.await_args.args[0]
    update.callback_query.message.reply_html.assert_not_awaited()


def test_summary_marks_partial_technical_score():
    value = snapshot()
    value.technical_price_basis = 'unavailable'
    text = rule_ui.summary(value)
    assert '部分评分' in text and '不包含 MA200' in text


def test_persisted_drawdown_snapshot_renders_without_refetch_and_legacy_renders_safely(rules_db):
    snap = snapshot(rid=1, score=66)
    snap.current_drawdown_60 = 0.062
    snap.current_drawdown_120 = 0.104
    snap.drawdown_52w = 0.150
    snap.max_drawdown_3y = 0.273
    snap.max_drawdown_3y_peak_date = '2024-02-05'
    snap.max_drawdown_3y_trough_date = '2024-09-10'
    snap.drawdown_percentile_252 = 0.88
    snap.drawdown_ref_count = 756
    snap.drawdown_asof_date = '2026-09-10'
    snap.drawdown_mdd_asof_date = '2026-09-09'
    snap.drawdown_price_basis = 'qfq_history_close'
    snap.drawdown_status = 'MATURE_FULL'
    snap.shadow_model_id = 'v2_dd_15_10_v1'
    snap.shadow_total_score = 70.0
    snap.shadow_level = 'MODERATE'
    sid = save_opportunity_snapshot(snap, critical=True)

    update = callback(f'op:9:details:{sid}')
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    rendered = update.callback_query.message.reply_html.await_args.args[0]
    assert '回撤与风险（研究指标）' in rendered
    assert '27.3%' in rendered
    assert '88%' in rendered
    assert '仅验证，不作为操作信号' in rendered

    # Legacy snapshot (NULL drawdown fields) renders cleanly without error or fake 0s.
    legacy_sid = save_opportunity_snapshot(snapshot(rid=1, score=62), critical=True)
    update2 = callback(f'op:9:details:{legacy_sid}')
    asyncio.run(rule_ui.rule_callback(update2, SimpleNamespace()))
    legacy_rendered = update2.callback_query.message.reply_html.await_args.args[0]
    assert '回撤与风险（研究指标）' not in legacy_rendered
    assert '62 / 100' in legacy_rendered


def test_query_summary_includes_chart_button_and_chart_callback_preserves_baseline(rules_db, monkeypatch):
    import pandas as pd

    snap = snapshot(rid=1, score=68)
    snap.ma200 = 1.05
    snap.ma200_deviation = 0.0476
    snap.low_52w = 0.95
    snap.high_52w = 1.25
    snap.position_52w = 0.50
    snap.technical_price_date = '2026-09-09'
    monkeypatch.setattr(rule_ui, 'evaluate_opportunity', AsyncMock(return_value=snap))

    msg = message()
    msg.reply_photo = AsyncMock()

    async def run():
        context = SimpleNamespace(bot_data={})
        await rule_ui.run_query(msg, context, 9, [rule_ui.owned_rule(9, 1)])
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
        buttons = msg.reply_html.await_args.kwargs['reply_markup'].inline_keyboard[0]
        assert buttons[0].text == '完整明细'
        assert buttons[1].text == '查看图表'
        assert ':chart:' in buttons[1].callback_data
        assert '52周位置 50%' in msg.reply_html.await_args.args[0]

        # Seed a baseline so we verify chart callback never changes it.
        rules_db.execute(
            "UPDATE opportunity_rules SET last_monitor_score=55, last_monitor_level='WATCH' WHERE id=1"
        )
        rules_db.commit()

        # Wrong owner must be rejected before spawning any task.
        wrong_update = callback(buttons[1].callback_data, uid=8)
        wrong_update.callback_query.message.reply_photo = AsyncMock()
        await rule_ui.rule_callback(wrong_update, context)
        wrong_update.callback_query.message.reply_photo.assert_not_awaited()

        # Owner gets PNG photo via background task.
        dates = pd.bdate_range('2024-01-01', periods=550)
        hist = pd.DataFrame({'收盘': [1.0 + i * 0.0005 for i in range(550)]}, index=dates)
        hist.attrs['price_basis'] = 'qfq'
        monkeypatch.setattr(rule_ui, '_load_chart_history', AsyncMock(return_value=hist))

        ok_update = callback(buttons[1].callback_data, uid=9)
        ok_update.callback_query.message.reply_photo = AsyncMock()
        await rule_ui.rule_callback(ok_update, context)
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task
        ok_update.callback_query.message.reply_photo.assert_awaited_once()
        row = rule_ui.owned_rule(9, 1)
        assert (row['last_monitor_score'], row['last_monitor_level']) == (55, 'WATCH')

    asyncio.run(run())


def test_opchart_command_validates_args_and_sends_photo_without_moving_baseline(rules_db, monkeypatch):
    import pandas as pd

    rules_db.execute(
        "UPDATE opportunity_rules SET last_monitor_score=50, last_monitor_level='WATCH' WHERE id=1"
    )
    rules_db.commit()

    bad_msg = message()
    asyncio.run(handlers.chart_opportunity_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=9), message=bad_msg),
        SimpleNamespace(args=[], bot_data={}),
    ))
    assert '正确格式：/opchart' in bad_msg.reply_text.await_args.args[0]

    snap = snapshot(rid=1, score=74)
    snap.technical_price_date = '2026-09-09'
    dates = pd.bdate_range('2024-01-01', periods=550)
    hist = pd.DataFrame({'收盘': [1.0 + i * 0.0005 for i in range(550)]}, index=dates)
    hist.attrs['price_basis'] = 'qfq'
    monkeypatch.setattr(rule_ui, '_load_chart_history', AsyncMock(return_value=hist))
    monkeypatch.setattr(rule_ui, 'evaluate_opportunity', AsyncMock(return_value=snap))

    ok_msg = message()
    ok_msg.reply_photo = AsyncMock()

    async def run():
        context = SimpleNamespace(args=['1'], bot_data={})
        await handlers.chart_opportunity_command(
            SimpleNamespace(effective_user=SimpleNamespace(id=9), message=ok_msg),
            context,
        )
        await (task_manager(context).active.get(9) or task_manager(context).recent[9]).task

    asyncio.run(run())
    ok_msg.reply_photo.assert_awaited_once()
    kwargs = ok_msg.reply_photo.await_args.kwargs
    assert kwargs['photo'].getvalue().startswith(b'\x89PNG\r\n\x1a\n')
    assert kwargs['reply_markup'].inline_keyboard[0][0].text == '完整明细'
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_monitor_score'], row['last_monitor_level']) == (50, 'WATCH')
    assert row['last_score'] == 74


def test_deleted_snapshot_details_on_photo_message_edits_caption(rules_db):
    msg = message()
    msg.photo = [object()]
    query = SimpleNamespace(
        data='op:9:details:99999',
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_caption=AsyncMock(),
        message=msg,
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), callback_query=query)
    asyncio.run(rule_ui.rule_callback(update, SimpleNamespace()))
    query.edit_message_caption.assert_awaited_once()
    assert '已删除' in query.edit_message_caption.await_args.kwargs['caption']
    query.edit_message_text.assert_not_awaited()


def test_summary_distinguishes_history_close_and_unavailable_price_labels():
    hist_snap = snapshot(rid=1, score=68)
    hist_snap.price = 1.100
    hist_snap.spot_price = 1.200
    hist_snap.technical_price_basis = 'qfq_history_close'
    hist_snap.technical_price_date = '2026-09-09'
    text_hist = rule_ui.summary(hist_snap)
    assert '历史收盘价 1.100（2026-09-09）' in text_hist
    assert '现价 1.100' not in text_hist
    assert '未使用实时行情' in text_hist

    unavail_snap = snapshot(rid=1, score=30)
    unavail_snap.price = 1.100
    unavail_snap.spot_price = 1.200
    unavail_snap.technical_price_basis = 'unavailable'
    text_unavail = rule_ui.summary(unavail_snap)
    assert '参考现价 1.200' in text_unavail
    assert '现价 1.100' not in text_unavail
    assert '部分评分' in text_unavail


def test_chart_caption_marks_v2_fallback_and_partial_score():
    fallback_snap = snapshot(rid=1, score=64)
    fallback_snap.active_model_available = False
    fallback_snap.scoring_model = 'v2_dd_15_10_v1'
    fallback_snap.technical_price_basis = 'qfq_realtime'
    caption_fb = rule_ui._chart_caption(fallback_snap, None)
    assert 'V2降级·仅供诊断' in caption_fb
    assert 'V2 降级评分' in caption_fb
    assert 'v2_dd_15_10_v1' in caption_fb

    partial_snap = snapshot(rid=1, score=32)
    partial_snap.technical_price_basis = 'unavailable'
    caption_pt = rule_ui._chart_caption(partial_snap, None)
    assert '部分评分' in caption_pt


def test_rule_page_has_chart_button_and_summary_shows_key_drivers(rules_db, monkeypatch):
    text, markup = rule_ui.rule_page(9)
    assert '1/2' in text
    assert markup.inline_keyboard[0][0].callback_data == 'op:9:check:1'
    assert markup.inline_keyboard[0][1].callback_data == 'op:9:rulechart:1'
    assert markup.inline_keyboard[0][1].text == '查看图表'
    assert markup.inline_keyboard[-1][0].callback_data == 'op:9:page:1'

    run_chart = AsyncMock()
    monkeypatch.setattr(rule_ui, 'run_chart_for_rule', run_chart)
    rules_db.execute(
        "UPDATE opportunity_rules SET last_monitor_score=51, last_monitor_level='WATCH' WHERE id=1"
    )
    rules_db.commit()
    asyncio.run(rule_ui.rule_callback(callback('op:9:rulechart:1'), SimpleNamespace()))
    run_chart.assert_awaited_once()
    assert run_chart.await_args.args[3]['id'] == 1
    assert rule_ui.owned_rule(9, 1)['last_monitor_score'] == 51

    s = snapshot(rid=1, score=47)
    s.scoring_mode = 'ABSOLUTE_FALLBACK'
    s.technical_price_basis = 'qfq_history_close'
    s.dividend_yield_used = 4.77
    s.valuation_score = 31.0
    s.long_term_score = 7.0
    s.tactical_score = 4.0
    s.ma200_deviation = 0.0215
    s.rsi14 = 57.1
    summary_text = rule_ui.summary(s)
    assert '重点：看点：估值偏优(31/45)' in summary_text
    assert '拖累：贴近均线(MA200 +2.1%)、RSI14 57(中性)' in summary_text


def test_smart_briefing_rebaselines_on_model_switch_and_rollback_when_intraday_disabled(rules_db, monkeypatch):
    rules_db.execute("UPDATE opportunity_rules SET is_active=0 WHERE id=2")
    rules_db.execute("""UPDATE opportunity_rules SET min_score=60, last_score=50,
        last_level='WATCH', last_monitor_score=50, last_monitor_level='WATCH',
        last_monitor_model='v2', last_monitor_feature_version=NULL,
        last_monitor_model_reset_date=NULL WHERE id=1""")
    rules_db.execute("UPDATE whitelist SET daily_briefing_enabled=2 WHERE user_id=9")
    rules_db.commit()

    monkeypatch.setattr(jobs, 'ENABLE_INTRADAY_MONITOR', False)
    monkeypatch.setattr(jobs, 'is_trading_day', lambda now: True)
    monkeypatch.setattr(jobs, 'calendar_covers', lambda day: True)
    monkeypatch.setattr(jobs, '_fetch_all_realtime_quotes', AsyncMock(return_value=({'510301': object()}, True)))
    monkeypatch.setattr(jobs, '_load_opportunity_history', AsyncMock(return_value={}))

    def set_now(ts: str):
        fixed = datetime.fromisoformat(ts)
        monkeypatch.setattr(jobs, 'datetime', SimpleNamespace(now=lambda tz=None: fixed))

    def make_snap(ts, model, fv=None, score=72, level='MODERATE', quality='OK', basis='qfq_realtime'):
        s = snapshot(rid=1, score=score)
        s.snapshot_at = ts
        s.scoring_model = model
        s.drawdown_feature_version = fv
        s.active_model_available = True if model != 'v2' else None
        s.level = level
        s.data_quality = quality
        s.technical_price_basis = basis
        s.scoring_mode = 'PERCENTILE'
        return s

    send = AsyncMock()
    context = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send))

    # Forward switch: v2 -> v2_dd_15_10_v1
    # 1. Degraded Day (STALE_VALUATION): pushes anomaly notice, must NOT reset model or reset date.
    set_now('2026-12-21T14:50:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-21T14:50:00+08:00', 'v2_dd_15_10_v1', 'dd_v1', quality='STALE_VALUATION')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 1
    assert '数据异常/降级' in send.await_args.kwargs['text']
    row = rule_ui.owned_rule(9, 1)
    assert (
        row['last_monitor_model'], row['last_monitor_feature_version'],
        row['last_monitor_score'], row['last_monitor_model_reset_date'],
    ) == ('v2', None, 50, None)

    # 2. Multi-briefing transition Day 10:30: suppresses threshold push AND persists reset date.
    set_now('2026-12-22T10:30:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-22T10:30:00+08:00', 'v2_dd_15_10_v1', 'dd_v1', score=72, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 1
    row = rule_ui.owned_rule(9, 1)
    assert (
        row['last_monitor_model'], row['last_monitor_feature_version'],
        row['last_monitor_score'], row['last_monitor_level'], row['last_monitor_model_reset_date'],
    ) == ('v2_dd_15_10_v1', 'dd_v1', 72, 'MODERATE', '2026-12-22')

    # 3. Same-day second briefing 14:50 (healthy, >= threshold): STILL suppresses threshold push!
    set_now('2026-12-22T14:50:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-22T14:50:00+08:00', 'v2_dd_15_10_v1', 'dd_v1', score=74, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 1

    # 4. Same-day anomaly 14:55 (STALE_VALUATION): STILL sends anomaly alert!
    set_now('2026-12-22T14:55:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-22T14:55:00+08:00', 'v2_dd_15_10_v1', 'dd_v1', score=74, level='MODERATE', quality='STALE_VALUATION')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 2
    assert '数据异常/降级' in send.await_args.kwargs['text']

    # 5. Next trading day 14:50: pushes Smart Briefing threshold alert normally.
    set_now('2026-12-23T14:50:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-23T14:50:00+08:00', 'v2_dd_15_10_v1', 'dd_v1', score=74, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 3
    assert '达到补仓阈值' in send.await_args.kwargs['text']

    # Rollback: v2_dd_15_10_v1 -> v2
    # 6. Rollback transition Day 10:30: suppresses push AND persists reset date.
    set_now('2026-12-24T10:30:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-24T10:30:00+08:00', 'v2', None, score=68, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 3
    row = rule_ui.owned_rule(9, 1)
    assert (
        row['last_monitor_model'], row['last_monitor_feature_version'],
        row['last_monitor_score'], row['last_monitor_level'], row['last_monitor_model_reset_date'],
    ) == ('v2', None, 68, 'MODERATE', '2026-12-24')

    # 7. Same-day second briefing after rollback 14:50: STILL suppresses threshold push!
    set_now('2026-12-24T14:50:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-24T14:50:00+08:00', 'v2', None, score=70, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 3

    # 8. Next trading day after rollback 14:50: pushes Smart Briefing threshold alert normally.
    set_now('2026-12-25T14:50:00+08:00')
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(
        return_value=make_snap('2026-12-25T14:50:00+08:00', 'v2', None, score=70, level='MODERATE')
    ))
    asyncio.run(jobs.daily_briefing_job(context))
    assert send.await_count == 4
    assert '达到补仓阈值' in send.await_args.kwargs['text']

    # 9. Explicit /opon resume clears last_monitor_model_reset_date.
    rules_db.execute("UPDATE opportunity_rules SET is_active=0, last_drawdown_tier=12, last_monitor_model_reset_date='2026-12-25' WHERE id=1")
    rules_db.commit()
    resumed_snap = make_snap('2026-12-25T15:00:00+08:00', 'v2', None, score=70, level='MODERATE')
    monkeypatch.setattr(handlers, 'evaluate_opportunity', AsyncMock(return_value=resumed_snap))
    asyncio.run(handlers.set_rule_active(rule_ui.owned_rule(9, 1), 9, context, True))
    assert rule_ui.owned_rule(9, 1)['last_monitor_model_reset_date'] is None
    assert rule_ui.owned_rule(9, 1)['last_drawdown_tier'] is None


def test_briefing_does_not_rebaseline_when_intraday_monitor_enabled(rules_db, monkeypatch):
    rules_db.execute("UPDATE opportunity_rules SET is_active=0 WHERE id=2")
    rules_db.execute("""UPDATE opportunity_rules SET min_score=60, last_score=50,
        last_level='WATCH', last_monitor_score=50, last_monitor_level='WATCH',
        last_monitor_model='v2', last_monitor_feature_version=NULL WHERE id=1""")
    rules_db.execute("UPDATE whitelist SET daily_briefing_enabled=2 WHERE user_id=9")
    rules_db.commit()

    monkeypatch.setattr(jobs, 'ENABLE_INTRADAY_MONITOR', True)
    monkeypatch.setattr(jobs, 'is_trading_day', lambda now: True)
    monkeypatch.setattr(jobs, 'calendar_covers', lambda day: True)
    monkeypatch.setattr(jobs, '_fetch_all_realtime_quotes', AsyncMock(return_value=({'510301': object()}, True)))
    monkeypatch.setattr(jobs, '_load_opportunity_history', AsyncMock(return_value={}))

    switched = snapshot(rid=1, score=72)
    switched.snapshot_at = '2026-12-22T14:50:00+08:00'
    switched.scoring_model = 'v2_dd_15_10_v1'
    switched.drawdown_feature_version = 'dd_v1'
    switched.active_model_available = True
    switched.level = 'MODERATE'
    switched.data_quality = 'OK'
    switched.technical_price_basis = 'qfq_realtime'
    switched.scoring_mode = 'PERCENTILE'

    send = AsyncMock()
    context = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send))
    monkeypatch.setattr(jobs, 'evaluate_opportunity', AsyncMock(return_value=switched))
    asyncio.run(jobs.daily_briefing_job(context))

    send.assert_not_awaited()
    row = rule_ui.owned_rule(9, 1)
    assert (row['last_monitor_model'], row['last_monitor_feature_version'], row['last_monitor_score']) == ('v2', None, 50)


@pytest.mark.parametrize("mode", [1, 2])
def test_drawdown_briefing_delivery_and_rearming(rules_db, monkeypatch, mode):
    rules_db.execute("UPDATE opportunity_rules SET is_active=0 WHERE id<>1")
    rules_db.execute("UPDATE opportunity_rules SET last_monitor_score=30, min_score=65 WHERE id=1")
    rules_db.execute("UPDATE whitelist SET daily_briefing_enabled=? WHERE user_id=9", (mode,))
    rules_db.commit()
    monkeypatch.setattr(jobs, "ENABLE_INTRADAY_MONITOR", False)
    monkeypatch.setattr(jobs, "is_trading_day", lambda now: True)
    monkeypatch.setattr(jobs, "calendar_covers", lambda day: True)
    monkeypatch.setattr(jobs, "_fetch_all_realtime_quotes", AsyncMock(return_value=({}, True)))
    monkeypatch.setattr(jobs, "_load_opportunity_history", AsyncMock(return_value={}))
    send = AsyncMock()
    ctx = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=send))

    def tick(day, dd, hour=14, live=True, confirmed=False):
        now = datetime.fromisoformat(f"2026-09-{day:02d}T{hour}:50:00+08:00")
        monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda tz: now))
        snap = snapshot(score=50)
        snap.snapshot_at = now.isoformat()
        snap.confirmed_close = confirmed
        snap.technical_price_date = now.date().isoformat()
        snap.level, snap.scoring_mode = "WATCH", "ABSOLUTE_FALLBACK"
        snap.high_52w, snap.drawdown_52w = 1.5, dd
        snap.data_quality = "INSUFFICIENT_VALUATION_HISTORY"
        if live:
            snap.technical_price_basis = "qfq_realtime"
        monkeypatch.setattr(jobs, "evaluate_opportunity", AsyncMock(return_value=snap))
        send.reset_mock()
        asyncio.run(jobs.daily_briefing_job(ctx))
        row = rule_ui.owned_rule(9, 1)
        assert row["last_monitor_score"] == 30 and row["last_alert_at"] is None
        return row["last_drawdown_tier"], send.await_args.kwargs["text"] if send.await_count else ""

    tier, text = tick(7, .05)
    assert tier == 5 and "触及 5% 回撤观察档" in text and "下档 8%" in text
    assert tick(8, .15, live=False)[0] == 5
    with monkeypatch.context() as scoped:
        scoped.setattr(jobs, "split_message", lambda text: [text, "第二段"])
        send.side_effect = [None, RuntimeError("delivery failed")]
        assert tick(9, .12, hour=10)[0] == 5
        send.side_effect = None
    tier, text = tick(9, .12)
    assert tier == 12 and "触及 12%" in text and "触及 8%" not in text
    for day, dd, expected in [(10, .04, 12), (11, .125, 12), (14, .02, 0)]:
        tier, text = tick(day, dd)
        assert tier == expected and "触及" not in text
        assert bool(text) == (mode == 1)
        if text:
            assert ("下档 15%" if expected else "下档 5%") in text
    tier, text = tick(15, .05, hour=15, live=False, confirmed=True)
    assert tier == 5 and "收盘后" in text and "当日已确认" in text and "仅有历史" not in text
    tier, text = tick(16, .02, hour=15, live=False, confirmed=True)
    assert tier == 0 and bool(text) == (mode == 1)
    assert tick(17, .05)[0] == 5

    async def edit_during_delivery(**kwargs):
        rules_db.execute("UPDATE opportunity_rules SET revision=revision+1 WHERE id=1")
        rules_db.commit()

    send.side_effect = edit_during_delivery
    assert tick(18, .08)[0] == 5


def test_summary_identifies_dividend_source_and_preserves_missing_spread():
    from src.opportunity import format_metric_lines, format_opportunity_detail

    snap = snapshot()
    snap.valuation_source = 'etf_holdings'
    snap.dividend_yield_used = 4.73
    assert '股息率 4.73%' in rule_ui.summary(snap)
    assert '股债利差' not in rule_ui.summary(snap)
    for text in [rule_ui.summary(snap), format_opportunity_detail(snap), " ".join(format_metric_lines(snap))]:
        assert 'ETF 持仓估算' in text
    snap.valuation_source = 'csindex'
    snap.pb = 0.93
    snap.dividend_bond_spread = 3.1659
    assert '股债利差 +3.17 个百分点' in rule_ui.summary(snap)
    assert 'PB 可含 ETF 持仓估算' not in rule_ui.summary(snap)
    assert 'PB 可含 ETF 持仓估算' in format_opportunity_detail(snap)
    assert 'PB 可含 ETF 持仓估算' in ' '.join(format_metric_lines(snap))
    for pb in (0, -1, float('nan')):
        snap.pb = pb
        detail = format_opportunity_detail(snap)
        metrics = ' '.join(format_metric_lines(snap))
        assert 'PB 可含' not in detail + metrics
        assert 'PB 缺失' in metrics and ' · PB：' not in detail
