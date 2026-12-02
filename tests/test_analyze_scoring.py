import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from scripts.analyze_scoring import (
    _fetch_adjusted_history,
    build_parser,
    fetch_adjusted_history,
    print_report,
    replay_scores,
)


def test_adjusted_history_installs_proxy_patch_before_provider_call(monkeypatch):
    from src import data_fetcher, provider_bootstrap

    calls = []

    def install_patch():
        calls.append("patch")

    async def get_history_data(asset, days, *, price_adjust):
        calls.append((asset, days, price_adjust))
        frame = pd.DataFrame({"日期": ["2026-08-24"], "收盘": [100.0]})
        frame.attrs["price_basis"] = price_adjust
        return frame

    monkeypatch.setattr(provider_bootstrap, "install_data_provider_patch", install_patch)
    monkeypatch.setattr(data_fetcher, "get_history_data", get_history_data)

    result = asyncio.run(_fetch_adjusted_history("515180", 300))

    assert calls == ["patch", ("515180", 300, "hfq")]
    assert result.attrs["price_basis"] == "hfq"


def test_replay_warmup_makes_long_term_indicators_available_on_first_requested_date():
    dates = pd.bdate_range("2024-01-02", periods=320)
    start = dates[252].date()
    prices = pd.DataFrame({"日期": dates, "收盘": [100 + i * 0.1 for i in range(len(dates))]})
    valuations = [{"valuation_date": dates[0].date(), "dividend_yield2": 4.0}]
    bonds = [{"yield_date": dates[0].date(), "cn10y": 2.0}]

    result = replay_scores(
        prices,
        valuations,
        bonds,
        start=start,
        minimum_observations=999,
        minimum_span_years=99,
    )

    first = result.iloc[0]
    assert first["date"] == start
    assert pd.notna(first["ma200_deviation"])
    assert pd.notna(first["drawdown_52w"])


def test_replay_fetch_window_includes_full_warmup(monkeypatch):
    from scripts import analyze_scoring

    requested_start = date(2026, 8, 24)
    captured = {}

    async def fetch(asset, days, price_adjust):
        captured.update(asset=asset, days=days, price_adjust=price_adjust)
        frame = pd.DataFrame({"日期": [requested_start], "收盘": [100.0]})
        frame.attrs["price_basis"] = price_adjust
        return frame

    monkeypatch.setattr(analyze_scoring, "_fetch_adjusted_history", fetch)
    fetch_adjusted_history("515180", requested_start, None, None, "hfq")

    elapsed = (analyze_scoring.datetime.now(analyze_scoring.SHANGHAI_TZ).date() - requested_start).days
    assert captured == {
        "asset": "515180",
        "days": max(analyze_scoring.TECHNICAL_HISTORY_DAYS, elapsed + analyze_scoring.TECHNICAL_HISTORY_DAYS + 1),
        "price_adjust": "hfq",
    }


def test_replay_price_adjustment_cli_defaults_to_hfq_and_allows_qfq_diagnostic(capsys):
    parser = build_parser()
    assert parser.parse_args(["--asset", "515180", "--benchmark", "000922"]).price_adjust == "hfq"
    assert parser.parse_args(
        ["--asset", "515180", "--benchmark", "000922", "--price-adjust", "qfq"]
    ).price_adjust == "qfq"

    result = pd.DataFrame(
        {
            "date": [date(2026, 8, 24)],
            "score": [50.0],
            "valuation_score": [0.0],
            "long_term_score": [0.0],
            "tactical_score": [0.0],
            "level": ["WATCH"],
            "scoring_mode": ["ABSOLUTE_FALLBACK"],
            **{f"forward_{horizon}d": [float("nan")] for horizon in (21, 63, 126, 252)},
            **{column: [0.0] for column in (
                "dividend_yield_score",
                "spread_score",
                "pb_score",
                "ma200_score",
                "rsi14_score",
                "crowding_subscore",
            )},
        }
    )
    print_report(result, "qfq")
    output = capsys.readouterr().out
    assert "Replay technical price basis: QFQ" in output
    assert "WARNING: qfq historical prices are restated after corporate actions" in output
    assert "PERCENTILE" in output
    assert "MIXED" in output
    assert "ABSOLUTE_FALLBACK" in output
    assert "NONE" in output


def test_replay_does_not_use_future_values_for_an_earlier_score():
    dates = pd.bdate_range("2024-01-02", periods=320)
    target = dates[270].date()
    prices = pd.DataFrame({"日期": dates, "收盘": [100 + i * 0.1 for i in range(len(dates))]})
    prices.attrs["price_basis"] = "hfq"
    valuations = [
        {"valuation_date": dates[0].date(), "dividend_yield2": 4.0},
        {"valuation_date": target, "dividend_yield2": 5.0},
        {"valuation_date": (dates[271] + timedelta(days=1)).date(), "dividend_yield2": 99.0},
    ]
    bonds = [
        {"yield_date": dates[0].date(), "cn10y": 2.0, "source": "chinabond"},
        {"yield_date": target, "cn10y": 2.0, "source": "chinabond"},
        {"yield_date": (dates[271] + timedelta(days=1)).date(), "cn10y": -50.0, "source": "future"},
    ]

    changed_prices = prices.copy()
    changed_prices.loc[changed_prices["日期"] > pd.Timestamp(target), "收盘"] = 900.0
    changed_valuations = valuations[:-1] + [
        {"valuation_date": (dates[271] + timedelta(days=1)).date(), "dividend_yield2": -99.0}
    ]
    changed_bonds = bonds[:-1] + [
        {"yield_date": (dates[271] + timedelta(days=1)).date(), "cn10y": 50.0, "source": "future"}
    ]

    kwargs = {"minimum_observations": 999, "minimum_span_years": 99}
    before = replay_scores(prices, valuations, bonds, **kwargs)
    after = replay_scores(changed_prices, changed_valuations, changed_bonds, **kwargs)
    before_row = before.loc[before["date"] == target].iloc[0]
    after_row = after.loc[after["date"] == target].iloc[0]

    for column in (
        "dividend_yield_score",
        "spread_score",
        "pb_score",
        "ma200_score",
        "rsi14_score",
        "crowding_subscore",
        "total_score",
        "level",
        "valuation_date",
        "cn10y_date",
    ):
        assert before_row[column] == after_row[column]

    # The later close is used only for evaluation, after the target score exists.
    assert before_row["forward_21d"] != after_row["forward_21d"]

    print_report(before)


def test_v2_replay_no_lookahead_and_smart_dca(capsys):
    from scripts.analyze_scoring import simulate_smart_dca

    dates = pd.bdate_range("2024-01-02", periods=320)
    target = dates[270].date()
    # Price dips around day 270 then rebounds so Smart DCA lowers average cost
    closes = [100.0] * 240 + [80.0] * 40 + [110.0] * 40
    amounts = [100.0] * 320
    prices = pd.DataFrame({"日期": dates, "收盘": closes, "成交额": amounts})
    market_prices = pd.DataFrame({"日期": dates, "收盘": [4000.0] * 320})
    valuations = [
        {"valuation_date": dates[0].date(), "dividend_yield2": 4.8, "pe2": 9.0, "pb": 0.90},
        {"valuation_date": target, "dividend_yield2": 5.2, "pe2": 8.5, "pb": 0.85},
    ]
    bonds = [{"yield_date": dates[0].date(), "cn10y": 1.8, "source": "chinabond"}]

    changed_prices = prices.copy()
    changed_prices.loc[changed_prices["日期"] > pd.Timestamp(target), "成交额"] = 99999.0
    changed_market = market_prices.copy()
    changed_market.loc[changed_market["日期"] > pd.Timestamp(target), "收盘"] = 99999.0

    kwargs = {"minimum_observations": 999, "minimum_span_years": 99}
    before = replay_scores(prices, valuations, bonds, market_prices=market_prices, **kwargs)
    after = replay_scores(changed_prices, valuations, bonds, market_prices=changed_market, **kwargs)

    b_row = before.loc[before["date"] == target].iloc[0]
    a_row = after.loc[after["date"] == target].iloc[0]
    for col in ("crowding_ratio", "relative_strength_60d", "pb_score", "total_score", "level"):
        assert b_row[col] == a_row[col]
    assert b_row["long_term_score"] == b_row["ma200_score"]
    assert b_row["tactical_score"] == b_row["rsi14_score"]
    assert b_row["crowding_score"] == b_row["crowding_subscore"]

    dca = simulate_smart_dca(before, freq_days=21)
    assert dca is not None
    assert dca["contributions"] > 5
    assert dca["smart_avg_cost"] < dca["fixed_avg_cost"]
    assert dca["excess_return_pct"] > 0

    print_report(before)
    output = capsys.readouterr().out
    assert "6-factor orthogonal model" in output
    assert "pb_score:" in output
    assert "crowding_subscore:" in output
    assert "Smart DCA vs Fixed DCA" in output


def test_danjuan_research_history_has_no_future_dy_backprojection_and_merges_local_dy(monkeypatch):
    import scripts.analyze_scoring as analyze_scoring

    ts_1 = int(pd.Timestamp("2025-01-03 00:00:00+08:00").timestamp() * 1000)
    ts_2 = int(pd.Timestamp("2025-01-10 00:00:00+08:00").timestamp() * 1000)
    ts_detail = int(pd.Timestamp("2025-01-17 00:00:00+08:00").timestamp() * 1000)

    pe_hist = {"data": {"index_eva_pe_growths": [{"ts": ts_1, "pe": 8.0}, {"ts": ts_2, "pe": 8.5}]}}
    pb_hist = {"data": {"index_eva_pb_growths": [{"ts": ts_1, "pb": 0.80}, {"ts": ts_2, "pb": 0.85}]}}
    detail_a = {"data": {"name": "中证红利", "pe": 10.0, "pb": 0.95, "yeild": 0.045, "ts": ts_detail}}
    detail_b = {"data": {"name": "中证红利", "pe": 15.0, "pb": 1.20, "yeild": 0.080, "ts": ts_detail}}

    rows_a = analyze_scoring.build_danjuan_research_history("SH000922", detail_a, pe_hist, pb_hist)
    rows_b = analyze_scoring.build_danjuan_research_history("SH000922", detail_b, pe_hist, pb_hist)

    assert len(rows_a) == 3
    # Earlier rows must not receive DY back-projected from detail_a vs detail_b.
    for idx in (0, 1):
        assert rows_a[idx]["dividend_yield1"] is None
        assert rows_a[idx]["dividend_yield2"] is None
        assert rows_a[idx] == rows_b[idx]
    assert rows_a[2]["valuation_date"] == date(2025, 1, 17)
    assert rows_a[2]["dividend_yield2"] == 4.5
    assert rows_b[2]["dividend_yield2"] == 8.0

    # fetch_danjuan_research_history delegates without future leakage.
    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        if "detail" in url:
            return FakeResp(detail_a)
        if "pe_history" in url:
            return FakeResp(pe_hist)
        return FakeResp(pb_hist)

    monkeypatch.setattr(analyze_scoring.requests, "get", fake_get)
    fetched = analyze_scoring.fetch_danjuan_research_history("SH000922")
    assert fetched == rows_a

    # Point-in-time local DY merges strictly by matching date, never leaking backward.
    local_rows = [
        {"valuation_date": date(2025, 1, 10), "dividend_yield1": 5.1, "dividend_yield2": 5.2},
        {"valuation_date": date(2025, 1, 20), "dividend_yield1": 4.9, "dividend_yield2": 5.0},
    ]
    merged = analyze_scoring.merge_point_in_time_valuations(rows_a, local_rows)
    by_date = {row["valuation_date"]: row for row in merged}
    assert by_date[date(2025, 1, 3)]["dividend_yield2"] is None
    assert by_date[date(2025, 1, 10)]["dividend_yield2"] == 5.2
    assert by_date[date(2025, 1, 10)]["pe2"] == 8.5
    assert by_date[date(2025, 1, 20)]["dividend_yield2"] == 5.0


def test_mature_percentile_replay_signal_invariance_to_future_inputs():
    dates = pd.bdate_range("2022-01-03", periods=900)
    target = dates[750].date()

    prices = pd.DataFrame(
        {
            "日期": dates,
            "收盘": [100.0 + (i % 30) * 0.5 for i in range(len(dates))],
            "成交额": [100.0 + (i % 10) * 5.0 for i in range(len(dates))],
        }
    )
    market_prices = pd.DataFrame(
        {"日期": dates, "收盘": [3500.0 + (i % 25) * 10.0 for i in range(len(dates))]}
    )
    valuations = [
        {
            "valuation_date": d.date(),
            "dividend_yield2": 4.0 + (i % 20) * 0.1,
            "pe2": 7.5 + (i % 15) * 0.2,
            "pb": 0.75 + (i % 12) * 0.03,
        }
        for i, d in enumerate(dates)
    ]
    bonds = [
        {"yield_date": d.date(), "cn10y": 2.0 + (i % 10) * 0.05, "source": "chinabond"}
        for i, d in enumerate(dates)
    ]

    changed_prices = prices.copy()
    changed_prices.loc[changed_prices["日期"] > pd.Timestamp(target), "收盘"] = 999.0
    changed_prices.loc[changed_prices["日期"] > pd.Timestamp(target), "成交额"] = 99999.0
    changed_market = market_prices.copy()
    changed_market.loc[changed_market["日期"] > pd.Timestamp(target), "收盘"] = 9999.0
    changed_valuations = [
        {
            "valuation_date": row["valuation_date"],
            "dividend_yield2": 99.0 if row["valuation_date"] > target else row["dividend_yield2"],
            "pe2": 99.0 if row["valuation_date"] > target else row["pe2"],
            "pb": 9.9 if row["valuation_date"] > target else row["pb"],
        }
        for row in valuations
    ]
    changed_bonds = [
        {
            "yield_date": row["yield_date"],
            "cn10y": 15.0 if row["yield_date"] > target else row["cn10y"],
            "source": row["source"],
        }
        for row in bonds
    ]

    before = replay_scores(prices, valuations, bonds, market_prices=market_prices)
    after = replay_scores(changed_prices, changed_valuations, changed_bonds, market_prices=changed_market)

    assert "PERCENTILE" in before["scoring_mode"].values
    before_upto = before[before["date"] <= target].reset_index(drop=True)
    after_upto = after[after["date"] <= target].reset_index(drop=True)
    signal_cols = [
        "date",
        "scoring_mode",
        "dividend_yield_percentile",
        "spread_percentile",
        "pb_percentile",
        "dividend_yield_score",
        "spread_score",
        "pb_score",
        "ma200_score",
        "rsi14_score",
        "crowding_subscore",
        "total_score",
        "level",
    ]
    pd.testing.assert_frame_equal(before_upto[signal_cols], after_upto[signal_cols])


def test_smart_dca_executes_at_next_session_price_after_signal():
    from scripts.analyze_scoring import simulate_smart_dca

    # Day 0 has signal RARE (3x) -> executes on Day 1 at price 50.0.
    # Day 1 has signal NEUTRAL (0.5x) -> changing Day 1's level must NOT affect Day 0's fill!
    # Day 2 has signal STRONG (2x) -> on final row, no next trading day exists so it is not executed.
    base = pd.DataFrame(
        {
            "price": [100.0, 50.0, 100.0],
            "level": ["RARE", "NEUTRAL", "STRONG"],
        }
    )
    changed_next_day_level = pd.DataFrame(
        {
            "price": [100.0, 50.0, 100.0],
            "level": ["RARE", "RARE", "NEUTRAL"],
        }
    )

    dca1 = simulate_smart_dca(base, freq_days=2)
    dca2 = simulate_smart_dca(changed_next_day_level, freq_days=2)
    assert dca1 is not None
    assert dca1 == dca2
    # Only 1 fill occurred (signal on idx 0 filled at idx 1 price=50.0 -> 3.0 invested, 0.06 shares).
    assert dca1["contributions"] == 1
    assert dca1["fixed_invested"] == 1.0
    assert dca1["fixed_avg_cost"] == 50.0
    assert dca1["smart_invested"] == 3.0
    assert dca1["smart_avg_cost"] == 50.0
    assert dca1["smart_value"] == 3.0 * (100.0 / 50.0)

    # Non-positive prices are filtered with clean index reset before signal/fill alignment.
    with_bad = pd.DataFrame({"price": [-1.0, 100.0, 50.0, 100.0], "level": ["RARE", "RARE", "NEUTRAL", "STRONG"]})
    assert simulate_smart_dca(with_bad, freq_days=2) == dca1


def test_replay_pe_pb_only_row_does_not_shadow_valid_local_dividend_yield():
    from scripts.analyze_scoring import merge_point_in_time_valuations

    # 2025-12-01 is Monday; build 260 business days ending 2025-12-08 (5 XSHG trading days after 12-01).
    dates = pd.bdate_range(end="2025-12-08", periods=260)
    d_dec01 = date(2025, 12, 1)
    d_dec02 = date(2025, 12, 2)
    d_dec08 = date(2025, 12, 8)

    # Low price so technicals alone would score high; DY is needed for valuation_score >= 18.
    prices = pd.DataFrame({"日期": dates, "收盘": [100.0] * 240 + [80.0] * 20})
    local_rows = [
        {"valuation_date": d_dec01, "dividend_yield1": 5.2, "dividend_yield2": 5.2, "pe2": 9.5, "pb": 0.90},
    ]
    danjuan_rows = [
        {"valuation_date": d_dec02, "dividend_yield1": None, "dividend_yield2": None, "pe2": 9.0, "pb": 0.88},
    ]
    merged = merge_point_in_time_valuations(danjuan_rows, local_rows)
    bonds = [{"yield_date": d_dec01, "cn10y": 1.8, "source": "chinabond"}]

    result = replay_scores(
        prices,
        merged,
        bonds,
        stale_max_trading_days=3,
        minimum_observations=999,
        minimum_span_years=99,
    )

    row_dec02 = result.loc[result["date"] == d_dec02].iloc[0]
    assert row_dec02["dividend_yield_used"] == 5.2
    assert row_dec02["valuation_date"] == d_dec01
    assert row_dec02["stale_valuation"] == False  # noqa: E712
    assert row_dec02["scoring_mode"] == "ABSOLUTE_FALLBACK"
    assert row_dec02["pe2"] == 9.0
    assert row_dec02["pb"] == 0.88

    # After > 3 trading days from 12-01 (12-08 = 5 XSHG sessions later), DY becomes stale and caps level at WATCH.
    row_dec08 = result.loc[result["date"] == d_dec08].iloc[0]
    assert row_dec08["dividend_yield_used"] == 5.2
    assert row_dec08["valuation_date"] == d_dec01
    assert row_dec08["stale_valuation"] == True  # noqa: E712
    assert row_dec08["level"] == "WATCH"


def test_replay_expires_stale_pb_independently_of_fresh_dividend_yield():
    dates = pd.bdate_range(end="2026-09-30", periods=260)
    d_target = date(2026, 9, 30)
    # Price dips below MA200 so technicals contribute strongly, while DY/spread alone give 16 + 0 = 16 (< 18).
    # An ancient 2021-01-04 PB=0.70 would falsely add 10 pts (lifting valuation_score from 16 to 26 -> MODERATE).
    closes = [100.0] * 240 + [85.0] * 20
    prices = pd.DataFrame({"日期": dates, "收盘": closes})
    valuations_stale_pb = [
        {"valuation_date": date(2021, 1, 4), "dividend_yield2": None, "pb": 0.70},
        {"valuation_date": d_target, "dividend_yield2": 4.6, "pb": None},
    ]
    valuations_fresh_pb = [
        {"valuation_date": date(2021, 1, 4), "dividend_yield2": None, "pb": 0.70},
        {"valuation_date": d_target, "dividend_yield2": 4.6, "pb": 0.70},
    ]
    bonds = [{"yield_date": d_target, "cn10y": 3.5, "source": "chinabond"}]

    kwargs = dict(stale_max_trading_days=3, minimum_observations=999, minimum_span_years=99)
    res_stale = replay_scores(prices, valuations_stale_pb, bonds, **kwargs)
    res_fresh = replay_scores(prices, valuations_fresh_pb, bonds, **kwargs)

    row_stale = res_stale.loc[res_stale["date"] == d_target].iloc[0]
    row_fresh = res_fresh.loc[res_fresh["date"] == d_target].iloc[0]

    # Fresh DY is NOT stale, while 2021-01-04 PB IS stale -> treated as missing (pb_score == 0.0).
    assert row_stale["stale_valuation"] == False  # noqa: E712
    assert pd.isna(row_stale["pb"])
    assert row_stale["pb_score"] == 0.0
    assert row_stale["valuation_score"] == 16.0
    assert row_stale["level"] == "WATCH"

    # Fresh PB on 2026-09-30 still scores full 10 pts and enables MODERATE/STRONG.
    assert row_fresh["pb"] == 0.70
    assert row_fresh["pb_score"] == 10.0
    assert row_fresh["valuation_score"] == 26.0
    assert row_fresh["total_score"] == row_stale["total_score"] + 10.0
    assert row_fresh["level"] in {"MODERATE", "STRONG"}


def test_replay_pre_window_holiday_gap_uses_xshg_calendar():
    # 2024-09-30 is the last trading day before National Day holiday; 2024-10-08 is the first session after.
    # Starting prices on 2024-10-08 must match keeping 2024-09-30 in prices: only 1 trading session elapsed.
    post_holiday_dates = [date(2024, 10, 8), date(2024, 10, 9), date(2024, 10, 10)]
    prices_after_holiday = pd.DataFrame({"日期": post_holiday_dates, "收盘": [100.0, 100.0, 100.0]})
    prices_with_pre_holiday = pd.DataFrame(
        {"日期": [date(2024, 9, 30)] + post_holiday_dates, "收盘": [100.0, 100.0, 100.0, 100.0]}
    )
    valuations = [{"valuation_date": date(2024, 9, 30), "dividend_yield2": 5.2, "pe2": 8.0, "pb": 0.75}]
    bonds = [{"yield_date": date(2024, 9, 30), "cn10y": 2.1, "source": "chinabond"}]
    kwargs = dict(stale_max_trading_days=3, minimum_observations=999, minimum_span_years=99)

    res_after = replay_scores(prices_after_holiday, valuations, bonds, **kwargs)
    res_with = replay_scores(prices_with_pre_holiday, valuations, bonds, **kwargs)

    row_after = res_after.loc[res_after["date"] == date(2024, 10, 8)].iloc[0]
    row_with = res_with.loc[res_with["date"] == date(2024, 10, 8)].iloc[0]

    assert row_after["stale_valuation"] == False  # noqa: E712
    assert row_after["pb"] == 0.75
    assert row_after["pb_score"] == 10.0
    assert row_after["valuation_score"] == row_with["valuation_score"]
    assert row_after["level"] == row_with["level"]


def test_replay_missing_interior_bars_still_expires_pb_and_dy_by_xshg_calendar():
    # 2024-10-08 -> 2024-10-15 spans 5 XSHG trading days (> 3 max), even if 4 interior bars are dropped.
    warmup = pd.bdate_range(end="2024-09-30", periods=255)
    full_tail = [
        date(2024, 10, 8),
        date(2024, 10, 9),
        date(2024, 10, 10),
        date(2024, 10, 11),
        date(2024, 10, 14),
        date(2024, 10, 15),
    ]
    sparse_tail = [date(2024, 10, 8), date(2024, 10, 15)]

    full_dates = [d.date() for d in warmup] + full_tail
    sparse_dates = [d.date() for d in warmup] + sparse_tail
    prices_full = pd.DataFrame({"日期": full_dates, "收盘": [100.0] * 240 + [85.0] * (len(full_dates) - 240)})
    prices_sparse = pd.DataFrame({"日期": sparse_dates, "收盘": [100.0] * 240 + [85.0] * (len(sparse_dates) - 240)})

    # PB from 2024-10-08 is stale on 2024-10-15 (5 sessions), while DY on 2024-10-15 is fresh.
    valuations = [
        {"valuation_date": date(2024, 10, 8), "dividend_yield2": 4.6, "pb": 0.70},
        {"valuation_date": date(2024, 10, 15), "dividend_yield2": 4.6, "pb": None},
    ]
    bonds = [{"yield_date": date(2024, 10, 15), "cn10y": 3.5, "source": "chinabond"}]
    kwargs = dict(stale_max_trading_days=3, minimum_observations=999, minimum_span_years=99)

    res_full = replay_scores(prices_full, valuations, bonds, **kwargs)
    res_sparse = replay_scores(prices_sparse, valuations, bonds, **kwargs)

    row_full = res_full.loc[res_full["date"] == date(2024, 10, 15)].iloc[0]
    row_sparse = res_sparse.loc[res_sparse["date"] == date(2024, 10, 15)].iloc[0]

    for row in (row_full, row_sparse):
        assert row["stale_valuation"] == False  # noqa: E712
        assert pd.isna(row["pb"])
        assert row["pb_score"] == 0.0
        assert row["valuation_score"] == 16.0
        assert row["level"] == "WATCH"

    # Also verify DY staleness when 4 interior bars are missing (2024-10-08 DY on 2024-10-15).
    res_sparse_dy = replay_scores(
        prices_sparse,
        [{"valuation_date": date(2024, 10, 8), "dividend_yield2": 5.2, "pb": 0.70}],
        [{"yield_date": date(2024, 10, 8), "cn10y": 1.8, "source": "chinabond"}],
        **kwargs,
    )
    row_sparse_dy = res_sparse_dy.loc[res_sparse_dy["date"] == date(2024, 10, 15)].iloc[0]
    assert row_sparse_dy["stale_valuation"] == True  # noqa: E712
    assert row_sparse_dy["pb_score"] == 0.0
    assert row_sparse_dy["level"] == "WATCH"


def test_replay_uncovered_calendar_interval_conservatively_marks_stale(monkeypatch):
    from src import market

    # Ensure provider trade-day cache is empty so dates beyond LOCAL_CALENDAR_COVERAGE_END are uncovered.
    monkeypatch.setitem(market._trade_day_cache, "days", None)
    monkeypatch.setitem(market._trade_day_cache, "first", None)
    monkeypatch.setitem(market._trade_day_cache, "last", None)

    d1 = date(2027, 5, 10)  # Monday, beyond local XSHG coverage
    d2 = date(2027, 5, 11)  # Tuesday
    prices = pd.DataFrame({"日期": [d1, d2], "收盘": [100.0, 100.0]})
    valuations = [{"valuation_date": d1, "dividend_yield2": 5.2, "pb": 0.75}]
    bonds = [{"yield_date": d1, "cn10y": 1.8, "source": "chinabond"}]

    result = replay_scores(
        prices,
        valuations,
        bonds,
        stale_max_trading_days=3,
        minimum_observations=999,
        minimum_span_years=99,
    )
    row_d1 = result.loc[result["date"] == d1].iloc[0]
    row_d2 = result.loc[result["date"] == d2].iloc[0]

    # Same-day observation has 0 sessions elapsed -> valid even outside calendar coverage.
    assert row_d1["stale_valuation"] == False  # noqa: E712
    assert row_d1["pb_score"] == 10.0

    # Uncovered multi-day weekday interval -> unknown freshness -> conservatively marked stale.
    assert row_d2["stale_valuation"] == True  # noqa: E712
    assert pd.isna(row_d2["pb"])
    assert row_d2["pb_score"] == 0.0


@pytest.mark.parametrize(
    ("valuation_date", "replay_date", "provider_calls", "calendar_unavailable"),
    [
        (date(2026, 11, 30), date(2026, 12, 1), 0, False),
        (date(2027, 5, 10), date(2027, 5, 11), 1, False),
        (date(2027, 5, 10), date(2027, 5, 11), 1, True),
    ],
    ids=["local-calendar", "provider-calendar", "unavailable-calendar"],
)
def test_cli_loads_calendar_only_when_needed_and_reports_missing_coverage(
    monkeypatch, tmp_path, capsys, valuation_date, replay_date, provider_calls, calendar_unavailable,
):
    from scripts import analyze_scoring
    from src import market

    monkeypatch.setattr(market, "_trade_day_refresh_task", None)
    for key in ("days", "first", "last", "failed_at", "loaded_on"):
        monkeypatch.setitem(market._trade_day_cache, key, None)
    monkeypatch.setitem(market._trade_day_cache, "retry_after", market.CALENDAR_FAILURE_RETRY)

    provider = AsyncMock(return_value=None if calendar_unavailable else {valuation_date, replay_date})
    monkeypatch.setattr(market, "run_provider_call", provider)
    prices = pd.DataFrame({"日期": [valuation_date, replay_date], "收盘": [100.0, 100.0]})
    valuations = [{"valuation_date": valuation_date, "dividend_yield2": 5.2, "pb": 0.75}]
    bonds = [{"yield_date": valuation_date, "cn10y": 2.1}]
    monkeypatch.setattr(analyze_scoring, "_fetch_adjusted_history", AsyncMock(return_value=prices))
    monkeypatch.setattr(analyze_scoring, "load_local_history", lambda *args: (valuations, bonds))

    csv_path = tmp_path / "replay.csv"
    assert analyze_scoring.main([
        "--asset", "515180", "--benchmark", "000922",
        "--start", replay_date.isoformat(), "--csv", str(csv_path),
    ]) == 0

    row = pd.read_csv(csv_path).iloc[0]
    assert provider.await_count == provider_calls
    assert row["stale_valuation"] == calendar_unavailable
    assert row["calendar_unavailable"] == calendar_unavailable
    assert row["pb_score"] == (0.0 if calendar_unavailable else 10.0)
    assert ("XSHG calendar coverage is unavailable" in capsys.readouterr().out) == calendar_unavailable
