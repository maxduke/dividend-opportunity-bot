# A股 / ETF 红利机会监控 Telegram Bot

这是一个红利机会监控 Telegram 机器人：将红利指数估值、可交易资产的长期价格位置和 RSI6 短期节奏组合为 Opportunity Score。RSI6 是内部技术因子，不是独立的 RSI 规则产品。

## ✨ 功能特性

- **红利机会监控**: 将可交易资产技术指标与独立 benchmark 指数估值分离，计算 0–100 Opportunity Score。
- **收盘前简报**: 默认在每个交易日 14:50，向开启了此功能的用户推送红利机会评分。
- **白名单**: 只有授权的 Telegram 用户才能与机器人交互。
- **开盘监控**: 任务仅在中国 A 股交易日及交易时段内运行，自动处理节假日和调休。本地日历覆盖期之外使用 AKShare（新浪）交易日历；若无法确认当天是否为交易日，简报和盘中监控会保守跳过，并每天通知管理员一次。
- **高效缓存**: 资产名称和历史数据均有缓存机制，最大限度减少API调用。
- **健壮性设计**: 包含随机延迟、请求间隔、失败重试与管理员警报等多种机制。
- **Docker化**: 提供优化的 `Dockerfile` 和 `docker-compose.yml`，实现一键启动。
- **CI/CD**: 集成 GitHub Actions，测试通过后自动构建并推送多架构镜像到 GHCR。

## 🤖 机器人命令

- `/start` - 开始使用机器人。
- `/help` - 获取帮助信息。
- `/briefing on|smart|off` - 设置每日收盘前简报（`on` 每日推送、`smart` 静默巡检仅达标/异常才推、`off` 关闭）。
- `/task` - 查看自己的当前或最近一次后台任务及进度。
- `/cancel` - 取消自己的当前后台任务，也可使用任务消息中的取消按钮。

### Opportunity Monitor 命令

- `/addop <asset_code> [benchmark_code] [min_score]` - 添加机会监控；例如 `/addop 515180 000922 70`，或直接使用内置预设 `/addop 008163` / `/addop 008163 70`（支持场外联接基金自动映射目标 ETF 行情代理，支持 `SPCLLHCP`、`H30269` 等非纯数字基准代码）。
- `/delop <id>` - 确认后删除机会监控及其历史快照。
- `/oplist` - 分页浏览规则卡片，直接查询、暂停/恢复、修改阈值和删除。
- `/opon <id>` / `/opoff <id>` - 开启 / 关闭机会监控。
- `/opcheck [id]` - 查询评分摘要，点击“完整明细”展开同次计算的快照，或点击“查看图表”生成诊断图；估值和国债数据遵守缓存 TTL。按 ID 可查询暂停规则，不带 ID 时只查询启用规则。
- `/opchart <id>` - 按需生成单标的诊断图表卡片（含近 3~5 年前复权走势与对数趋势通道、一维关键价位标尺及因子得分拆解；复用长历史缓存，历史不足 2 年时自动降级展示均线）。
- `/opthreshold <id> <score>` - 将规则告警阈值改为 0–100 的任意分数（可含小数），保留监控状态和历史。

修改阈值本身不发送告警，后续仍遵循跨阈值或等级升级的触发条件。手动查询和每日简报只更新展示结果，不推进盘中告警基线；创建或恢复规则会同时初始化展示结果与告警基线。

规则卡片和查询按钮只允许原用户在仍具有白名单权限时操作。卡片显示最近一次观测的评分；手动查询后返回新的摘要，包含分项评分、数据质量和数据日期。批量查询单条失败不影响后续规则，可点击“重试本条”。展开完整明细读取已持久化的原始快照，不重新请求行情；删除规则后，对应的旧明细按钮会提示结果已删除。

### 后台任务

手动查询、添加规则、恢复监控及管理员代理状态查询在后台执行，慢数据源不会占住其他命令的处理队列。手动后台任务最多同时运行 2 个，排队和运行合计最多 20 个；每位用户同时只允许一个耗时任务，重复提交会提示等待或取消。暂停、修改阈值、删除确认和帮助等轻量操作仍直接处理。

任务消息显示当前阶段及取消入口。取消会停止后续处理，不再保存或推送未完成部分的规则和机会快照；已完成的结果及历史数据缓存保留。AKShare 调用在最多 4 个独立工作进程中运行；超时或取消会终止并回收对应进程，释放实际执行容量。每次调用包含启动进程和导入数据源库的开销，排队与执行共用超时预算。任务记录仅保留在内存中，服务重启后不自动续跑；旧取消按钮不会影响新任务。

编辑、暂停或删除规则会使其正在计算的旧结果失效，旧任务不会覆盖新的规则状态。添加规则完成初始评分后才写入数据库，取消不会留下尚未完成的规则；恢复监控也会在写入前重新核对规则状态。升级时会为规则增量增加所需字段，已有规则及快照继续保留。首次迁移独立告警基线时使用已有的最近评分和等级，此后手动查询不会覆盖告警基线。

### (管理员命令)

- `/add_w <user_id>` - 添加用户到白名单。
- `/del_w <user_id>` - 从白名单移除用户。
- `/list_w` - 查看白名单列表（会显示简报开启状态）。
- `/refresh` - 清空历史数据与失败冷却缓存。
- `/proxy_status [refresh]` - 查看或刷新付费 proxy 健康状态。

## ⚙️ 配置

通过在项目根目录创建 `.env` 文件来配置机器人。

Docker 部署请保留 `.env.example` 中的 `DB_FILE=/app/data/rules.db`，确保数据库写入持久化卷。本地直接运行时可改为 `DB_FILE=rules.db`。

### 基础配置

| 环境变量         | 描述                               | 示例值                                     |
| ---------------- | ---------------------------------- | ------------------------------------------ |
| `TELEGRAM_TOKEN` | **必需**. Telegram Bot Token.      | `123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11` |
| `ADMIN_USER_ID`  | **必需**. 你的 Telegram User ID.   | `123456789`                                |

### 监控参数配置

| 环境变量                      | 描述                               | 默认值 |
| ----------------------------- | ---------------------------------- | ------ |
| `CHECK_INTERVAL_SECONDS`      | 启用盘中监控时的规则检查间隔（秒）。 | `60`   |
| `ENABLE_INTRADAY_MONITOR`     | 是否启用盘中循环及自动告警；场外联接基金建议关闭，场内 ETF 可开启。 | `false` |
| `RSI_PERIOD`                  | Opportunity 的 RSI 技术因子周期。 | `6`    |
| `TECHNICAL_HISTORY_DAYS`      | 获取 MA200 / 52 周指标、5 年对数趋势通道与 `/opchart` 的自然日窗口（默认即可开箱使用趋势高位提示，无需开启研究开关）。旧版 `.env` 若显式写了 `550`（且关闭回撤诊断），升级后建议删除该行或改为 `1800`。 | `1800` |
| `ENABLE_DRAWDOWN_DIAGNOSTICS` | 是否启用回撤与历史最大回撤研究诊断指标（不改变 V2 决策）。 | `false` |
| `ENABLE_DRAWDOWN_SHADOW`      | 是否计算影子候选模型 `v2_dd_15_10_v1`（需同时开启回撤诊断，仅记录不告警）。 | `false` |
| `DRAWDOWN_HISTORY_DAYS`       | 回撤分位（3 年参考）与历史最大回撤所需的长历史自然日窗口。 | `1800` |
| `CHART_FONT_PATH`             | 可选：指定诊断图表使用的中文字体文件路径（默认自动探测系统 CJK 字体，Docker 镜像内置文泉驿正黑）。 | 空 |
| `OPPORTUNITY_ACTIVE_MODEL`    | 激活的评分模型（默认 `v2`；仅在研究通过且人工审批后显式切换候选模型，未知值拒绝启动）。 | `v2` |

### 高级配置

| 环境变量                   | 描述                                                         | 默认值     |
| -------------------------- | ------------------------------------------------------------ | ---------- |
| `REQUEST_INTERVAL_SECONDS` | 每个API请求之间的固定间隔时间（秒），用于防止接口限制。     | `1.0`      |
| `FETCH_FAILURE_THRESHOLD`  | 连续获取数据失败多少次后，向管理员发送一条警报通知。         | `5`        |
| `DAILY_BRIEFING_TIMES`      | 每日简报的发送时间 (上海时间, 24小时制)。支持多个，用逗号分隔；留空可全局关闭。 | `14:50` |
| `FETCH_RETRY_ATTEMPTS` | 获取数据失败后的重试次数。     | `3`      |
| `FETCH_RETRY_DELAY_SECONDS`  | 每次重试之间的等待时间（秒）。         | `5`        |
| `AKSHARE_CALL_TIMEOUT_SECONDS` | 单次 AKShare 调用的排队、进程启动及执行总时限；超时回收进程后进入已有 retry/fallback。 | `15` |
| `AKSHARE_PROXY_CALL_TIMEOUT_SECONDS` | proxy 模式下 EastMoney 调用的总时限；超时会回收工作进程。 | `300` |
| `HISTORY_FAILURE_COOLDOWN_MINUTES` | 历史数据连续失败后的冷却时间，避免监控循环重复请求。 | `30` |
| `AKSHARE_PROXY_BALANCE_CACHE_MINUTES` | 付费 proxy 余额检查的内存缓存时间。 | `30` |
| `AKSHARE_PROXY_LOW_BALANCE_THRESHOLD` | 正数余额预警阈值；`0` 仅在余额非正或无效时告警。 | `0` |
| `VALUATION_CACHE_HOURS` | 同一 benchmark 的估值缓存时间。 | `12` |
| `BOND_CACHE_HOURS` | 所有规则共享的中国十年期国债缓存时间。 | `12` |
| `ETF_HOLDINGS_CACHE_DAYS` | 非中证基准的 ETF 持仓结构缓存天数。 | `14` |
| `VALUATION_STALE_MAX_TRADING_DAYS` | 估值日期超过该交易日数后降级为 WATCH。 | `3` |
| `VALUATION_PERCENTILE_MIN_OBS` | 启用历史估值分位所需的最少样本数。 | `252` |
| `VALUATION_PERCENTILE_MIN_SPAN_YEARS` | 启用成熟历史估值分位所需的最短实际历史跨度（年）。 | `2.0` |
| `VALUATION_PERCENTILE_LOOKBACK_YEARS` | 估值分位回看年数。 | `5` |
| `CSI_DIVIDEND_YIELD_FIELD` | 评分使用 `股息率1` 或 `股息率2`。 | `股息率2` |
| `OPPORTUNITY_ALERT_THRESHOLD` | `/addop` 未指定阈值时使用的告警阈值。 | `60` |
| `MIN_VALUATION_SCORE_FOR_OPPORTUNITY` | 达到 MODERATE 及以上所需的估值最低分（有效范围 `0`–`45`；旧版 V1 上限为 `50`）。 | `18` |
| `OPPORTUNITY_ALERT_COOLDOWN_MINUTES` | 普通机会告警冷却时间。 | `240` |
| `OPPORTUNITY_MAX_ALERTS_PER_DAY` | 每条机会规则每日普通告警上限；等级升级可覆盖。 | `1` |

场外联接基金的默认模式是 `ENABLE_INTRADAY_MONITOR=false`：不会注册 60 秒循环任务，仅在 14:50 简报或手动 `/opcheck` 时计算。场内 ETF 需要盘中告警时将该开关设为 `true`。简报还需用户执行一次 `/briefing on`（每日都推）或 `/briefing smart`（静默巡检：每天更新数据但只在达标或异常时推送）。

创建规则后会显示盘中告警、每日简报的实际开关和发送安排。未订阅简报时，可点击“开启每日简报”；只有创建该规则的白名单用户可操作该按钮。两种推送均未启用时会明确提示“当前仅支持手动查询”。管理员未配置有效简报时间时不会显示启用按钮。

实时行情最多允许落后 5 分钟；午休和收盘后分别以 11:30、15:00 为新鲜度参照，非交易时段报价不参与技术评分。过期或不可用的报价会回退到已确认的 qfq 历史收盘，并注明原因和历史价格日期。历史数据必须覆盖到前一交易日；末日过旧、日期重复或未来日期的数据不参与技术评分，也不会拼接当天报价。今天的日线允许尚未发布，交易日历无法确认历史新鲜度时安全降级。每日简报在实时行情失败时仍尝试生成降级结果，单条规则失败会显示重试命令，不影响其他规则。

盘中等级升级仅在超过当天已通知的最高等级时才能突破普通告警限制；回落后重返已通知等级不会重复发送升级告警。当天最高等级从持久化告警快照读取，重启后仍有效。

Opportunity Score 采用实证校验的 **6 因子正交评分模型**（总分 100）：
- **估值（45 分）**：股息率 20、股息率—国债利差 / 比值 15、PB 估值 10。
- **长期（25 分）**：MA200 偏离 25。
- **战术（20 分）**：RSI14 20。
- **拥挤风控（10 分）**：20/120 日成交额量比拥挤度 10。当交易拥挤度 `>= 1.60x`（拥挤过热）时，最高机会等级封顶降级为 `MODERATE`；并展示相对上次快照的评分变化归因。
- **每日简报优先级速览与高位风险提示**：每日 14:50 简报顶部按评分从高到低展示优先级排序与 Smart DCA 参考定投倍数（`0.5x` ~ `3x`）；当处于低估值（估值分 `<= 10` 或股息率分位 `< 15%`）或均线高偏离（`MA200 >= +10%`）叠加拥挤过热（`>= 1.60x`），或低估高偏离总分 `< 25` 时，自动提示暂停定投、注意回撤或评估分批止盈；当 `MA200 >= +10%` 且近 5 年因果对数趋势通道 `Z >= +1.0σ` 时，额外给出 `STRETCHED_HIGH` 趋势高位区提示（建议暂停定投、等回落再补，不建议卖出底仓）。

可使用历史回放脚本对 6 因子评分及分档智能定投（Smart DCA）进行实证检验，或通过 CSV 脚本导入理杏仁等历史估值解锁 5 年分位：

```bash
python scripts/analyze_scoring.py --asset 515180 --benchmark 000922 --db /app/data/rules.db
python scripts/analyze_scoring.py --asset 515180 --benchmark 000922 --danjuan-code SH000922 --price-source nav
python scripts/import_valuation_csv.py --csv history.csv --benchmark SPCLLHCP --db /app/data/rules.db
```

回放从数据库已有的 CSI 估值和 CN10Y 历史起步，默认只获取适合历史研究且价格基准稳定的 `hfq` 日线；`--price-adjust qfq` 可用于和运行时对照诊断，但 qfq 会在后续公司行动后重述历史价格。回放只输出分数分布、相关性和 forward-return 描述，不会修改运行时权重。

Opportunity 监控始终使用前复权（`qfq`）价格。原始价格仅可用于展示或数据源诊断，不参与 MA200、RSI14 或拥挤度评分。

### 可选的同花顺官方 REST API（`MARKET_DATA_PROVIDER=hithink`）

如需停用付费 `akshare-proxy-patch`，可将行情数据源切换为同花顺官方 REST API（仅使用纯 `requests` GET JSON，不依赖 Node CLI / MCP / DuckDB）：

- `MARKET_DATA_PROVIDER=hithink`（默认仍为 `akshare`）。
- 必须设置 `HITHINK_API_KEY` 或显式指定 `HITHINK_API_KEY_FILE`（严禁提交 Key；日志、异常和状态输出均不打印 Key）。
- 启用 `hithink` 后，启动阶段会自动跳过 `akshare-proxy-patch` 安装与余额检查，`/proxy_status` 显示当前数据源状态且不误报代理异常。
- 接管范围：ETF 前复权日线（固定近 5 个自然年窗口，自动裁剪避免 `code=1003`）、A 股前/后复权日线（近 10 个自然年窗口）、标的中文名解析（按 `thscode` + `asset_type` 精确匹配）；盘中实时报价固定使用腾讯 `qt.gtimg.cn`（不回退新浪，不使用同花顺 snapshot 时间戳）。
- 保持不变：交易日历（新浪 `calendar_trade_date_hist_sina`）、宽基指数（`index_zh_daily_sina`）、中证估值、10 年国债及 ETF 持仓（`fund_portfolio_hold_em`，14 天缓存）。
- 本地历史缓存在内存与 SQLite 中按来源（`akshare` / `hithink`）和窗口层级隔离，新数据通过日期覆盖与完整性校验后才原子替换旧缓存。

### 可选的东方财富代理

项目默认锁定 AKShare `1.20.78`。如果部署环境频繁触发东方财富限流，可安装并显式开启 `akshare-proxy-patch`：

- `ENABLE_AKSHARE_PROXY_PATCH=false`：默认关闭。
- 开启时必须设置 `AKSHARE_PROXY_AUTH_TOKEN`；`AKSHARE_PROXY_AUTH_IP` 默认是服务商文档中的 `101.201.173.125`，这里只填写 IP，不要填写端口。token 只放在部署环境，不要提交到仓库。
- `AKSHARE_PROXY_HOOK_DOMAINS` 只列出需要代理的东方财富域名；新浪、中证、ChinaBond 请求不经过这个补丁。
- 按服务商官方示例默认 `AKSHARE_PROXY_RETRY=30`，并强制 `fast=False`；重试次数可配置，失败请求的计费规则以服务商当前条款为准。
- 启动时会先检查余额；只有有限正数余额才安装补丁。余额不足、响应无效或无法验证时，Bot 继续以安全降级模式启动并只通知管理员。补丁未在启动时安装时，后续充值需要重启 Bot；已安装的进程可在余额缓存过期后自动恢复 qfq 请求。
- proxy 模式下，股票和不复权历史先尝试新浪；前复权 ETF 每日只请求一次 EastMoney。历史失败、估值和国债快照均有缓存，监控循环不会每 60 秒重复调用。
- `fund_name_em()` 使用 `.js` 资源，而补丁会明确绕过 `.js`/`.html`；proxy 模式不调用它，ETF 名称回退为代码，避免产生未代理请求。

补丁会在主程序导入 AKShare 前安装；补丁包不可用或凭据缺失会让启动失败。它是第三方付费代理服务，不是 AKShare 官方组件。请避免在日志、命令行和仓库中暴露长期 token。

余额查询目前由服务商通过 **HTTP** 提供，并把可重复使用的 token 放在 URL 中。因此网络中间设备、服务商访问日志和反向代理理论上都可能看到 token。仅在信任网络路径并接受该风险时启用；代码和通知不会记录 URL、响应正文或 token。如果服务商以后提供 HTTPS 并支持 header/body 凭据，应立即优先迁移到该方式。

## 🚀 部署与运行

**数据库与升级提示**: 不要删除或重新创建旧的数据库文件 (`./data/rules.db`)。启动时会通过 `CREATE TABLE IF NOT EXISTS` 和增量字段迁移创建 Opportunity 表，原 `rules` / `whitelist` 数据及已有 Opportunity 数据都会保留。

1.  **安装 Docker 和 Docker Compose**。
2.  **克隆本仓库**。
3.  **创建并配置 `.env` 文件**。
4.  **首次部署准备数据目录**（镜像使用固定的 `appuser` UID/GID `10001:10001`）:
    ```bash
    mkdir -p data
    sudo chown -R 10001:10001 data
    chmod 700 data
    ```
5.  **启动机器人**:
    ```bash
    docker-compose up -d --build
    ```
6.  **查看日志**: `docker-compose logs -f`
7.  **停止服务**: `docker-compose down`

已有部署升级到固定 UID 镜像时，只需迁移一次数据目录所有权；不要删除 `rules.db`:

```bash
docker compose down
sudo chown -R 10001:10001 ./data
docker compose up -d --build
```

应用在打开 SQLite 前会检查 `/app/data` 是否存在且可写；权限不匹配会立即报错，并提示将 bind-mounted 目录所有权改为 `10001:10001`，不会静默切换到其他数据库路径，也不会在容器内替宿主机执行 `chmod`/`chown`。

### 升级与配置迁移（6 因子模型）

从旧版 V1（估值满分 50）升级到 6 因子正交模型（估值满分 45，默认门槛由 `20` 调整为 `18` 以保持 40% 比例）时，请按 `.env` 中 `MIN_VALUATION_SCORE_FOR_OPPORTUNITY` 的旧配置值处理：

- **未显式设置**：自动使用新默认值 `18`，无需修改。
- **已设为 `0`–`45`（含旧默认值 `20`）**：可直接通过启动校验并正常运行；如需保持与旧版一致的估值门槛比例，可按 `× 45 / 50` 折算（例如 `20` → `18`、`30` → `27`）。
- **已设为 `46`–`50`**：由于 6 因子模型估值总分上限已由 `50` 收紧为 `45`，继续保留 `46`–`50` 会在启动校验时报错退出（`validate_config()` 返回码 1）。请在升级重启前将该值下调至 `<= 45`（按 `× 45 / 50` 折算，如 `46` → `41.4`、`50` → `45`，或直接删除该行使用默认值 `18`）。
- **其他兼容说明**：旧 `.env` 中遗留的 `SCORING_MODEL=v1` 或 `v2` 会被安全忽略并在启动日志中提示；升级旧 SQLite 数据库后，首次有效的盘中监控评分会静默建立 6 因子模型告警基线，不触发跨模型误告警。

### 升级与配置说明（回撤研究诊断与影子评分）

- **默认完全兼容**：`ENABLE_DRAWDOWN_DIAGNOSTICS=false` 与 `ENABLE_DRAWDOWN_SHADOW=false` 默认关闭；关闭时不增加长历史请求、不改变任何 V2 评分、等级、Smart DCA 或告警行为。
- **迁移安全**：数据库升级时会在 `opportunity_snapshots` 增量新增可空的回撤诊断与影子评分字段，保留全部历史规则与快照，旧快照继续按 V2 原样展示。
- **启用方式**：如需开启灰度诊断与影子评分记录（仍不影响生产 V2 决策与推送触发），可在 `.env` 中设置：
  ```dotenv
  ENABLE_DRAWDOWN_DIAGNOSTICS=true
  ENABLE_DRAWDOWN_SHADOW=true
  DRAWDOWN_HISTORY_DAYS=1800
  ```
- **激活门控与回滚**：生产默认保持 `OPPORTUNITY_ACTIVE_MODEL=v2`。仅在研究决策为 `GO`、完成连续至少 **20 个交易日** 的线上真实影子对照（可用性、请求成本、无误报）并获得人工明确批准后，才可切换 `OPPORTUNITY_ACTIVE_MODEL`（如 `v2_dd_15_10_v1`）。切换或回滚 `OPPORTUNITY_ACTIVE_MODEL=v2` 后，系统将在首次有效盘中监控时静默重建告警基线，不因模型切换触发误告警，且完整保留历史 V2 快照。
- **详情展示示例**（开启诊断与影子评分后，`/opcheck` 完整明细末尾新增研究块）：
  ```text
  📉 回撤与风险（研究指标）
  近60/120/252交易日当前回撤：6.2% / 10.4% / 15.0%
  近3年历史最大回撤：27.3%（2024-02-05 → 2024-09-10；截至 2026-12-07 上一有效收盘，仅作历史风险参考）
  252日回撤历史分位：88%（756个历史观测；含252日预热）
  回撤口径：前复权实时价（qfq）；截至 2026-12-08
  研究评分：V2 66.0 / 候选 v2_dd_15_10_v1 70.0（仅验证，不作为操作信号）
  ```

## Database backup

`/app/data/rules.db` 保存逐渐累积的本地历史，包括 CSI 估值、中国十年期国债、Opportunity 快照和历史规则数据。升级或迁移权限前请先备份该文件。在运行中备份时请使用 SQLite `backup` API / `sqlite3 .backup`，或先停止 Bot 再复制数据库；不要在可能写入时直接复制 `rules.db`。机器人不会在应用内自动执行备份。

## 数据源与风险说明

- ETF / 股票价格：默认 `akshare`（EastMoney → 新浪 fallback；proxy 开启后，股票或不复权历史优先使用新浪，前复权 ETF 通过 EastMoney 获取）；可选 `MARKET_DATA_PROVIDER=hithink`（同花顺官方 REST API，ETF 近 5 年 / A 股近 10 年前复权日线）。盘中实时报价优先腾讯 `qt.gtimg.cn`（`hithink` 模式不回退新浪）。历史请求按日且按来源隔离缓存。
- CSI / 非中证基准估值：默认通过 AKShare 获取中证指数估值（PE1/PE2、股息率1/股息率2）；预设中证红利基准（`000922` / `930955` / `H30269` / `000015`）会自动通过代表 ETF 持仓免费补充当日 `PB`，使 V2 评分满 100 分同口径对齐；对未在中证收录的标普红利低波50（`SPCLLHCP`，对应 `008163` / `515450`）等基准，免费通过目标 ETF 全持仓结合腾讯行情加权计算股息率、PE 与 PB，并支持通过 `scripts/import_valuation_csv.py` 导入历史估值。
- China 10Y：优先 ChinaBond（`bond_china_yield`），失败时使用 Sina fallback。

中证估值接口只保证近期数据。Bot 不假设首次运行拥有 5 年历史，而是将上游返回的数据持久化并在后续运行中累积本地历史。

资产与 benchmark 的对应关系由用户在 `/addop` 中指定，Bot 只验证两端数据可用，不验证基金实际跟踪关系。错误配对会让估值分数失去意义，请以基金合同或管理人资料为准。

首次部署可运行 `python scripts/verify_data_sources.py` 验证实时数据源；启用 proxy 后可用 `python scripts/verify_data_sources.py --proxy-only --timeout 300` 逐个验证可 hook 的 EastMoney 接口。proxy smoke 会阻断补丁自带的目标域名直连 fallback，确保显示 `route=PATCH` 时请求确实由代理返回。普通 CI 不访问真实 AKShare，只有设置 `RUN_LIVE_AKSHARE_TESTS=1` 才执行 live smoke test。

Opportunity Score 是量化监控信号，不是投资建议，也不预测市场底部。
