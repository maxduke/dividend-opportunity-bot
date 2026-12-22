# ADR 0009: Optional HiThink market data provider and Tencent realtime quotes

## Context

The default `akshare` data path relies on EastMoney endpoints (`fund_etf_hist_em`,
`stock_zh_a_hist_em`, `stock_individual_info_em`, `fund_name_em`) routed through
the paid `akshare-proxy-patch` service, and Sina (`stock_zh_a_hist_min_sina`) for
intraday quotes. From overseas VPS hosts, direct EastMoney requests are blocked
or rate-limited and Sina `hq.sinajs.cn` returns `HTTP 403 Forbidden`.

To allow disabling the paid proxy while preserving ADR 0004 (qfq correctness and
authentic exchange timestamps) and ADR 0007 (disposable process isolation and
secret hygiene), the bot adds an opt-in HiThink (同花顺) official REST API
provider using pure `requests` GET JSON calls (no Node CLI, MCP, or DuckDB).

## Decision

1. **Opt-in provider switch (`MARKET_DATA_PROVIDER=akshare|hithink`)**:
   - Default remains `akshare`.
   - `hithink` uses `https://fuyao.aicubes.cn` with Header `X-api-key` loaded
     from `HITHINK_API_KEY` or explicit `HITHINK_API_KEY_FILE` (never implicitly
     reading `~/.fuyao.key`).
   - `hithink` mode takes precedence over `ENABLE_AKSHARE_PROXY_PATCH`: startup
     skips `akshare-proxy-patch` installation, skips proxy balance checks,
     suppresses proxy alerts, and `/proxy_status` renders a clear non-error
     status for the active provider.

2. **HiThink endpoint scope and window limits**:
   - **ETF qfq daily history**: `GET /api/fund/market/historical` (`thscode` with
     `.SH`/`.SZ`, `interval=1d`, Asia/Shanghai millisecond `start`/`end`). The
     endpoint always returns forward-adjusted prices with `data.adjust = null`
     and enforces a strict **5-calendar-year** maximum range (`code=1003` if
     exceeded). Requests are clamped strictly below 5 calendar years (handling
     leap years), `hfq` requests fail closed, and `get_long_history_data_cached`
     skips its bounded `extended_days` second call once the 5-year ceiling is
     reached. When `DRAWDOWN_HISTORY_DAYS > 1824` in `hithink` mode, startup
     logs a warning that requests will be clamped.
   - **A-share historical daily bars**: `GET /api/a-share/prices/historical`
     (`adjust=forward` for `qfq`, `adjust=backward` for `hfq`, max 10 calendar
     years). Responses must match the requested `data.adjust`.
   - **Ticker Chinese name resolution**: `GET /api/meta/tickers/search`
     (`q=<code>`). Empirical testing showed codes such as `000001` return
     multiple asset classes (`000001.CCI`, `000001.OF`, `000001.SZ`); lookup
     strictly disambiguates by exact `thscode` and `asset_type` (`fund-etf` or
     `a-share`).
   - **Fail-closed routing**: in `hithink` mode, history and name failures do
     not fall back to EastMoney or Sina, preventing cross-source qfq mixing and
     overseas-VPS timeouts.

3. **Realtime quotes via Tencent `qt.gtimg.cn` (ADR 0004 compliance)**:
   - HiThink `/api/fund/market/snapshot` is **not** used for realtime freshness
     because empirical checks showed `data.timestamp` reflects server wall-clock
     time rather than exchange quote time, violating ADR 0004.
   - Sina `hq.sinajs.cn` is **not** relied upon (returns HTTP 403 on overseas
     VPS hosts).
   - Tencent `https://qt.gtimg.cn/q={sh|sz|bj}<code>` is the primary realtime
     quote source in both modes: `hithink` mode uses Tencent only (no Sina
     fallback); `akshare` mode retains `stock_zh_a_hist_min_sina` fallback when
     Tencent fails.
   - Parser verifies field 2 matches the requested 6-digit code, parses field 3
     (latest price), field 4 (prev close), field 6 (volume in lots, `×100` to
     shares), field 30 (strict 14-digit `YYYYMMDDHHMMSS` in `Asia/Shanghai`),
     and field 35 third segment (exact turnover in CNY, fallback field 37
     `×10000`).
   - **Post-close handling**: the strict `<= 15:00:00` quote session window is
     preserved. When `now >= 15:00` and `hist_df` already contains today's
     confirmed qfq close bar (`latest_date == today` and `fetched_at` is on
     `today` at/after `15:00:00`), `build_indicator_close_series` uses today's
     confirmed close with `degraded=False` instead of marking the snapshot
     degraded solely because Tencent's post-close settlement tick is timestamped
     after `15:00:00` (e.g., `16:14:49`).

4. **Unchanged chains and ETF holdings decision**:
   - Trade calendar (`calendar_trade_date_hist_sina` via `finance.sina.com.cn`),
     broad-market index (`index_zh_daily_sina` via `finance.sina.com.cn`), CSI
     valuation (`index_value_csindex`), and China 10Y (`bond_china_yield` + Sina
     fallback) remain unchanged.
   - **ETF holdings (`fund_portfolio_hold_em`) remain unchanged**: empirical
     testing of HiThink `GET /api/fund/portfolio/holdings` on `515180.SH`
     returned only the top 10 holdings (`len=10`, `total_stock_ratio_pct=20.03%`),
     far below `valuation_fetcher.py`'s `MIN_HOLDINGS_COVERAGE_WEIGHT = 50.0%`
     (and `>= 80%` full-portfolio selection). `fund_portfolio_hold_em` already
     runs with `use_proxy=False` (`fundf10.eastmoney.com`) and 14-day SQLite
     caching.

5. **Error, rate-limit, and daily-limit state machine**:
   - HTTP 429 / `code=4001`: distinguish `rate_limited` (bounded exponential
     backoff honoring capped `Retry-After`) from `daily_limited` (stop retrying
     immediately, suppress requests until `Asia/Shanghai` next-day `00:00:00`,
     and send at most one deduped daily admin alert without secrets).
   - `code=3002` (data not ready): do not retry.
   - `1xxx`, `2xxx`, `3001`, `3004`, and other 4xx responses: fail closed without
     retrying.
   - `5xxx`, timeouts, and network errors: bounded exponential backoff retry.

6. **ADR 0007 isolation and secret hygiene**:
   - All HiThink and Tencent HTTP requests execute inside disposable worker
     subprocesses via `run_provider_call`.
   - `_worker_env` strips `HITHINK_API_KEY` and `HITHINK_API_KEY_FILE` unless
     `hithink_active=True`, and strips `TELEGRAM_TOKEN` and
     `AKSHARE_PROXY_AUTH_TOKEN` from HiThink workers.
   - Sync workers return secret-free `HiThinkCallResult` dataclasses; unexpected
     exceptions remain redacted to `type(exc).__name__` by `provider_worker.py`.

7. **Provider-isolated atomic local history cache**:
   - History caches are isolated across both memory (`bot_data` tagged with
     `KEY_CACHE_PROVIDER`) and SQLite (`price_history_meta` and
     `price_history_bars` keyed by `(asset_code, provider, window_tier)`).
   - Switching between `akshare` and `hithink` never merges or reuses another
     provider's qfq series.
   - Before replacing cached data, newly fetched bars must pass coverage and
     integrity checks (qfq basis, matching provider, monotonic unique non-future
     dates, finite positive closes, sufficiency, currency through previous
     session, and anti-truncation relative to existing same-provider cache).
     Valid replacements commit in a single SQLite transaction; partial returns
     or failures leave the previous cache untouched.
   - Cross-day persisted caches retain old `price_basis_asof` dates and never
     merge today's realtime quote (preserving ADR 0004).
   - `/refresh` records `KEY_CACHE_REFRESHED_AT` to force fresh fetches without
     pre-deleting persisted SQLite caches.

## Consequences

- Operators can switch to `MARKET_DATA_PROVIDER=hithink` and turn off the paid
  EastMoney proxy without sacrificing qfq correctness, exchange timestamp
  integrity, or subprocess isolation.
- Persisting validated per-provider daily bars lowers restart quota usage and
  shields running rules from transient outages, rate limits, or partial API
  responses.
- Historical drawdown diagnostics on ETFs under `hithink` operate within the
  vendor's 5-calendar-year ceiling (~1,200 trading sessions, sufficient for
  `MATURE_FULL >= 1008` bars; `MDD_5Y` remains `None` when fewer than 1,260
  sessions are returned).
