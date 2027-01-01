"""Equal cash flows, next-session fills and reinvested dividends. No production DB."""

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.analyze_scoring import _causal_rsi_series
from scripts.compare_drawdown_models import _compute_xirr
from src.drawdown import build_drawdown_features_batch, score_drawdown_percentile
from src.metrics import (
    score_crowding,
    score_dividend_bond_spread,
    score_dividend_yield,
    score_ma200,
    score_rsi14,
)
from src.utils import get_sina_symbol

DATA = Path("research/data/p01")
OUT = Path("research/results/20261231_entries")
END = "2026-12-31"
FUNDS = {"515180": "515180", "008163": "515450", "515100": "515100", "159307": "159307"}
INDICES = ("H00922", "H20955")


def download():
    import akshare as ak

    DATA.mkdir(parents=True, exist_ok=True)
    for code in INDICES:
        ak.index_hist_csindex(symbol=code, start_date="20050101", end_date="20261231").to_csv(
            DATA / f"{code}.csv", index=False
        )
    ak.bond_china_yield(start_date="20261204", end_date="20261231").to_csv(
        DATA / "yields.csv", index=False
    )
    for code in ("000922", "930955"):
        # The source rolls over after 20 sessions. Keep already archived observations.
        path = DATA / f"{code}.csv"
        recent = ak.index_value_csindex(symbol=code)
        if path.exists():
            recent = pd.concat([pd.read_csv(path), recent], ignore_index=True)
        recent["日期"] = pd.to_datetime(recent["日期"])
        recent = recent.loc[recent["日期"] <= END].drop_duplicates("日期", keep="last")
        recent.to_csv(path, index=False)
    for code in sorted(set(FUNDS) | set(FUNDS.values())):
        ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势").to_csv(
            DATA / f"{code}.csv", index=False
        )
    for code in FUNDS.values():
        ak.fund_etf_hist_sina(symbol=get_sina_symbol(code)).to_csv(DATA / f"{code}_bars.csv", index=False)


def read(code):
    frame = pd.read_csv(DATA / f"{code}.csv", index_col=0, parse_dates=True).sort_index()
    if frame.index.has_duplicates:
        raise ValueError(f"Duplicate dates: {code}")
    return frame.loc[:END]


def valuation_audit():
    """Reconstruct only observable absolute factors. Never carry a future PB backward."""
    raw = pd.read_csv(DATA / "yields.csv", parse_dates=["日期"])
    bonds = raw.loc[raw["曲线名称"] == "中债国债收益率曲线"].set_index("日期")["10年"]
    rows = []
    for code in ("000922", "930955"):
        for date, dy in read(code)["股息率2"].loc["2026-12-04":].items():
            if date not in bonds.index or pd.isna(dy):
                continue
            rate = bonds.at[date]
            div = score_dividend_yield(dy)
            spread = score_dividend_bond_spread(dy - rate, dy / rate)
            rows.append(
                {
                    "code": code,
                    "date": date.date(),
                    "dy": dy,
                    "cn10y": rate,
                    "dy_score": div,
                    "spread_score": spread,
                    "subtotal_without_pb": div + spread,
                }
            )
    return pd.DataFrame(rows)


def fund_series(code):
    proxy = FUNDS[code]
    amount = read(proxy + "_bars").amount

    def nav(symbol):
        daily = read(symbol)["日增长率"].reindex(amount.index)
        if not np.isfinite(daily).all() or daily.min() <= -100:
            raise ValueError(f"Invalid NAV returns: {symbol}")
        return (1 + daily / 100).cumprod()

    return nav(code), nav(proxy), amount


def technical_parts(x, amount):
    ma = (x / x.rolling(200).mean() - 1).map(score_ma200)
    rsi = pd.Series(_causal_rsi_series(x, 14), index=x.index).map(score_rsi14)
    positive = amount[amount > 0]
    ratio = positive.rolling(20).mean() / positive.rolling(120).median()
    crowd = ratio.reindex(x.index, method="ffill").map(score_crowding)
    return pd.DataFrame(dict(ma=ma, rsi=rsi, crowd=crowd, dd=1 - x / x.rolling(252).max()))


def technical(x, amount):
    parts = technical_parts(x, amount)
    ma, rsi, crowd, dd = parts.ma, parts.rsi, parts.crowd, parts.dd
    features = build_drawdown_features_batch(x.index, x, check_calendar_gaps=False)
    rank = pd.Series(
        [score_drawdown_percentile(f.drawdown_percentile_252, f.current_drawdown_252) for f in features],
        index=x.index,
        dtype=float,
    )
    return pd.DataFrame(
        {
            "V2": ma + rsi + crowd,
            "DD10": ma * 0.6 + rank + rsi + crowd,
            "Mix": ma * 0.6 + rank + (dd * 100).clip(0, 15) + rsi * 0.5 + crowd * 0.5,
        }
    ).round(2)


def replay(prices, legs, cap=None):
    """Each (weight, target) allocates a monthly tranche. -1 means keep waiting.

    target is yesterday's decision, indexed by execution day. Cash expires into
    equal weights after cap sessions. Existing holdings are never rebalanced.
    """
    dates = prices.index
    p = prices.to_numpy()
    n, assets = p.shape
    months = np.flatnonzero(~dates.to_period("M").duplicated())
    deposits = np.zeros(n)
    deposits[months] = 1000
    orders = np.zeros_like(p, dtype=float)
    longest = 0
    for weight, target in legs:
        target = np.asarray(target)
        valid = np.flatnonzero(target >= 0)
        fills = np.r_[valid, n][np.searchsorted(valid, months)]
        if cap is not None:
            fills = np.minimum(fills, months + cap)
        longest = max(longest, int((fills - months).max()))
        fills = fills[fills < n]
        selected = target[fills]
        np.add.at(orders, (fills[selected >= 0], selected[selected >= 0]), weight * 1000)
        np.add.at(orders, fills[selected < 0], weight * 1000 / assets)
    cash = (deposits - orders.sum(axis=1)).cumsum()
    value = cash + ((orders / p).cumsum(axis=0) * p).sum(axis=1)
    unit = np.r_[1, np.cumprod((value[1:] - deposits[1:]) / value[:-1])]
    flows = [(dates[i].date(), -1000) for i in months] + [(dates[-1].date(), value[-1])]
    return {
        "final": value[-1],
        "xirr": _compute_xirr(flows),
        "mdd": (1 - unit / np.maximum.accumulate(unit)).max(),
        "idle": (cash / value).mean(),
        "longest": longest,
        "cash": cash[-1],
    }


def events(price, signal, *, already_grouped=False):
    """Group continuous gates only. Recovery-based signals already identify entries."""
    new = signal
    if not already_grouped:
        new = signal & ~signal.shift(1, fill_value=False).rolling(20, min_periods=1).max().astype(bool)
    entries = np.flatnonzero(new)
    result = {
        "events": len(entries),
        "years": new.groupby(new.index.year).any().sum(),
        "hit_years": signal.groupby(signal.index.year).any().sum(),
    }
    for h in (63, 126, 252):
        returns = (price.shift(-h) / price - 1).iloc[entries].dropna()
        result[f"n{h}"] = len(returns)
        result[f"r{h}"] = returns.mean()
    result["adverse63"] = (price.rolling(64).min().shift(-63) / price - 1).iloc[entries].mean()
    result["annual"] = "/".join(map(str, new.groupby(new.index.year).sum()))
    return result


def study(code, price, x, start, scores=None):
    dd = (1 - x / x.rolling(252).max()).shift().loc[start:]
    if dd.isna().any():
        raise ValueError(f"Missing warmup: {code}")
    price = price.loc[start:]
    frame = price.to_frame()
    now = np.zeros(len(price), dtype=int)
    rows = []

    def add(name, legs, cap=None, signal=None, *, already_grouped=False):
        stats = replay(frame, legs, cap)
        if signal is not None:
            stats.update(events(price, signal, already_grouped=already_grouped))
        rows.append(dict(code=code, start=price.index[0].date(), strategy=name, **stats))

    add("monthly", [(1, now)])
    gates = {t: dd.ge(t / 100 - 1e-12) for t in (3, 5, 8, 10, 12, 15, 20)}
    for t, gate in gates.items():
        target = np.where(gate, 0, -1)
        add(f"dd{t}", [(1, target)], signal=gate)
        if t in (5, 8):
            for cap in (63, 126, 252):
                add(f"dd{t}-cap{cap}", [(1, target)], cap)
            for base in (0.3, 0.5):
                add(f"dd{t}-base{base}", [(base, now), (1 - base, target)])
    # One notification per tier until recovery to a drawdown of 2% or less.
    reset = dd.le(0.02 + 1e-12).cumsum()
    for t in (5, 8, 12, 15):
        first = gates[t] & (gates[t].groupby(reset).cumsum() == 1)
        add(f"once{t}", [(1, np.where(first, 0, -1))], signal=first, already_grouped=True)
    for name, weights in [("equal", [1 / 3] * 3), ("deep", [0.2, 0.3, 0.5])]:
        add(name, [(w, np.where(gates[t], 0, -1)) for t, w in zip((5, 8, 12), weights)])
    if scores is not None:
        for model, series in scores.shift().loc[start:].items():
            if series.isna().any():
                continue
            for v in (30, 37 if code == "008163" else 39):
                for cut in (55, 60, 65, 70, 75, 80):
                    for t in (0, 5, 8):
                        gate = (series + v >= cut) & gates.get(t, True)
                        add(f"{model}-v{v}-{cut}-dd{t}", [(1, np.where(gate, 0, -1))], signal=gate)
    return rows


def run():
    OUT.mkdir(parents=True, exist_ok=True)
    rows, basket, signals = [], {}, {}
    calendar = read("H00922").loc["2006":].index
    if calendar.empty or calendar[-1] != pd.Timestamp(END) or calendar[0] > pd.Timestamp("2006-01-04"):
        raise ValueError("Incomplete reference index history")
    for code in INDICES:
        history = read(code).loc["2006":]
        x = history["收盘"]
        if not x.index.equals(calendar) or not history["指数代码"].eq(code).all() or not (x > 0).all():
            raise ValueError(f"Invalid total return data: {code}")
        for year in ("2008", "2013", "2018", "2022"):
            rows.extend(study(code, x, x, year))
    for code in FUNDS:
        price, x, amount = fund_series(code)
        if not x.index.equals(calendar[calendar >= x.index[0]]):
            raise ValueError(f"Missing ETF sessions: {code}")
        scores = technical(x, amount)
        start = "2025-06" if code == "159307" else "2021-08"
        rows.extend(study(code, price, x, start, scores))
        if code != "159307":
            if scores.DD10.loc["2024":].isna().any():
                raise ValueError(f"Incomplete DD10: {code}")
            rows.extend(study(code, price, x, "2024", scores))
        if code != "515100":
            basket[code] = price.loc["2025-06":]
            signals[code] = (1 - x / x.rolling(252).max()).shift().loc["2025-06":]
    prices, dd = pd.DataFrame(basket), pd.DataFrame(signals)
    if prices.isna().any().any() or dd.isna().any().any():
        raise ValueError("Basket dates not aligned")
    for t in (0, 5, 8):
        equal = [(1 / 3, np.where(dd[c] >= t / 100, i, -1)) for i, c in enumerate(dd)]
        best = np.where(dd.max(axis=1) >= t / 100, dd.to_numpy().argmax(axis=1), -1)
        for name, legs in [("split", equal), ("deepest", [(1, best)])]:
            rows.append(
                dict(
                    code="basket",
                    start=prices.index[0].date(),
                    strategy=f"{name}-{t}",
                    **replay(prices, legs),
                )
            )
    audit = valuation_audit()
    if len(audit) == 40:
        audit.to_csv(OUT / "valuation.csv", index=False)
    else:
        print(f"估值审计仅匹配 {len(audit)}/40 条，跳过更新 valuation.csv。")
    pd.DataFrame(rows).to_csv(OUT / "entries.csv", index=False, float_format="%.6f")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true")
    if parser.parse_args().download:
        download()
    run()
