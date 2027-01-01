# -*- coding: utf-8 -*-

"""Scheduled Opportunity monitoring jobs.

The old standalone RSI-rule scheduler was intentionally removed. RSI6 is
calculated inside Opportunity evaluation and these jobs only operate on
``opportunity_rules``.
"""

from __future__ import annotations

import asyncio
import html
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter
from telegram.ext import ContextTypes

from .config import (
    ADMIN_USER_ID,
    BRIEFING_DAILY,
    BRIEFING_SMART,
    DATA_QUALITY_LABELS,
    DRAWDOWN_HISTORY_DAYS,
    DRAWDOWN_STATUS_LABELS,
    ENABLE_DRAWDOWN_DIAGNOSTICS,
    ENABLE_INTRADAY_MONITOR,
    HIGH_RISK_WARNING_LABELS,
    OPPORTUNITY_LEVEL_LABELS,
    REQUEST_INTERVAL_SECONDS,
    SCORING_MODE_LABELS,
    TECHNICAL_HISTORY_DAYS,
)
from .data_fetcher import (
    _fetch_all_realtime_quotes,
    ensure_daily_history_cache,
    get_history_data_cached,
    get_long_history_data_cached,
    history_cache_is_fresh,
    history_failure_is_fresh,
    long_history_failure_is_fresh,
    long_history_is_usable,
    runtime_history_is_usable,
)
from .database import db_execute, rule_is_current
from .market import (
    calendar_covers,
    ensure_trade_days_loaded,
    is_market_hours,
    is_session_time,
    is_trading_day,
)
from .metrics import level_icon, level_rank
from .opportunity import (
    briefing_drawdown_change,
    confirmed_briefing_close,
    evaluate_opportunity,
    format_briefing_overview,
    format_drawdown_targets,
    format_yield_summary,
    format_opportunity_alert,
    record_rule_alert,
    record_rule_evaluation,
    rule_has_model_transition,
    save_opportunity_snapshot,
    should_rebaseline_monitor_in_briefing,
    should_send_opportunity_alert,
    snapshot_key_drivers,
    snapshot_risk_warning,
    snapshot_should_persist,
    smart_briefing_triggers,
    sort_briefing_rules,
)
from .presets import resolve_pricing_asset_code
from .utils import split_message

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
CALENDAR_ALERT_DATE_KEY = "calendar_unavailable_alert_date"
CALENDAR_UNKNOWN_SINCE_KEY = "calendar_unknown_since"
# Several calendar retries fit in this window, so a single startup timeout is quiet.
CALENDAR_ALERT_GRACE = timedelta(minutes=5)


def _retry_after_seconds(exc: RetryAfter) -> int:
    retry_after = exc.retry_after
    if isinstance(retry_after, timedelta):
        retry_after = retry_after.total_seconds()
    return int(retry_after) + 1


async def _warn_if_calendar_unavailable(context, now, grace=timedelta(0)):
    """Alert the admin once per day when today's session status stays unknown.

    Jobs still skip such days: guessing a session could publish holiday data.
    """
    today = now.date()
    if today.weekday() >= 5 or calendar_covers(today):
        context.bot_data.pop(CALENDAR_UNKNOWN_SINCE_KEY, None)
        return
    unknown_since = context.bot_data.setdefault(CALENDAR_UNKNOWN_SINCE_KEY, now)
    if now - unknown_since < grace or context.bot_data.get(CALENDAR_ALERT_DATE_KEY) == today:
        return
    logger.warning("交易日历无法确认 %s 是否为交易日，每日简报和盘中监控将跳过。", today)
    try:
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=(
                "🚨 交易日历不可用\n\n"
                f"无法确认 {today.isoformat()} 是否为交易日，"
                "每日简报和盘中监控将跳过，直到日历恢复。\n"
                "机器人会自动重试加载交易日历。"
            ),
        )
    except Exception as exc:
        # Leave the date unmarked so the next job run retries the alert.
        logger.warning("向管理员发送交易日历告警失败: %s", exc)
        return
    context.bot_data[CALENDAR_ALERT_DATE_KEY] = today


async def _load_opportunity_history(context, codes, now):
    """Populate one shared qfq history cache, respecting failure cooldowns."""
    cache = ensure_daily_history_cache(context, now)
    if ENABLE_DRAWDOWN_DIAGNOSTICS:
        long_cache = context.bot_data.setdefault("long_hist_data_cache", {})
        long_missing = [
            code for code in codes
            if not history_cache_is_fresh(long_cache.get(code), DRAWDOWN_HISTORY_DAYS, now, is_long=True)
            and not long_history_failure_is_fresh(context, code, now)
        ]
        for index, code in enumerate(long_missing):
            if index and REQUEST_INTERVAL_SECONDS > 0:
                await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
            logger.debug("正在获取 %s 的扩展 qfq 长历史数据...", code)
            await get_long_history_data_cached(context, code, DRAWDOWN_HISTORY_DAYS, now)

    missing = [
        code for code in codes
        if not history_cache_is_fresh(cache.get(code), TECHNICAL_HISTORY_DAYS, now)
        and not history_failure_is_fresh(context, code, now)
    ]
    for index, code in enumerate(missing):
        if index and REQUEST_INTERVAL_SECONDS > 0:
            await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
        logger.debug("正在获取 %s 的 qfq 历史数据...", code)
        history = await get_history_data_cached(context, code, TECHNICAL_HISTORY_DAYS, now)
        if history is not None and not history.empty:
            cache[code] = history
    return cache


async def check_opportunity_job(context: ContextTypes.DEFAULT_TYPE):
    """Run at most one intraday Opportunity check at a time."""
    lock = context.bot_data.setdefault("check_opportunity_job_lock", asyncio.Lock())
    if lock.locked():
        logger.warning("上一次 Opportunity 检查仍在运行，本次跳过以避免重复请求。")
        return
    async with lock:
        await _check_opportunity_job(context)


async def _check_opportunity_job(context: ContextTypes.DEFAULT_TYPE):
    if not ENABLE_INTRADAY_MONITOR:
        return
    await ensure_trade_days_loaded()
    current = datetime.now(SHANGHAI_TZ)
    if is_session_time(current):
        await _warn_if_calendar_unavailable(context, current, grace=CALENDAR_ALERT_GRACE)
    if not is_market_hours():
        return

    rules = db_execute(
        """
        SELECT opportunity_rules.*
        FROM opportunity_rules
        INNER JOIN whitelist ON whitelist.user_id = opportunity_rules.user_id
        WHERE opportunity_rules.is_active = 1
        """,
        fetchall=True,
    ) or []
    if not rules:
        return

    now = datetime.now(SHANGHAI_TZ)
    codes = sorted({resolve_pricing_asset_code(rule) for rule in rules})
    history = await _load_opportunity_history(context, codes, now)
    quotes, success = await _fetch_all_realtime_quotes(context, codes)
    if not success:
        return
    await _evaluate_opportunity_rules(context, rules, quotes, history, now)


async def _send_opportunity_alert(context, rule, snapshot, reason) -> bool:
    message = format_opportunity_alert(snapshot, reason=reason)
    for attempt in range(2):
        try:
            if not rule_is_current(rule):
                return False
            await context.bot.send_message(
                chat_id=rule["user_id"], text=message, parse_mode=ParseMode.HTML
            )
            return True
        except RetryAfter as exc:
            if attempt:
                return False
            wait_seconds = _retry_after_seconds(exc)
            logger.warning(
                "Opportunity 告警触发限流，%s秒后重试。用户: %s",
                wait_seconds,
                rule["user_id"],
            )
            await asyncio.sleep(wait_seconds)
        except Forbidden:
            db_execute(
                "UPDATE opportunity_rules SET is_active = 0, revision = revision + 1, updated_at = ? WHERE user_id = ?",
                (datetime.now(SHANGHAI_TZ).isoformat(), rule["user_id"]),
                swallow_errors=False,
            )
            logger.warning(
                "无法向用户 %s 发送 Opportunity 告警，已停用该用户的监控规则。",
                rule["user_id"],
            )
            return False
        except Exception as exc:
            logger.error("向用户 %s 发送 Opportunity 告警失败: %s", rule["user_id"], exc)
            return False
    return False


def _opportunity_alerts_today(rule_id: int, today: datetime) -> int:
    row = db_execute(
        """
        SELECT COUNT(*) AS count FROM opportunity_snapshots
        WHERE rule_id = ? AND alert_sent = 1 AND snapshot_at >= ? AND snapshot_at < ?
        """,
        (rule_id, today.strftime("%Y-%m-%d"), (today + timedelta(days=1)).strftime("%Y-%m-%d")),
        fetchone=True,
        swallow_errors=False,
    )
    return int(row["count"]) if row else 0


async def _evaluate_opportunity_rules(context, rules, quotes, history, now):
    for rule in rules:
        try:
            if not rule_is_current(rule):
                continue
            pricing_code = resolve_pricing_asset_code(rule)
            quote = quotes.get(pricing_code)
            if quote is None:
                logger.warning("实时价格缺失，跳过 Opportunity Rule: %s", rule["id"])
                continue
            snapshot = await evaluate_opportunity(
                rule,
                context,
                quote=quote,
                hist_df=(
                    cached
                    if runtime_history_is_usable(
                        (cached := history.get(pricing_code)),
                        TECHNICAL_HISTORY_DAYS,
                        now,
                    )
                    else None
                ),
            )
            if not rule_is_current(rule):
                continue
            alerts_today = _opportunity_alerts_today(rule["id"], now)
            notified = []
            if alerts_today:
                notified = db_execute(
                    """SELECT level FROM opportunity_snapshots
                    WHERE rule_id = ? AND alert_sent = 1
                        AND snapshot_at >= ? AND snapshot_at < ?""",
                    (
                        rule["id"], now.strftime("%Y-%m-%d"),
                        (now + timedelta(days=1)).strftime("%Y-%m-%d"),
                    ),
                    fetchall=True, swallow_errors=False,
                )
            highest_level = max((row["level"] for row in notified), key=level_rank, default=None)
            should_alert, reason = should_send_opportunity_alert(
                rule, snapshot, now=now, alerts_today=alerts_today,
                highest_alert_level_today=highest_level,
            )
            sent = await _send_opportunity_alert(context, rule, snapshot, reason) if should_alert else False
            if should_alert and not sent:
                # Preserve the old baseline so a transient Telegram failure can retry.
                continue
            if not rule_is_current(rule):
                # If the user edited the rule while Telegram was delivering the alert,
                # still persist the sent-alert audit (unless the rule was deleted) so
                # cooldown and daily alert limits remain accurate.
                if sent and db_execute(
                    "SELECT 1 FROM opportunity_rules WHERE id = ? AND user_id = ?",
                    (rule["id"], rule["user_id"]),
                    fetchone=True,
                ):
                    save_opportunity_snapshot(snapshot, alert_sent=True)
                    record_rule_alert(rule["id"], snapshot, now)
                    logger.info("[OPPORTUNITY] 已发送告警 rule=%s reason=%s", rule["id"], reason)
                continue
            if snapshot_should_persist(rule["id"], snapshot, alert_sent=sent):
                save_opportunity_snapshot(snapshot, alert_sent=sent)
            if rule_has_model_transition(rule, snapshot):
                reset_date = (now.astimezone(SHANGHAI_TZ) if now.tzinfo else now).date().isoformat()
                record_rule_evaluation(
                    rule["id"], snapshot, now, monitor=True, model_reset_date=reset_date
                )
            else:
                record_rule_evaluation(rule["id"], snapshot, now, monitor=True)
            if sent:
                record_rule_alert(rule["id"], snapshot, now)
                logger.info("[OPPORTUNITY] 已发送告警 rule=%s reason=%s", rule["id"], reason)
        except Exception as exc:
            logger.exception("[OPPORTUNITY] 评估规则 %s 失败: %s", rule["id"], exc)


async def daily_briefing_job(context: ContextTypes.DEFAULT_TYPE):
    """Run at most one daily briefing job at a time."""
    lock = context.bot_data.setdefault("daily_briefing_job_lock", asyncio.Lock())
    if lock.locked():
        logger.warning("上一次每日简报任务仍在运行，本次跳过以避免重复推送。")
        return
    async with lock:
        await _daily_briefing_job(context)


def _row_briefing_mode(row) -> int:
    try:
        value = row["daily_briefing_enabled"]
    except (KeyError, IndexError, TypeError):
        return BRIEFING_DAILY
    if value is None:
        return BRIEFING_DAILY
    try:
        return int(value)
    except (TypeError, ValueError):
        return BRIEFING_DAILY


def _record_briefing_tier(rule, tier):
    # An edit, pause or resume during Telegram delivery invalidates this observation.
    db_execute(
        """UPDATE opportunity_rules SET last_drawdown_tier = ?
           WHERE id = ? AND user_id = ? AND is_active = 1 AND revision = ?""",
        (tier, rule["id"], rule["user_id"], rule["revision"]),
    )


async def _daily_briefing_job(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(SHANGHAI_TZ)
    await ensure_trade_days_loaded(now)
    await _warn_if_calendar_unavailable(context, now)
    if not is_trading_day(now):
        logger.info("今天 (%s) 非交易日，跳过每日简报。", now.strftime("%Y-%m-%d"))
        return

    enabled_users = db_execute(
        "SELECT user_id, daily_briefing_enabled FROM whitelist WHERE daily_briefing_enabled IN (1, 2)",
        fetchall=True,
    ) or []
    if not enabled_users:
        return
    user_modes = {row["user_id"]: _row_briefing_mode(row) for row in enabled_users}
    user_ids = set(user_modes)
    placeholders = ",".join("?" for _ in user_ids)
    rules = db_execute(
        f"SELECT * FROM opportunity_rules WHERE is_active = 1 AND user_id IN ({placeholders})",
        tuple(user_ids),
        fetchall=True,
    ) or []
    if not rules:
        return

    codes = sorted({resolve_pricing_asset_code(rule) for rule in rules})
    quotes, success = await _fetch_all_realtime_quotes(context, codes)
    if not success:
        logger.warning("每日简报实时行情不可用，将尝试历史收盘与估值数据。")
    history = await _load_opportunity_history(context, codes, now)

    briefing_date = (now.astimezone(SHANGHAI_TZ) if now.tzinfo else now).date().isoformat()
    snapshots = {}
    for rule in rules:
        pricing_code = resolve_pricing_asset_code(rule)
        quote = quotes.get(pricing_code)
        try:
            if not rule_is_current(rule):
                continue
            snapshot = await evaluate_opportunity(
                rule,
                context,
                quote=quote,
                fetch_quote=False,
                hist_df=(
                    cached
                    if runtime_history_is_usable(
                        (cached := history.get(pricing_code)),
                        TECHNICAL_HISTORY_DAYS,
                        now,
                    )
                    else None
                ),
            )
            if not rule_is_current(rule):
                continue
            rebaseline_monitor = should_rebaseline_monitor_in_briefing(
                rule,
                snapshot,
                intraday_monitor_enabled=ENABLE_INTRADAY_MONITOR,
            )
            save_opportunity_snapshot(snapshot)
            if rebaseline_monitor:
                record_rule_evaluation(
                    rule["id"],
                    snapshot,
                    now,
                    monitor=True,
                    model_reset_date=briefing_date,
                )
            else:
                record_rule_evaluation(rule["id"], snapshot, now)
            snapshots[rule["id"]] = snapshot
        except Exception as exc:
            logger.exception("每日简报计算 Opportunity Rule %s 失败: %s", rule["id"], exc)

    rules_by_user = defaultdict(list)
    for rule in rules:
        rules_by_user[rule["user_id"]].append(rule)
    today = now.strftime("%Y年%m月%d日")
    for user_id, user_rules in rules_by_user.items():
        ordered_rules = sort_briefing_rules([r for r in user_rules if rule_is_current(r)], snapshots)
        if not ordered_rules:
            continue
        mode = user_modes.get(user_id, BRIEFING_DAILY)
        changes = {}
        for rule in ordered_rules:
            snap = snapshots.get(rule["id"])
            if snap is None:
                continue
            tier = briefing_drawdown_change(rule, snap, now)
            if tier is not None:
                changes[rule["id"]] = tier
            if tier == 0:
                # Recovery is an observation, including on a silent smart briefing.
                _record_briefing_tier(rule, 0)
        should_send, reasons = smart_briefing_triggers(
            ordered_rules, snapshots, now=now, tier_changes=changes
        )
        if mode == BRIEFING_SMART and not should_send:
            logger.info("静默巡检完成（用户 %s）：没有新回撤档、评分达标或数据异常。", user_id)
            continue
        period = "收盘后" if now.hour >= 15 else "收盘前"
        title = f"🔔 <b>{period}红利机会提醒" if mode == BRIEFING_SMART else f"📰 <b>{period}红利机会简报"
        message = f"{title}（{today}）</b>\n"
        if reasons:
            label = "触发原因" if mode == BRIEFING_SMART else "今日关注"
            message += f"{label}：{html.escape('；'.join(reasons))}\n"
        message += "\n"
        if any(
            snapshots.get(rule["id"]) is not None
            and snapshots[rule["id"]].technical_price_basis == "unavailable"
            for rule in ordered_rules
        ):
            message += (
                "⚠️ 一个或多个资产的技术数据已降级。\n"
                "请使用 /opcheck 查看详情。\n\n"
            )
        message += format_briefing_overview(ordered_rules, snapshots)
        if any(resolve_pricing_asset_code(rule) != rule["asset_code"] for rule in ordered_rules):
            message += "联接基金按代理 ETF 观察回撤，参考价不代表申购净值。\n\n"
        for rule in ordered_rules:
            snapshot = snapshots.get(rule["id"])
            if snapshot is None:
                asset_label = html.escape(str(rule["asset_name"] or rule["asset_code"]))
                message += f"❓ {asset_label} ({rule['asset_code']}) 查询失败，请稍后使用 /opcheck {rule['id']} 重试\n\n"
                continue
            if confirmed_briefing_close(snapshot, now):
                message += "使用当日已确认的前复权收盘价。\n"
            elif snapshot.technical_price_basis == "qfq_history_close":
                message += "⚠️ 实时行情未用于评分，本条使用历史收盘价。\n"
                if snapshot.data_notes:
                    message += html.escape(snapshot.data_notes[0]) + "\n"
            technically_degraded = snapshot.technical_price_basis == "unavailable"
            displayed_quality = "DEGRADED" if technically_degraded else snapshot.data_quality
            proxy_suffix = (
                f" [代理 {html.escape(snapshot.pricing_asset_code)}]"
                if snapshot.pricing_asset_code and snapshot.pricing_asset_code != snapshot.asset_code
                else ""
            )
            prior = rule["last_drawdown_tier"] if "last_drawdown_tier" in rule.keys() else None
            target = format_drawdown_targets(
                snapshot, compact=True, notified_tier=changes.get(rule["id"], prior or 0)
            )
            extra_lines = f"  {target}\n" if target else ""
            drivers = snapshot_key_drivers(snapshot)
            if drivers:
                extra_lines += f"  重点：{html.escape(drivers)}\n"
            if snapshot.ma200_deviation is not None:
                extra_lines += f"  MA200 偏离 {snapshot.ma200_deviation:+.1%}\n"
            if snapshot.dividend_yield_used is not None and not snapshot.has_pb:
                extra_lines += "  PB 缺失，估值中该项计 0 分\n"
            risk = snapshot_risk_warning(snapshot)
            if risk in HIGH_RISK_WARNING_LABELS:
                extra_lines += f"  {html.escape(HIGH_RISK_WARNING_LABELS[risk])}\n"
            if getattr(snapshot, "score_delta_reason", None):
                extra_lines += f"  较上次：{html.escape(snapshot.score_delta_reason)}\n"
            if getattr(snapshot, "drawdown_status", None) is not None:
                dd_q = getattr(snapshot, "drawdown_percentile_252", None)
                dd_252 = getattr(snapshot, "drawdown_52w", None)
                dd_mdd = getattr(snapshot, "max_drawdown_3y", None)
                if dd_q is not None and dd_252 is not None:
                    mdd_part = f" | 近3年最大 {dd_mdd * 100:.1f}%" if dd_mdd is not None else ""
                    extra_lines += (
                        f"  回撤(研究)：252日 {dd_252 * 100:.1f}%（分位 {dd_q * 100:.0f}%）{mdd_part}\n"
                    )
                else:
                    dd_label = DRAWDOWN_STATUS_LABELS.get(snapshot.drawdown_status, snapshot.drawdown_status)
                    extra_lines += f"  回撤(研究)：{html.escape(dd_label)}\n"
            if technically_degraded:
                extra_lines += "  技术数据：不可用\n"
            message += (
                f"{level_icon(snapshot.level)} <b>{html.escape(snapshot.asset_name)}</b> ({snapshot.asset_code}){proxy_suffix}\n"
                f"  评分：<b>{snapshot.total_score:.0f}</b> | 等级：{OPPORTUNITY_LEVEL_LABELS.get(snapshot.level, snapshot.level)}\n"
                + "".join(f"  {line}\n" for line in format_yield_summary(snapshot).splitlines())
                + extra_lines
                + f"  模式：<code>{html.escape(SCORING_MODE_LABELS.get(snapshot.scoring_mode, snapshot.scoring_mode))}</code> | 数据：<code>{html.escape(DATA_QUALITY_LABELS.get(displayed_quality, displayed_quality))}</code>\n"
                f"  截至：价格 {html.escape(snapshot.technical_price_date or '暂无')} | 估值 {html.escape(snapshot.valuation_date or '暂无')}\n"
                + "\n"
            )
        try:
            for chunk in split_message(message):
                for attempt in range(2):
                    try:
                        await context.bot.send_message(
                            chat_id=user_id, text=chunk, parse_mode=ParseMode.HTML
                        )
                        break
                    except RetryAfter as exc:
                        if attempt:
                            raise
                        wait_seconds = _retry_after_seconds(exc)
                        logger.warning(
                            "每日简报触发限流，%s秒后重试。用户: %s",
                            wait_seconds,
                            user_id,
                        )
                        await asyncio.sleep(wait_seconds)
            for rule in ordered_rules:
                tier = changes.get(rule["id"])
                if tier:
                    _record_briefing_tier(rule, tier)
            logger.info("已成功向用户 %s 发送每日 Opportunity 简报。", user_id)
        except Forbidden:
            db_execute(
                "UPDATE whitelist SET daily_briefing_enabled = 0 WHERE user_id = ?",
                (user_id,),
            )
            logger.warning("无法向用户 %s 发送每日简报，已自动关闭该用户的每日简报。", user_id)
        except Exception as exc:
            logger.error("向用户 %s 发送每日简报时发生未知错误: %s", user_id, exc)
