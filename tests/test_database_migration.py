import sqlite3

import pytest


def _close_database(database):
    if database._conn is not None:
        database._conn.close()
        database._conn = None


def test_legacy_database_migration_is_non_destructive(monkeypatch, tmp_path):
    from src import database

    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            asset_code TEXT NOT NULL,
            asset_name TEXT,
            rsi_min REAL NOT NULL,
            rsi_max REAL NOT NULL,
            is_active INTEGER DEFAULT 1,
            last_notified_rsi REAL DEFAULT 0,
            notification_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, asset_code, rsi_min, rsi_max)
        )
        """
    )
    conn.execute("CREATE TABLE whitelist (user_id INTEGER PRIMARY KEY, daily_briefing_enabled INTEGER NOT NULL DEFAULT 0)")
    conn.execute(
        "CREATE TABLE opportunity_snapshots "
        "(id INTEGER PRIMARY KEY, rule_id INTEGER NOT NULL, snapshot_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO opportunity_snapshots (id, rule_id, snapshot_at) "
        "VALUES (7, 99, '2026-08-01T10:00:00+08:00')"
    )
    conn.execute("INSERT INTO rules (user_id, asset_code, rsi_min, rsi_max) VALUES (1, '510300', 20, 30)")
    conn.commit()
    conn.close()

    _close_database(database)
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    database.db_init()

    assert database.db_execute("SELECT COUNT(*) AS n FROM rules", fetchone=True)["n"] == 1
    legacy_columns = {
        row["name"]
        for row in database.db_execute("PRAGMA table_info(rules)", fetchall=True)
    }
    assert "last_notification_date" not in legacy_columns
    snapshot_columns = {
        row["name"]
        for row in database.db_execute(
            "PRAGMA table_info(opportunity_snapshots)", fetchall=True
        )
    }
    assert {"technical_price_date", "technical_price_basis", "spot_price"} <= snapshot_columns
    assert database.db_execute(
        "SELECT spot_price FROM opportunity_snapshots WHERE id = 7", fetchone=True
    )["spot_price"] is None
    assert database.db_execute(
        "SELECT id FROM opportunity_snapshots WHERE id = 7", fetchone=True
    )["id"] == 7
    tables = {
        row["name"]
        for row in database.db_execute("SELECT name FROM sqlite_master WHERE type = 'table'", fetchall=True)
    }
    assert {
        "rules",
        "whitelist",
        "opportunity_rules",
        "benchmark_valuation_snapshots",
        "macro_yield_snapshots",
        "opportunity_snapshots",
        "etf_holdings_cache",
        "price_history_meta",
        "price_history_bars",
    } <= tables

    rule_columns = {
        row["name"]
        for row in database.db_execute("PRAGMA table_info(opportunity_rules)", fetchall=True)
    }
    assert {"last_drawdown_tier", "pricing_asset_code", "last_monitor_feature_version", "last_monitor_methodology_version"} <= rule_columns
    val_columns = {
        row["name"]
        for row in database.db_execute("PRAGMA table_info(benchmark_valuation_snapshots)", fetchall=True)
    }
    assert "pb" in val_columns
    assert {
        "pb",
        "valuation_source",
        "pricing_asset_code",
        "scoring_model",
        "dividend_bond_ratio",
        "pe_percentile",
        "pb_percentile",
        "rsi14",
        "ma60_deviation",
        "crowding_ratio",
        "crowding_level",
        "relative_strength_60d",
        "score_delta",
        "score_delta_reason",
        "current_drawdown_60",
        "current_drawdown_120",
        "max_drawdown_3y",
        "max_drawdown_3y_peak_date",
        "max_drawdown_3y_trough_date",
        "max_drawdown_5y",
        "drawdown_percentile_252",
        "drawdown_ref_count",
        "drawdown_ref_start",
        "drawdown_ref_end",
        "drawdown_asof_date",
        "drawdown_mdd_asof_date",
        "drawdown_price_basis",
        "drawdown_status",
        "drawdown_reason",
        "drawdown_feature_version",
        "shadow_model_id",
        "shadow_ma200_score",
        "shadow_drawdown_score",
        "shadow_total_score",
        "shadow_level",
        "shadow_reason",
        "active_model_available",
        "ma200_score",
        "drawdown_score",
        "trend_channel_z",
    } <= snapshot_columns
    # Idempotent re-init preserves legacy rows with NULL drawdown columns.
    database.db_init()
    legacy_row = database.db_execute(
        "SELECT drawdown_status, shadow_total_score, trend_channel_z FROM opportunity_snapshots WHERE id = 7",
        fetchone=True,
    )
    assert legacy_row["drawdown_status"] is None
    assert legacy_row["shadow_total_score"] is None
    assert legacy_row["trend_channel_z"] is None


def test_existing_opportunity_rule_baseline_is_migrated_once(monkeypatch, tmp_path):
    from src import database

    db_file = tmp_path / "existing-opportunity.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("""CREATE TABLE opportunity_rules (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, asset_code TEXT NOT NULL,
            benchmark_code TEXT NOT NULL, min_score REAL NOT NULL,
            is_active INTEGER NOT NULL, last_score REAL, last_level TEXT,
            last_alert_score REAL, last_alert_level TEXT, last_alert_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        conn.execute("""INSERT INTO opportunity_rules
            VALUES (1, 9, '510300', '000922', 70, 1, 65, 'MODERATE',
                    NULL, NULL, NULL, '2026-08-24', '2026-08-24')""")

    _close_database(database)
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    database.db_init()
    row = database.db_execute("SELECT * FROM opportunity_rules WHERE id = 1", fetchone=True)
    assert (row["last_score"], row["last_level"]) == (65, "MODERATE")
    assert (row["last_monitor_score"], row["last_monitor_level"]) == (65, "MODERATE")
    assert row["last_monitor_model"] is None
    assert row["last_monitor_model_reset_date"] is None
    assert row["last_observed_at"] is None

    database.db_execute("UPDATE opportunity_rules SET last_score = 75, last_level = 'STRONG' WHERE id = 1")
    database.db_init()
    row = database.db_execute("SELECT * FROM opportunity_rules WHERE id = 1", fetchone=True)
    assert (row["last_monitor_score"], row["last_monitor_level"]) == (65, "MODERATE")
    assert row["last_monitor_model"] is None
    assert (row["last_score"], row["last_level"]) == (75, "STRONG")
    _close_database(database)


def test_pre_v2_opportunity_rule_with_monitor_columns_migrates_null_monitor_model(monkeypatch, tmp_path):
    from src import database

    db_file = tmp_path / "pre-v2-opportunity.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("""CREATE TABLE opportunity_rules (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, asset_code TEXT NOT NULL,
            asset_name TEXT, pricing_asset_code TEXT, benchmark_code TEXT NOT NULL,
            benchmark_name TEXT, min_score REAL NOT NULL, is_active INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0, last_score REAL, last_level TEXT,
            last_observed_at TEXT, last_monitor_score REAL, last_monitor_level TEXT,
            last_alert_score REAL, last_alert_level TEXT, last_alert_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        conn.execute("""INSERT INTO opportunity_rules
            VALUES (1, 9, '515180', '中证红利ETF', NULL, '000922', '中证红利',
                    60, 1, 0, 52, 'WATCH', '2026-11-30T14:50:00+08:00', 52, 'WATCH',
                    NULL, NULL, NULL, '2026-08-24', '2026-11-30')""")

    _close_database(database)
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    database.db_init()
    row = database.db_execute("SELECT * FROM opportunity_rules WHERE id = 1", fetchone=True)
    assert (row["last_monitor_score"], row["last_monitor_level"]) == (52, "WATCH")
    assert row["last_monitor_model"] is None
    assert row["last_monitor_model_reset_date"] is None

    # Idempotent re-init keeps NULL until the first valid intraday v2 evaluation resets it.
    database.db_init()
    row = database.db_execute("SELECT * FROM opportunity_rules WHERE id = 1", fetchone=True)
    assert row["last_monitor_model"] is None
    _close_database(database)


def test_db_preflight_creates_missing_parent(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    db_file = tmp_path / "new" / "nested" / "rules.db"
    monkeypatch.setattr(database, "DB_FILE", str(db_file))

    database.db_init()

    assert db_file.parent.is_dir()
    assert db_file.is_file()
    assert database.db_execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'rules'",
        fetchone=True,
    ) is None
    _close_database(database)


def test_db_preflight_rejects_unwritable_parent(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    db_file = tmp_path / "data" / "rules.db"
    db_file.parent.mkdir()
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    monkeypatch.setattr(database.os, "access", lambda path, mode: False)

    with pytest.raises(PermissionError) as error:
        database.db_init()

    message = str(error.value)
    assert f"DB_FILE={db_file}" in message
    assert f"directory={db_file.parent.resolve()}" in message
    assert f"uid={database.os.getuid()}" in message
    assert f"gid={database.os.getgid()}" in message
    assert "10001:10001" in message
    assert "directory is not writable" in message


def test_db_preflight_rejects_readonly_existing_file(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    db_file = tmp_path / "rules.db"
    db_file.touch(mode=0o400)
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    real_access = database.os.access
    monkeypatch.setattr(
        database.os,
        "access",
        lambda path, mode: False
        if path == db_file and mode == (database.os.R_OK | database.os.W_OK)
        else real_access(path, mode),
    )

    with pytest.raises(PermissionError) as error:
        database.db_init()

    message = str(error.value)
    assert f"DB_FILE={db_file}" in message
    assert f"directory={tmp_path.resolve()}" in message
    assert "database file is not readable/writable" in message
    assert "10001:10001" in message


def test_db_executemany_rolls_back_and_propagates_failure(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "rules.db"))
    database.db_execute("CREATE TABLE items (value INTEGER UNIQUE)")

    with pytest.raises(sqlite3.IntegrityError):
        database.db_executemany("INSERT INTO items (value) VALUES (?)", [(1,), (1,)])

    assert database.db_execute("SELECT COUNT(*) AS n FROM items", fetchone=True)["n"] == 0
    _close_database(database)


def test_whitelist_writes_are_critical(monkeypatch):
    from src import database

    calls = []

    def fake_db_execute(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(database, "db_execute", fake_db_execute)
    database.add_to_whitelist(1)
    database.remove_from_whitelist(1)

    assert [call["swallow_errors"] for call in calls] == [False, False]


def test_price_history_cache_is_provider_isolated_and_atomic_on_failure(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "hist.db"))
    database.db_init()

    meta_ak = ("510300", "akshare", "short", "qfq", "2026-12-22", 550, "2026-12-21", "2026-12-22", 2, "fp1", "2026-12-22T16:00:00+08:00")
    bars_ak = [
        ("510300", "akshare", "short", "2026-12-21", 4.0, 4.1, 3.9, 4.05, 100.0, 400.0),
        ("510300", "akshare", "short", "2026-12-22", 4.05, 4.12, 4.0, 4.1, 120.0, 490.0),
    ]
    database.replace_price_history_cache("510300", "akshare", "short", meta_ak, bars_ak)

    meta_ht = ("510300", "hithink", "short", "qfq", "2026-12-22", 550, "2026-12-21", "2026-12-22", 2, "fp2", "2026-12-22T16:00:00+08:00")
    bars_ht = [
        ("510300", "hithink", "short", "2026-12-21", 4.01, 4.11, 3.91, 4.06, 101.0, 401.0),
        ("510300", "hithink", "short", "2026-12-22", 4.06, 4.13, 4.01, 4.11, 121.0, 491.0),
    ]
    database.replace_price_history_cache("510300", "hithink", "short", meta_ht, bars_ht)

    ak_loaded = database.load_price_history_cache("510300", "akshare", "short")
    ht_loaded = database.load_price_history_cache("510300", "hithink", "short")
    assert ak_loaded[0]["series_fingerprint"] == "fp1"
    assert ht_loaded[0]["series_fingerprint"] == "fp2"

    # Trigger IntegrityError via duplicate trade_date; old hithink rows must remain intact!
    bad_bars = [bars_ht[0], bars_ht[0]]
    bad_meta = ("510300", "hithink", "short", "qfq", "2026-12-22", 550, "2026-12-21", "2026-12-21", 2, "bad", "2026-12-22T17:00:00+08:00")
    with pytest.raises(sqlite3.IntegrityError):
        database.replace_price_history_cache("510300", "hithink", "short", bad_meta, bad_bars)

    after_fail = database.load_price_history_cache("510300", "hithink", "short")
    assert after_fail[0]["series_fingerprint"] == "fp2"
    assert len(after_fail[1]) == 2
    _close_database(database)


def test_snapshot_schema_migration_adds_diagnostic_columns(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """CREATE TABLE opportunity_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id INTEGER NOT NULL,
            snapshot_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    database.db_init()
    cols = {
        row[1]
        for row in database.db_execute("PRAGMA table_info(opportunity_snapshots)", fetchall=True)
    }
    for expected in (
        "low_52w",
        "position_52w",
        "ma60",
        "dy_history_mean",
        "dy_history_min",
        "dy_history_max",
        "spread_history_mean",
        "spread_history_min",
        "spread_history_max",
    ):
        assert expected in cols
    _close_database(database)


def test_db_init_backfills_placeholder_preset_rule_names_safely(monkeypatch, tmp_path):
    from src import database

    _close_database(database)
    db_file = tmp_path / "names.db"
    monkeypatch.setattr(database, "DB_FILE", str(db_file))
    database.db_init()
    database.db_execute(
        """INSERT INTO opportunity_rules (
            user_id, asset_code, asset_name, benchmark_code, benchmark_name,
            revision, last_monitor_score, created_at, updated_at
        ) VALUES
            (1, '515180', 'Asset_515180', '000922', '000922', 3, 52.0, '2026-01-01', '2026-01-01'),
            (2, '515180', '资产_515180', '000922', NULL, 2, 48.0, '2026-01-01', '2026-01-01'),
            (3, '515180', '515180', '000922', '中证红利', 1, 45.0, '2026-01-01', '2026-01-01'),
            (4, '515180', NULL, '000922', '', 0, NULL, '2026-01-01', '2026-01-01'),
            (5, '515180', '我的自定义红利', '000922', '自定义基准', 7, 66.0, '2026-01-01', '2026-01-01'),
            (6, '515180', '资产_养老组合', '000922', '自定义基准', 4, 58.0, '2026-01-01', '2026-01-01'),
            (7, '515180', 'Asset_Core', '000922', '自定义基准', 5, 60.0, '2026-01-01', '2026-01-01')"""
    )

    database.db_init()
    rows = {
        r["user_id"]: dict(r)
        for r in database.db_execute("SELECT * FROM opportunity_rules ORDER BY user_id", fetchall=True)
    }
    for uid in (1, 2, 3, 4):
        assert rows[uid]["asset_name"] == "易方达中证红利ETF"
        assert rows[uid]["benchmark_name"] == "中证红利"
    assert (rows[1]["revision"], rows[1]["last_monitor_score"]) == (3, 52.0)
    assert rows[5]["asset_name"] == "我的自定义红利"
    assert rows[5]["benchmark_name"] == "自定义基准"
    assert (rows[5]["revision"], rows[5]["last_monitor_score"]) == (7, 66.0)
    assert rows[6]["asset_name"] == "资产_养老组合"
    assert rows[7]["asset_name"] == "Asset_Core"
    _close_database(database)
