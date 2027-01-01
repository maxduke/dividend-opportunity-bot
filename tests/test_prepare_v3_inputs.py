import pandas as pd
import pytest

from scripts.prepare_v3_inputs import check_prices, market_table


def test_ex_dividend_check_rejects_unadjusted_or_missing_prices():
    index = pd.to_datetime(["2026-10-15", "2026-10-16"])
    raw = pd.Series([1.428, 1.377], index=index)
    adjusted = pd.Series([1.367, 1.377], index=index)
    dividends = pd.Series([0.332, 0.393], index=pd.to_datetime(["2025-10-21", "2026-10-16"]))
    result = check_prices("515180", raw, adjusted, dividends)
    assert result.index.tolist() == [index[1]]
    assert result.dividend.iloc[0] == pytest.approx(.061)
    with pytest.raises(ValueError, match="adjustment error"):
        check_prices("515180", raw, raw, dividends)
    with pytest.raises(ValueError, match="trading dates"):
        check_prices("515180", raw, adjusted.iloc[:1], dividends)


def test_market_input_prefers_recent_curve_and_keeps_pb_sparse(tmp_path):
    (tmp_path / "valuations").mkdir()
    (tmp_path / "valuations/000922.csv").write_text("date,pb\n2026-12-04,0.9\n")
    (tmp_path / "cn10y.csv").write_text("date,cn10y\n2026-12-03,1.4\n2026-12-04,1.5\n")
    (tmp_path / "yields.csv").write_text(
        "曲线名称,日期,10年\n中债国债收益率曲线,2026-12-04,1.6\n其他,2026-12-04,9.9\n"
    )
    result = market_table(tmp_path, tmp_path)
    assert result.cn10y.tolist() == [1.4, 1.6]
    assert pd.isna(result.pb_000922.iloc[0])
    assert result.pb_000922.iloc[1] == .9
