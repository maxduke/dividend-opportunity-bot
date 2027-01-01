import numpy as np
import pandas as pd
import pytest

from scripts.replay_v3 import compare, implied_yield, scores, valuation
from src.metrics import calculate_percentile


def test_ex_dividend_points_are_trailing_and_date_aligned():
    dates = pd.date_range("2024-01-01", periods=732)
    p = pd.Series(100.0, index=dates)
    total = p.copy()
    p.iloc[365:] = 95
    dy = implied_yield(p, total)
    assert dy.iloc[:365].isna().all()
    assert dy.iloc[365] == pytest.approx(500 / 95)
    assert dy.iloc[730] == 0
    with pytest.raises(ValueError):
        implied_yield(p, total.shift(freq="D"))


def test_absolute_scores_spread_without_ratio_and_missing_pb_bounds():
    frame = pd.DataFrame(dict(dy=[4.73, 4.73, 6], rate=[1.5641, 1.5641, 2], pb=[0.93, np.nan, 0.7]))
    val = valuation(frame)
    assert val.V2.tolist() == [39, 31, 45]
    assert val.V3.tolist() == pytest.approx([24 + 13 * 2 / 3 + 4, 24 + 13 * 2 / 3, 45])
    stress = valuation(frame, full_missing_pb=True)
    assert (stress - val).V2.tolist() == [0, 10, 0]
    assert (stress - val).V3.tolist() == [0, 5, 0]
    parts = pd.DataFrame(dict(ma=25, rsi=20, crowd=10, dd=[0, 0.08, 0.42]))
    assert scores(parts, val).iloc[-1].tolist() == [100, 100]
    assert scores(parts, val).V3.iloc[1] == pytest.approx(val.V3.iloc[1] + 43)


def test_rank_is_causal_with_ties_and_no_future_pb():
    idx = pd.bdate_range("2019-01-01", periods=1500)
    frame = pd.DataFrame(dict(dy=np.arange(len(idx)) % 5 + 3, rate=2, pb=np.nan), index=idx)
    val = valuation(frame, percentile=True)
    assert val.iloc[:500].isna().all().all()
    day = idx[-2]
    window = frame.dy.loc[day - pd.DateOffset(years=5):day]
    assert val.V2.loc[day] == pytest.approx(35 * calculate_percentile(window.iloc[-1], window))
    frame.loc[idx[-1]] = [100, 1, 0.7]
    pd.testing.assert_frame_equal(val.iloc[:-1], valuation(frame, percentile=True).iloc[:-1])


def test_comparison_next_session_no_unobserved_returns():
    idx = pd.to_datetime(["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"])
    parts = pd.DataFrame(dict(ma=[0, 25, 0, 0], rsi=0, crowd=0, dd=0), index=idx)
    val = pd.DataFrame(dict(V2=40, V3=40), index=idx)
    price = pd.Series([1.0, 1.0, 0.5, 0.6], index=idx)
    rows = compare("demo", price, parts, {"example": val}, "2026-12-29")
    v2, v3 = [r for r in rows if r["cut"] == 65]
    assert v2["events"] == 1 and v2["n63"] == 0 and np.isnan(v2["adverse63"])
    assert v2["final"] == pytest.approx(1200)
    assert v3["events"] == 0 and v3["cash"] == 1000
    with pytest.raises(ValueError, match="Missing score"):
        compare("demo", price, parts, {"bad": val.iloc[1:]}, "2026-12-29")
