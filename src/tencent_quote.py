# -*- coding: utf-8 -*-
"""Tencent qt.gtimg.cn realtime quote client and strict parser (ADR 0004)."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import requests

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_STOCK_CODE_RE = re.compile(r"^[0-9]{6}$")


def to_tencent_symbol(code: str) -> Optional[str]:
    """Convert a 6-digit A-share/ETF code to Tencent quote symbol format."""
    cleaned = str(code or "").strip()
    if not _STOCK_CODE_RE.fullmatch(cleaned):
        return None
    if cleaned.startswith("92") or cleaned.startswith(("4", "8")):
        return f"bj{cleaned}"
    if cleaned.startswith(("6", "5", "9")):
        return f"sh{cleaned}"
    if cleaned.startswith(("0", "3", "1", "2")):
        return f"sz{cleaned}"
    return None


def _finite_number(raw: object) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.lower() in {"-", "--", "nan", "none", "inf", "+inf", "-inf"}:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _finite_positive(raw: object) -> Optional[float]:
    value = _finite_number(raw)
    return value if (value is not None and value > 0) else None


def _finite_non_negative(raw: object) -> Optional[float]:
    value = _finite_number(raw)
    return value if (value is not None and value >= 0) else None


def _parse_exchange_timestamp(raw: object) -> Optional[datetime]:
    """Parse strict 14-digit YYYYMMDDHHMMSS Tencent exchange timestamp (Asia/Shanghai)."""
    text = str(raw or "").strip()
    if len(text) < 14 or not text[:14].isdigit():
        return None
    try:
        return datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI_TZ)
    except ValueError:
        return None


def parse_tencent_realtime_quote(text: str, expected_code: str) -> Optional[dict]:
    """Parse a single asset's Tencent qt.gtimg.cn payload into normalized fields.

    Field layout (``~`` separated):
    - 2: 6-digit security code
    - 3: latest price
    - 4: previous close
    - 6: volume in lots (multiplied by 100 -> shares)
    - 30: exchange quote timestamp (``YYYYMMDDHHMMSS``, Asia/Shanghai)
    - 35: ``price/volume_lots/turnover_yuan`` (3rd segment preferred)
    - 37: turnover in 10k CNY (fallback ``* 10000``)
    """
    code = str(expected_code or "").strip()
    expected_symbol = to_tencent_symbol(code)
    if not text or not expected_symbol:
        return None

    matched_parts: Optional[list[str]] = None
    for line in str(text).splitlines():
        if '="' not in line:
            continue
        left, right = line.split('="', 1)
        symbol = left.replace("v_", "").strip().lower()
        payload = right.rsplit('"', 1)[0]
        parts = payload.split("~")
        if len(parts) <= 37:
            continue
        if parts[2].strip() != code:
            continue
        if symbol == expected_symbol or matched_parts is None:
            matched_parts = parts
            if symbol == expected_symbol:
                break

    if matched_parts is None:
        return None

    price = _finite_positive(matched_parts[3])
    if price is None:
        return None

    prev_close = _finite_positive(matched_parts[4])
    raw_volume_lots = _finite_non_negative(matched_parts[6])
    volume = raw_volume_lots * 100.0 if raw_volume_lots is not None else None
    timestamp = _parse_exchange_timestamp(matched_parts[30])

    turnover: Optional[float] = None
    detail_segments = matched_parts[35].split("/") if matched_parts[35] else []
    if len(detail_segments) >= 3:
        turnover = _finite_non_negative(detail_segments[2])
    if turnover is None:
        raw_turnover_wan = _finite_non_negative(matched_parts[37])
        if raw_turnover_wan is not None:
            turnover = raw_turnover_wan * 10000.0

    return {
        "price": price,
        "timestamp": timestamp,
        "prev_close": prev_close,
        "volume": volume,
        "turnover": turnover,
        "source": "tencent",
    }


def fetch_tencent_realtime_quote_sync(code: str, timeout: float = 10.0) -> Optional[str]:
    """Fetch raw Tencent quote payload; top-level picklable for worker isolation."""
    symbol = to_tencent_symbol(code)
    if not symbol:
        return None
    response = requests.get(f"https://qt.gtimg.cn/q={symbol}", timeout=timeout)
    response.raise_for_status()
    return response.text
