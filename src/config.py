# -*- coding: utf-8 -*-

import logging
import math
import os
import re
import sys

from .scoring_config import DRAWDOWN_CANDIDATE_MODELS

# --- 日志配置 ---
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
)
for _logger_name in ("httpx", "telegram.ext", "apscheduler"):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

_CONFIG_PARSE_ERRORS = []
_ASCII_INT_RE = re.compile(r"^[+-]?[0-9]+$")


def _parse_int(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip()
    if not _ASCII_INT_RE.fullmatch(value):
        message = f"{name} 必须是 ASCII 整数，当前值: {raw!r}"
        _CONFIG_PARSE_ERRORS.append(message)
        return default
    try:
        return int(value)
    except ValueError:
        message = f"{name} 不是合法整数，当前值: {raw!r}"
        _CONFIG_PARSE_ERRORS.append(message)
        return default


def _parse_float(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    if not raw.strip().isascii():
        message = f"{name} 必须使用 ASCII 数字，当前值: {raw!r}"
        _CONFIG_PARSE_ERRORS.append(message)
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        message = f"{name} 必须是数字，当前值: {raw!r}"
        _CONFIG_PARSE_ERRORS.append(message)
        return default
    if not math.isfinite(value):
        message = f"{name} 必须是有限数字，当前值: {raw!r}"
        _CONFIG_PARSE_ERRORS.append(message)
        return default
    return value


def _parse_bool(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    message = f"{name} 只能是 true 或 false，当前值: {raw!r}"
    _CONFIG_PARSE_ERRORS.append(message)
    return default

# --- 机器人配置 (从环境变量读取) ---
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN')
ADMIN_USER_ID = _parse_int('ADMIN_USER_ID', None)
CHECK_INTERVAL_SECONDS = _parse_int('CHECK_INTERVAL_SECONDS', 60)
DB_FILE = os.getenv('DB_FILE', 'rules.db')

# --- 监控参数配置 ---
RSI_PERIOD = _parse_int('RSI_PERIOD', 6)
# User-visible indicator name; stored columns keep the machine name ``rsi6``.
RSI_LABEL = f"RSI{RSI_PERIOD}"
# Opportunity technical history is always forward-adjusted.  This is a
# correctness invariant, not an end-user scoring switch.
PRICE_ADJUSTMENT = 'qfq'
TECHNICAL_HISTORY_DAYS = _parse_int('TECHNICAL_HISTORY_DAYS', 1800)
ENABLE_DRAWDOWN_DIAGNOSTICS = _parse_bool('ENABLE_DRAWDOWN_DIAGNOSTICS', False)
ENABLE_DRAWDOWN_SHADOW = _parse_bool('ENABLE_DRAWDOWN_SHADOW', False)
DRAWDOWN_HISTORY_DAYS = _parse_int('DRAWDOWN_HISTORY_DAYS', max(1800, TECHNICAL_HISTORY_DAYS))
CHART_FONT_PATH = os.getenv('CHART_FONT_PATH', '').strip()
ENABLE_INTRADAY_MONITOR = _parse_bool('ENABLE_INTRADAY_MONITOR')
VALUATION_CACHE_HOURS = _parse_float('VALUATION_CACHE_HOURS', 12.0)
BOND_CACHE_HOURS = _parse_float('BOND_CACHE_HOURS', 12.0)
ETF_HOLDINGS_CACHE_DAYS = _parse_float('ETF_HOLDINGS_CACHE_DAYS', 14.0)
VALUATION_STALE_MAX_TRADING_DAYS = _parse_int('VALUATION_STALE_MAX_TRADING_DAYS', 3)
VALUATION_PERCENTILE_MIN_OBS = _parse_int('VALUATION_PERCENTILE_MIN_OBS', 252)
VALUATION_PERCENTILE_MIN_SPAN_YEARS = _parse_float('VALUATION_PERCENTILE_MIN_SPAN_YEARS', 2.0)
VALUATION_PERCENTILE_LOOKBACK_YEARS = _parse_int('VALUATION_PERCENTILE_LOOKBACK_YEARS', 5)
CSI_DIVIDEND_YIELD_FIELD = os.getenv('CSI_DIVIDEND_YIELD_FIELD', '股息率2')
_LEGACY_SCORING_MODEL_ENV = os.getenv('SCORING_MODEL', '').strip().lower()
SCORING_MODEL = 'v2'
OPPORTUNITY_ACTIVE_MODEL = (os.getenv('OPPORTUNITY_ACTIVE_MODEL', 'v2').strip().lower() or 'v2')
VALID_OPPORTUNITY_ACTIVE_MODELS = frozenset(
    {'v2'} | {k for k, v in DRAWDOWN_CANDIDATE_MODELS.items() if v.get('promotable', False)}
)
BROAD_MARKET_SYMBOL = os.getenv('BROAD_MARKET_SYMBOL', 'sh000300').strip()
OPPORTUNITY_ALERT_THRESHOLD = _parse_float('OPPORTUNITY_ALERT_THRESHOLD', 60.0)
MIN_VALUATION_SCORE_FOR_OPPORTUNITY = _parse_float('MIN_VALUATION_SCORE_FOR_OPPORTUNITY', 18.0)
OPPORTUNITY_ALERT_COOLDOWN_MINUTES = _parse_int('OPPORTUNITY_ALERT_COOLDOWN_MINUTES', 240)
OPPORTUNITY_MAX_ALERTS_PER_DAY = _parse_int('OPPORTUNITY_MAX_ALERTS_PER_DAY', 1)

# --- 高级配置 ---
FETCH_FAILURE_THRESHOLD = _parse_int('FETCH_FAILURE_THRESHOLD', 5)
REQUEST_INTERVAL_SECONDS = _parse_float('REQUEST_INTERVAL_SECONDS', 1.0)
BRIEFING_TIMES_STR = os.getenv('DAILY_BRIEFING_TIMES', '14:50')
FETCH_RETRY_ATTEMPTS = _parse_int('FETCH_RETRY_ATTEMPTS', 3)
FETCH_RETRY_DELAY_SECONDS = _parse_int('FETCH_RETRY_DELAY_SECONDS', 5)
AKSHARE_CALL_TIMEOUT_SECONDS = _parse_float('AKSHARE_CALL_TIMEOUT_SECONDS', 15.0)
AKSHARE_PROXY_CALL_TIMEOUT_SECONDS = _parse_float('AKSHARE_PROXY_CALL_TIMEOUT_SECONDS', 300.0)
HISTORY_FAILURE_COOLDOWN_MINUTES = _parse_float('HISTORY_FAILURE_COOLDOWN_MINUTES', 30.0)
ENABLE_AKSHARE_PROXY_PATCH = _parse_bool('ENABLE_AKSHARE_PROXY_PATCH')
AKSHARE_PROXY_AUTH_IP = os.getenv('AKSHARE_PROXY_AUTH_IP', '101.201.173.125').strip()
AKSHARE_PROXY_AUTH_TOKEN = os.getenv('AKSHARE_PROXY_AUTH_TOKEN', '').strip()
AKSHARE_PROXY_RETRY = _parse_int('AKSHARE_PROXY_RETRY', 30)
AKSHARE_PROXY_HOOK_DOMAINS = os.getenv(
    'AKSHARE_PROXY_HOOK_DOMAINS',
    'push2.eastmoney.com,push2his.eastmoney.com',
)
AKSHARE_PROXY_BALANCE_CACHE_MINUTES = _parse_float('AKSHARE_PROXY_BALANCE_CACHE_MINUTES', 30.0)
AKSHARE_PROXY_LOW_BALANCE_THRESHOLD = _parse_float('AKSHARE_PROXY_LOW_BALANCE_THRESHOLD', 0.0)

# --- 行情数据源配置 ---
MARKET_DATA_PROVIDER = (
    os.getenv('MARKET_DATA_PROVIDER', 'akshare').strip().lower() or 'akshare'
)
VALID_MARKET_DATA_PROVIDERS = frozenset({'akshare', 'hithink'})
HITHINK_API_KEY = os.getenv('HITHINK_API_KEY', '').strip()
HITHINK_API_KEY_FILE = os.getenv('HITHINK_API_KEY_FILE', '').strip()
HITHINK_BASE_URL = (
    os.getenv('HITHINK_BASE_URL', 'https://fuyao.aicubes.cn').strip().rstrip('/')
)
HITHINK_TIMEOUT_SECONDS = _parse_float('HITHINK_TIMEOUT_SECONDS', 15.0)
HITHINK_MAX_RETRIES = _parse_int('HITHINK_MAX_RETRIES', 3)
HITHINK_RETRY_BASE_DELAY_SECONDS = _parse_float('HITHINK_RETRY_BASE_DELAY_SECONDS', 1.0)
HITHINK_MAX_RETRY_DELAY_SECONDS = _parse_float('HITHINK_MAX_RETRY_DELAY_SECONDS', 16.0)
HITHINK_ETF_MAX_SAFE_DAYS = 1824


def resolve_hithink_api_key(
    env_key: str | None = None,
    key_file: str | None = None,
) -> str:
    """Resolve the HiThink API key from env or an explicit key file without logging it."""
    key = os.getenv('HITHINK_API_KEY', '') if env_key is None else env_key
    key = str(key or '').strip()
    if key:
        return key
    path_raw = os.getenv('HITHINK_API_KEY_FILE', '') if key_file is None else key_file
    path_raw = str(path_raw or '').strip()
    if not path_raw:
        return ''
    try:
        expanded = os.path.expanduser(path_raw)
        with open(expanded, 'r', encoding='utf-8') as handle:
            return handle.read().strip()
    except OSError:
        return ''


# --- 应用内常量 ---
KEY_HIST_CACHE = 'hist_data_cache'
KEY_LONG_HIST_CACHE = 'long_hist_data_cache'
KEY_NAME_CACHE = 'name_cache'
KEY_CACHE_DATE = 'cache_date'
KEY_CACHE_PROVIDER = 'cache_provider'
KEY_CACHE_REFRESHED_AT = 'cache_refreshed_at'
KEY_HIST_FAILURE_CACHE = 'hist_failure_cache'
KEY_LONG_HIST_FAILURE_CACHE = 'long_hist_failure_cache'
KEY_BROAD_MARKET_CACHE = 'broad_market_cache'
KEY_BROAD_MARKET_FAILURE_AT = 'broad_market_failure_at'
KEY_QUOTE_FAILURE_COUNTS = 'quote_failure_counts'
KEY_QUOTE_FAILURE_NOTIFIED = 'quote_failure_notification_sent'
STOCK_PREFIXES = ('0', '3', '6', '4', '8')
ETF_PREFIXES = ('5', '1')

# Telegram 展示层标签；数据库和评分逻辑继续使用英文机器值。
OPPORTUNITY_LEVEL_LABELS = {
    'NEUTRAL': '中性',
    'WATCH': '关注',
    'MODERATE': '中等机会',
    'STRONG': '较强机会',
    'RARE': '稀有机会',
}
SCORING_MODE_LABELS = {
    'NONE': '不可评分',
    'PERCENTILE': '历史分位',
    'ABSOLUTE_FALLBACK': '绝对值回退',
    'MIXED': '混合模式',
}
DATA_QUALITY_LABELS = {
    'OK': '正常',
    'DEGRADED': '降级',
    'VALUATION_UNAVAILABLE': '估值不可用',
    'STALE_VALUATION': '估值过期',
    'BOND_YIELD_UNAVAILABLE': '国债收益率不可用',
    'INSUFFICIENT_TECHNICAL_HISTORY': '技术历史数据不足',
    'INSUFFICIENT_VALUATION_HISTORY': '估值历史数据不足',
}
DRAWDOWN_STATUS_LABELS = {
    'MATURE_FULL': '完整参考（3年）',
    'MATURE_PARTIAL': '部分参考（2年+）',
    'INSUFFICIENT_HISTORY': '暂无（历史不足）',
    'INVALID_DATA': '暂无（数据异常）',
    'UNAVAILABLE': '暂无',
}
TECHNICAL_BASIS_LABELS = {
    'unavailable': '不可用',
    'qfq_realtime': '前复权实时价（qfq）',
    'qfq_history_close': '前复权历史收盘价（qfq）',
}
PROXY_STATE_LABELS = {
    'DISABLED': '未启用',
    'POSITIVE': '余额充足',
    'NO_BALANCE_OR_INVALID': '余额不足或 Token 无效',
    'UNVERIFIED': '无法验证',
    'LOW_BALANCE': '余额偏低',
}
VALUATION_SOURCE_LABELS = {
    'csindex': '中证指数',
    'etf_holdings': 'ETF持仓加权',
    'csv_import': '本地历史导入',
}
CROWDING_LEVEL_LABELS = {
    'LOW': '低拥挤（筹码清爽）',
    'NORMAL': '正常',
    'ELEVATED': '偏热',
    'OVERHEATED': '⚠️ 拥挤过热',
}
HIGH_RISK_WARNING_LABELS = {
    'OVERHEATED_HIGH': '🔥 高位过热区：建议暂停定投，可评估分批止盈',
    'OVERVALUED_HIGH': '⚠️ 高位偏贵区：建议暂停定投，注意回撤风险',
    'STRETCHED_HIGH': '⏸️ 趋势高位区：建议暂停定投，等回落再补（不建议卖出底仓）',
}
BRIEFING_OFF = 0
BRIEFING_DAILY = 1
BRIEFING_SMART = 2
BRIEFING_MODE_LABELS = {
    BRIEFING_OFF: '关闭',
    BRIEFING_DAILY: '开启（每日推送）',
    BRIEFING_SMART: '静默巡检（达标/异常才推）',
}


def _valid_briefing_time(value):
    parts = value.split(':')
    if len(parts) != 2 or not all(re.fullmatch(r'[0-9]+', part) for part in parts):
        return False
    try:
        hour, minute = (int(part) for part in parts)
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


def validate_config():
    """验证关键配置值的合法性，不合法则退出。"""
    errors = list(_CONFIG_PARSE_ERRORS)

    if not TELEGRAM_TOKEN:
        errors.append("TELEGRAM_TOKEN 未设置")
    if ADMIN_USER_ID is None or ADMIN_USER_ID <= 0:
        errors.append("ADMIN_USER_ID 未设置或不是合法的正整数")

    if CHECK_INTERVAL_SECONDS <= 0:
        errors.append(f"CHECK_INTERVAL_SECONDS 必须 > 0，当前值: {CHECK_INTERVAL_SECONDS}")
    if RSI_PERIOD <= 0:
        errors.append(f"RSI_PERIOD 必须 > 0，当前值: {RSI_PERIOD}")
    if TECHNICAL_HISTORY_DAYS <= RSI_PERIOD:
        errors.append(
            f"TECHNICAL_HISTORY_DAYS({TECHNICAL_HISTORY_DAYS}) 必须 > RSI_PERIOD({RSI_PERIOD})"
        )
    if DRAWDOWN_HISTORY_DAYS < max(TECHNICAL_HISTORY_DAYS, 1000):
        errors.append(
            f"DRAWDOWN_HISTORY_DAYS({DRAWDOWN_HISTORY_DAYS}) 必须 >= max(TECHNICAL_HISTORY_DAYS, 1000)"
        )
    if ENABLE_DRAWDOWN_SHADOW and not ENABLE_DRAWDOWN_DIAGNOSTICS:
        errors.append("ENABLE_DRAWDOWN_SHADOW=true 时必须同时启用 ENABLE_DRAWDOWN_DIAGNOSTICS=true")
    if OPPORTUNITY_ACTIVE_MODEL not in VALID_OPPORTUNITY_ACTIVE_MODELS:
        allowed = ", ".join(sorted(VALID_OPPORTUNITY_ACTIVE_MODELS))
        errors.append(
            f"OPPORTUNITY_ACTIVE_MODEL={OPPORTUNITY_ACTIVE_MODEL!r} 不受支持；"
            f"允许值为: {allowed}"
        )
    elif OPPORTUNITY_ACTIVE_MODEL != 'v2' and not ENABLE_DRAWDOWN_DIAGNOSTICS:
        errors.append(
            f"OPPORTUNITY_ACTIVE_MODEL={OPPORTUNITY_ACTIVE_MODEL} 时必须启用 ENABLE_DRAWDOWN_DIAGNOSTICS=true"
        )
    if VALUATION_CACHE_HOURS <= 0:
        errors.append(f"VALUATION_CACHE_HOURS 必须 > 0，当前值: {VALUATION_CACHE_HOURS}")
    if BOND_CACHE_HOURS <= 0:
        errors.append(f"BOND_CACHE_HOURS 必须 > 0，当前值: {BOND_CACHE_HOURS}")
    if ETF_HOLDINGS_CACHE_DAYS <= 0 or not math.isfinite(ETF_HOLDINGS_CACHE_DAYS):
        errors.append(f"ETF_HOLDINGS_CACHE_DAYS 必须是有限的正数，当前值: {ETF_HOLDINGS_CACHE_DAYS}")
    if VALUATION_STALE_MAX_TRADING_DAYS < 0:
        errors.append(
            "VALUATION_STALE_MAX_TRADING_DAYS 必须 >= 0，"
            f"当前值: {VALUATION_STALE_MAX_TRADING_DAYS}"
        )
    if VALUATION_PERCENTILE_MIN_OBS < 1:
        errors.append(f"VALUATION_PERCENTILE_MIN_OBS 必须 >= 1，当前值: {VALUATION_PERCENTILE_MIN_OBS}")
    if VALUATION_PERCENTILE_MIN_SPAN_YEARS <= 0:
        errors.append(
            "VALUATION_PERCENTILE_MIN_SPAN_YEARS 必须 > 0，"
            f"当前值: {VALUATION_PERCENTILE_MIN_SPAN_YEARS}"
        )
    if VALUATION_PERCENTILE_LOOKBACK_YEARS < 1:
        errors.append(
            f"VALUATION_PERCENTILE_LOOKBACK_YEARS 必须 >= 1，当前值: {VALUATION_PERCENTILE_LOOKBACK_YEARS}"
        )
    if CSI_DIVIDEND_YIELD_FIELD not in ('股息率1', '股息率2'):
        errors.append(f"CSI_DIVIDEND_YIELD_FIELD 必须是 股息率1 或 股息率2，当前值: {CSI_DIVIDEND_YIELD_FIELD}")
    if not BROAD_MARKET_SYMBOL:
        errors.append("BROAD_MARKET_SYMBOL 不能为空")
    if not 0 <= OPPORTUNITY_ALERT_THRESHOLD <= 100:
        errors.append(f"OPPORTUNITY_ALERT_THRESHOLD 必须在 0 到 100 之间，当前值: {OPPORTUNITY_ALERT_THRESHOLD}")
    if not 0 <= MIN_VALUATION_SCORE_FOR_OPPORTUNITY <= 45:
        errors.append(
            "MIN_VALUATION_SCORE_FOR_OPPORTUNITY 必须在 0 到 45 之间"
            "（6 因子模型估值满分为 45；若沿用旧版 46–50 配置，请下调至 <= 45 或改用默认值 18），"
            f"当前值: {MIN_VALUATION_SCORE_FOR_OPPORTUNITY}"
        )
    if OPPORTUNITY_ALERT_COOLDOWN_MINUTES < 0:
        errors.append(
            f"OPPORTUNITY_ALERT_COOLDOWN_MINUTES 必须 >= 0，当前值: {OPPORTUNITY_ALERT_COOLDOWN_MINUTES}"
        )
    if OPPORTUNITY_MAX_ALERTS_PER_DAY < 1:
        errors.append(f"OPPORTUNITY_MAX_ALERTS_PER_DAY 必须 >= 1，当前值: {OPPORTUNITY_MAX_ALERTS_PER_DAY}")
    if REQUEST_INTERVAL_SECONDS < 0:
        errors.append(f"REQUEST_INTERVAL_SECONDS 必须 >= 0，当前值: {REQUEST_INTERVAL_SECONDS}")
    if FETCH_RETRY_ATTEMPTS < 1:
        errors.append(f"FETCH_RETRY_ATTEMPTS 必须 >= 1，当前值: {FETCH_RETRY_ATTEMPTS}")
    if FETCH_FAILURE_THRESHOLD < 1:
        errors.append(f"FETCH_FAILURE_THRESHOLD 必须 >= 1，当前值: {FETCH_FAILURE_THRESHOLD}")
    if FETCH_RETRY_DELAY_SECONDS < 0:
        errors.append(f"FETCH_RETRY_DELAY_SECONDS 必须 >= 0，当前值: {FETCH_RETRY_DELAY_SECONDS}")
    if BRIEFING_TIMES_STR.strip():
        for time_str in BRIEFING_TIMES_STR.split(','):
            time_str = time_str.strip()
            if not _valid_briefing_time(time_str):
                errors.append(
                    f"DAILY_BRIEFING_TIMES 包含无效时间: {time_str!r}，应为 24 小时制 小时:分钟"
                )
    if AKSHARE_CALL_TIMEOUT_SECONDS <= 0:
        errors.append(f"AKSHARE_CALL_TIMEOUT_SECONDS 必须 > 0，当前值: {AKSHARE_CALL_TIMEOUT_SECONDS}")
    if AKSHARE_PROXY_CALL_TIMEOUT_SECONDS <= 0:
        errors.append(
            "AKSHARE_PROXY_CALL_TIMEOUT_SECONDS 必须 > 0，"
            f"当前值: {AKSHARE_PROXY_CALL_TIMEOUT_SECONDS}"
        )
    if HISTORY_FAILURE_COOLDOWN_MINUTES < 0:
        errors.append(
            "HISTORY_FAILURE_COOLDOWN_MINUTES 必须 >= 0，"
            f"当前值: {HISTORY_FAILURE_COOLDOWN_MINUTES}"
        )
    if AKSHARE_PROXY_BALANCE_CACHE_MINUTES <= 0 or not math.isfinite(
        AKSHARE_PROXY_BALANCE_CACHE_MINUTES
    ):
        errors.append(
            "AKSHARE_PROXY_BALANCE_CACHE_MINUTES 必须是有限的正数，"
            f"当前值: {AKSHARE_PROXY_BALANCE_CACHE_MINUTES}"
        )
    if AKSHARE_PROXY_LOW_BALANCE_THRESHOLD < 0 or not math.isfinite(
        AKSHARE_PROXY_LOW_BALANCE_THRESHOLD
    ):
        errors.append(
            "AKSHARE_PROXY_LOW_BALANCE_THRESHOLD 必须是有限的非负数，"
            f"当前值: {AKSHARE_PROXY_LOW_BALANCE_THRESHOLD}"
        )
    if MARKET_DATA_PROVIDER not in VALID_MARKET_DATA_PROVIDERS:
        allowed_providers = ", ".join(sorted(VALID_MARKET_DATA_PROVIDERS))
        errors.append(
            f"MARKET_DATA_PROVIDER={MARKET_DATA_PROVIDER!r} 不受支持；允许值为: {allowed_providers}"
        )
    if MARKET_DATA_PROVIDER == 'hithink':
        if not resolve_hithink_api_key(HITHINK_API_KEY, HITHINK_API_KEY_FILE):
            errors.append(
                "MARKET_DATA_PROVIDER=hithink 时必须设置 HITHINK_API_KEY 或可读的 HITHINK_API_KEY_FILE"
            )
        if not HITHINK_BASE_URL.startswith(('https://', 'http://')):
            errors.append(
                f"HITHINK_BASE_URL 必须以 https:// 或 http:// 开头，当前值: {HITHINK_BASE_URL!r}"
            )
        if HITHINK_TIMEOUT_SECONDS <= 0:
            errors.append(
                f"HITHINK_TIMEOUT_SECONDS 必须 > 0，当前值: {HITHINK_TIMEOUT_SECONDS}"
            )
        if HITHINK_MAX_RETRIES < 1:
            errors.append(
                f"HITHINK_MAX_RETRIES 必须 >= 1，当前值: {HITHINK_MAX_RETRIES}"
            )
        if HITHINK_RETRY_BASE_DELAY_SECONDS < 0:
            errors.append(
                "HITHINK_RETRY_BASE_DELAY_SECONDS 必须 >= 0，"
                f"当前值: {HITHINK_RETRY_BASE_DELAY_SECONDS}"
            )
        if HITHINK_MAX_RETRY_DELAY_SECONDS < HITHINK_RETRY_BASE_DELAY_SECONDS:
            errors.append(
                "HITHINK_MAX_RETRY_DELAY_SECONDS 必须 >= HITHINK_RETRY_BASE_DELAY_SECONDS，"
                f"当前值: {HITHINK_MAX_RETRY_DELAY_SECONDS} < {HITHINK_RETRY_BASE_DELAY_SECONDS}"
            )
    elif ENABLE_AKSHARE_PROXY_PATCH:
        if not AKSHARE_PROXY_AUTH_TOKEN:
            errors.append("ENABLE_AKSHARE_PROXY_PATCH=true 时必须设置 AKSHARE_PROXY_AUTH_TOKEN")
        if AKSHARE_PROXY_RETRY < 1:
            errors.append(f"AKSHARE_PROXY_RETRY 必须 >= 1，当前值: {AKSHARE_PROXY_RETRY}")
        if not any(domain.strip() for domain in AKSHARE_PROXY_HOOK_DOMAINS.split(',')):
            errors.append("AKSHARE_PROXY_HOOK_DOMAINS 至少需要一个域名")

    if errors:
        for err in errors:
            logger.critical(f"配置错误: {err}")
        sys.exit(1)


def log_config():
    """在启动时打印当前配置。"""
    logger.info("--- 机器人配置 ---")
    logger.info(f"RSI 周期: {RSI_PERIOD}")
    logger.info(f"技术指标历史数据天数: {TECHNICAL_HISTORY_DAYS}")
    logger.info(
        f"回撤诊断: {'开启' if ENABLE_DRAWDOWN_DIAGNOSTICS else '关闭'}，"
        f"回撤影子评分: {'开启' if ENABLE_DRAWDOWN_SHADOW else '关闭'}，"
        f"长历史天数: {DRAWDOWN_HISTORY_DAYS}"
    )
    logger.info(f"价格复权: {PRICE_ADJUSTMENT}")
    logger.info(f"检查间隔: {CHECK_INTERVAL_SECONDS}秒")
    logger.info(f"数据库文件: {DB_FILE}")
    logger.info(f"盘中高频监控: {'开启' if ENABLE_INTRADAY_MONITOR else '关闭'}")
    logger.info(
        f"估值缓存: {VALUATION_CACHE_HOURS}小时，国债缓存: {BOND_CACHE_HOURS}小时，"
        f"ETF持仓缓存: {ETF_HOLDINGS_CACHE_DAYS}天"
    )
    logger.info(
        f"估值字段: {CSI_DIVIDEND_YIELD_FIELD}，评分模型: {OPPORTUNITY_ACTIVE_MODEL}，"
        f"机会告警阈值: {OPPORTUNITY_ALERT_THRESHOLD}"
    )
    if _LEGACY_SCORING_MODEL_ENV == 'v1':
        logger.info("检测到 SCORING_MODEL=v1：V1 模型已下线，统一使用 6 因子正交评分模型。")
    logger.info(
        f"估值过期上限: {VALUATION_STALE_MAX_TRADING_DAYS}个交易日，"
        f"分位样本: {VALUATION_PERCENTILE_MIN_OBS}，"
        f"最短跨度: {VALUATION_PERCENTILE_MIN_SPAN_YEARS}年，"
        f"回看: {VALUATION_PERCENTILE_LOOKBACK_YEARS}年"
    )
    logger.info(
        f"机会最低估值分: {MIN_VALUATION_SCORE_FOR_OPPORTUNITY}，"
        f"冷却: {OPPORTUNITY_ALERT_COOLDOWN_MINUTES}分钟，每日上限: {OPPORTUNITY_MAX_ALERTS_PER_DAY}"
    )
    logger.info(f"失败通知阈值: {FETCH_FAILURE_THRESHOLD}次")
    logger.info(f"请求间隔: {REQUEST_INTERVAL_SECONDS}秒")
    logger.info(f"AKShare单次调用超时: {AKSHARE_CALL_TIMEOUT_SECONDS}秒")
    logger.info(
        f"AKShare代理调用超时: {AKSHARE_PROXY_CALL_TIMEOUT_SECONDS}秒，"
        f"历史失败冷却: {HISTORY_FAILURE_COOLDOWN_MINUTES}分钟"
    )
    logger.info(
        f"AKShare代理余额缓存: {AKSHARE_PROXY_BALANCE_CACHE_MINUTES}分钟，"
        f"低余额阈值: {AKSHARE_PROXY_LOW_BALANCE_THRESHOLD}"
    )
    logger.info(f"行情数据源: {MARKET_DATA_PROVIDER}")
    if MARKET_DATA_PROVIDER == 'hithink':
        key_configured = bool(resolve_hithink_api_key(HITHINK_API_KEY, HITHINK_API_KEY_FILE))
        logger.info(
            f"同花顺 API: {HITHINK_BASE_URL}，API Key: {'已配置' if key_configured else '未配置'}，"
            f"超时: {HITHINK_TIMEOUT_SECONDS}秒，最大重试: {HITHINK_MAX_RETRIES}"
        )
        logger.info("AKShare代理补丁: 已跳过（hithink 模式不启用付费代理）")
        if TECHNICAL_HISTORY_DAYS > HITHINK_ETF_MAX_SAFE_DAYS:
            logger.warning(
                "hithink 模式下 ETF 历史窗口上限为 5 个自然年，"
                "TECHNICAL_HISTORY_DAYS=%s 将被自动裁剪。",
                TECHNICAL_HISTORY_DAYS,
            )
        if ENABLE_DRAWDOWN_DIAGNOSTICS and DRAWDOWN_HISTORY_DAYS > HITHINK_ETF_MAX_SAFE_DAYS:
            logger.warning(
                "hithink 模式下 ETF 历史窗口上限为 5 个自然年，"
                "DRAWDOWN_HISTORY_DAYS=%s 将被自动裁剪。",
                DRAWDOWN_HISTORY_DAYS,
            )
    else:
        logger.info(
            f"AKShare代理补丁: {'开启' if ENABLE_AKSHARE_PROXY_PATCH else '关闭'}"
            + (f"，内部重试: {AKSHARE_PROXY_RETRY}，快速替换: 关闭" if ENABLE_AKSHARE_PROXY_PATCH else "")
        )
    logger.info(f"每日简报发送时间: {BRIEFING_TIMES_STR} (上海时间)")
    logger.info("--------------------")
