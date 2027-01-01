"""Offline only. Separate observed CSI yields, historical proxies and SP scenarios."""

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.replay_entries import DATA, END, FUNDS, events, fund_series, read, replay, technical_parts
from src.metrics import score_dividend_bond_spread, score_dividend_yield, score_pb

OUT = Path("research/results/20261231_v3")
PAIRS = {"000922": "H00922", "930955": "H20955"}


def implied_yield(price, total):
    """Trailing distributed index points, not the current basket's D/P2."""
    if not price.index.equals(total.index) or not price.index.is_monotonic_increasing or price.index.has_duplicates:
        raise ValueError("Index dates do not match")
    for series in (price, total):
        if not (np.isfinite(series) & series.gt(0)).all():
            raise ValueError("Invalid index prices")
    points = (total.pct_change() - price.pct_change()) * price.shift()
    dy = 100 * points.rolling("365D").sum() / price
    return dy.where(price.index >= price.index[0] + pd.Timedelta(days=365))


def inputs(code, market):
    bonds = market.cn10y.dropna()
    price, total = read("p" + code), read(PAIRS[code])
    if not (price["指数代码"].astype(str).str.zfill(6).eq(code).all()
            and total["指数代码"].eq(PAIRS[code]).all()):
        raise ValueError(f"Wrong index pair for {code}")
    p = price.loc["2016":, "收盘"]
    dy = implied_yield(p, total.loc["2016":, "收盘"]).loc["2018":]
    rate = bonds.reindex(dy.index, method="ffill", tolerance=pd.Timedelta(days=7))
    if not (np.isfinite(rate) & rate.gt(0)).all():
        raise ValueError(f"Missing bond yields for {code}: {rate[rate.isna()].index[:3]}")
    pb = market.get(f"pb_{code}", pd.Series(index=market.index, dtype=float)).dropna()
    pb = pb.reindex(dy.index, method="ffill", tolerance=pd.Timedelta(days=7))
    return pd.DataFrame(dict(dy=dy, rate=rate, pb=pb, price=p.reindex(dy.index)))


def audit(code, data):
    rows = pd.read_csv(OUT / f"{code}.csv", index_col=0, parse_dates=True, dtype={"benchmark_code": str})
    if not rows.benchmark_code.eq(code).all() or rows.index.has_duplicates:
        raise ValueError("Mismatched CSI observations")
    rows = rows.sort_index().join(data[["dy", "price", "rate"]], validate="1:1")
    if rows.isna().any().any():
        raise ValueError("Incomplete CSI observation")
    y = rows.dividend_yield2
    rows["price_return"] = rows.price.pct_change()
    rows["dy_change_pp"] = y.diff()
    rows["dy_change_beyond_price_pp"] = y - y.shift() / (1 + rows.price_return)
    observed = valuation(rows.assign(dy=y, pb=np.nan))
    rows["v2_ex_pb"] = observed.V2
    rows["score_change"] = rows.v2_ex_pb.diff()
    rows["v3_ex_pb"] = observed.V3
    rows["proxy_v2_ex_pb"] = valuation(rows.assign(pb=np.nan)).V2
    return rows.rename(columns={"dy": "proxy_dy"})


def nav_audit(code, x):
    """Flag discrepancies for review. A gap alone does not prove a distribution."""
    raw = read(code)["单位净值"].reindex(x.index)
    frame = pd.DataFrame({
        "etf": code,
        "raw_return": raw.pct_change(fill_method=None),
        "adjusted_return": x.pct_change(),
        "raw_dd": 1 - raw / raw.rolling(252).max(),
        "adjusted_dd": 1 - x / x.rolling(252).max(),
    })
    return frame[(frame.raw_return - frame.adjusted_return).abs() >= 0.002]


def valuation(data, percentile=False, full_missing_pb=False):
    """Keep the missing-PB stress separate from the zero-point production fallback."""
    dy, rate = data.dy, data.rate
    if not (np.isfinite(dy) & np.isfinite(rate) & rate.gt(0)).all():
        raise ValueError("Incomplete dividend or bond series")
    spread = dy - rate
    if percentile:
        # Daily proxy history starts in 2018. Only use ranks after two years.
        def rank(series):
            first = series.index.searchsorted(series.index - pd.DateOffset(years=5))
            values = series.to_numpy()
            result = []
            for i, start in enumerate(first):
                sample = values[start:i + 1]
                if len(sample) < 252 or (series.index[i] - series.index[start]).days < 730:
                    result.append(np.nan)
                    continue
                less = np.count_nonzero(sample < values[i])
                ties = np.count_nonzero(sample == values[i])
                result.append((less + (ties + 1) / 2) / len(sample))
            return pd.Series(result, index=series.index)

        d, s = 20 * rank(dy), 15 * rank(spread)
        spread_only = s
    else:
        d = dy.map(score_dividend_yield)
        s = pd.Series([score_dividend_bond_spread(v, q) for v, q in zip(spread, dy / rate)], index=dy.index)
        spread_only = spread.map(score_dividend_bond_spread)
    pb = data.pb.map(score_pb).where(data.pb.notna(), 10 if full_missing_pb else 0)
    return pd.DataFrame({"V2": d + s + pb, "V3": 1.5 * d + spread_only * (10 / 15) + pb / 2})


def scores(parts, val):
    ma, rsi, crowd, dd = (parts[k] for k in ("ma", "rsi", "crowd", "dd"))
    return pd.DataFrame({
        "V2": val.V2 + ma + rsi + crowd,
        "V3": val.V3 + ma * 0.8 + (dd * 100).clip(0, 20) + (rsi + crowd) / 2,
    })


def compare(code, price, parts, cases, start):
    # All decisions are shifted over the full trading calendar before slicing.
    target = price.loc[start:]
    if target.empty or target.index[-1] != pd.Timestamp(END):
        raise ValueError("Incomplete price window")
    rows = []

    def add(case, model, cut, gate):
        record = dict(code=code, start=target.index[0].date(), case=case, model=model, cut=cut)
        record.update(replay(target.to_frame(), [(1, np.where(gate, 0, -1))]))
        if model != "monthly":
            record.update(events(target, gate))
        rows.append(record)

    add("reference", "monthly", None, np.ones(len(target), dtype=bool))
    dd = parts.dd.shift().loc[start:]
    if dd.isna().any():
        raise ValueError("Missing drawdown")
    add("reference", "dd8", None, dd.ge(0.08 - 1e-12))
    for name, val in cases.items():
        decision = scores(parts, val.reindex(parts.index)).shift().loc[start:]
        if not decision.index.equals(target.index) or not np.isfinite(decision).all().all():
            raise ValueError(f"Missing score for {code} {name}")
        for model, series in decision.items():
            for cut in (60, 65, 70):
                add(name, model, cut, series.ge(cut))
    return rows


def run():
    market = pd.read_csv(OUT / "market.csv", index_col=0, parse_dates=True)
    data = {code: inputs(code, market) for code in PAIRS}
    pd.concat([audit(c, d) for c, d in data.items()]).to_csv(OUT / "audit.csv", float_format="%.8g")
    results, gaps = [], []
    for code, benchmark in (("515180", "000922"), ("159307", "930955"), ("515100", "930955"), ("008163", None)):
        price, x, amount = fund_series(code)
        if not price.index.equals(data["000922"].loc[price.index[0]:].index):
            raise ValueError(f"Missing sessions for {code}")
        if code != "515100":
            gaps.append(nav_audit(FUNDS[code], x))
        parts = technical_parts(x, amount)
        if benchmark:
            history = data[benchmark]
            cases = {
                "proxy_abs": valuation(history),
                "proxy_rank": valuation(history, percentile=True),
                "proxy_abs_pb_max": valuation(history, full_missing_pb=True),
            }
        else:
            # Hold valuation equal to isolate technical differences. Never borrow a CSI yield.
            cases = {f"fixed_{v}": pd.DataFrame(dict(V2=v, V3=v), index=x.index) for v in (30, 37)}
        start = "2025-06" if code == "159307" else "2021-08"
        results.extend(compare(code, price, parts, cases, start))
    pd.concat(gaps).to_csv(OUT / "nav_gaps.csv", float_format="%.8g")
    pd.DataFrame(results).to_csv(OUT / "comparison.csv", index=False, float_format="%.8g")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download-prices", action="store_true")
    if parser.parse_args().download_prices:
        import akshare as ak

        DATA.mkdir(parents=True, exist_ok=True)
        for c in PAIRS:
            ak.index_hist_csindex(symbol=c, start_date="20160101", end_date="20261231").to_csv(
                DATA / f"p{c}.csv", index=False
            )
    run()
