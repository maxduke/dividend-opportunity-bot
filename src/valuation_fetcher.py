"""CSI valuation and China 10Y data access, persistence, and cache."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
import requests

from .config import (
    BOND_CACHE_HOURS,
    ETF_HOLDINGS_CACHE_DAYS,
    REQUEST_INTERVAL_SECONDS,
    VALUATION_CACHE_HOURS,
)
from .data_fetcher import _call_akshare, _run_with_retries
from .database import db_execute, db_executemany, replace_etf_holdings
from .presets import BenchmarkMeta, get_benchmark_meta

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
VALUATION_FAILURE_CACHE_KEY = "valuation_failure_cache"
BOND_FAILURE_CACHE_KEY = "bond_failure_cache"
BOND_LAST_FETCH_KEY = "bond_last_fetch_at"
VALUATION_CACHE_LOCK_KEY = "valuation_cache_lock"
BOND_CACHE_LOCK_KEY = "bond_cache_lock"
PROVIDER_FAILURE_COOLDOWN = timedelta(minutes=30)


def _now() -> datetime:
    return datetime.now(SHANGHAI_TZ)


def _as_number(value) -> Optional[float]:
    if value is None or isinstance(value, bool) or pd.isna(value):
        return None
    try:
        text = str(value).strip().replace("%", "")
        if text.lower() in {"", "-", "--", "nan", "none", "inf", "+inf", "-inf"}:
            return None
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _matches_benchmark(values: pd.Series, code: str) -> bool:
    # AKShare reads numeric codes like 000922 as integers.
    codes = values.astype("string").str.strip().str.upper()
    if pd.api.types.is_float_dtype(values):
        codes = codes.str.replace(r"^([0-9]+)\.0+$", r"\1", regex=True)
    numeric = codes.str.isdigit().fillna(False)
    codes = codes.where(~numeric, codes.str.zfill(6))
    code = code.strip()
    expected = code.zfill(6) if code.isdigit() else code.upper()
    return bool(codes.eq(expected).fillna(False).all())


def normalize_csi_valuation(frame: pd.DataFrame, benchmark_code: str) -> Optional[pd.DataFrame]:
    if frame is None or frame.empty:
        return None
    if "指数代码" in frame and not _matches_benchmark(frame["指数代码"], benchmark_code):
        logger.warning("中证估值指数代码与目标基准 %s 不一致", benchmark_code)
        return None
    required = ("日期", "股息率1", "股息率2")
    if any(column not in frame.columns for column in required):
        logger.warning("中证估值字段不完整: %s", list(frame.columns))
        return None

    result = frame.copy()
    result["日期"] = pd.to_datetime(result["日期"], errors="coerce").dt.date
    result = result.dropna(subset=["日期"])
    if result.empty:
        return None
    for column in ("市盈率1", "市盈率2", "股息率1", "股息率2"):
        if column not in result.columns:
            result[column] = None
        result[column] = result[column].map(_as_number)
    if "pb" in result.columns:
        result["pb"] = result["pb"].map(_as_number)
    elif "市净率" in result.columns:
        result["pb"] = result["市净率"].map(_as_number)
    else:
        result["pb"] = None
    if "benchmark_name" in result.columns:
        result["benchmark_name"] = result["benchmark_name"].where(result["benchmark_name"].notna(), None)
    elif "指数中文简称" in result.columns:
        result["benchmark_name"] = result["指数中文简称"].where(result["指数中文简称"].notna(), None)
    elif "指数名称" in result.columns:
        result["benchmark_name"] = result["指数名称"].where(result["指数名称"].notna(), None)
    else:
        result["benchmark_name"] = None
    result["benchmark_code"] = str(benchmark_code)
    return result.sort_values("日期").drop_duplicates("日期", keep="last").reset_index(drop=True)


async def fetch_csi_valuation(benchmark_code: str) -> Optional[pd.DataFrame]:
    async def operation():
        try:
            frame = await _call_akshare(ak.index_value_csindex, symbol=benchmark_code)
            return normalize_csi_valuation(frame, benchmark_code)
        except Exception as exc:
            logger.warning("[VALUATION] 获取中证估值失败(%s): %s", benchmark_code, exc)
            return None

    return await _run_with_retries(operation, f"获取中证估值({benchmark_code})")


def persist_valuation_rows(
    benchmark_code: str,
    frame: Optional[pd.DataFrame],
    fetched_at: Optional[datetime] = None,
    source: str = "csindex",
    overwrite_existing: bool = True,
) -> int:
    frame = normalize_csi_valuation(frame, benchmark_code) if frame is not None else None
    if frame is None or frame.empty:
        return 0
    fetched = (fetched_at or _now()).isoformat()
    rows = []
    for _, row in frame.iterrows():
        row_source = row.get("source") if "source" in frame.columns and pd.notna(row.get("source")) else source
        rows.append(
            (
                str(benchmark_code),
                row["日期"].isoformat(),
                row.get("benchmark_name"),
                row.get("市盈率1"),
                row.get("市盈率2"),
                row.get("pb"),
                row.get("股息率1"),
                row.get("股息率2"),
                str(row_source),
                fetched,
                overwrite_existing,
            )
        )
    # A partial CSV refresh must not erase previously supplied PB or D/P1.
    db_executemany(
        """
        INSERT INTO benchmark_valuation_snapshots (
            benchmark_code, valuation_date, benchmark_name, pe1, pe2, pb,
            dividend_yield1, dividend_yield2, source, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(benchmark_code, valuation_date) DO UPDATE SET
            benchmark_name = COALESCE(excluded.benchmark_name, benchmark_valuation_snapshots.benchmark_name),
            pe1 = COALESCE(excluded.pe1, benchmark_valuation_snapshots.pe1),
            pe2 = COALESCE(excluded.pe2, benchmark_valuation_snapshots.pe2),
            pb = COALESCE(excluded.pb, benchmark_valuation_snapshots.pb),
            dividend_yield1 = COALESCE(excluded.dividend_yield1, benchmark_valuation_snapshots.dividend_yield1),
            dividend_yield2 = COALESCE(excluded.dividend_yield2, benchmark_valuation_snapshots.dividend_yield2),
            source = excluded.source,
            fetched_at = excluded.fetched_at
        WHERE ? OR benchmark_valuation_snapshots.source = 'csv_import'
        """,
        rows,
    )
    return len(rows)


_QUARTER_RE = re.compile(r"(\d{4})\D+(\d+)")
_STOCK_CODE_RE = re.compile(r"^[0-9]{6}$")


def _quarter_sort_key(quarter: str) -> tuple[int, int, str]:
    match = _QUARTER_RE.search(str(quarter))
    if match:
        return int(match.group(1)), int(match.group(2)), str(quarter)
    return 0, 0, str(quarter)


def select_full_holdings_quarter(frame: Optional[pd.DataFrame]) -> Optional[tuple[str, pd.DataFrame]]:
    """Select the latest full-portfolio report (>=80% total weight), or latest quarter fallback."""
    if frame is None or frame.empty:
        return None
    required = ("季度", "股票代码", "占净值比例")
    if any(column not in frame.columns for column in required):
        return None

    work = frame.copy()
    work["stock_code"] = work["股票代码"].astype(str).str.strip()
    work = work[work["stock_code"].map(lambda c: bool(_STOCK_CODE_RE.fullmatch(c)))]
    work["weight"] = work["占净值比例"].map(_as_number)
    work = work.dropna(subset=["weight"])
    work = work[work["weight"] > 0]
    work["report_quarter"] = work["季度"].astype(str).str.strip()
    work = work[work["report_quarter"] != ""]
    if work.empty:
        return None

    if "股票名称" in work.columns:
        work["stock_name"] = work["股票名称"].where(work["股票名称"].notna(), None)
    else:
        work["stock_name"] = None

    quarter_sums = work.groupby("report_quarter", as_index=False)["weight"].sum()
    quarter_sums["sort_key"] = quarter_sums["report_quarter"].map(_quarter_sort_key)
    full_quarters = quarter_sums[quarter_sums["weight"] >= 80.0]
    candidates = full_quarters if not full_quarters.empty else quarter_sums
    chosen_quarter = candidates.sort_values("sort_key").iloc[-1]["report_quarter"]

    selected = work[work["report_quarter"] == chosen_quarter]
    aggregated = (
        selected.groupby("stock_code", as_index=False)
        .agg({"stock_name": "first", "weight": "sum"})
        .sort_values("weight", ascending=False)
        .reset_index(drop=True)
    )
    return str(chosen_quarter), aggregated


def get_cached_etf_holdings(etf_code: str) -> list[dict]:
    rows = (
        db_execute(
            """
            SELECT etf_code, report_quarter, stock_code, stock_name, weight, fetched_at
            FROM etf_holdings_cache
            WHERE etf_code = ?
            ORDER BY weight DESC
            """,
            (str(etf_code),),
            fetchall=True,
        )
        or []
    )
    return [dict(row) for row in rows]


def persist_etf_holdings(
    etf_code: str,
    quarter: str,
    holdings_df: Optional[pd.DataFrame],
    fetched_at: Optional[datetime] = None,
) -> int:
    if holdings_df is None or holdings_df.empty:
        return 0
    fetched = (fetched_at or _now()).isoformat()
    code = str(etf_code)
    rows = [
        (
            code,
            str(quarter),
            str(row["stock_code"]),
            row.get("stock_name"),
            float(row["weight"]),
            fetched,
        )
        for _, row in holdings_df.iterrows()
    ]
    replace_etf_holdings(code, rows)
    return len(rows)


async def fetch_etf_holdings(etf_code: str) -> list[dict]:
    code = str(etf_code)
    cached = get_cached_etf_holdings(code)
    if cached and _cache_is_fresh(cached[0], ETF_HOLDINGS_CACHE_DAYS * 24.0):
        return cached

    async def _fetch_year(year: int) -> Optional[pd.DataFrame]:
        async def operation():
            try:
                return await _call_akshare(
                    ak.fund_portfolio_hold_em,
                    symbol=code,
                    date=str(year),
                    use_proxy=False,
                )
            except Exception as exc:
                logger.warning("[VALUATION] 获取ETF持仓失败(%s, %s): %s", code, year, exc)
                return None

        return await _run_with_retries(operation, f"获取ETF持仓({code}, {year})")

    current_year = _now().year
    df_curr = await _fetch_year(current_year)
    selection = select_full_holdings_quarter(df_curr)
    if selection is None or float(selection[1]["weight"].sum()) < 80.0:
        df_prev = await _fetch_year(current_year - 1)
        frames = [df for df in (df_prev, df_curr) if df is not None and not df.empty]
        if frames:
            selection = select_full_holdings_quarter(pd.concat(frames, ignore_index=True))

    if selection is not None:
        quarter, holdings_df = selection
        persist_etf_holdings(code, quarter, holdings_df)
        logger.info(
            "[VALUATION] ETF %s 持仓已缓存: %s (%s 只成分股, 权重合计 %.2f%%)",
            code,
            quarter,
            len(holdings_df),
            float(holdings_df["weight"].sum()),
        )
        return get_cached_etf_holdings(code)

    if cached:
        logger.warning("[VALUATION] ETF %s 持仓刷新失败，降级使用本地缓存(%s)", code, cached[0]["report_quarter"])
        return cached
    return []


def _to_tencent_symbol(stock_code: str) -> Optional[str]:
    code = str(stock_code).strip()
    if not _STOCK_CODE_RE.fullmatch(code):
        return None
    if code.startswith("92") or code.startswith(("4", "8")):
        return f"bj{code}"
    if code.startswith(("6", "5", "9")):
        return f"sh{code}"
    if code.startswith(("0", "3", "1", "2")):
        return f"sz{code}"
    return None


def _parse_tencent_date(raw_value: str) -> Optional[date]:
    text = str(raw_value or "").strip()
    if len(text) < 8 or not text[:8].isdigit():
        return None
    try:
        return datetime.strptime(text[:8], "%Y%m%d").date()
    except ValueError:
        return None


def parse_tencent_quote_payload(text: str) -> dict[str, dict]:
    """Parse Tencent qt.gtimg.cn batch quote payload into symbol-indexed dicts."""
    quotes: dict[str, dict] = {}
    if not text:
        return quotes
    for line in str(text).splitlines():
        if '="' not in line:
            continue
        left, right = line.split('="', 1)
        symbol = left.replace("v_", "").strip()
        payload = right.rsplit('"', 1)[0]
        parts = payload.split("~")
        if len(parts) <= 64 or not symbol:
            continue
        quotes[symbol] = {
            "price": _as_number(parts[3]),
            "pe_ttm": _as_number(parts[39]),
            "pb": _as_number(parts[46]),
            "dy_ttm": _as_number(parts[64]),
            "date": _parse_tencent_date(parts[30]),
        }
    return quotes


def _fetch_tencent_batch_quotes_sync(symbols: list[str], timeout: float = 10.0) -> str:
    """Fetch Tencent batch quotes in chunks; top-level picklable for worker isolation."""
    if not symbols:
        return ""
    chunks = []
    for offset in range(0, len(symbols), 60):
        batch = ",".join(symbols[offset : offset + 60])
        response = requests.get(f"https://qt.gtimg.cn/q={batch}", timeout=timeout)
        response.raise_for_status()
        chunks.append(response.text)
    return "\n".join(chunks)


MIN_HOLDINGS_COVERAGE_WEIGHT = 50.0


def _as_date(value) -> Optional[date]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, pd.Timestamp):
        return None if pd.isna(value) else value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        parsed = pd.to_datetime(value, errors="coerce")
    except (TypeError, ValueError, OverflowError):
        return None
    return None if pd.isna(parsed) else parsed.date()


def compute_weighted_valuation(
    holdings: list[dict],
    quotes: dict[str, dict],
    benchmark_code: str,
    benchmark_name: str,
) -> Optional[pd.DataFrame]:
    """Compute same-date portfolio-weighted DY and harmonic PE/PB from constituent quotes."""
    if not holdings or not quotes:
        return None

    entries: list[tuple[date, float, Optional[float], Optional[float], Optional[float]]] = []
    dy_weight_by_date: dict[date, float] = defaultdict(float)

    for holding in holdings:
        symbol = _to_tencent_symbol(holding.get("stock_code", ""))
        weight = _as_number(holding.get("weight"))
        if not symbol or weight is None or weight <= 0:
            continue
        quote = quotes.get(symbol)
        if not quote:
            continue
        quote_date = _as_date(quote.get("date"))
        if quote_date is None:
            continue
        dy = _as_number(quote.get("dy_ttm"))
        valid_dy = dy if (dy is not None and dy >= 0) else None
        pe = _as_number(quote.get("pe_ttm"))
        valid_pe = pe if (pe is not None and pe > 0) else None
        pb = _as_number(quote.get("pb"))
        valid_pb = pb if (pb is not None and pb > 0) else None
        entries.append((quote_date, weight, valid_dy, valid_pe, valid_pb))
        if valid_dy is not None:
            dy_weight_by_date[quote_date] += weight

    eligible_dates = [
        d for d, total_weight in dy_weight_by_date.items()
        if total_weight >= MIN_HOLDINGS_COVERAGE_WEIGHT
    ]
    if not eligible_dates:
        best_date = max(dy_weight_by_date, key=lambda d: (dy_weight_by_date[d], d), default=None)
        best_weight = dy_weight_by_date.get(best_date, 0.0) if best_date is not None else 0.0
        logger.warning(
            "[VALUATION] %s 持仓加权估值同日覆盖不足: 最高单日股息率权重=%.2f%% (日期=%s, 日期数=%s)",
            benchmark_code,
            best_weight,
            best_date.isoformat() if best_date is not None else "暂无",
            len(dy_weight_by_date),
        )
        return None

    valuation_date = max(eligible_dates, key=lambda d: (dy_weight_by_date[d], d))

    w_dy = s_dy = 0.0
    w_pe = s_ep = 0.0
    w_pb = s_bp = 0.0
    for entry_date, weight, valid_dy, valid_pe, valid_pb in entries:
        if entry_date != valuation_date:
            continue
        if valid_dy is not None:
            w_dy += weight
            s_dy += weight * valid_dy
        if valid_pe is not None:
            w_pe += weight
            s_ep += weight / valid_pe
        if valid_pb is not None:
            w_pb += weight
            s_bp += weight / valid_pb

    if w_dy < MIN_HOLDINGS_COVERAGE_WEIGHT:
        return None

    dy_val = round(s_dy / w_dy, 4)
    pe_val = round(w_pe / s_ep, 4) if w_pe >= MIN_HOLDINGS_COVERAGE_WEIGHT and s_ep > 0 else None
    pb_val = round(w_pb / s_bp, 4) if w_pb >= MIN_HOLDINGS_COVERAGE_WEIGHT and s_bp > 0 else None

    return pd.DataFrame(
        [
            {
                "日期": valuation_date,
                "benchmark_code": str(benchmark_code),
                "benchmark_name": benchmark_name,
                "市盈率1": pe_val,
                "市盈率2": pe_val,
                "pb": pb_val,
                "股息率1": dy_val,
                "股息率2": dy_val,
            }
        ]
    )


async def fetch_etf_holdings_valuation(meta: BenchmarkMeta) -> Optional[pd.DataFrame]:
    if not meta.valuation_etf_code:
        return None
    holdings = await fetch_etf_holdings(meta.valuation_etf_code)
    if not holdings:
        return None
    symbols = [
        sym
        for row in holdings
        if (sym := _to_tencent_symbol(row.get("stock_code", ""))) is not None
    ]
    if not symbols:
        return None

    async def operation():
        try:
            return await _call_akshare(
                _fetch_tencent_batch_quotes_sync,
                symbols,
                use_proxy=False,
            )
        except Exception as exc:
            logger.warning("[VALUATION] 获取持仓估值行情失败(%s): %s", meta.benchmark_code, exc)
            return None

    payload = await _run_with_retries(operation, f"获取持仓估值行情({meta.benchmark_code})")
    if not payload:
        return None
    quotes = parse_tencent_quote_payload(payload)
    return compute_weighted_valuation(holdings, quotes, meta.benchmark_code, meta.benchmark_name)


async def _enrich_csi_frame_with_pb(
    frame: pd.DataFrame,
    meta: BenchmarkMeta,
) -> pd.DataFrame:
    """Fill missing latest PB on CSI valuation rows using representative ETF holdings."""
    if frame.empty or not meta.valuation_etf_code:
        return frame
    if "pb" in frame.columns and pd.notna(frame["pb"].iloc[-1]):
        return frame
    try:
        etf_frame = await fetch_etf_holdings_valuation(meta)
    except Exception as exc:
        logger.warning("[VALUATION] %s 补充持仓 PB 失败: %s", meta.benchmark_code, exc)
        return frame
    if etf_frame is None or etf_frame.empty or "pb" not in etf_frame.columns:
        return frame
    etf_pb = _as_number(etf_frame["pb"].iloc[-1])
    raw_date = etf_frame["日期"].iloc[-1] if "日期" in etf_frame.columns else None
    etf_date = _as_date(raw_date)
    if etf_pb is None or etf_pb <= 0 or etf_date is None:
        return frame

    result = frame.copy()
    if "pb" not in result.columns:
        result["pb"] = None
    row_dates = result["日期"].map(_as_date)
    matched = row_dates == etf_date
    fill_mask = matched & result["pb"].isna()
    if fill_mask.any():
        result.loc[fill_mask, "pb"] = etf_pb
    elif not matched.any():
        logger.info(
            "[VALUATION] %s 持仓 PB 日期(%s)与中证估值日期不匹配，跳过 PB 补充",
            meta.benchmark_code,
            etf_date.isoformat(),
        )
    return result


async def fetch_benchmark_valuation(benchmark_code: str) -> tuple[Optional[pd.DataFrame], str]:
    """Fetch benchmark valuation from its configured source adapter."""
    meta = get_benchmark_meta(benchmark_code)
    if meta is not None and meta.valuation_source == "etf_holdings":
        return await fetch_etf_holdings_valuation(meta), "etf_holdings"
    frame = await fetch_csi_valuation(benchmark_code)
    if (
        isinstance(frame, pd.DataFrame)
        and not frame.empty
        and meta is not None
        and meta.valuation_etf_code
    ):
        frame = await _enrich_csi_frame_with_pb(frame, meta)
    return frame, "csindex"


def import_valuation_csv(
    csv_path: str | Path,
    benchmark_code: str,
    benchmark_name: Optional[str] = None,
    decimal_yield: bool = False,
    overwrite: bool = False,
) -> int:
    """Import historical index valuation rows from CSV into benchmark_valuation_snapshots."""
    frame = pd.read_csv(csv_path, dtype=str)
    if frame.empty:
        return 0

    col_lookup = {str(col).strip().lower(): col for col in frame.columns}

    def pick(*aliases: str) -> Optional[str]:
        for alias in aliases:
            found = col_lookup.get(alias.lower())
            if found is not None:
                return found
        return None

    code = str(benchmark_code).strip().upper()
    for key in ("benchmark_code", "指数代码"):
        code_col = pick(key)
        if code_col is not None and not _matches_benchmark(frame[code_col], code):
            raise ValueError(f"CSV 指数代码与目标基准 {code} 不一致")

    date_col = pick("valuation_date", "date", "日期")
    dy2_col = pick("dividend_yield2", "股息率2", "dividend_yield", "股息率", "dy")
    if date_col is None or dy2_col is None:
        raise ValueError("CSV 必须包含日期列（date/日期/valuation_date）和股息率列（dividend_yield/股息率/dy）")

    # Explicit D/P2 data cannot supply D/P1. Keep generic single-yield imports compatible.
    dy1_col = pick("dividend_yield1", "股息率1")
    if not pick("dividend_yield2", "股息率2"):
        dy1_col = dy1_col or dy2_col
    pe2_col = pick("pe2", "pe", "pe_ttm", "市盈率2", "市盈率")
    pe1_col = pick("pe1", "市盈率1") or pick("pe", "pe_ttm", "市盈率")
    pb_col = pick("pb", "市净率")

    def parse_dy(value):
        num = _as_number(value)
        if num is None:
            return None
        return num * 100.0 if decimal_yield else num

    meta = get_benchmark_meta(code)
    resolved_name = benchmark_name or (meta.benchmark_name if meta else None)
    data = pd.DataFrame(
        {
            "日期": frame[date_col],
            "benchmark_name": resolved_name,
            "市盈率1": frame[pe1_col].map(_as_number) if pe1_col else None,
            "市盈率2": frame[pe2_col].map(_as_number) if pe2_col else None,
            "pb": frame[pb_col].map(_as_number) if pb_col else None,
            "股息率1": frame[dy1_col].map(parse_dy) if dy1_col else None,
            "股息率2": frame[dy2_col].map(parse_dy),
        }
    )
    data = data.dropna(subset=["日期", "股息率2"])
    if data.empty:
        return 0
    return persist_valuation_rows(
        code,
        data,
        source="csv_import",
        overwrite_existing=overwrite,
    )


def get_latest_valuation(benchmark_code: str):
    return db_execute(
        """
        SELECT * FROM benchmark_valuation_snapshots
        WHERE benchmark_code = ?
        ORDER BY valuation_date DESC
        LIMIT 1
        """,
        (str(benchmark_code),),
        fetchone=True,
    )


def get_valuation_history(benchmark_code: str, start_date: date, end_date: Optional[date] = None):
    end_date = end_date or _now().date()
    return db_execute(
        """
        SELECT * FROM benchmark_valuation_snapshots
        WHERE benchmark_code = ? AND valuation_date >= ? AND valuation_date <= ?
        ORDER BY valuation_date
        """,
        (str(benchmark_code), start_date.isoformat(), end_date.isoformat()),
        fetchall=True,
    ) or []


def get_bond_history(start_date: Optional[date] = None, end_date: Optional[date] = None):
    query = "SELECT * FROM macro_yield_snapshots"
    params = []
    conditions = []
    if start_date:
        conditions.append("yield_date >= ?")
        params.append(start_date.isoformat())
    if end_date:
        conditions.append("yield_date <= ?")
        params.append(end_date.isoformat())
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY yield_date"
    return db_execute(query, tuple(params), fetchall=True) or []


def _cache_is_fresh(entry: Optional[dict], hours: float) -> bool:
    if not entry:
        return False
    fetched_at = entry["fetched_at"]
    if not fetched_at:
        return False
    if isinstance(fetched_at, str):
        try:
            fetched_at = datetime.fromisoformat(fetched_at)
        except ValueError:
            return False
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=SHANGHAI_TZ)
    return (_now() - fetched_at).total_seconds() < hours * 3600


def _failure_is_fresh(failed_at) -> bool:
    if not failed_at:
        return False
    if isinstance(failed_at, str):
        try:
            failed_at = datetime.fromisoformat(failed_at)
        except ValueError:
            return False
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=SHANGHAI_TZ)
    return _now() - failed_at < PROVIDER_FAILURE_COOLDOWN


async def get_cached_valuation(benchmark_code: str, bot_data: dict):
    lock = bot_data.setdefault(VALUATION_CACHE_LOCK_KEY, asyncio.Lock())
    async with lock:
        code = str(benchmark_code).strip().upper()
        failures = bot_data.setdefault(VALUATION_FAILURE_CACHE_KEY, {})
        latest = get_latest_valuation(code)
        if _cache_is_fresh(latest, VALUATION_CACHE_HOURS):
            logger.debug("[VALUATION] %s 命中持久化缓存，跳过网络请求", code)
            return latest
        if _failure_is_fresh(failures.get(code)):
            return latest

        frame, source = await fetch_benchmark_valuation(code)
        if frame is not None:
            failures.pop(code, None)
            count = persist_valuation_rows(code, frame, source=source)
            logger.info("[VALUATION] %s 保存 %s 条估值记录 (source=%s)", code, count, source)
        else:
            failures[code] = _now()
            logger.warning("[VALUATION] %s 刷新失败，使用本地已有估值（如有）", code)
        return get_latest_valuation(code)


def normalize_bond_frame(frame: pd.DataFrame) -> Optional[pd.DataFrame]:
    if frame is None or frame.empty:
        return None
    if "10年" not in frame.columns:
        logger.warning("中债收益率字段不完整: %s", list(frame.columns))
        return None
    if "曲线名称" in frame.columns:
        result = frame[frame["曲线名称"] == "中债国债收益率曲线"].copy()
    else:
        # Some AKShare releases fix the curve in the request
        # but omits the curve-name column from the returned table.
        logger.info("[BOND] bond_china_yield 未返回曲线名称列，按接口固定的国债曲线处理")
        result = frame.copy()
    date_column = "日期" if "日期" in result.columns else "date"
    if date_column not in result.columns:
        return None
    result["日期"] = pd.to_datetime(result[date_column], errors="coerce").dt.date
    # Both AKShare bond providers document yield values directly in percent.
    result["cn10y"] = result["10年"].map(_as_number)
    result = result.dropna(subset=["日期", "cn10y"])
    return result[["日期", "cn10y"]].sort_values("日期").drop_duplicates("日期", keep="last") if not result.empty else None


def normalize_sina_bond_frame(frame: pd.DataFrame) -> Optional[pd.DataFrame]:
    if frame is None or frame.empty:
        return None
    date_column = next((column for column in ("日期", "date", "日期时间") if column in frame.columns), None)
    close_column = next((column for column in ("close", "收盘", "最新价") if column in frame.columns), None)
    if not date_column or not close_column:
        logger.warning("新浪国债字段不完整: %s", list(frame.columns))
        return None
    result = pd.DataFrame({"日期": pd.to_datetime(frame[date_column], errors="coerce").dt.date,
                           "cn10y": frame[close_column].map(_as_number)})
    result = result.dropna(subset=["日期", "cn10y"])
    return result.sort_values("日期").drop_duplicates("日期", keep="last") if not result.empty else None


async def _fetch_primary_bond(start_date: date, end_date: date) -> Optional[pd.DataFrame]:
    async def operation():
        try:
            raw = await _call_akshare(
                ak.bond_china_yield,
                start_date=start_date.strftime("%Y%m%d"),
                end_date=end_date.strftime("%Y%m%d"),
            )
            return normalize_bond_frame(raw)
        except Exception as exc:
            logger.warning("[BOND] 中债接口失败(%s至%s): %s", start_date, end_date, exc)
            return None

    return await _run_with_retries(operation, f"获取中债10Y({start_date}至{end_date})")


async def fetch_cn10y() -> tuple[Optional[pd.DataFrame], str]:
    end_date = _now().date()
    primary = await _fetch_primary_bond(end_date - timedelta(days=30), end_date)
    if primary is not None and not primary.empty:
        return primary, "chinabond"

    async def fallback():
        try:
            raw = await _call_akshare(ak.bond_gb_zh_sina, symbol="中国10年期国债")
            return normalize_sina_bond_frame(raw)
        except Exception as exc:
            logger.warning("[BOND] 新浪备用接口失败: %s", exc)
            return None

    fallback_frame = await _run_with_retries(fallback, "获取新浪10Y备用数据")
    if fallback_frame is not None and not fallback_frame.empty:
        fallback_frame = fallback_frame.tail(1).copy()
    return fallback_frame, "sina"


def persist_bond_rows(frame: Optional[pd.DataFrame], source: str, fetched_at: Optional[datetime] = None) -> int:
    if frame is None or frame.empty:
        return 0
    fetched = (fetched_at or _now()).isoformat()
    rows = [
        (row["日期"].isoformat(), float(row["cn10y"]), source, fetched)
        for _, row in frame.iterrows()
    ]
    db_executemany(
        """
        INSERT INTO macro_yield_snapshots (yield_date, cn10y, source, fetched_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(yield_date) DO UPDATE SET
            cn10y = excluded.cn10y,
            source = excluded.source,
            fetched_at = excluded.fetched_at
        WHERE macro_yield_snapshots.source <> 'chinabond'
           OR excluded.source = 'chinabond'
        """,
        rows,
    )
    return len(rows)


class BondCurve:
    """CN10Y rows indexed once by date for repeated as-of lookups."""

    def __init__(self, rows):
        dated = []
        for row in rows:
            try:
                row_date = date.fromisoformat(str(row["yield_date"])[:10])
            except (KeyError, TypeError, ValueError):
                continue
            dated.append((row_date, row))
        dated.sort(key=lambda item: item[0])
        self._dates = [row_date for row_date, _ in dated]
        self._rows = [row for _, row in dated]

    def as_of(self, target_date: date, max_gap_days: int = 7):
        """Latest row on or before ``target_date``; never a future observation."""
        position = bisect_right(self._dates, target_date)
        if not position or (target_date - self._dates[position - 1]).days > max_gap_days:
            return None
        return self._rows[position - 1]


def latest_bond_on_or_before(target_date: date, max_gap_days: int = 7):
    rows = get_bond_history(
        start_date=target_date - timedelta(days=max_gap_days), end_date=target_date
    )
    return BondCurve(rows).as_of(target_date, max_gap_days)


async def get_cached_cn10y(bot_data: dict):
    lock = bot_data.setdefault(BOND_CACHE_LOCK_KEY, asyncio.Lock())
    async with lock:
        latest_recent = latest_bond_on_or_before(_now().date(), max_gap_days=7)
        if _cache_is_fresh(latest_recent, BOND_CACHE_HOURS):
            logger.debug("[BOND] 命中持久化缓存，跳过网络请求")
            return latest_recent
        last_fetch_at = bot_data.get(BOND_LAST_FETCH_KEY)
        if last_fetch_at is not None and _cache_is_fresh({"fetched_at": last_fetch_at}, BOND_CACHE_HOURS):
            logger.debug("[BOND] 命中近期刷新缓存（长假窗口），跳过网络请求")
            return latest_bond_on_or_before(_now().date(), max_gap_days=36500)
        if _failure_is_fresh(bot_data.get(BOND_FAILURE_CACHE_KEY)):
            return latest_bond_on_or_before(_now().date(), max_gap_days=36500)

        frame, source = await fetch_cn10y()
        if frame is not None:
            bot_data.pop(BOND_FAILURE_CACHE_KEY, None)
            bot_data[BOND_LAST_FETCH_KEY] = _now()
            count = persist_bond_rows(frame, source)
            logger.info("[BOND] 保存 %s 条 %s 收益率记录", count, source)
        else:
            bot_data[BOND_FAILURE_CACHE_KEY] = _now()
            logger.warning("[BOND] 刷新失败，使用本地已有国债收益率（如有）")
        return latest_bond_on_or_before(_now().date(), max_gap_days=36500)


async def backfill_cn10y() -> int:
    missing_rows = (
        db_execute(
            """
            SELECT DISTINCT v.valuation_date
            FROM benchmark_valuation_snapshots v
            WHERE NOT EXISTS (
                SELECT 1 FROM macro_yield_snapshots b
                WHERE b.yield_date BETWEEN date(v.valuation_date, '-7 days')
                                       AND v.valuation_date
            )
            ORDER BY v.valuation_date
            """,
            fetchall=True,
        )
        or []
    )
    ranges = []
    for row in missing_rows:
        missing_date = date.fromisoformat(row["valuation_date"])
        window_start = missing_date - timedelta(days=7)
        if ranges and window_start <= ranges[-1][1] + timedelta(days=1):
            ranges[-1] = (ranges[-1][0], missing_date)
        else:
            ranges.append((window_start, missing_date))

    total = 0
    request_count = 0
    for range_start, range_end in ranges:
        cursor = range_start
        while cursor <= range_end:
            chunk_end = min(cursor + timedelta(days=349), range_end)
            if request_count and REQUEST_INTERVAL_SECONDS > 0:
                await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
            frame = await _fetch_primary_bond(cursor, chunk_end)
            request_count += 1
            if frame is None:
                logger.warning(
                    "[BOND] 回填区间失败，继续下一个区间: %s至%s", cursor, chunk_end
                )
            else:
                total += persist_bond_rows(frame, "chinabond")
            cursor = chunk_end + timedelta(days=1)
    logger.info("[BOND] 历史回填完成，有效记录 %s 条", total)
    return total
