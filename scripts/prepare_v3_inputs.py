"""Rebuild the two archived V3 tables independently of the bot database."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

ARCHIVE = Path("research/data/20261207_public")
DATA = Path("research/data/p01")


def market_table(archive=ARCHIVE, data=DATA):
    rates = pd.read_csv(archive / "cn10y.csv", index_col=0, parse_dates=True).cn10y
    pb = pd.read_csv(archive / "valuations/000922.csv", index_col=0, parse_dates=True).pb.dropna()
    curves = pd.read_csv(data / "yields.csv", parse_dates=["日期"])
    recent = curves.loc[curves["曲线名称"] == "中债国债收益率曲线"].set_index("日期")["10年"]
    combined = recent.combine_first(rates).rename("cn10y")
    return pd.concat([combined, pb.rename("pb_000922")], axis=1, sort=True).loc[:"2026-12-31"]


def check_prices(code, raw, adjusted, dividends):
    if (not raw.index.equals(adjusted.index) or raw.index.has_duplicates
            or not raw.index.is_monotonic_increasing or raw.empty):
        raise ValueError(f"{code}: inconsistent trading dates")
    # Anchor at the final sample date. Only subsequent cash payments within the sample adjust each bar.
    cumulative = dividends.sort_index().reindex(raw.index, method="ffill")
    if not all(np.isfinite(s).all() for s in (raw, adjusted, cumulative)):
        raise ValueError(f"{code}: missing price or dividend history")
    error = (adjusted - (raw + cumulative - cumulative.iloc[-1])).abs()
    if error.max() > 0.0005 + 1e-12:
        raise ValueError(f"{code}: adjustment error {error.max():.6f} exceeds half a tick")
    rows = pd.DataFrame(dict(
        code=code, dividend=cumulative.diff(), raw_prev=raw.shift(), raw=raw,
        qfq_prev=adjusted.shift(), qfq=adjusted, price_error=error,
        dd252=1 - adjusted / adjusted.rolling(252).max(),
    ))
    return rows.loc[rows.dividend > 0]


def ex_dividend_table():
    import akshare as ak

    rows = []
    for symbol in ("sh515180", "sh515450", "sz159307"):
        code = symbol[2:]
        raw = pd.read_csv(DATA / f"{code}_bars.csv", index_col=0, parse_dates=True).close.loc["2025":"2026"]
        tx = ak.stock_zh_a_hist_tx(symbol=symbol, start_date="20250101", end_date="20261231", adjust="qfq")
        div = ak.fund_etf_dividend_sina(symbol=symbol)
        adjusted = tx.set_index(pd.to_datetime(tx.date)).close
        dividends = div.set_index(pd.to_datetime(div["日期"]))["累计分红"]
        if len(raw) != 485:
            raise ValueError(f"{code}: expected 485 trading days in 2025–2026")
        rows.append(check_prices(code, raw, adjusted, dividends))
    return pd.concat(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("table", choices=["market", "ex_dividend"])
    parser.add_argument("--out", type=Path, required=True, help="Destination CSV")
    args = parser.parse_args()
    if args.table == "market":
        market_table().to_csv(args.out, index_label="date")
    else:
        ex_dividend_table().to_csv(args.out, index_label="date", float_format="%.6f")
