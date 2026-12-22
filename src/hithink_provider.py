# -*- coding: utf-8 -*-
"""Optional HiThink (同花顺) official REST API provider (ADR 0009).

Uses pure ``requests`` GET JSON inside ADR 0007 disposable worker processes.
API keys are never logged, formatted into exceptions, or returned in payloads.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from . import config
from .provider_calls import ProviderCallError, run_provider_call

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
HITHINK_ETF_MAX_YEARS = 5
HITHINK_ASHARE_MAX_YEARS = 10
HITHINK_ETF_MAX_SAFE_DAYS = config.HITHINK_ETF_MAX_SAFE_DAYS

_CODE_RE = re.compile(r"^[0-9]{6}$")
_THSCODE_RE = re.compile(r"^([0-9]{6})\.(SH|SZ|BJ)$", re.IGNORECASE)

_NON_RETRYABLE_STATUSES = frozenset({
    "daily_limited",
    "data_not_ready",
    "client_error",
    "auth_error",
    "invalid_response",
    "missing_key",
})
_RETRYABLE_STATUSES = frozenset({
    "rate_limited",
    "server_error",
    "network_error",
})
_DAILY_LIMIT_KEYWORDS = (
    "daily",
    "day limit",
    "per day",
    "today",
    "quota",
    "日限",
    "每日",
    "当日",
    "次日",
    "daily_limit",
    "daily_limited",
)


@dataclass(frozen=True)
class HiThinkCallResult:
    """Secret-free result envelope returned from isolated worker processes."""

    ok: bool
    status: str
    api_code: Optional[int] = None
    http_status: Optional[int] = None
    retry_after_seconds: Optional[float] = None
    data: Any = None
    window_clamped: bool = False


_state_lock = threading.RLock()
_daily_limited_until: Optional[datetime] = None
_last_notified_daily_limit_date: Optional[date] = None
_last_status = "OK"
_last_error_status: Optional[str] = None
_last_error_at: Optional[datetime] = None
_last_success_at: Optional[datetime] = None
_notification_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _get_notification_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _notification_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _notification_locks[loop] = lock
    return lock


def _as_shanghai(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(SHANGHAI_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=SHANGHAI_TZ)
    return now.astimezone(SHANGHAI_TZ)


def _next_shanghai_midnight(current: datetime) -> datetime:
    return datetime.combine(current.date() + timedelta(days=1), time.min, tzinfo=SHANGHAI_TZ)


def _subtract_calendar_years(d: date, years: int) -> date:
    target_year = d.year - years
    try:
        return d.replace(year=target_year)
    except ValueError:
        # Handle Feb 29 on leap years safely.
        return d.replace(year=target_year, day=28)


def to_hithink_code(code: str) -> Optional[str]:
    """Map a 6-digit asset code (or existing thscode) to ``XXXXXX.(SH|SZ|BJ)``."""
    raw = str(code or "").strip()
    existing = _THSCODE_RE.fullmatch(raw)
    if existing:
        return f"{existing.group(1)}.{existing.group(2).upper()}"
    if not _CODE_RE.fullmatch(raw):
        return None
    if raw.startswith("92") or raw.startswith(("4", "8")):
        return f"{raw}.BJ"
    if raw.startswith(("6", "5", "9")):
        return f"{raw}.SH"
    if raw.startswith(("0", "3", "1", "2")):
        return f"{raw}.SZ"
    return None


def _is_etf_code(code: str) -> bool:
    raw = str(code or "").strip()
    digits = raw.split(".", 1)[0]
    return digits.startswith(config.ETF_PREFIXES)


def clamp_history_window(
    end_dt: datetime,
    days: int,
    *,
    is_etf: bool,
) -> tuple[datetime, datetime, bool]:
    """Clamp ``[start, end]`` strictly below HiThink's calendar-year window cap.

    Using ``end_date - max_years + 1 day`` at ``00:00:00`` Asia/Shanghai guarantees
    ``(end_dt - start_dt) < max_years`` for every time of day and leap year.
    """
    end_sh = _as_shanghai(end_dt)
    max_years = HITHINK_ETF_MAX_YEARS if is_etf else HITHINK_ASHARE_MAX_YEARS
    min_start_date = _subtract_calendar_years(end_sh.date(), max_years) + timedelta(days=1)
    requested_start_date = (end_sh - timedelta(days=max(0, int(days)))).date()
    was_clamped = requested_start_date < min_start_date
    effective_start_date = max(requested_start_date, min_start_date)
    start_sh = datetime.combine(effective_start_date, time.min, tzinfo=SHANGHAI_TZ)
    return start_sh, end_sh, was_clamped


def _parse_int_code(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_retry_after(headers: Optional[dict]) -> Optional[float]:
    if not headers:
        return None
    raw = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            raw = v
            break
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _is_daily_limit_signal(payload: Any, headers: Optional[dict]) -> bool:
    if headers:
        for k, v in headers.items():
            if str(k).lower() == "x-ratelimit-remaining-day" and str(v).strip() == "0":
                return True
    if not isinstance(payload, dict):
        return False
    texts: list[str] = []
    for key in ("message", "msg", "error", "detail", "reason"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val.lower())
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("limit_type", "reason", "error_type", "detail", "message"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val.lower())
    combined = " ".join(texts)
    return any(keyword in combined for keyword in _DAILY_LIMIT_KEYWORDS)


def classify_hithink_error(
    http_status: Optional[int],
    payload: Any,
    headers: Optional[dict] = None,
) -> tuple[str, Optional[int], Optional[float]]:
    """Classify HiThink HTTP / JSON responses into retry & suppression categories."""
    api_code = _parse_int_code(payload.get("code")) if isinstance(payload, dict) else None
    retry_after = _parse_retry_after(headers)

    if http_status == 429 or api_code == 4001:
        if _is_daily_limit_signal(payload, headers):
            return "daily_limited", api_code, None
        return "rate_limited", api_code, retry_after
    if http_status in (401, 403) or (api_code is not None and 2000 <= api_code < 3000):
        return "auth_error", api_code, None
    if api_code == 3002:
        return "data_not_ready", api_code, None
    if api_code in (3001, 3004) or (api_code is not None and 3000 <= api_code < 4000):
        return "client_error", api_code, None
    if (api_code is not None and 1000 <= api_code < 2000) or http_status in (400, 404, 422):
        return "client_error", api_code, None
    if (http_status is not None and http_status >= 500) or (
        api_code is not None and api_code >= 5000
    ):
        return "server_error", api_code, retry_after
    if http_status == 200 and api_code == 0:
        return "ok", 0, None
    return "invalid_response", api_code, None


def _as_finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_historical_items(
    payload: dict,
    *,
    is_etf: bool,
    expected_adjust: str,
) -> Optional[pd.DataFrame]:
    """Parse HiThink historical bar JSON payload into normalized Chinese columns."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None

    adjust = data.get("adjust")
    if is_etf:
        if expected_adjust != "qfq":
            return None
        if adjust not in (None, "forward"):
            return None
    else:
        expected_api_adjust = {"qfq": "forward", "hfq": "backward"}.get(expected_adjust)
        if expected_api_adjust is None or adjust != expected_api_adjust:
            return None

    items = data.get("item")
    if not isinstance(items, list) or not items:
        return None

    rows: list[dict] = []
    seen_dates: set[date] = set()
    for entry in items:
        if not isinstance(entry, dict):
            return None
        raw_ms = entry.get("date_ms")
        if raw_ms is None or isinstance(raw_ms, bool):
            return None
        try:
            trade_date = datetime.fromtimestamp(int(raw_ms) / 1000.0, tz=SHANGHAI_TZ).date()
        except (TypeError, ValueError, OSError, OverflowError):
            return None
        if trade_date in seen_dates:
            return None
        seen_dates.add(trade_date)

        close_price = _as_finite_float(entry.get("close_price"))
        if close_price is None or close_price <= 0:
            return None

        rows.append(
            {
                "日期": pd.Timestamp(trade_date),
                "开盘": _as_finite_float(entry.get("open_price")),
                "最高": _as_finite_float(entry.get("high_price")),
                "最低": _as_finite_float(entry.get("low_price")),
                "收盘": close_price,
                "成交量": _as_finite_float(entry.get("volume")),
                "成交额": _as_finite_float(entry.get("turnover")),
            }
        )

    if not rows:
        return None
    frame = pd.DataFrame(rows)
    frame = frame.sort_values("日期").reset_index(drop=True)
    return frame


def parse_ticker_search_name(
    payload: dict,
    *,
    asset_code: str,
    expected_thscode: str,
    is_etf: bool,
) -> Optional[str]:
    """Extract exact matching security Chinese name without blind ``item[0]`` selection."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    items = data.get("item")
    if not isinstance(items, list) or not items:
        return None

    expected_type = "fund-etf" if is_etf else "a-share"
    target_code = str(expected_thscode).upper()
    target_ticker = str(asset_code).strip()

    def _clean_name(item: dict) -> Optional[str]:
        raw = item.get("name")
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
        return cleaned or None

    # Pass 1: exact thscode AND asset_type
    for item in items:
        if not isinstance(item, dict):
            continue
        if (
            str(item.get("thscode") or "").strip().upper() == target_code
            and str(item.get("asset_type") or "").strip().lower() == expected_type
        ):
            name = _clean_name(item)
            if name:
                return name

    # Pass 2: exact thscode
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("thscode") or "").strip().upper() == target_code:
            name = _clean_name(item)
            if name:
                return name

    # Pass 3: exact 6-digit ticker AND asset_type
    for item in items:
        if not isinstance(item, dict):
            continue
        if (
            str(item.get("ticker") or "").strip() == target_ticker
            and str(item.get("asset_type") or "").strip().lower() == expected_type
        ):
            name = _clean_name(item)
            if name:
                return name

    return None


def _safe_headers(headers: Any) -> dict[str, str]:
    safe: dict[str, str] = {}
    if not headers or not hasattr(headers, "items"):
        return safe
    canonical = {
        "retry-after": "Retry-After",
        "x-ratelimit-remaining-day": "X-RateLimit-Remaining-Day",
    }
    for key, val in headers.items():
        mapped = canonical.get(str(key).lower())
        if mapped is not None and val is not None:
            safe[mapped] = str(val)
    return safe


def _request_hithink_sync(
    path: str,
    params: dict[str, Any],
    *,
    base_url: str,
    timeout: float,
) -> tuple[Optional[int], Any, dict[str, str], Optional[str]]:
    """Execute one pure GET JSON request without ever returning secret/URL text."""
    api_key = config.resolve_hithink_api_key()
    if not api_key:
        return None, None, {}, "missing_key"

    url = f"{base_url.rstrip('/')}{path}"
    try:
        response = requests.get(
            url,
            params=params,
            headers={"X-api-key": api_key},
            timeout=timeout,
        )
    except requests.RequestException:
        return None, None, {}, "network_error"

    safe_hdrs = _safe_headers(getattr(response, "headers", None))
    status_code = getattr(response, "status_code", None)
    try:
        payload = response.json()
    except (TypeError, ValueError):
        # Preserve HTTP status & rate-limit headers so classify_hithink_error handles
        # non-JSON 429 / daily-limit / 5xx responses accurately.
        return status_code, None, safe_hdrs, None
    return status_code, payload, safe_hdrs, None


def fetch_etf_history_sync(
    asset_code: str,
    start_ms: int,
    end_ms: int,
    *,
    price_adjust: str = "qfq",
    base_url: str = config.HITHINK_BASE_URL,
    request_timeout: float = config.HITHINK_TIMEOUT_SECONDS,
) -> HiThinkCallResult:
    """Fetch ETF forward-adjusted daily history; top-level picklable for worker isolation."""
    if price_adjust != "qfq":
        return HiThinkCallResult(ok=False, status="client_error")
    thscode = to_hithink_code(asset_code)
    if not thscode:
        return HiThinkCallResult(ok=False, status="client_error")

    http_status, payload, headers, transport_err = _request_hithink_sync(
        "/api/fund/market/historical",
        {
            "thscode": thscode,
            "interval": "1d",
            "start": int(start_ms),
            "end": int(end_ms),
        },
        base_url=base_url,
        timeout=request_timeout,
    )
    if transport_err:
        return HiThinkCallResult(ok=False, status=transport_err, http_status=http_status)

    status, api_code, retry_after = classify_hithink_error(http_status, payload, headers)
    if status != "ok":
        return HiThinkCallResult(
            ok=False,
            status=status,
            api_code=api_code,
            http_status=http_status,
            retry_after_seconds=retry_after,
        )

    frame = parse_historical_items(payload, is_etf=True, expected_adjust=price_adjust)
    if frame is None or frame.empty:
        return HiThinkCallResult(
            ok=False, status="invalid_response", api_code=api_code, http_status=http_status
        )
    return HiThinkCallResult(ok=True, status="ok", api_code=0, http_status=http_status, data=frame)


def fetch_ashare_history_sync(
    asset_code: str,
    start_ms: int,
    end_ms: int,
    *,
    price_adjust: str = "qfq",
    base_url: str = config.HITHINK_BASE_URL,
    request_timeout: float = config.HITHINK_TIMEOUT_SECONDS,
) -> HiThinkCallResult:
    """Fetch A-share adjusted daily history; top-level picklable for worker isolation."""
    adjust_map = {"qfq": "forward", "hfq": "backward"}
    api_adjust = adjust_map.get(price_adjust)
    if api_adjust is None:
        return HiThinkCallResult(ok=False, status="client_error")
    thscode = to_hithink_code(asset_code)
    if not thscode:
        return HiThinkCallResult(ok=False, status="client_error")

    http_status, payload, headers, transport_err = _request_hithink_sync(
        "/api/a-share/prices/historical",
        {
            "thscode": thscode,
            "interval": "1d",
            "adjust": api_adjust,
            "start": int(start_ms),
            "end": int(end_ms),
        },
        base_url=base_url,
        timeout=request_timeout,
    )
    if transport_err:
        return HiThinkCallResult(ok=False, status=transport_err, http_status=http_status)

    status, api_code, retry_after = classify_hithink_error(http_status, payload, headers)
    if status != "ok":
        return HiThinkCallResult(
            ok=False,
            status=status,
            api_code=api_code,
            http_status=http_status,
            retry_after_seconds=retry_after,
        )

    frame = parse_historical_items(payload, is_etf=False, expected_adjust=price_adjust)
    if frame is None or frame.empty:
        return HiThinkCallResult(
            ok=False, status="invalid_response", api_code=api_code, http_status=http_status
        )
    return HiThinkCallResult(ok=True, status="ok", api_code=0, http_status=http_status, data=frame)


def search_ticker_name_sync(
    asset_code: str,
    *,
    base_url: str = config.HITHINK_BASE_URL,
    request_timeout: float = config.HITHINK_TIMEOUT_SECONDS,
) -> HiThinkCallResult:
    """Resolve Chinese ticker name via HiThink search; picklable for worker isolation."""
    thscode = to_hithink_code(asset_code)
    if not thscode:
        return HiThinkCallResult(ok=False, status="client_error")

    http_status, payload, headers, transport_err = _request_hithink_sync(
        "/api/meta/tickers/search",
        {"q": str(asset_code).strip()},
        base_url=base_url,
        timeout=request_timeout,
    )
    if transport_err:
        return HiThinkCallResult(ok=False, status=transport_err, http_status=http_status)

    status, api_code, retry_after = classify_hithink_error(http_status, payload, headers)
    if status != "ok":
        return HiThinkCallResult(
            ok=False,
            status=status,
            api_code=api_code,
            http_status=http_status,
            retry_after_seconds=retry_after,
        )

    name = parse_ticker_search_name(
        payload,
        asset_code=str(asset_code).strip(),
        expected_thscode=thscode,
        is_etf=_is_etf_code(asset_code),
    )
    return HiThinkCallResult(ok=True, status="ok", api_code=0, http_status=http_status, data=name)


# --- Parent-side runtime state, daily-limit suppression, and alerts ---

def is_daily_limited(now: Optional[datetime] = None) -> bool:
    current = _as_shanghai(now)
    with _state_lock:
        if _daily_limited_until is None:
            return False
        if current >= _daily_limited_until:
            return False
        return True


def get_daily_limit_until() -> Optional[datetime]:
    with _state_lock:
        return _daily_limited_until


def mark_daily_limited(now: Optional[datetime] = None) -> datetime:
    current = _as_shanghai(now)
    until = _next_shanghai_midnight(current)
    global _daily_limited_until, _last_status, _last_error_status, _last_error_at
    with _state_lock:
        _daily_limited_until = until
        _last_status = "DAILY_LIMITED"
        _last_error_status = "daily_limited"
        _last_error_at = current
    return until


def _record_success(now: Optional[datetime] = None) -> None:
    current = _as_shanghai(now)
    global _daily_limited_until, _last_status, _last_error_status, _last_success_at
    with _state_lock:
        _last_success_at = current
        # Never clear an active daily-limit suppression when an earlier concurrent
        # request completes successfully afterwards.
        if _daily_limited_until is not None and current < _daily_limited_until:
            return
        _daily_limited_until = None
        _last_status = "OK"
        _last_error_status = None


def _record_error(status: str, now: Optional[datetime] = None) -> None:
    current = _as_shanghai(now)
    global _last_status, _last_error_status, _last_error_at
    with _state_lock:
        if _daily_limited_until is None or current >= _daily_limited_until:
            _last_status = "ERROR"
        _last_error_status = status
        _last_error_at = current


def get_runtime_status(now: Optional[datetime] = None) -> dict[str, Any]:
    current = _as_shanghai(now)
    with _state_lock:
        daily_active = _daily_limited_until is not None and current < _daily_limited_until
        if daily_active:
            state = "DAILY_LIMITED"
            suppressed_until = _daily_limited_until
        else:
            state = "ERROR" if _last_status == "ERROR" else "OK"
            suppressed_until = None
        return {
            "state": state,
            "daily_limited": daily_active,
            "suppressed_until": suppressed_until,
            "last_error_status": _last_error_status,
            "last_error_at": _last_error_at,
            "last_success_at": _last_success_at,
        }


def reset_runtime_state() -> None:
    global _daily_limited_until, _last_notified_daily_limit_date
    global _last_status, _last_error_status, _last_error_at, _last_success_at
    with _state_lock:
        _daily_limited_until = None
        _last_notified_daily_limit_date = None
        _last_status = "OK"
        _last_error_status = None
        _last_error_at = None
        _last_success_at = None


async def _execute_with_policy(
    sync_fn,
    *args,
    description: str,
    now: Optional[datetime] = None,
    **kwargs,
) -> HiThinkCallResult:
    current = _as_shanghai(now)
    if is_daily_limited(current):
        logger.info("[HITHINK] 当日限额抑制中，跳过请求: %s", description)
        return HiThinkCallResult(ok=False, status="daily_limited")

    max_retries = max(1, int(config.HITHINK_MAX_RETRIES))
    base_delay = max(0.0, float(config.HITHINK_RETRY_BASE_DELAY_SECONDS))
    max_delay = max(base_delay, float(config.HITHINK_MAX_RETRY_DELAY_SECONDS))
    timeout = float(config.HITHINK_TIMEOUT_SECONDS)

    last_result = HiThinkCallResult(ok=False, status="network_error")
    for attempt in range(1, max_retries + 1):
        attempt_now = _as_shanghai(now)
        if is_daily_limited(attempt_now):
            logger.info("[HITHINK] 当日限额抑制中，停止重试: %s", description)
            return HiThinkCallResult(ok=False, status="daily_limited")
        try:
            result = await run_provider_call(
                sync_fn,
                *args,
                timeout=timeout,
                proxy_active=False,
                hithink_active=True,
                **kwargs,
            )
        except asyncio.TimeoutError:
            result = HiThinkCallResult(ok=False, status="network_error")
        except ProviderCallError:
            result = HiThinkCallResult(ok=False, status="network_error")

        if not isinstance(result, HiThinkCallResult):
            result = HiThinkCallResult(ok=False, status="invalid_response")

        last_result = result
        if result.ok:
            _record_success(attempt_now)
            return result

        if result.status == "daily_limited":
            until = mark_daily_limited(attempt_now)
            logger.warning(
                "[HITHINK] %s 触发当日限额(code=%s http=%s)，停止重试并抑制至 %s。",
                description,
                result.api_code,
                result.http_status,
                until.isoformat(),
            )
            return result

        if result.status in _NON_RETRYABLE_STATUSES:
            _record_error(result.status, attempt_now)
            logger.warning(
                "[HITHINK] %s 失败且不重试 status=%s code=%s http=%s",
                description,
                result.status,
                result.api_code,
                result.http_status,
            )
            return result

        _record_error(result.status, attempt_now)
        if result.status in _RETRYABLE_STATUSES and attempt < max_retries:
            if is_daily_limited(_as_shanghai(now)):
                logger.info("[HITHINK] 当日限额抑制中，跳过退避重试: %s", description)
                return HiThinkCallResult(ok=False, status="daily_limited")
            exp_delay = base_delay * (2 ** (attempt - 1))
            hint = result.retry_after_seconds if result.retry_after_seconds is not None else 0.0
            delay = min(max_delay, max(exp_delay, hint))
            logger.warning(
                "[HITHINK] %s 失败 status=%s code=%s http=%s，%.2f秒后重试 (%d/%d)",
                description,
                result.status,
                result.api_code,
                result.http_status,
                delay,
                attempt,
                max_retries,
            )
            await asyncio.sleep(delay)
        else:
            logger.warning(
                "[HITHINK] %s 失败 status=%s code=%s http=%s，已达最大尝试次数 (%d/%d)",
                description,
                result.status,
                result.api_code,
                result.http_status,
                attempt,
                max_retries,
            )
            return result

    return last_result


async def fetch_history_dataframe(
    asset_code: str,
    days: int,
    *,
    price_adjust: str = "qfq",
    now: Optional[datetime] = None,
) -> tuple[Optional[pd.DataFrame], bool]:
    """Fetch normalized HiThink daily history for an ETF or A-share."""
    current = _as_shanghai(now)
    is_etf = _is_etf_code(asset_code)
    start_dt, end_dt, was_clamped = clamp_history_window(current, days, is_etf=is_etf)
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)
    if was_clamped:
        logger.debug(
            "[HITHINK] %s 请求窗口 %sd 超出上限，已裁剪至 %s -> %s",
            asset_code,
            days,
            start_dt.date().isoformat(),
            end_dt.date().isoformat(),
        )

    sync_fn = fetch_etf_history_sync if is_etf else fetch_ashare_history_sync
    result = await _execute_with_policy(
        sync_fn,
        str(asset_code).strip(),
        start_ms,
        end_ms,
        price_adjust=price_adjust,
        base_url=config.HITHINK_BASE_URL,
        request_timeout=config.HITHINK_TIMEOUT_SECONDS,
        description=f"历史日线({asset_code})",
        now=current,
    )
    if not result.ok or not isinstance(result.data, pd.DataFrame) or result.data.empty:
        return None, was_clamped
    return result.data.copy(), was_clamped


async def fetch_ticker_name(
    asset_code: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Resolve Chinese ticker name via HiThink search API."""
    current = _as_shanghai(now)
    result = await _execute_with_policy(
        search_ticker_name_sync,
        str(asset_code).strip(),
        base_url=config.HITHINK_BASE_URL,
        request_timeout=config.HITHINK_TIMEOUT_SECONDS,
        description=f"标的中文名({asset_code})",
        now=current,
    )
    if not result.ok or not isinstance(result.data, str):
        return None
    name = result.data.strip()
    return name or None


async def notify_hithink_daily_limit(bot, now: Optional[datetime] = None) -> bool:
    """Send at most one deduped admin alert per Shanghai date when daily-limited."""
    if bot is None or not config.ADMIN_USER_ID:
        return False
    current = _as_shanghai(now)
    if not is_daily_limited(current):
        return False

    global _last_notified_daily_limit_date
    async with _get_notification_lock():
        with _state_lock:
            if _last_notified_daily_limit_date == current.date():
                return False
            until = _daily_limited_until
        until_text = (
            until.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M (+08:00)")
            if until is not None
            else "次日 00:00 (+08:00)"
        )
        message = (
            "⚠️ 同花顺数据源触发当日限额\n\n"
            f"已停止重试并抑制请求至：{until_text}。\n"
            "现有本地历史缓存将被保留，不会混拼或覆盖为其他数据源。\n"
            "可使用 /proxy_status 查看当前数据源状态。"
        )
        try:
            await bot.send_message(chat_id=config.ADMIN_USER_ID, text=message)
        except Exception as exc:  # noqa: BLE001 - Telegram implementation varies
            logger.warning(
                "同花顺日限额通知发送失败 error_type=%s",
                type(exc).__name__,
            )
            return False
        with _state_lock:
            _last_notified_daily_limit_date = current.date()
        return True
