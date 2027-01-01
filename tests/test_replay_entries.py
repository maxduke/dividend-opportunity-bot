import numpy as np
import pandas as pd
import pytest

from scripts.replay_entries import events, replay, study


def test_cash_is_included_and_waiting_contributions_fill_together():
    dates = pd.to_datetime(["2025-01-31", "2025-02-03", "2025-02-04", "2025-02-05"])
    prices = pd.DataFrame({"a": [10, 5, 4, 6]}, index=dates)
    waiting = replay(prices, [(1, [-1] * 4)])
    assert waiting["final"] == waiting["cash"] == 2000
    assert waiting["mdd"] == 0
    both = replay(prices, [(1, [-1, -1, 0, -1])])
    assert both["final"] == 3000 and both["cash"] == 0
    capped = replay(prices, [(1, [-1] * 4)], cap=1)
    assert capped["final"] == 2700 and capped["longest"] == 1
    assert capped["mdd"] == pytest.approx(0.1)


def test_drawdown_signal_fills_next_day_and_no_future_return_padding():
    dates = pd.bdate_range(end="2025-01-03", periods=255)
    x = pd.Series([100.0] * 252 + [90.0, 80.0, 88.0], index=dates)
    rows = study("demo", x, x, "2025")
    result = next(r for r in rows if r["strategy"] == "dd8")
    assert result["final"] == pytest.approx(1100)
    assert result["n63"] == 0 and np.isnan(result["r63"])
    assert result["events"] == 1
    assert events(x, x.le(90))["years"] == 1


def test_recovery_rearms_tier_without_second_twenty_day_filter():
    dates = pd.bdate_range(end="2025-01-06", periods=256)
    x = pd.Series([100.0] * 252 + [95.0, 98.0, 95.0, 95.0], index=dates)
    rows = {r["strategy"]: r for r in study("demo", x, x, "2025")}
    assert rows["once5"]["events"] == 2
    assert rows["dd5"]["events"] == 1


def test_valuation_refresh_preserves_historical_dates(monkeypatch, tmp_path):
    import akshare as ak

    from scripts import replay_entries as replay_module

    monkeypatch.setattr(replay_module, "DATA", tmp_path)
    monkeypatch.setattr(replay_module, "INDICES", ())
    monkeypatch.setattr(replay_module, "FUNDS", {})
    monkeypatch.setattr(ak, "bond_china_yield", lambda **kwargs: pd.DataFrame())
    for code in ("000922", "930955"):
        pd.DataFrame({"日期": ["2026-12-30", "2026-12-31"], "股息率2": [4.5, 4.6]}).to_csv(
            tmp_path / f"{code}.csv", index=False
        )
    monkeypatch.setattr(
        ak,
        "index_value_csindex",
        lambda **kwargs: pd.DataFrame(
            {
                "日期": ["2026-12-31", "2027-01-04"],
                "股息率2": [4.7, 5.1],
            }
        ),
    )
    replay_module.download()
    assert replay_module.read("000922")["股息率2"].tolist() == [4.5, 4.7]
