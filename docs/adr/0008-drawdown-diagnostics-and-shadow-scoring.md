# ADR 0008: Drawdown diagnostics and shadow scoring (Phase 1)

Base commit: `afec1f1` (branch `fix/issue-25-six-factor-regressions`; `main` at `4b7d3eb`).

## Context

The 6-factor orthogonal Opportunity Score (`V2`) already persists `drawdown_52w` (`CD_252`), while long-term positioning is scored exclusively by `score_ma200`. To test whether within-asset drawdown severity adds decision value without altering production recommendations or double-counting declines, Phase 1 introduces pure drawdown diagnostics and shadow scoring behind opt-in flags.

## Decision

1. **Dedicated pure module (`src/drawdown.py`)**:
   - Compute `CD_60`, `CD_120`, `CD_252` (`1 - P_t / peak_N(t)`), chronological historical `MDD_3Y` (756 completed sessions, optional `MDD_5Y` at 1260 sessions when already available), and causal midpoint-tie historical percentile `drawdown_percentile_252` (`q_t`) over up to 756 completed `CD_252` observations strictly preceding `t`.
   - Keep `src/metrics.py::calculate_percentile` unchanged for V2 valuation (`(less + (equal + 1) / 2) / N`); `calculate_drawdown_percentile` implements `(less + 0.5 * equal) / len(R_t)` with `tie_tolerance = 1e-10` and a zero-drawdown score override (`CD_252 <= 1e-10 => DD10 = 0`).
   - Enforce strict date monotonicity, uniqueness, finite positive prices, and offline XSHG trading-session continuity per required window; missing expected sessions without suspension evidence invalidate the affected drawdown window rather than forward-filling.
2. **Isolated long-history cache (`DRAWDOWN_HISTORY_DAYS=1800`)**:
   - Keep `TECHNICAL_HISTORY_DAYS=550` intact. When `ENABLE_DRAWDOWN_DIAGNOSTICS=true`, `get_long_history_data_cached` performs one single-flight `qfq` fetch per pricing asset per trading day (with one bounded extension if `<1008` bars) and shares it across A/C linked funds. Valid extended `qfq` frames can populate the short cache when absent; failed or invalid extended fetches never overwrite a valid short cache or degrade V2.
3. **Shadow candidate (`v2_dd_15_10_v1`) and non-disruptive storage/UI**:
   - `ENABLE_DRAWDOWN_DIAGNOSTICS=false` and `ENABLE_DRAWDOWN_SHADOW=false` by default.
   - Additive nullable columns on `opportunity_snapshots` store all diagnostics, provenance, and shadow candidate scores (`MA15 = 0.6 * score_ma200`, `DD10`, total, and gated level capped at `STRONG` on `MATURE_PARTIAL`).
   - Production V2 scores, levels, alert baselines, Smart DCA multipliers, priority sorting, and notification triggers remain completely unchanged in Phase 1.

## Consequences

- Runtime evaluation and offline research replay share the exact same pure drawdown feature and candidate scoring functions.
- Legacy databases migrate idempotently with `NULL` diagnostic/shadow columns and unchanged historical rendering.

## Spec Verification & Empirical Pitfalls Audited

1. **Percentile formula separation**: Existing `src/metrics.py::calculate_percentile` (`(less + (equal + 1) / 2) / N`) is preserved untouched for V2 valuation; `src/drawdown.py::calculate_drawdown_percentile` implements `(less + 0.5 * equal) / len(R_t)` with `tie_tolerance=1e-10`.
2. **Real exchange halts vs missing bars**: Verified on Sina/XSHG data that `512890` had a 1-day trading halt on `2021-10-22` for a 2-for-1 share split (`1.639 -> 0.801`). Per-window XSHG continuity checks support an explicit `known_suspensions` registry so verified halts do not corrupt long history while unexplained gaps still fail safely.
3. **Trivial-dip quantile artifact**: When `CD_252 = 0` for `> 30%` of the 756-session reference window during strong uptrends, a trivial dip (`0 < CD_252 < 1%`) ranks above all zeros (`q > 0.30`) and scores `DD10 > 0`. Phase 1 preserves the preregistered formula faithfully and Phase 2 explicitly audits this frequency rather than post-hoc tuning.

## Optional Activation Gate & Rollback (Phase 2)

- `OPPORTUNITY_ACTIVE_MODEL` defaults to `v2`; unknown or non-promotable IDs (`v2_dd_0_25_v1`) fail startup validation (`validate_config()`) without silent fallback.
- Any future switch away from `v2` requires a research `GO` decision, at least 20 trading sessions of clean live shadow verification, and explicit operator approval.
- When an active drawdown candidate has unavailable/invalid drawdown features, `active_model_available=False` keeps V2 visible strictly as diagnostic context while blocking candidate alerts, elevated Smart DCA, actionable ranking, and monitor baseline advancement.
- Model/feature-version transitions (forward or rollback to `v2`) silently reset the rule's `(last_monitor_model, last_monitor_feature_version)` baseline on the next valid monitor observation and suppress initial-transition Smart Briefing triggers. When `ENABLE_INTRADAY_MONITOR=false`, the first clean daily briefing suppresses that day's Smart Briefing threshold trigger and silently resets `(last_monitor_model, last_monitor_feature_version)` so subsequent days alert normally.


