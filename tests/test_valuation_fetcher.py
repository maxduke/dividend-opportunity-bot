import pandas as pd


def test_csi_normalization_keeps_all_valid_dates():
    from src.valuation_fetcher import normalize_csi_valuation

    frame = pd.DataFrame(
        {
            "日期": ["2026-08-12", "2026-08-13"],
            "指数中文简称": ["中证红利", "中证红利"],
            "市盈率1": [8, 8.1],
            "市盈率2": [7, 7.1],
            "股息率1": [5, 5.1],
            "股息率2": [5.2, 5.3],
        }
    )
    result = normalize_csi_valuation(frame, "000922")
    assert result is not None
    assert len(result) == 2
    assert result.iloc[-1]["benchmark_name"] == "中证红利"


def test_persist_valuation_saves_every_returned_date(monkeypatch, tmp_path):
    from src import database
    from src.valuation_fetcher import get_valuation_history, persist_valuation_rows

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "valuation.db"))
    database.db_init()
    frame = pd.DataFrame(
        {
            "日期": ["2026-08-12", "2026-08-13"],
            "股息率1": [5, 5.1],
            "股息率2": [5.2, 5.3],
        }
    )
    assert persist_valuation_rows("000922", frame) == 2
    rows = get_valuation_history("000922", __import__("datetime").date(2026, 8, 1))
    assert len(rows) == 2


def test_bond_matching_never_uses_future_data(monkeypatch):
    from src import valuation_fetcher

    monkeypatch.setattr(
        valuation_fetcher,
        "get_bond_history",
        lambda **kwargs: [
            {"yield_date": "2026-08-12", "cn10y": 1.8, "source": "chinabond"},
            {"yield_date": "2026-08-14", "cn10y": 1.7, "source": "chinabond"},
        ],
    )
    row = valuation_fetcher.latest_bond_on_or_before(__import__("datetime").date(2026, 8, 13), max_gap_days=7)
    assert row["yield_date"] == "2026-08-12"


def test_bond_values_are_already_percentage_points():
    from src.valuation_fetcher import normalize_bond_frame

    frame = pd.DataFrame(
        {
            "日期": ["2026-08-13"],
            "曲线名称": ["中债国债收益率曲线"],
            "10年": [0.82],
        }
    )
    result = normalize_bond_frame(frame)
    assert result.iloc[0]["cn10y"] == 0.82


def test_bond_endpoint_without_curve_name_is_accepted():
    from src.valuation_fetcher import normalize_bond_frame

    frame = pd.DataFrame({"日期": ["2026-08-13"], "10年": [1.82]})
    result = normalize_bond_frame(frame)
    assert result.iloc[0]["cn10y"] == 1.82


def test_sina_fallback_keeps_only_latest_observation(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from src import valuation_fetcher

    frame = pd.DataFrame(
        {
            "date": ["2026-08-12", "2026-08-13"],
            "close": [1.81, 1.82],
        }
    )
    monkeypatch.setattr(
        valuation_fetcher,
        "_fetch_primary_bond",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        valuation_fetcher,
        "_call_akshare",
        AsyncMock(return_value=frame),
    )

    result, source = asyncio.run(valuation_fetcher.fetch_cn10y())

    assert source == "sina"
    assert len(result) == 1
    assert result.iloc[0]["cn10y"] == 1.82


def test_bond_backfill_starts_seven_days_before_local_valuation(monkeypatch):
    import asyncio
    from datetime import date, timedelta
    from unittest.mock import AsyncMock

    from src import valuation_fetcher

    valuation_dates = [date(2026, 7, 27) + timedelta(days=offset) for offset in range(29)]
    monkeypatch.setattr(
        valuation_fetcher,
        "db_execute",
        lambda query, *args, **kwargs: [
            {"valuation_date": value.isoformat()} for value in valuation_dates
        ],
    )
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(valuation_fetcher, "_fetch_primary_bond", fetch)

    assert asyncio.run(valuation_fetcher.backfill_cn10y()) == 0
    fetch.assert_awaited_once_with(date(2026, 7, 20), date(2026, 8, 24))


def test_bond_backfill_extends_history_for_an_earlier_benchmark(monkeypatch):
    import asyncio
    from datetime import date, timedelta
    from unittest.mock import AsyncMock

    from src import valuation_fetcher

    missing_dates = [date(2026, 7, 27) + timedelta(days=offset) for offset in range(5)]
    monkeypatch.setattr(
        valuation_fetcher,
        "db_execute",
        lambda query, *args, **kwargs: [
            {"valuation_date": value.isoformat()} for value in missing_dates
        ],
    )
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(valuation_fetcher, "_fetch_primary_bond", fetch)

    assert asyncio.run(valuation_fetcher.backfill_cn10y()) == 0
    fetch.assert_awaited_once_with(date(2026, 7, 20), date(2026, 7, 31))


def test_bond_backfill_skips_network_when_history_already_covers_valuation(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from src import valuation_fetcher

    monkeypatch.setattr(valuation_fetcher, "db_execute", lambda *args, **kwargs: [])
    fetch = AsyncMock(side_effect=AssertionError("covered history must not refetch"))
    monkeypatch.setattr(valuation_fetcher, "_fetch_primary_bond", fetch)

    assert asyncio.run(valuation_fetcher.backfill_cn10y()) == 0
    fetch.assert_not_awaited()


def test_bond_backfill_repairs_an_interior_coverage_gap(monkeypatch, tmp_path):
    import asyncio
    from datetime import date, timedelta
    from unittest.mock import AsyncMock

    from src import database, valuation_fetcher

    valuation_dates = [
        date(2026, 7, 27) + timedelta(days=offset) for offset in range(29)
    ]
    bond_dates = [
        date(2026, 7, 20) + timedelta(days=offset)
        for offset in range(36)
        if not 16 <= offset <= 23
    ]
    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "bond-gap.db"))
    database.db_init()
    valuation_fetcher.persist_valuation_rows(
        "000922",
        pd.DataFrame(
            {
                "日期": valuation_dates,
                "股息率1": [5.0] * len(valuation_dates),
                "股息率2": [5.1] * len(valuation_dates),
            }
        ),
    )
    valuation_fetcher.persist_bond_rows(
        pd.DataFrame({"日期": bond_dates, "cn10y": [1.8] * len(bond_dates)}),
        "chinabond",
    )
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(valuation_fetcher, "_fetch_primary_bond", fetch)

    assert asyncio.run(valuation_fetcher.backfill_cn10y()) == 0
    fetch.assert_awaited_once_with(date(2026, 8, 5), date(2026, 8, 12))


def test_sina_fallback_does_not_overwrite_chinabond(monkeypatch, tmp_path):
    from datetime import date

    from src import database, valuation_fetcher

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "bond.db"))
    database.db_init()
    primary = pd.DataFrame({"日期": [date(2026, 8, 13)], "cn10y": [1.82]})
    fallback = pd.DataFrame({"日期": [date(2026, 8, 13)], "cn10y": [1.90]})

    valuation_fetcher.persist_bond_rows(primary, "chinabond")
    valuation_fetcher.persist_bond_rows(fallback, "sina")
    row = valuation_fetcher.latest_bond_on_or_before(date(2026, 8, 13))

    assert row["cn10y"] == 1.82
    assert row["source"] == "chinabond"


def test_latest_bond_query_is_bounded_to_gap_window(monkeypatch):
    from datetime import date
    from src import valuation_fetcher

    calls = []

    def history(**kwargs):
        calls.append(kwargs)
        return [{"yield_date": "2026-08-10", "cn10y": 1.8, "source": "chinabond"}]

    monkeypatch.setattr(valuation_fetcher, "get_bond_history", history)

    assert valuation_fetcher.latest_bond_on_or_before(date(2026, 8, 13))["cn10y"] == 1.8
    assert calls == [{"start_date": date(2026, 8, 6), "end_date": date(2026, 8, 13)}]
    assert valuation_fetcher.latest_bond_on_or_before(date(2026, 8, 18)) is None


def test_as_number_rejects_non_finite_values():
    from src.valuation_fetcher import _as_number

    for value in ("inf", "-inf", "+inf", "NaN", "nan", float("inf"), float("-inf"), float("nan"), True, False):
        assert _as_number(value) is None
    assert _as_number("5.25%") == 5.25


def test_select_full_holdings_quarter_prefers_full_report_and_filters_zero_weights():
    from src.valuation_fetcher import select_full_holdings_quarter

    frame = pd.DataFrame(
        {
            "季度": [
                "2026年2季度股票投资明细",
                "2026年2季度股票投资明细",
                "2026年2季度股票投资明细",
                "2026年3季度股票投资明细",
            ],
            "股票代码": ["000651", "601088", "301599", "000651"],
            "股票名称": ["格力电器", "中国神华", "打新股", "格力电器"],
            "占净值比例": [55.0, 45.0, 0.0, 40.0],
        }
    )
    selected = select_full_holdings_quarter(frame)
    assert selected is not None
    quarter, holdings = selected
    assert quarter == "2026年2季度股票投资明细"
    assert list(holdings["stock_code"]) == ["000651", "601088"]
    assert list(holdings["weight"]) == [55.0, 45.0]


def test_parse_tencent_quote_payload_and_weighted_valuation():
    from datetime import date
    from src.valuation_fetcher import (
        compute_weighted_valuation,
        parse_tencent_quote_payload,
    )

    def make_line(prefix, name, code, price, dt, pe, pb, dy):
        fields = [""] * 70
        fields[0] = "1"
        fields[1] = name
        fields[2] = code
        fields[3] = str(price)
        fields[30] = dt
        fields[39] = str(pe)
        fields[46] = str(pb)
        fields[64] = str(dy)
        return f'v_{prefix}{code}="' + "~".join(fields) + '"'

    payload = "\n".join(
        [
            make_line("sh", "中国神华", "601088", 50.0, "20261130150000", 20.0, 2.0, 4.0),
            make_line("sz", "格力电器", "000651", 40.0, "20261130150000", 10.0, 1.0, 6.0),
            'v_sh600000="broken"',
        ]
    )
    quotes = parse_tencent_quote_payload(payload)
    assert set(quotes) == {"sh601088", "sz000651"}
    assert quotes["sh601088"]["date"] == date(2026, 11, 30)
    assert quotes["sz000651"]["dy_ttm"] == 6.0

    holdings = [
        {"stock_code": "601088", "weight": 40.0},
        {"stock_code": "000651", "weight": 60.0},
    ]
    frame = compute_weighted_valuation(holdings, quotes, "SPCLLHCP", "标普红利低波50")
    assert frame is not None
    row = frame.iloc[0]
    assert row["日期"] == date(2026, 11, 30)
    # DY = 0.4 * 4.0 + 0.6 * 6.0 = 5.2
    assert row["股息率2"] == 5.2
    # Harmonic PE = 100 / (40/20 + 60/10) = 100 / 8 = 12.5
    assert row["市盈率2"] == 12.5
    # Harmonic PB = 100 / (40/2.0 + 60/1.0) = 100 / 80 = 1.25
    assert row["pb"] == 1.25

    # Insufficient coverage (< 50% weight) returns None
    low_cov = compute_weighted_valuation(
        [{"stock_code": "601088", "weight": 30.0}], quotes, "SPCLLHCP", "标普红利低波50"
    )
    assert low_cov is None


def test_fetch_benchmark_valuation_routes_by_source(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from src import valuation_fetcher

    csi = AsyncMock(return_value="csi-frame")
    etf = AsyncMock(return_value="etf-frame")
    monkeypatch.setattr(valuation_fetcher, "fetch_csi_valuation", csi)
    monkeypatch.setattr(valuation_fetcher, "fetch_etf_holdings_valuation", etf)

    res_sp, src_sp = asyncio.run(valuation_fetcher.fetch_benchmark_valuation("SPCLLHCP"))
    res_csi, src_csi = asyncio.run(valuation_fetcher.fetch_benchmark_valuation("H30269"))

    assert (res_sp, src_sp) == ("etf-frame", "etf_holdings")
    assert (res_csi, src_csi) == ("csi-frame", "csindex")
    etf.assert_awaited_once()
    csi.assert_awaited_once_with("H30269")


def test_etf_holdings_cache_hit_and_stale_fallback(monkeypatch, tmp_path):
    import asyncio
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from src import database, valuation_fetcher

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "holdings.db"))
    database.db_init()

    now = datetime(2026, 11, 30, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(valuation_fetcher, "_now", lambda: now)
    df = pd.DataFrame(
        {"stock_code": ["601088", "000651"], "stock_name": ["神华", "格力"], "weight": [50.0, 50.0]}
    )
    assert valuation_fetcher.persist_etf_holdings("515450", "2026年2季度股票投资明细", df, fetched_at=now) == 2

    # Fresh cache: network must not run
    monkeypatch.setattr(
        valuation_fetcher, "_call_akshare",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cache should avoid network")),
    )
    rows = asyncio.run(valuation_fetcher.fetch_etf_holdings("515450"))
    assert len(rows) == 2

    # Stale cache + network failure: falls back to stale cache
    later = now + timedelta(days=30)
    monkeypatch.setattr(valuation_fetcher, "_now", lambda: later)
    monkeypatch.setattr(valuation_fetcher, "_run_with_retries", __import__("unittest.mock").mock.AsyncMock(return_value=None))
    rows_fallback = asyncio.run(valuation_fetcher.fetch_etf_holdings("515450"))
    assert len(rows_fallback) == 2


def test_import_valuation_csv_respects_live_sources_unless_overwrite(monkeypatch, tmp_path):
    from datetime import date
    from src import database, valuation_fetcher

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "csv_import.db"))
    database.db_init()

    live = pd.DataFrame(
        {
            "日期": [date(2026, 11, 28)],
            "股息率1": [4.9],
            "股息率2": [4.9],
            "pb": [0.91],
        }
    )
    valuation_fetcher.persist_valuation_rows("SPCLLHCP", live, source="etf_holdings")

    csv_file = tmp_path / "hist.csv"
    csv_file.write_text(
        "date,dividend_yield,pe,pb\n"
        "2026-11-27,0.045,10.5,0.88\n"
        "2026-11-28,0.040,9.5,0.80\n",
        encoding="utf-8",
    )
    count = valuation_fetcher.import_valuation_csv(
        csv_file, "spcllhcp", decimal_yield=True, overwrite=False
    )
    assert count == 2

    rows = valuation_fetcher.get_valuation_history("SPCLLHCP", date(2026, 11, 1), date(2026, 11, 30))
    by_date = {r["valuation_date"]: dict(r) for r in rows}
    assert by_date["2026-11-27"]["dividend_yield2"] == 4.5
    assert by_date["2026-11-27"]["pb"] == 0.88
    assert by_date["2026-11-27"]["source"] == "csv_import"
    # Live source row must NOT be overwritten when overwrite=False
    assert by_date["2026-11-28"]["dividend_yield2"] == 4.9
    assert by_date["2026-11-28"]["source"] == "etf_holdings"

    # overwrite=True updates live source row
    valuation_fetcher.import_valuation_csv(
        csv_file, "SPCLLHCP", decimal_yield=True, overwrite=True
    )
    rows_after = valuation_fetcher.get_valuation_history("SPCLLHCP", date(2026, 11, 1), date(2026, 11, 30))
    by_date_after = {r["valuation_date"]: dict(r) for r in rows_after}
    assert by_date_after["2026-11-28"]["dividend_yield2"] == 4.0
    assert by_date_after["2026-11-28"]["source"] == "csv_import"


def test_persist_valuation_preserves_existing_pb_when_refresh_lacks_pb(monkeypatch, tmp_path):
    from datetime import date
    from src import database, valuation_fetcher

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "preserve_pb.db"))
    database.db_init()

    first = pd.DataFrame(
        {
            "日期": [date(2026, 11, 27), date(2026, 11, 28)],
            "市盈率1": [9.5, 9.6],
            "市盈率2": [10.0, 10.1],
            "pb": [0.92, 0.93],
            "股息率1": [4.5, 4.4],
            "股息率2": [4.3, 4.2],
        }
    )
    valuation_fetcher.persist_valuation_rows("000922", first, source="csindex")

    # Later 20-day CSI refresh returns updated DY/PE without PB for 2026-11-28, plus new 2026-11-30 with PB=0.91.
    refresh = pd.DataFrame(
        {
            "日期": [date(2026, 11, 28), date(2026, 11, 30)],
            "市盈率1": [9.7, 9.8],
            "市盈率2": [10.2, 10.3],
            "pb": [None, 0.91],
            "股息率1": [4.45, 4.4],
            "股息率2": [4.25, 4.2],
        }
    )
    valuation_fetcher.persist_valuation_rows("000922", refresh, source="csindex")

    rows = valuation_fetcher.get_valuation_history("000922", date(2026, 11, 1), date(2026, 11, 30))
    by_date = {r["valuation_date"]: dict(r) for r in rows}
    assert by_date["2026-11-27"]["pb"] == 0.92
    # Existing PB must not be wiped out by NULL PB on refresh; updated DY/PE must apply.
    assert by_date["2026-11-28"]["pb"] == 0.93
    assert by_date["2026-11-28"]["dividend_yield2"] == 4.25
    assert by_date["2026-11-30"]["pb"] == 0.91


def test_csi_valuation_enriches_pb_without_failing_on_etf_error(monkeypatch):
    import asyncio
    from datetime import date
    from unittest.mock import AsyncMock
    from src import valuation_fetcher

    csi_df = pd.DataFrame(
        {
            "日期": [date(2026, 11, 28), date(2026, 11, 30)],
            "benchmark_name": ["中证红利", "中证红利"],
            "市盈率1": [9.4, 9.5],
            "市盈率2": [10.0, 10.1],
            "pb": [None, None],
            "股息率1": [4.5, 4.4],
            "股息率2": [4.2, 4.15],
        }
    )
    etf_df = pd.DataFrame({"日期": [date(2026, 11, 30)], "pb": [0.9226]})

    monkeypatch.setattr(valuation_fetcher, "fetch_csi_valuation", AsyncMock(return_value=csi_df))
    monkeypatch.setattr(valuation_fetcher, "fetch_etf_holdings_valuation", AsyncMock(return_value=etf_df))

    frame, source = asyncio.run(valuation_fetcher.fetch_benchmark_valuation("000922"))
    assert source == "csindex"
    assert frame is not None
    assert pd.isna(frame.iloc[0]["pb"])
    assert frame.iloc[1]["pb"] == 0.9226

    # If ETF enrichment raises, CSI primary valuation still succeeds cleanly.
    monkeypatch.setattr(
        valuation_fetcher,
        "fetch_etf_holdings_valuation",
        AsyncMock(side_effect=RuntimeError("tencent timeout")),
    )
    frame_fallback, source_fallback = asyncio.run(valuation_fetcher.fetch_benchmark_valuation("000922"))
    assert source_fallback == "csindex"
    assert frame_fallback is not None
    assert frame_fallback.iloc[1]["股息率2"] == 4.15


def test_replace_etf_holdings_is_atomic(monkeypatch, tmp_path):
    import sqlite3
    import pytest
    from src import database, valuation_fetcher

    if database._conn is not None:
        database._conn.close()
        database._conn = None
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "atomic_holdings.db"))
    database.db_init()

    df = pd.DataFrame({"stock_code": ["601088"], "stock_name": ["中国神华"], "weight": [5.0]})
    assert valuation_fetcher.persist_etf_holdings("515180", "2026Q2", df) == 1

    # Duplicate PK in second batch forces IntegrityError during executemany; old cache must survive.
    bad_rows = [
        ("515180", "2026Q3", "000651", "格力电器", 4.0, "2026-12-01T00:00:00+08:00"),
        ("515180", "2026Q3", None, "坏数据", 4.0, "2026-12-01T00:00:00+08:00"),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        database.replace_etf_holdings("515180", bad_rows)

    cached = valuation_fetcher.get_cached_etf_holdings("515180")
    assert len(cached) == 1
    assert cached[0]["stock_code"] == "601088"
