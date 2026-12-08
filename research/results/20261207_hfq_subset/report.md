# Drawdown-Aware Opportunity Score — Phase 2 Empirical Audit Report

- **Decision**: **INCONCLUSIVE**
- **Reasons**: qualifying_assets=0<3, oos_years=0<2, episodes=0<20_or_assets=0<3
- **Base Commit**: `0bcc3e016e7e1262688c8ac8826500f1c4fcbc52`
- **Price Basis**: `hfq` | **Availability Lag**: `1` sessions | **DCA Freq**: `21` sessions | **Fee**: `10.0` bps

## 1. Data Audit & Point-in-Time Provenance

| Asset | Benchmark | Sessions | Range | Suspensions | DD Mature Full | Val Rows | DY Rows | Full-V2 Pct Rows | Regime Note |
|---|---|---:|---|---|---:|---:|---:|---:|---|
| 515180 | 000922 | 1687 | 2019-12-20..2026-12-07 | - | 680 | 274 | 20 | 0 | standard |
| 515100 | 930955 | 1560 | 2020-07-03..2026-12-07 | - | 553 | 20 | 20 | 0 | standard |
| 515450 | SPCLLHCP | 1646 | 2020-02-26..2026-12-07 | - | 639 | 0 | 0 | 0 | standard |

### Methodological Pitfalls Verified
- EastMoney `累计净值走势` is additive (not dividend-reinvested), distorting returns downward on ex-dividend distributions (verified on `510880` 2026-01-21); diagnostic NAV studies must use compounded `nav_tr` from `单位净值走势` (`日增长率`) rather than additive cumulative NAV.
- `512890` had a verified 1-day trading halt on `2021-10-22` (2-for-1 share split); accounted for explicitly via `known_suspensions`.
- Production remains on **V2** (`OPPORTUNITY_ACTIVE_MODEL=v2`).

## 2. Official Full-V2 Promotion Gate Results

```json
{
  "candidate": "DD10",
  "decision": "INCONCLUSIVE",
  "reasons": [
    "qualifying_assets=0<3",
    "oos_years=0<2",
    "episodes=0<20_or_assets=0<3"
  ],
  "gates": {
    "gate1_evidence_provenance": {
      "status": "INCONCLUSIVE",
      "reasons": [
        "qualifying_assets=0<3",
        "oos_years=0<2",
        "episodes=0<20_or_assets=0<3"
      ],
      "qualifying_assets": [],
      "oos_years": []
    },
    "gate2_primary_wealth_and_ci": {
      "status": "INCONCLUSIVE",
      "pooled_diff_pp": null,
      "bootstrap": {
        "status": "INCONCLUSIVE",
        "reason": "insufficient-common-oos-sessions:0<126",
        "n_common": 0,
        "ci_low_pp": null,
        "ci_high_pp": null,
        "mean_diff_pp": null
      }
    },
    "gate3_cross_asset_and_mdd": {
      "status": "INCONCLUSIVE",
      "asset_diffs_pp": {},
      "mdd_diffs_pp": {}
    },
    "gate4_episode_precision_63d": {
      "status": "INCONCLUSIVE"
    },
    "gate5_frequency_gates_sensitivity": {
      "status": "INCONCLUSIVE",
      "sensitivities_pp": {}
    },
    "gate6_fixed_dca_context": {
      "v2_vs_fixed_pp": null,
      "cand_vs_fixed_pp": null
    }
  }
}
```

## 3. Exploratory Multi-Year Technical & Drawdown Audit (NON-GATING)

> **Note**: Where multi-year point-in-time historical dividend yield is unavailable from free public APIs, full-V2 gate evaluation remains `INCONCLUSIVE`. The table below measures real 2020–2026 ETF price behavior (collinearity with MA200/RSI14/crowding, trivial-dip quantile artifacts, and technical-only ablation with synthetic constant valuation=30) purely as diagnostic evidence.

| Asset | Mature N | Spearman(q,-MA200) | Spearman(q,-RSI14) | DD>0 Days | Trivial Dip <1% | Trivial Dip <2% | Tech IC63 V2 | Tech IC63 DD10 | Exp Tech DCA DD10-V2 (pp) | Exp Tech V2-Fixed (pp) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 515180 | 932 | 0.865 | 0.764 | 598 | 0 | 0 | 0.495 | 0.499 | -0.45 | -0.55 |
| 515100 | 805 | 0.861 | 0.676 | 532 | 0 | 2 | 0.450 | 0.432 | -0.69 | 0.21 |
| 515450 | 891 | 0.625 | 0.781 | 549 | 0 | 53 | 0.353 | 0.369 | 0.37 | -4.36 |
