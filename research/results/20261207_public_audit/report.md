# Drawdown-Aware Opportunity Score — Phase 2 Empirical Audit Report

- **Decision**: **INCONCLUSIVE**
- **Reasons**: qualifying_assets=0<3, oos_years=0<2, episodes=0<20_or_assets=0<3, methodology-revision-blocks-universe
- **Base Commit**: `0bcc3e016e7e1262688c8ac8826500f1c4fcbc52`
- **Price Basis**: `nav_tr` | **Availability Lag**: `1` sessions | **DCA Freq**: `21` sessions | **Fee**: `10.0` bps

## 1. Data Audit & Point-in-Time Provenance

| Asset | Benchmark | Sessions | Range | Suspensions | DD Mature Full | Val Rows | DY Rows | Full-V2 Pct Rows | Regime Note |
|---|---|---:|---|---|---:|---:|---:|---:|---|
| 515180 | 000922 | 1697 | 2019-11-26..2026-12-07 | - | 686 | 274 | 20 | 0 | standard |
| 515100 | 930955 | 1571 | 2020-05-22..2026-12-07 | - | 557 | 20 | 20 | 0 | standard |
| 512890 | H30269 | 1923 | 2018-12-19..2026-12-07 | 2021-10-22 | 909 | 274 | 20 | 0 | 2026-12 index methodology revision noted separately; active promotion blocked until post-revision gate/data verified |
| 510880 | 000015 | 4868 | 2006-11-17..2026-12-07 | - | 3850 | 274 | 20 | 0 | 2026-12 index methodology revision noted separately; active promotion blocked until post-revision gate/data verified |
| 515450 | SPCLLHCP | 1656 | 2020-01-17..2026-12-07 | - | 643 | 0 | 0 | 0 | standard |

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
    "episodes=0<20_or_assets=0<3",
    "methodology-revision-blocks-universe"
  ],
  "gates": {
    "gate1_evidence_provenance": {
      "status": "INCONCLUSIVE",
      "reasons": [
        "qualifying_assets=0<3",
        "oos_years=0<2",
        "episodes=0<20_or_assets=0<3",
        "methodology-revision-blocks-universe"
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
| 515180 | 686 | 0.899 | 0.778 | 419 | 0 | 0 | 0.490 | 0.493 | -0.79 | -0.06 |
| 515100 | 557 | 0.849 | 0.715 | 366 | 0 | 0 | 0.408 | 0.397 | -0.03 | -0.45 |
| 512890 | 909 | 0.727 | 0.740 | 562 | 0 | 0 | 0.419 | 0.399 | 0.78 | -3.49 |
| 510880 | 3850 | 0.722 | 0.572 | 2345 | 0 | 4 | 0.104 | 0.091 | -1.08 | -2.33 |
| 515450 | 643 | 0.678 | 0.781 | 417 | 0 | 26 | 0.384 | 0.422 | 0.11 | -2.12 |
