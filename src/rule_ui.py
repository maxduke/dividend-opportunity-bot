"""Rule cards and snapshot navigation for Telegram; callbacks are owner-scoped."""

import asyncio
import html
import io
import json
import logging
import math
from dataclasses import fields
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from .chart_renderer import (
    build_chart_series_for_snapshot,
    degraded_score_labels,
    price_display_info,
    render_opportunity_chart,
)
from .config import (
    CROWDING_LEVEL_LABELS,
    DATA_QUALITY_LABELS,
    DRAWDOWN_HISTORY_DAYS,
    HIGH_RISK_WARNING_LABELS,
    KEY_HIST_CACHE,
    OPPORTUNITY_LEVEL_LABELS,
    SCORING_MODE_LABELS,
    TECHNICAL_HISTORY_DAYS,
)
from .data_fetcher import (
    get_history_data_cached,
    get_long_history_data_cached,
    long_history_is_usable,
    runtime_history_is_usable,
)
from .database import db_execute, delete_opportunity_rule, is_whitelisted, rule_is_current
from .user_tasks import task_manager
from .opportunity import (
    OpportunitySnapshot, evaluate_opportunity, format_drawdown_targets, format_opportunity_chunks,
    record_rule_evaluation, save_opportunity_snapshot, snapshot_dca_action,
    snapshot_key_drivers, snapshot_one_line_summary, snapshot_risk_warning, format_yield_summary,
)
from .presets import resolve_pricing_asset_code

logger = logging.getLogger(__name__)
TZ = ZoneInfo('Asia/Shanghai')


def button(label, user_id, action, value):
    return InlineKeyboardButton(label, callback_data=f'op:{user_id}:{action}:{value}')


def owned_rule(user_id, rule_id):
    return db_execute(
        'SELECT * FROM opportunity_rules WHERE id = ? AND user_id = ?',
        (rule_id, user_id), fetchone=True, swallow_errors=False,
    )


def rule_page(user_id, page=0):
    count = db_execute('SELECT COUNT(*) AS n FROM opportunity_rules WHERE user_id = ?',
                       (user_id,), fetchone=True, swallow_errors=False)['n']
    if not count:
        return '您还没有设置红利机会监控规则。使用 /addop 添加。', None
    page = max(0, min(page, count - 1))
    rule = db_execute('SELECT * FROM opportunity_rules WHERE user_id = ? ORDER BY id LIMIT 1 OFFSET ?',
                      (user_id, page), fetchone=True, swallow_errors=False)
    score = '暂无' if rule['last_score'] is None else f"{rule['last_score']:.0f}"
    name = html.escape(str(rule['asset_name'] or rule['asset_code'])[:120])
    benchmark = html.escape(str(rule['benchmark_name'] or rule['benchmark_code'])[:120])
    pricing_code = resolve_pricing_asset_code(rule)
    proxy_line = f'行情代理：{html.escape(pricing_code)}\n' if pricing_code != rule['asset_code'] else ''
    text = (
        f'<b>红利机会监控 · {page + 1}/{count}</b>\n\n'
        f"{name} ({rule['asset_code']}) · ID {rule['id']}\n"
        f'{proxy_line}'
        f"估值基准：{benchmark} ({rule['benchmark_code']})\n"
        f"状态：{'监控中' if rule['is_active'] else '已暂停（仍可手动查询）'}\n"
        f"最近评分：{score} · {OPPORTUNITY_LEVEL_LABELS.get(rule['last_level'], '暂无')}\n"
        f"告警阈值：{rule['min_score']:g}\n"
        f"规则更新：{html.escape(str(rule['updated_at']))}\n"
        '评分为最近一次观测，点击查询获取当前结果。'
    )
    rid = rule['id']
    rows = [
        [button('查询摘要', user_id, 'check', rid),
         button('查看图表', user_id, 'rulechart', rid)],
        [button('暂停' if rule['is_active'] else '恢复', user_id, 'off' if rule['is_active'] else 'on', rid),
         button('修改阈值', user_id, 'threshold', rid),
         button('删除', user_id, 'delete', rid)],
    ]
    nav = []
    if page:
        nav.append(button('上一条', user_id, 'page', page - 1))
    if page + 1 < count:
        nav.append(button('下一条', user_id, 'page', page + 1))
    if nav:
        rows.append(nav)
    return text, InlineKeyboardMarkup(rows)


def summary(snapshot):
    def label(labels, value):
        return html.escape(labels.get(value, value) or '暂无')
    proxy_line = (
        f'行情代理：{html.escape(snapshot.pricing_asset_code)}\n'
        if snapshot.pricing_asset_code and snapshot.pricing_asset_code != snapshot.asset_code
        else ''
    )
    score_breakdown_line = (
        f'估值 {snapshot.valuation_score:.0f}/45 · 长期 {snapshot.long_term_score:.0f}/25 · '
        f'战术 {snapshot.tactical_score:.0f}/20 · 拥挤 {snapshot.crowding_score:.0f}/10\n'
    )
    delta_line = (
        f'较上次：{html.escape(snapshot.score_delta_reason)}\n'
        if getattr(snapshot, 'score_delta_reason', None)
        else ''
    )
    crowding_line = (
        f'拥挤度：{snapshot.crowding_ratio:.2f}x（{html.escape(CROWDING_LEVEL_LABELS.get(snapshot.crowding_level, snapshot.crowding_level or "暂无"))}）\n'
        if getattr(snapshot, 'crowding_ratio', None) is not None
        else ''
    )
    risk = snapshot_risk_warning(snapshot)
    risk_line = f'{html.escape(HIGH_RISK_WARNING_LABELS[risk])}\n' if risk in HIGH_RISK_WARNING_LABELS else ''
    drivers = snapshot_key_drivers(snapshot)
    drivers_line = f'重点：{html.escape(drivers)}\n' if drivers else ''
    pos_parts = []
    price_label, display_price, _ = price_display_info(snapshot)
    if display_price is not None:
        if snapshot.technical_price_basis == 'qfq_history_close':
            pos_parts.append(f'{price_label} {display_price:.3f}（{snapshot.technical_price_date or "暂无"}）')
        else:
            pos_parts.append(f'{price_label} {display_price:.3f}')
    if snapshot.ma200 is not None:
        dev_str = f' ({snapshot.ma200_deviation * 100:+.1f}%)' if snapshot.ma200_deviation is not None else ''
        pos_parts.append(f'MA200 {snapshot.ma200:.3f}{dev_str}')
    if snapshot.position_52w is not None:
        pos_parts.append(f'52周位置 {snapshot.position_52w * 100:.0f}%')
    position_line = (' · '.join(pos_parts) + '\n') if pos_parts else ''
    text = (
        f'<b>{html.escape(snapshot.asset_name[:120])} ({snapshot.asset_code})</b>\n'
        f'{proxy_line}'
        f'规则 {snapshot.rule_id} · 估值基准：{html.escape(snapshot.benchmark_name[:120])} ({snapshot.benchmark_code})\n'
        f'评分：<b>{snapshot.total_score:.0f}/100</b> · {label(OPPORTUNITY_LEVEL_LABELS, snapshot.level)}\n'
        f'参考定投：{html.escape(snapshot_dca_action(snapshot))}\n'
        f'{drivers_line}'
        f'{risk_line}'
        f'{delta_line}'
        f'{format_yield_summary(snapshot)}'
        f'{position_line}'
        f'{format_drawdown_targets(snapshot)}'
        f'{score_breakdown_line}'
        f'{crowding_line}'
        f'模式：{label(SCORING_MODE_LABELS, snapshot.scoring_mode)}\n'
        f'数据：{label(DATA_QUALITY_LABELS, snapshot.data_quality)}\n'
        f'价格日期：{html.escape(snapshot.technical_price_date or "暂无")}\n'
        f'估值日期：{html.escape(snapshot.valuation_date or "暂无")}\n'
        f'计算时间：{html.escape(snapshot.snapshot_at)}'
    )
    if getattr(snapshot, 'active_model_available', None) is False:
        text += '\n⚠️ 候选模型回撤数据不可用，V2 评分仅作诊断展示。'
    if snapshot.technical_price_basis == 'unavailable':
        text += '\n⚠️ 部分评分：不包含 MA200、RSI14 和拥挤度。'
    elif snapshot.technical_price_basis == 'qfq_history_close':
        text += '\n⚠️ 使用历史收盘价，未使用实时行情。'
    if snapshot.data_quality != 'OK' and snapshot.data_notes:
        text += '\n' + html.escape(snapshot.data_notes[0][:300])
    return text


async def run_query(message, context, user_id, rules):
    await task_manager(context).submit(
        user_id, message, '查询机会评分',
        lambda work: _run_query(message, context, user_id, rules, work),
    )


async def _run_query(message, context, user_id, rules, work):
    succeeded = 0
    failed = 0
    skipped = 0
    for index, rule in enumerate(rules):
        await work.progress(f'已处理 {index}/{len(rules)} 条，正在查询规则 {rule["id"]}。')
        try:
            if not rule_is_current(rule):
                skipped += 1
                continue
            snapshot = await evaluate_opportunity(rule, context)
            work.check()
            if not rule_is_current(rule):
                skipped += 1
                continue
            snapshot_id = save_opportunity_snapshot(snapshot, critical=True)
            record_rule_evaluation(rule['id'], snapshot)
            markup = InlineKeyboardMarkup([[
                button('完整明细', user_id, 'details', snapshot_id),
                button('查看图表', user_id, 'chart', snapshot_id),
            ]])
            await message.reply_html(summary(snapshot), reply_markup=markup)
            succeeded += 1
        except Exception:
            work.check()
            failed += 1
            logger.exception('手动查询规则 %s 失败', rule['id'])
            await message.reply_text(
                f"规则 {rule['id']} 查询失败，请稍后重试。",
                reply_markup=InlineKeyboardMarkup([[button('重试本条', user_id, 'check', rule['id'])]]),
            )
    return f'查询完成：成功 {succeeded} 条，失败 {failed} 条，因规则变更跳过 {skipped} 条。'


def parse_threshold(value) -> float:
    score = float(value)
    if not math.isfinite(score) or not 0 <= score <= 100:
        raise ValueError('threshold out of range')
    return score


def set_threshold(user_id, rule_id, value):
    score = parse_threshold(value)
    if owned_rule(user_id, rule_id) is None:
        return False
    db_execute('UPDATE opportunity_rules SET min_score = ?, revision = revision + 1, updated_at = ? WHERE id = ? AND user_id = ?',
               (score, datetime.now(TZ).isoformat(), rule_id, user_id), swallow_errors=False)
    return True


def delete_confirmation(user_id, rule):
    return (
        f"确认删除规则 {rule['id']}（{rule['asset_code']}）？\n该规则的历史快照也会删除，无法撤销。",
        InlineKeyboardMarkup([[button('确认删除', user_id, 'confirm', rule['id']),
                               button('取消', user_id, 'page', 0)]]),
    )


async def _edit(query, text, markup=None):
    try:
        if getattr(query.message, 'photo', None):
            await query.edit_message_caption(caption=text, parse_mode='HTML', reply_markup=markup)
        else:
            await query.edit_message_text(text, parse_mode='HTML', reply_markup=markup)
    except BadRequest as exc:
        lowered = str(exc).lower()
        if 'message is not modified' in lowered:
            return
        if 'no text in the message' in lowered:
            await query.message.reply_text(text, reply_markup=markup)
            return
        raise


def load_saved_snapshot(snapshot_id: int, user_id: int):
    """Load and reconstruct an exact persisted snapshot owned by ``user_id``."""
    saved = db_execute(
        '''SELECT s.*, r.asset_code, r.asset_name,
        r.pricing_asset_code AS rule_pricing_asset_code,
        r.benchmark_code, r.benchmark_name
        FROM opportunity_snapshots s JOIN opportunity_rules r ON r.id = s.rule_id
        WHERE s.id = ? AND r.user_id = ?''',
        (snapshot_id, user_id), fetchone=True, swallow_errors=False,
    )
    if saved is None:
        return None
    data = dict(saved)
    data['asset_name'] = data['asset_name'] or data['asset_code']
    data['benchmark_name'] = data['benchmark_name'] or data['benchmark_code']
    if not data.get('pricing_asset_code'):
        data['pricing_asset_code'] = data.get('rule_pricing_asset_code')
    data['crowding_score'] = round(
        max(
            0.0,
            float(data.get('total_score') or 0)
            - float(data.get('valuation_score') or 0)
            - float(data.get('long_term_score') or 0)
            - float(data.get('tactical_score') or 0),
        ),
        2,
    )
    data['data_notes'] = json.loads(data['data_notes'] or '[]')
    if data.get('active_model_available') is not None:
        data['active_model_available'] = bool(data['active_model_available'])
    return OpportunitySnapshot(**{f.name: data[f.name] for f in fields(OpportunitySnapshot) if f.name in data})


async def _load_chart_history(context, pricing_code: str, now: datetime):
    """Load 3-5y qfq history on-demand via the shared daily cache, falling back to short history."""
    long_df = await get_long_history_data_cached(context, pricing_code, DRAWDOWN_HISTORY_DAYS, now)
    if long_df is not None and not long_df.empty and long_df.attrs.get('price_basis') == 'qfq':
        return long_df
    short_df = await get_history_data_cached(context, pricing_code, TECHNICAL_HISTORY_DAYS, now)
    if short_df is not None and not short_df.empty and short_df.attrs.get('price_basis') == 'qfq':
        return short_df
    return None


def _chart_caption(snapshot: OpportunitySnapshot, trend_channel) -> str:
    level_label = OPPORTUNITY_LEVEL_LABELS.get(snapshot.level, snapshot.level or '暂无')
    badge_tag, degraded_notice = degraded_score_labels(snapshot)
    tag_suffix = f'（{html.escape(badge_tag)}）' if badge_tag else ''
    lines = [
        f'<b>{html.escape(str(snapshot.asset_name or snapshot.asset_code)[:80])} ({html.escape(snapshot.asset_code)})</b>'
        f' · <b>{snapshot.total_score:.0f}/100</b>（{html.escape(level_label)}）{tag_suffix}',
    ]
    if degraded_notice:
        lines.append(f'⚠️ {html.escape(degraded_notice)}')
    lines.append(html.escape(snapshot_one_line_summary(snapshot)))
    if trend_channel is not None:
        lines.append(
            f'对数趋势通道：Z={trend_channel.current_z:+.2f}σ（年化 {trend_channel.annualized_growth * 100:+.1f}%，仅作诊断参考）'
        )
    return '\n'.join(lines)


async def run_chart_for_snapshot(message, context, user_id: int, snapshot: OpportunitySnapshot):
    """Render and send a chart for an already-persisted snapshot without altering rule state."""
    await task_manager(context).submit(
        user_id, message, '生成诊断图表',
        lambda work: _render_and_send_snapshot_chart(message, context, user_id, snapshot, work),
    )


async def _render_and_send_snapshot_chart(message, context, user_id, snapshot, work):
    now = datetime.now(TZ)
    pricing_code = snapshot.pricing_asset_code or snapshot.asset_code
    await work.progress(f'正在加载 {pricing_code} 历史行情并生成图表。')
    hist_df = await _load_chart_history(context, pricing_code, now)
    work.check()
    series, trend_channel = build_chart_series_for_snapshot(snapshot, hist_df)
    png_bytes = await asyncio.to_thread(
        render_opportunity_chart, snapshot, series, trend_channel=trend_channel,
    )
    work.check()
    await message.reply_photo(
        photo=io.BytesIO(png_bytes),
        filename=f'opchart_{snapshot.asset_code}.png',
        caption=_chart_caption(snapshot, trend_channel),
        parse_mode='HTML',
    )
    return f'图表已生成：{snapshot.asset_code}（{snapshot.total_score:.0f}/100）。'


async def run_chart_for_rule(message, context, user_id: int, rule):
    """Evaluate one rule with on-demand long history and send a diagnostic chart card."""
    await task_manager(context).submit(
        user_id, message, '生成诊断图表',
        lambda work: _evaluate_and_send_rule_chart(message, context, user_id, rule, work),
    )


async def _evaluate_and_send_rule_chart(message, context, user_id, rule, work):
    now = datetime.now(TZ)
    if not rule_is_current(rule):
        return '规则已变更或删除，已跳过图表生成。'
    pricing_code = resolve_pricing_asset_code(rule)
    await work.progress(f'正在加载 {pricing_code} 长历史行情。')
    hist_df = await _load_chart_history(context, pricing_code, now)
    work.check()
    if not rule_is_current(rule):
        return '规则已变更或删除，已跳过图表生成。'

    eval_hist_df = (
        hist_df
        if hist_df is not None and runtime_history_is_usable(hist_df, TECHNICAL_HISTORY_DAYS, now)
        else None
    )
    eval_long_df = (
        hist_df
        if hist_df is not None and long_history_is_usable(hist_df, DRAWDOWN_HISTORY_DAYS, now)
        else None
    )
    await work.progress(f'正在计算规则 {rule["id"]} 评分并渲染图表。')
    snapshot = await evaluate_opportunity(
        rule, context, hist_df=eval_hist_df, long_hist_df=eval_long_df,
    )
    work.check()
    if not rule_is_current(rule):
        return '规则已变更或删除，已跳过图表生成。'

    snapshot_id = save_opportunity_snapshot(snapshot, critical=True)
    record_rule_evaluation(rule['id'], snapshot)
    chart_hist_df = hist_df
    if chart_hist_df is None:
        chart_hist_df = context.bot_data.get(KEY_HIST_CACHE, {}).get(pricing_code)
    series, trend_channel = build_chart_series_for_snapshot(snapshot, chart_hist_df)
    png_bytes = await asyncio.to_thread(
        render_opportunity_chart, snapshot, series, trend_channel=trend_channel,
    )
    work.check()
    markup = InlineKeyboardMarkup([[button('完整明细', user_id, 'details', snapshot_id)]])
    await message.reply_photo(
        photo=io.BytesIO(png_bytes),
        filename=f'opchart_{snapshot.asset_code}.png',
        caption=_chart_caption(snapshot, trend_channel),
        parse_mode='HTML',
        reply_markup=markup,
    )
    return f'图表已生成：规则 {rule["id"]}（{snapshot.total_score:.0f}/100）。'


async def rule_callback(update, context):
    query = update.callback_query
    user_id = update.effective_user.id
    try:
        _, owner, action, raw_value = query.data.split(':')
        value = int(raw_value)
    except (ValueError, AttributeError):
        await query.answer('按钮无效，请重新使用 /oplist。', show_alert=True)
        return
    if owner != str(user_id) or not is_whitelisted(user_id):
        await query.answer('此按钮仅限原用户使用，且需要白名单权限。', show_alert=True)
        return
    if value < 0 or value > 2**63 - 1:
        await query.answer('按钮参数无效。', show_alert=True)
        return
    await query.answer()
    try:
        if action == 'page':
            await _edit(query, *rule_page(user_id, value))
            return
        if action == 'details':
            snapshot = load_saved_snapshot(value, user_id)
            if snapshot is None:
                await _edit(query, '该结果已删除或不属于您，请重新查询。')
                return
            # Read exactly the summary's persisted snapshot: expanding never fetches providers.
            for chunk in format_opportunity_chunks(snapshot):
                await query.message.reply_html(chunk)
            return
        if action == 'chart':
            snapshot = load_saved_snapshot(value, user_id)
            if snapshot is None:
                await _edit(query, '该结果已删除或不属于您，请重新查询。')
                return
            await run_chart_for_snapshot(query.message, context, user_id, snapshot)
            return
        rule = owned_rule(user_id, value)
        if rule is None:
            await _edit(query, '该规则已删除或不属于您，请重新使用 /oplist。')
            return
        if action == 'check':
            await run_query(query.message, context, user_id, [rule])
        elif action == 'rulechart':
            await run_chart_for_rule(query.message, context, user_id, rule)
        elif action in {'on', 'off'}:
            from .handlers import set_rule_active, start_resume
            if action == 'on' and not rule['is_active']:
                await start_resume(query.message, context, user_id, rule)
                return
            await set_rule_active(rule, user_id, context, action == 'on')
            page = db_execute('SELECT COUNT(*) AS n FROM opportunity_rules WHERE user_id = ? AND id < ?',
                              (user_id, value), fetchone=True, swallow_errors=False)['n']
            await _edit(query, *rule_page(user_id, page))
        elif action == 'threshold':
            await _edit(query, f"规则 {value} 当前阈值：{rule['min_score']:g}\n选择新阈值，或发送 /opthreshold {value} 分数（0–100）。",
                InlineKeyboardMarkup([[button(str(score), user_id, f'set{score}', value) for score in (60, 70, 80)],
                                      [button('返回列表', user_id, 'page', 0)]]))
        elif action in {'set60', 'set70', 'set80'}:
            set_threshold(user_id, value, action[3:])
            await _edit(query, f'✅ 规则 {value} 告警阈值已更新为 {action[3:]}。\n保留现有监控状态和历史记录。',
                        InlineKeyboardMarkup([[button('返回列表', user_id, 'page', 0)]]))
        elif action == 'delete':
            await _edit(query, *delete_confirmation(user_id, rule))
        elif action == 'confirm':
            delete_opportunity_rule(user_id, value)
            await _edit(query, f'✅ 规则 {value} 已删除。',
                        InlineKeyboardMarkup([[button('返回列表', user_id, 'page', 0)]]))
        else:
            await _edit(query, '按钮无效，请重新使用 /oplist。')
    except Exception:
        logger.exception('规则按钮处理失败 action=%s', action)
        await query.message.reply_text('操作未完成，请稍后重试或使用 /oplist 查看当前状态。')
