# -*- coding: utf-8 -*-

import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Optional

from .config import ADMIN_USER_ID, DB_FILE
from .presets import ASSET_PRESETS

logger = logging.getLogger(__name__)

# --- 持久连接 + 线程锁 ---
_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()


def _prepare_db_directory() -> Path | str:
    """Create and validate the directory used by SQLite before opening it."""
    if str(DB_FILE) == ":memory:":
        return ":memory:"
    db_path = Path(DB_FILE).expanduser()
    directory = db_path.parent.resolve()
    error = (
        f"DB_FILE={DB_FILE} directory={directory} uid={os.getuid()} gid={os.getgid()} "
        "directory is not writable; ensure the bind-mounted directory ownership "
        "matches the container user (10001:10001)."
    )
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PermissionError(error) from exc
    if not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionError(error)
    if db_path.exists() and not os.access(db_path, os.R_OK | os.W_OK):
        raise PermissionError(
            f"DB_FILE={DB_FILE} directory={directory} uid={os.getuid()} gid={os.getgid()} "
            "database file is not readable/writable; ensure the bind-mounted file ownership "
            "matches the container user (10001:10001)."
        )
    return db_path


def _get_connection() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        db_path = _prepare_db_directory()
        _conn = sqlite3.connect(db_path, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
    return _conn


def db_close() -> None:
    """Close the shared SQLite connection cleanly during application shutdown."""
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            finally:
                _conn = None


def db_init():
    with _lock:
        conn = _get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS whitelist (
                user_id INTEGER PRIMARY KEY,
                daily_briefing_enabled INTEGER NOT NULL DEFAULT 0
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS opportunity_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                asset_code TEXT NOT NULL,
                asset_name TEXT,
                pricing_asset_code TEXT,
                benchmark_code TEXT NOT NULL,
                benchmark_name TEXT,
                min_score REAL NOT NULL DEFAULT 60,
                is_active INTEGER NOT NULL DEFAULT 1,
                revision INTEGER NOT NULL DEFAULT 0,
                last_score REAL,
                last_level TEXT,
                last_observed_at TEXT,
                last_monitor_score REAL,
                last_monitor_level TEXT,
                last_monitor_model TEXT,
                last_monitor_feature_version TEXT,
                last_monitor_methodology_version TEXT,
                last_monitor_model_reset_date TEXT,
                last_drawdown_tier INTEGER,
                last_alert_score REAL,
                last_alert_level TEXT,
                last_alert_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(user_id, asset_code, benchmark_code)
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS benchmark_valuation_snapshots (
                benchmark_code TEXT NOT NULL,
                valuation_date TEXT NOT NULL,
                benchmark_name TEXT,
                pe1 REAL,
                pe2 REAL,
                pb REAL,
                dividend_yield1 REAL,
                dividend_yield2 REAL,
                source TEXT NOT NULL DEFAULT 'csindex',
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (benchmark_code, valuation_date)
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS etf_holdings_cache (
                etf_code TEXT NOT NULL,
                report_quarter TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT,
                weight REAL NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (etf_code, stock_code)
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_history_meta (
                asset_code TEXT NOT NULL,
                provider TEXT NOT NULL,
                window_tier TEXT NOT NULL,
                price_basis TEXT NOT NULL,
                price_basis_asof TEXT NOT NULL,
                requested_days INTEGER NOT NULL,
                first_date TEXT NOT NULL,
                last_date TEXT NOT NULL,
                obs_count INTEGER NOT NULL,
                series_fingerprint TEXT,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (asset_code, provider, window_tier)
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_history_bars (
                asset_code TEXT NOT NULL,
                provider TEXT NOT NULL,
                window_tier TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL NOT NULL,
                volume REAL,
                amount REAL,
                PRIMARY KEY (asset_code, provider, window_tier, trade_date)
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS macro_yield_snapshots (
                yield_date TEXT PRIMARY KEY,
                cn10y REAL NOT NULL,
                source TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )''')
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS opportunity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id INTEGER NOT NULL,
                snapshot_at TEXT NOT NULL,
                price REAL,
                spot_price REAL,
                rsi6 REAL,
                ma200 REAL,
                ma200_deviation REAL,
                high_52w REAL,
                drawdown_52w REAL,
                low_52w REAL,
                position_52w REAL,
                trend_channel_z REAL,
                ma60 REAL,
                dy_history_mean REAL,
                dy_history_min REAL,
                dy_history_max REAL,
                spread_history_mean REAL,
                spread_history_min REAL,
                spread_history_max REAL,
                pe1 REAL,
                pe2 REAL,
                pb REAL,
                dividend_yield1 REAL,
                dividend_yield2 REAL,
                dividend_yield_used REAL,
                dividend_yield_percentile REAL,
                cn10y REAL,
                dividend_bond_spread REAL,
                spread_percentile REAL,
                dividend_yield_score REAL,
                spread_score REAL,
                valuation_score REAL,
                long_term_score REAL,
                tactical_score REAL,
                total_score REAL,
                level TEXT,
                scoring_mode TEXT,
                scoring_model TEXT,
                data_quality TEXT,
                data_notes TEXT,
                valuation_date TEXT,
                valuation_source TEXT,
                cn10y_date TEXT,
                cn10y_source TEXT,
                technical_price_date TEXT,
                technical_price_basis TEXT,
                pricing_asset_code TEXT,
                dividend_bond_ratio REAL,
                pe_percentile REAL,
                pb_percentile REAL,
                rsi14 REAL,
                ma60_deviation REAL,
                crowding_ratio REAL,
                crowding_level TEXT,
                relative_strength_60d REAL,
                score_delta REAL,
                score_delta_reason TEXT,
                current_drawdown_60 REAL,
                current_drawdown_120 REAL,
                max_drawdown_3y REAL,
                max_drawdown_3y_peak_date TEXT,
                max_drawdown_3y_trough_date TEXT,
                max_drawdown_5y REAL,
                drawdown_percentile_252 REAL,
                drawdown_ref_count INTEGER,
                drawdown_ref_start TEXT,
                drawdown_ref_end TEXT,
                drawdown_asof_date TEXT,
                drawdown_mdd_asof_date TEXT,
                drawdown_price_basis TEXT,
                drawdown_status TEXT,
                drawdown_reason TEXT,
                drawdown_feature_version TEXT,
                shadow_model_id TEXT,
                shadow_ma200_score REAL,
                shadow_drawdown_score REAL,
                shadow_total_score REAL,
                shadow_level TEXT,
                shadow_reason TEXT,
                active_model_available INTEGER,
                ma200_score REAL,
                drawdown_score REAL,
                alert_sent INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(rule_id) REFERENCES opportunity_rules(id)
            )''')
            cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_opportunity_snapshots_rule_time
            ON opportunity_snapshots(rule_id, snapshot_at)
            ''')
            _ensure_opportunity_snapshot_schema(cursor)
            _ensure_opportunity_rule_schema(cursor)
            _backfill_preset_rule_names(cursor)
            _ensure_benchmark_valuation_schema(cursor)
            if ADMIN_USER_ID:
                cursor.execute('INSERT OR IGNORE INTO whitelist (user_id) VALUES (?)', (ADMIN_USER_ID,))
            conn.commit()
            logger.info("数据库初始化完成。")
        except Exception:
            _rollback(conn)
            raise

def _ensure_opportunity_snapshot_schema(cursor: sqlite3.Cursor):
    """Keep additive snapshot metadata compatible with an earlier V1 schema."""
    cursor.execute("PRAGMA table_info(opportunity_snapshots)")
    existing = {row[1] for row in cursor.fetchall()}
    for column, definition in (
        ("spot_price", "REAL"),
        ("pb", "REAL"),
        ("scoring_model", "TEXT"),
        ("valuation_date", "TEXT"),
        ("valuation_source", "TEXT"),
        ("cn10y_date", "TEXT"),
        ("cn10y_source", "TEXT"),
        ("technical_price_date", "TEXT"),
        ("technical_price_basis", "TEXT"),
        ("pricing_asset_code", "TEXT"),
        ("dividend_bond_ratio", "REAL"),
        ("pe_percentile", "REAL"),
        ("pb_percentile", "REAL"),
        ("rsi14", "REAL"),
        ("ma60_deviation", "REAL"),
        ("crowding_ratio", "REAL"),
        ("crowding_level", "TEXT"),
        ("relative_strength_60d", "REAL"),
        ("score_delta", "REAL"),
        ("score_delta_reason", "TEXT"),
        ("current_drawdown_60", "REAL"),
        ("current_drawdown_120", "REAL"),
        ("max_drawdown_3y", "REAL"),
        ("max_drawdown_3y_peak_date", "TEXT"),
        ("max_drawdown_3y_trough_date", "TEXT"),
        ("max_drawdown_5y", "REAL"),
        ("drawdown_percentile_252", "REAL"),
        ("drawdown_ref_count", "INTEGER"),
        ("drawdown_ref_start", "TEXT"),
        ("drawdown_ref_end", "TEXT"),
        ("drawdown_asof_date", "TEXT"),
        ("drawdown_mdd_asof_date", "TEXT"),
        ("drawdown_price_basis", "TEXT"),
        ("drawdown_status", "TEXT"),
        ("drawdown_reason", "TEXT"),
        ("drawdown_feature_version", "TEXT"),
        ("shadow_model_id", "TEXT"),
        ("shadow_ma200_score", "REAL"),
        ("shadow_drawdown_score", "REAL"),
        ("shadow_total_score", "REAL"),
        ("shadow_level", "TEXT"),
        ("shadow_reason", "TEXT"),
        ("active_model_available", "INTEGER"),
        ("ma200_score", "REAL"),
        ("drawdown_score", "REAL"),
        ("low_52w", "REAL"),
        ("position_52w", "REAL"),
        ("trend_channel_z", "REAL"),
        ("ma60", "REAL"),
        ("dy_history_mean", "REAL"),
        ("dy_history_min", "REAL"),
        ("dy_history_max", "REAL"),
        ("spread_history_mean", "REAL"),
        ("spread_history_min", "REAL"),
        ("spread_history_max", "REAL"),
        ("alert_sent", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in existing:
            cursor.execute(f"ALTER TABLE opportunity_snapshots ADD COLUMN {column} {definition}")


def _ensure_opportunity_rule_schema(cursor: sqlite3.Cursor):
    """Keep display observations separate from the automatic monitor baseline."""
    cursor.execute("PRAGMA table_info(opportunity_rules)")
    existing = {row[1] for row in cursor.fetchall()}
    if "pricing_asset_code" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN pricing_asset_code TEXT")
    if "revision" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
    for column, definition in (("last_score", "REAL"), ("last_level", "TEXT")):
        if column not in existing:
            cursor.execute(f"ALTER TABLE opportunity_rules ADD COLUMN {column} {definition}")
    if "last_observed_at" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_observed_at TEXT")
    if "last_monitor_score" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_score REAL")
        cursor.execute("UPDATE opportunity_rules SET last_monitor_score = last_score")
    if "last_monitor_level" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_level TEXT")
        cursor.execute("UPDATE opportunity_rules SET last_monitor_level = last_level")
    if "last_monitor_model" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_model TEXT")
    if "last_monitor_feature_version" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_feature_version TEXT")
    if "last_monitor_methodology_version" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_methodology_version TEXT")
    if "last_drawdown_tier" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_drawdown_tier INTEGER")
    if "last_monitor_model_reset_date" not in existing:
        cursor.execute("ALTER TABLE opportunity_rules ADD COLUMN last_monitor_model_reset_date TEXT")


def _backfill_preset_rule_names(cursor: sqlite3.Cursor):
    """Replace placeholder asset/benchmark names with verified preset display names."""
    cursor.execute("PRAGMA table_info(opportunity_rules)")
    existing = {row[1] for row in cursor.fetchall()}
    required = {"id", "asset_code", "asset_name", "benchmark_code", "benchmark_name"}
    if not required.issubset(existing):
        return
    rows = cursor.execute(
        "SELECT id, asset_code, asset_name, benchmark_code, benchmark_name FROM opportunity_rules"
    ).fetchall()
    for row in rows:
        rule_id, asset_code, asset_name, benchmark_code, benchmark_name = row
        preset = ASSET_PRESETS.get(str(asset_code).strip())
        if preset is None:
            continue
        code = str(asset_code).strip()
        asset_text = str(asset_name or "").strip()
        is_placeholder_asset = (
            not asset_text
            or asset_text == code
            or asset_text.lower() == f"asset_{code.lower()}"
            or asset_text == f"资产_{code}"
        )
        new_asset_name = preset.display_name if is_placeholder_asset else asset_name

        bench_text = str(benchmark_name or "").strip()
        is_placeholder_bench = (
            str(benchmark_code).strip().upper() == preset.benchmark_code.upper()
            and (not bench_text or bench_text.upper() == str(benchmark_code).strip().upper())
        )
        new_bench_name = preset.benchmark_name if is_placeholder_bench else benchmark_name

        if new_asset_name != asset_name or new_bench_name != benchmark_name:
            cursor.execute(
                "UPDATE opportunity_rules SET asset_name = ?, benchmark_name = ? WHERE id = ?",
                (new_asset_name, new_bench_name, rule_id),
            )
            logger.info(
                "已自动补全预设规则名称 id=%s code=%s: %r -> %r",
                rule_id,
                asset_code,
                asset_name,
                new_asset_name,
            )


def _ensure_benchmark_valuation_schema(cursor: sqlite3.Cursor):
    """Ensure additive benchmark valuation columns exist on migrated databases."""
    cursor.execute("PRAGMA table_info(benchmark_valuation_snapshots)")
    existing = {row[1] for row in cursor.fetchall()}
    if "pb" not in existing:
        cursor.execute("ALTER TABLE benchmark_valuation_snapshots ADD COLUMN pb REAL")


def _rollback(conn):
    if conn is None:
        return
    try:
        conn.rollback()
    except sqlite3.Error as exc:
        logger.error("数据库回滚失败: %s", exc)


def db_execute(query, params=(), fetchone=False, fetchall=False, swallow_errors=True, return_lastrowid=False):
    with _lock:
        conn = None
        try:
            conn = _get_connection()
            cursor = conn.cursor()
            cursor.execute(query, params)
            conn.commit()
            if fetchone:
                return cursor.fetchone()
            if fetchall:
                return cursor.fetchall()
            if return_lastrowid:
                return cursor.lastrowid
            return None
        except sqlite3.Error as e:
            _rollback(conn)
            logger.error(f"数据库操作失败: {e} | query={query}")
            if not swallow_errors:
                raise
            return None


def db_executemany(query, params_list):
    """Execute a batch under the same SQLite lock and transaction."""
    with _lock:
        conn = None
        try:
            conn = _get_connection()
            conn.executemany(query, params_list)
            conn.commit()
        except sqlite3.Error as e:
            _rollback(conn)
            logger.error(f"数据库批量操作失败: {e} | query={query}")
            raise


def delete_opportunity_rule(user_id: int, rule_id: int) -> None:
    """Delete an owned rule and its snapshots atomically."""
    with _lock:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """DELETE FROM opportunity_snapshots WHERE rule_id IN
                    (SELECT id FROM opportunity_rules WHERE id = ? AND user_id = ?)""",
                    (rule_id, user_id),
                )
                conn.execute(
                    "DELETE FROM opportunity_rules WHERE id = ? AND user_id = ?",
                    (rule_id, user_id),
                )
        except sqlite3.Error:
            logger.exception("删除机会规则失败 rule_id=%s", rule_id)
            raise


def is_db_ready() -> bool:
    """Return True only when a database connection has already been initialized."""
    with _lock:
        return _conn is not None


def load_price_history_cache(
    asset_code: str,
    provider: str,
    window_tier: str,
) -> Optional[tuple[dict, list[dict]]]:
    """Load persisted history metadata and bars strictly for one provider and tier."""
    with _lock:
        if _conn is None:
            return None
        try:
            meta_row = _conn.execute(
                """
                SELECT asset_code, provider, window_tier, price_basis, price_basis_asof,
                       requested_days, first_date, last_date, obs_count,
                       series_fingerprint, fetched_at
                FROM price_history_meta
                WHERE asset_code = ? AND provider = ? AND window_tier = ?
                """,
                (str(asset_code), str(provider), str(window_tier)),
            ).fetchone()
            if meta_row is None:
                return None
            bar_rows = _conn.execute(
                """
                SELECT trade_date, open, high, low, close, volume, amount
                FROM price_history_bars
                WHERE asset_code = ? AND provider = ? AND window_tier = ?
                ORDER BY trade_date ASC
                """,
                (str(asset_code), str(provider), str(window_tier)),
            ).fetchall()
            if not bar_rows:
                return None
            return dict(meta_row), [dict(row) for row in bar_rows]
        except sqlite3.Error as exc:
            logger.warning(
                "读取本地历史行情缓存失败 asset=%s provider=%s tier=%s: %s",
                asset_code,
                provider,
                window_tier,
                exc,
            )
            return None


def replace_price_history_cache(
    asset_code: str,
    provider: str,
    window_tier: str,
    meta_row: tuple,
    bar_rows: list[tuple],
) -> None:
    """Atomically replace cached history bars and metadata in one transaction."""
    with _lock:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    DELETE FROM price_history_bars
                    WHERE asset_code = ? AND provider = ? AND window_tier = ?
                    """,
                    (str(asset_code), str(provider), str(window_tier)),
                )
                if bar_rows:
                    conn.executemany(
                        """
                        INSERT INTO price_history_bars (
                            asset_code, provider, window_tier, trade_date,
                            open, high, low, close, volume, amount
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        bar_rows,
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO price_history_meta (
                        asset_code, provider, window_tier, price_basis, price_basis_asof,
                        requested_days, first_date, last_date, obs_count,
                        series_fingerprint, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    meta_row,
                )
        except sqlite3.Error:
            logger.exception(
                "原子更新历史行情缓存失败 asset=%s provider=%s tier=%s",
                asset_code,
                provider,
                window_tier,
            )
            raise


def replace_etf_holdings(etf_code: str, rows: list[tuple]) -> None:
    """Atomically replace cached holdings for one ETF inside a single transaction."""
    with _lock:
        conn = _get_connection()
        try:
            with conn:
                conn.execute("DELETE FROM etf_holdings_cache WHERE etf_code = ?", (str(etf_code),))
                if rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO etf_holdings_cache (
                            etf_code, report_quarter, stock_code, stock_name, weight, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
        except sqlite3.Error:
            logger.exception("原子更新 ETF 持仓缓存失败 etf_code=%s", etf_code)
            raise


def rule_is_current(rule) -> bool:
    """User edits invalidate in-flight work; routine score updates do not."""
    current = db_execute(
        """SELECT r.revision FROM opportunity_rules r
        JOIN whitelist w ON w.user_id = r.user_id WHERE r.id = ? AND r.user_id = ?""",
        (rule["id"], rule["user_id"]), fetchone=True, swallow_errors=False,
    )
    return current is not None and current["revision"] == rule["revision"]


# --- 白名单操作 ---
def is_whitelisted(user_id: int) -> bool:
    return db_execute("SELECT 1 FROM whitelist WHERE user_id = ?", (user_id,), fetchone=True) is not None


def add_to_whitelist(user_id: int):
    db_execute(
        "INSERT OR IGNORE INTO whitelist (user_id) VALUES (?)",
        (user_id,),
        swallow_errors=False,
    )


def remove_from_whitelist(user_id: int):
    db_execute(
        "DELETE FROM whitelist WHERE user_id = ?",
        (user_id,),
        swallow_errors=False,
    )
