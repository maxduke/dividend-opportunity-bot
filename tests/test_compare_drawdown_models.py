import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from scripts.analyze_scoring import replay_scores
from scripts.compare_drawdown_models import (
    assign_split_and_purge,
    compute_chronological_splits,
    evaluate_promotion_gates,
    extract_actionable_episodes,
    paired_block_bootstrap_dca,
    replay_candidates,
    run_research_pipeline,
    simulate_equal_budget_dca,
)
from src import opportunity
from src.market import CHINA_CALENDAR


def _xshg_dates(count: int, end: str = "2026-12-04") -> list[date]:
    days = [ts.date() for ts in CHINA_CALENDAR.valid_days(start_date="2018-01-01", end_date=end)]
    assert len(days) >= count
    return days[-count:]


def _synthetic_dataset(n: int = 1200):
    dates = _xshg_dates(n)
    closes = []
    for i in range(n):
        wave = 0.15 * ((i % 90) - 45) / 45.0
        closes.append(round(1.20 + wave + 0.0002 * i, 4))
    prices = pd.DataFrame({
        "日期": dates,
        "收盘": closes,
        "成交额": [100.0 + (i % 7) * 5.0 for i in range(n)],
    })
    valuations = [
        {
            "valuation_date": d.isoformat(),
            "dividend_yield1": 4.8 + (i % 15) * 0.05,
            "dividend_yield2": 4.8 + (i % 15) * 0.05,
            "pe2": 8.5,
            "pb": 0.90,
        }
        for i, d in enumerate(dates)
    ]
    bonds = [
        {"yield_date": d.isoformat(), "cn10y": 2.0, "source": "chinabond"}
        for d in dates[::5]
    ]
    return dates, prices, valuations, bonds


def test_v2_control_parity_with_analyze_scoring_and_future_mutation_invariance():
    dates, prices, valuations, bonds = _synthetic_dataset(1150)
    target = dates[1080]

    v2_orig = replay_scores(prices, valuations, bonds)
    cand_df = replay_candidates(
        prices,
        valuations,
        bonds,
        asset_code="515180",
        benchmark_code="000922",
        availability_lag=0,
    )
    assert len(v2_orig) == len(cand_df)
    for col in ("valuation_score", "ma200_score", "rsi14_score", "crowding_score", "total_score", "level"):
        cand_col = "V2_CONTROL_score" if col == "total_score" else ("V2_CONTROL_level" if col == "level" else col)
        assert (v2_orig[col].values == cand_df[cand_col].values).all()

    # Future input mutation test: mutating prices/valuations/bonds strictly after target
    # must leave every earlier feature, candidate score, level, and forward_exec unavailable? Wait:
    # forward labels change, but ALL scores/features/decisions up to target stay identical.
    mod_prices = prices.copy()
    mod_prices.loc[mod_prices["日期"] > target, "收盘"] = 999.0
    mod_prices.loc[mod_prices["日期"] > target, "成交额"] = 99999.0
    mod_vals = [
        {**v, "dividend_yield2": 99.0, "pb": 0.1} if date.fromisoformat(v["valuation_date"]) > target else v
        for v in valuations
    ]
    mod_bonds = [
        {**b, "cn10y": 10.0} if date.fromisoformat(b["yield_date"]) > target else b
        for b in bonds
    ]

    cand_after = replay_candidates(
        mod_prices,
        mod_vals,
        mod_bonds,
        asset_code="515180",
        benchmark_code="000922",
        availability_lag=1,
    )
    cand_before_lag1 = replay_candidates(
        prices,
        valuations,
        bonds,
        asset_code="515180",
        benchmark_code="000922",
        availability_lag=1,
    )
    b_sub = cand_before_lag1[cand_before_lag1["date"] <= target].reset_index(drop=True)
    a_sub = cand_after[cand_after["date"] <= target].reset_index(drop=True)
    for col in (
        "V2_CONTROL_score",
        "V2_CONTROL_level",
        "DD10_score",
        "DD10_level",
        "DD10_dd_score",
        "current_drawdown_252",
        "drawdown_percentile_252",
        "max_drawdown_3y",
        "drawdown_status",
    ):
        assert b_sub[col].equals(a_sub[col]), f"mismatch on {col}"


def test_runtime_vs_replay_parity_within_1e9(monkeypatch, mock_calendar_preload):
    dates, prices, valuations, bonds = _synthetic_dataset(1050)
    last_d = dates[-1]
    now_ts = datetime.combine(last_d, datetime.min.time()).replace(
        hour=15, minute=5, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    hist_df = pd.DataFrame(
        {"收盘": prices["收盘"].tolist(), "成交额": prices["成交额"].tolist()},
        index=pd.DatetimeIndex(dates),
    )
    hist_df.attrs.update(price_basis="qfq", price_basis_asof=last_d.isoformat(), technical_history_days=1800)

    rule = {
        "id": 1,
        "user_id": 9,
        "asset_code": "515180",
        "asset_name": "中证红利ETF",
        "benchmark_code": "000922",
        "benchmark_name": "中证红利",
        "min_score": 60,
    }
    val_rows_db = [
        {
            "valuation_date": v["valuation_date"],
            "benchmark_name": "中证红利",
            "pe1": v["pe2"],
            "pe2": v["pe2"],
            "pb": v["pb"],
            "dividend_yield1": v["dividend_yield1"],
            "dividend_yield2": v["dividend_yield2"],
            "source": "csindex",
        }
        for v in valuations
    ]

    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_DIAGNOSTICS", True)
    monkeypatch.setattr(opportunity, "ENABLE_DRAWDOWN_SHADOW", True)
    monkeypatch.setattr(opportunity, "_now", lambda: now_ts)
    monkeypatch.setattr(opportunity, "get_cached_valuation", AsyncMock(return_value=val_rows_db[-1]))
    monkeypatch.setattr(opportunity, "get_cached_cn10y", AsyncMock(return_value=bonds[-1]))
    monkeypatch.setattr(
        opportunity,
        "get_valuation_history",
        lambda bm, cutoff, end_d: [
            r for r in val_rows_db if cutoff <= date.fromisoformat(r["valuation_date"]) <= end_d
        ],
    )
    monkeypatch.setattr(
        opportunity,
        "get_bond_history",
        lambda start_date, end_date: [
            b for b in bonds if start_date <= date.fromisoformat(b["yield_date"]) <= end_date
        ],
    )

    snap = asyncio.run(
        opportunity.evaluate_opportunity(
            rule,
            SimpleNamespace(bot_data={}),
            fetch_quote=False,
            hist_df=hist_df,
            long_hist_df=hist_df,
        )
    )
    replay_df = replay_candidates(
        prices,
        valuations,
        bonds,
        asset_code="515180",
        benchmark_code="000922",
        price_basis="qfq",
        availability_lag=0,
    )
    r_last = replay_df.iloc[-1]

    assert abs(snap.total_score - float(r_last["V2_CONTROL_score"])) < 1e-9
    assert abs(snap.drawdown_52w - float(r_last["current_drawdown_252"])) < 1e-9
    assert abs(snap.drawdown_percentile_252 - float(r_last["drawdown_percentile_252"])) < 1e-9
    assert abs(snap.max_drawdown_3y - float(r_last["max_drawdown_3y"])) < 1e-9
    assert abs(snap.shadow_total_score - float(r_last["DD10_score"])) < 1e-9
    assert snap.shadow_level == r_last["DD10_level"]


def test_equal_budget_dca_invariants_cash_fees_reserve_and_unitized_mdd():
    dates = _xshg_dates(120)
    df = pd.DataFrame({
        "date": dates,
        "price": [1.0 + 0.01 * (i % 10) for i in range(120)],
        "scoring_mode": ["PERCENTILE"] * 120,
        "data_quality": ["OK"] * 120,
        "price_basis": ["hfq"] * 120,
        "V2_CONTROL_score": [65.0 if i < 60 else 80.0 for i in range(120)],
        "V2_CONTROL_level": ["MODERATE" if i < 60 else "STRONG" for i in range(120)],
        "V2_CONTROL_risk": [None] * 120,
        "DD10_score": [None if i < 30 else (85.0 if i < 90 else 15.0) for i in range(120)],
        "DD10_level": [None if i < 30 else ("RARE" if i < 90 else "NEUTRAL") for i in range(120)],
        "DD10_risk": [None if i < 90 else "OVERHEATED_HIGH" for i in range(120)],
    })
    # Drop one execution session to verify missing-session cash retention
    df_missing = df.drop(index=22).reset_index(drop=True)

    fixed_s, _ = simulate_equal_budget_dca(df_missing, policy="FIXED", base_budget=1000.0, freq_days=21, fee_bps=10.0, initial_reserve_mult=3.0)
    v2_s, _ = simulate_equal_budget_dca(df_missing, policy="V2_CONTROL", base_budget=1000.0, freq_days=21, fee_bps=10.0, initial_reserve_mult=3.0)
    dd_s, dd_ledger = simulate_equal_budget_dca(df_missing, policy="DD10", base_budget=1000.0, freq_days=21, fee_bps=10.0, initial_reserve_mult=3.0)

    assert fixed_s and v2_s and dd_s
    assert fixed_s["total_contributed"] == v2_s["total_contributed"] == dd_s["total_contributed"]
    assert fixed_s["skipped_missing"] == 1
    assert dd_s["skipped_gate"] >= 1  # unavailable before i=30 and OVERHEATED_HIGH after i=90
    assert (dd_ledger["cash"] >= 0).all()

    # Unitized equity MDD on flat price=1.0 with cash inflows must be 0.0 (flows don't cause drawdown)
    flat_df = df.copy()
    flat_df["price"] = 1.0
    flat_s, flat_ledger = simulate_equal_budget_dca(flat_df, policy="FIXED", base_budget=1000.0, freq_days=21, fee_bps=0.0)
    assert flat_s["flow_adj_mdd_pct"] == pytest.approx(0.0)
    assert flat_ledger["unit_nav"].tolist() == pytest.approx([1.0] * len(flat_ledger))


def test_split_purge_episodes_bootstrap_and_gate_outcomes(tmp_path):
    dates, prices, valuations, bonds = _synthetic_dataset(1250)
    df = replay_candidates(prices, valuations, bonds, asset_code="515180", benchmark_code="000922", availability_lag=1)
    splits = compute_chronological_splits(df["date"].tolist(), embargo_sessions=63)
    purged = assign_split_and_purge(df, splits, embargo_sessions=63)

    dev_end = date.fromisoformat(splits["dev"]["end"])
    last_dev = purged[purged["split"] == "dev"].iloc[-1]
    assert pd.isna(last_dev["forward_exec_63d"])
    assert bool(last_dev["purged_selection_63d"]) is True

    # Episodes separated by >= 20 sessions
    ep_df = pd.DataFrame({
        "asset": ["515180"] * 50,
        "date": dates[:50],
        "exec_date_next": dates[1:51],
        "split": ["test"] * 50,
        "scoring_mode": ["PERCENTILE"] * 50,
        "data_quality": ["OK"] * 50,
        "exec_missing": [False] * 50,
        "DD10_score": [70.0] * 50,
        "DD10_level": ["MODERATE"] * 50,
        "DD10_risk": [None] * 50,
        "forward_exec_63d": [0.05] * 50,
        "forward_exec_mdd_63d": [0.02] * 50,
    })
    eps = extract_actionable_episodes(ep_df, model_col_prefix="DD10", min_separation_sessions=20)
    assert len(eps) == 1

    # Paired bootstrap deterministic with fixed seed
    oos_map = {"A1": purged.tail(250), "A2": purged.tail(250), "A3": purged.tail(250)}
    b1 = paired_block_bootstrap_dca(oos_map, candidate="DD10", block_size=63, reps=120, seed=42)
    b2 = paired_block_bootstrap_dca(oos_map, candidate="DD10", block_size=63, reps=120, seed=42)
    assert b1 == b2
    assert b1["status"] == "OK"

    # Gate outcomes: GO, NO_GO, INCONCLUSIVE
    ep_many = pd.concat([eps] * 25, ignore_index=True)
    ep_many["asset"] = ["A1", "A2", "A3"] * 8 + ["A1"]
    dca_v2 = {a: {"total_contributed": 10000.0, "final_wealth": 10500.0, "flow_adj_mdd_pct": 10.0} for a in ("A1", "A2", "A3")}
    dca_go = {a: {"total_contributed": 10000.0, "final_wealth": 10700.0, "flow_adj_mdd_pct": 9.5} for a in ("A1", "A2", "A3")}
    dca_fx = {a: {"total_contributed": 10000.0, "final_wealth": 10400.0, "flow_adj_mdd_pct": 11.0} for a in ("A1", "A2", "A3")}
    go_res = evaluate_promotion_gates(
        candidate="DD10",
        oos_paired_dfs=oos_map,
        oos_dca_v2=dca_v2,
        oos_dca_cand=dca_go,
        oos_dca_fixed=dca_fx,
        oos_episodes_v2=ep_many,
        oos_episodes_cand=ep_many,
        bootstrap_result={"status": "OK", "ci_low_pp": 0.4},
        sensitivity_wealth_diffs_pp={"weekly_5d": 1.0},
    )
    assert go_res["decision"] == "GO"

    nogo_res = evaluate_promotion_gates(
        candidate="DD10",
        oos_paired_dfs=oos_map,
        oos_dca_v2=dca_v2,
        oos_dca_cand=dca_v2,
        oos_dca_fixed=dca_fx,
        oos_episodes_v2=ep_many,
        oos_episodes_cand=ep_many,
        bootstrap_result={"status": "OK", "ci_low_pp": -0.5},
        sensitivity_wealth_diffs_pp={"weekly_5d": 0.0},
    )
    assert nogo_res["decision"] == "NO_GO"

    inc_res = evaluate_promotion_gates(
        candidate="DD10",
        oos_paired_dfs={"A1": purged.tail(50)},
        oos_dca_v2={},
        oos_dca_cand={},
        oos_dca_fixed={},
        oos_episodes_v2=pd.DataFrame(),
        oos_episodes_cand=pd.DataFrame(),
        bootstrap_result={"status": "INCONCLUSIVE"},
        sensitivity_wealth_diffs_pp={},
    )
    assert inc_res["decision"] == "INCONCLUSIVE"

    # Pipeline creates all 9 artifacts cleanly
    out_dir = tmp_path / "res"
    run_research_pipeline(
        universe=[("515180", "000922")],
        prices_by_asset={"515180": prices},
        valuations_by_benchmark={"000922": valuations[:10]},
        bonds=bonds,
        output_dir=out_dir,
        bootstrap_reps=50,
    )
    expected_files = {
        "manifest.json",
        "data_audit.csv",
        "daily_scores.csv",
        "split_manifest.json",
        "episodes.csv",
        "dca_ledger.csv",
        "metrics.csv",
        "gate_results.json",
        "report.md",
    }
    assert expected_files <= {p.name for p in out_dir.iterdir()}
