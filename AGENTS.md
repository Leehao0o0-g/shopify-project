# AGENTS.md — 项目协作与架构约束

本文件供人类开发者与 AI 编码代理在修改 `shopify-local-warehouse` 时遵循。

## 1. 双机 Antigravity 自动对齐铁律

- **共享大脑定位规则**：优先读取系统环境变量 `$env:ZDH_BRAIN_DIR`；未设置时依次探测本机 Google Drive 挂载目录下的 `Zidonghua_Brain`（如 `G:\我的云端硬盘\Zidonghua_Brain` / `G:\My Drive\Zidonghua_Brain` / `$env:USERPROFILE\Google Drive\Zidonghua_Brain`），暂未挂载时回退 `$env:USERPROFILE\Zidonghua_Brain`。
- **【上机开工必读】**：每次开启新会话、换机或接手任务前，必须自动读取共享大脑中的 `01_WORKSPACE_MAP.md` 与 `02_HANDOFF_LOG.md` 最新一条交接记录，核对各仓分支、最新 Commit 与未完待办后再开工；换机首开推荐先执行主控仓的 `scripts\up-work.ps1`。
- **【下机收工必写】**：每次完成重要提交或用户发出“下机交接”指令时，运行主控仓的 `scripts\down-work.ps1`（或同步更新共享大脑的 `01_WORKSPACE_MAP.md` 与 `02_HANDOFF_LOG.md`），记录当前时间戳、电脑标识 `$env:COMPUTERNAME`、当前分支与最新 Commit、未完待办与下一台电脑接手动作。
- **【网盘同步安全红线】**：严禁把任何代码库 `.git`、实时运行态 `.sqlite`/`.duckdb`、`.env`、真实密钥/Token 或大体积 `.mp4`/`.xlsx` 直接放进网盘目录；跨机共享数据仅通过 `03_DATA_VAULT/` 的安全在线快照（`db_snapshots/`）与业务账本（`invite_ledger/`、`finance_csv/`）中转；严禁触碰商业隔离版 `Zidonghua-RPA-Commercial`；严禁直接向 `main` 提交或推送（全仓已装 `pre-push` 锁，走功能分支 + GitHub Squash and merge）。

## 2. 核心架构红线

- **仅使用 Shopify GraphQL Admin API**：默认版本 `2026-10`（通过 `.env` 的 `SHOPIFY_API_VERSION` 配置），严禁引入已废弃的 REST Admin API。
- **鉴权双模式不可破坏**：
  - 模式 A（优先）：`SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET`，调用 `POST https://{shop_domain}/admin/oauth/access_token`（`grant_type=client_credentials`，**严禁传 `scope` 参数**），缓存令牌并在到期前 10 分钟自动刷新。
  - 模式 B（兼容）：静态 `SHOPIFY_ACCESS_TOKEN`（`shpat_...`），直传 `X-Shopify-Access-Token` 请求头。
- **Windows 本地代理兼容**：所有新建的 `httpx.Client` 必须显式设置 `trust_env=True`，自动继承系统 `HTTP_PROXY` / `HTTPS_PROXY`。
- **单文件列式数仓**：所有本地分析数据存入 `data/warehouse.duckdb`（DuckDB），不引入常驻数据库进程或外部服务端口。`data/warehouse.duckdb` 严禁直接放入网盘同步目录，跨机流转仅允许在 DuckDB 无锁状态下通过主控仓 `scripts\down-work.ps1` 生成安全快照存至共享大脑 `03_DATA_VAULT/db_snapshots/`。
- **幂等与水位线**：原始表均以业务主键通过 `INSERT OR REPLACE` 写入，增量化查询采用 `updated_at:>='...'` 结合 `sync_state` 表保证零漏单、可重跑。
- **外部 CSV 安全兜底**：即使用户未放置 `imports/sku_costs.csv` 或 `imports/ad_spend.csv`，`ext_sku_costs` 与 `ext_ad_spend` 也必须存在且下游四大视图（`v_daily_pnl`、`v_sku_performance`、`v_channel_cohort`、`v_weekly_cohort`）不得报错。
- **数据最小化与防泄密**：
  - `raw_customers` 仅存储脱敏后的分析统计字段（不落库邮箱、手机号、详细门牌地址）。
  - 严禁提交 `.env`、`data/*.duckdb*`、`data/.token_cache.json`、`imports/*.csv`（仅保留 `imports/templates/*.csv` 与 `.env.example`）。

## 3. 目录结构约定

```text
shopify-local-warehouse/
├── src/shopify_warehouse/
│   ├── config.py          # pydantic-settings 配置与路径管理
│   ├── auth.py            # 双模式鉴权与 24h 令牌自动刷新缓存
│   ├── graphql_client.py  # httpx(trust_env=True)、throttleStatus 限流、指数退避重试
│   ├── extractor.py       # GraphQL 游标分页与增量拉取（Orders/Products/Customers）
│   ├── loader.py          # DuckDB 建表、幂等 Upsert、水位线与外部 CSV 导入
│   ├── views.py           # 内置四大 SQL 视图（v_daily_pnl / v_sku_performance / v_channel_cohort / v_weekly_cohort）
│   └── cli.py             # typer + rich CLI（sync / import-csv / report / sql）
├── imports/templates/     # 外部 CSV 模板（允许入库）
├── data/                  # 运行时 DuckDB 与令牌缓存（已 gitignore）
└── tests/                 # 全离线 pytest 单元测试（MockTransport + 临时 DuckDB）
```

## 4. 依赖管理、测试与提交流程

- **依赖管理**：统一使用 `uv`（项目级 `.venv` + `pyproject.toml` + `uv.lock`），严禁执行全局 `pip install`。
  - 安装/同步依赖：`uv sync`
  - 新增依赖：`uv add <package>`（须先获明确确认）
- **开发与质检**：
  - 修改代码或 SQL 视图后，必须运行全量测试：`uv run pytest`
  - 所有单元测试必须 100% 离线可复现（使用 `httpx.MockTransport` 与 `tmp_path`），不得请求真实 Shopify 生产店铺，不得写入工作区 `data/warehouse.duckdb`。
- **提交前检查**：
  - 执行 `git status`，确认暂存区不含 `.env`、真实 `.csv` 或 `.duckdb` 文件；
  - 确认 `uv run pytest` 全绿后再执行 `git commit`。
