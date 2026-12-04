# AGENTS.md — 项目协作与架构约束

本文件供人类开发者与 AI 编码代理在修改 `shopify-local-warehouse` 时遵循。

## 1. 核心架构红线

- **仅使用 Shopify GraphQL Admin API**：默认版本 `2026-10`（通过 `.env` 的 `SHOPIFY_API_VERSION` 配置），严禁引入已废弃的 REST Admin API。
- **鉴权双模式不可破坏**：
  - 模式 A（优先）：`SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET`，调用 `POST https://{shop_domain}/admin/oauth/access_token`（`grant_type=client_credentials`，**严禁传 `scope` 参数**），缓存令牌并在到期前 10 分钟自动刷新。
  - 模式 B（兼容）：静态 `SHOPIFY_ACCESS_TOKEN`（`shpat_...`），直传 `X-Shopify-Access-Token` 请求头。
- **Windows 本地代理兼容**：所有新建的 `httpx.Client` 必须显式设置 `trust_env=True`，自动继承系统 `HTTP_PROXY` / `HTTPS_PROXY`。
- **单文件列式数仓**：所有本地分析数据存入 `data/warehouse.duckdb`（DuckDB），不引入常驻数据库进程或外部服务端口。
- **幂等与水位线**：原始表均以业务主键通过 `INSERT OR REPLACE` 写入，增量化查询采用 `updated_at:>='...'` 结合 `sync_state` 表保证零漏单、可重跑。
- **外部 CSV 安全兜底**：即使用户未放置 `imports/sku_costs.csv` 或 `imports/ad_spend.csv`，`ext_sku_costs` 与 `ext_ad_spend` 也必须存在且下游三大视图（`v_daily_pnl`、`v_sku_performance`、`v_channel_cohort`）不得报错。
- **数据最小化与防泄密**：
  - `raw_customers` 仅存储脱敏后的分析统计字段（不落库邮箱、手机号、详细门牌地址）。
  - 严禁提交 `.env`、`data/*.duckdb*`、`data/.token_cache.json`、`imports/*.csv`（仅保留 `imports/templates/*.csv` 与 `.env.example`）。

## 2. 目录结构约定

```text
shopify-local-warehouse/
├── src/shopify_warehouse/
│   ├── config.py          # pydantic-settings 配置与路径管理
│   ├── auth.py            # 双模式鉴权与 24h 令牌自动刷新缓存
│   ├── graphql_client.py  # httpx(trust_env=True)、throttleStatus 限流、指数退避重试
│   ├── extractor.py       # GraphQL 游标分页与增量拉取（Orders/Products/Customers）
│   ├── loader.py          # DuckDB 建表、幂等 Upsert、水位线与外部 CSV 导入
│   ├── views.py           # 内置 SQL 视图（v_daily_pnl / v_sku_performance / v_channel_cohort）
│   └── cli.py             # typer + rich CLI（sync / import-csv / report / sql）
├── imports/templates/     # 外部 CSV 模板（允许入库）
├── data/                  # 运行时 DuckDB 与令牌缓存（已 gitignore）
└── tests/                 # 全离线 pytest 单元测试（MockTransport + 临时 DuckDB）
```

## 3. 依赖管理、测试与提交流程

- **依赖管理**：统一使用 `uv`（项目级 `.venv` + `pyproject.toml` + `uv.lock`），严禁执行全局 `pip install`。
  - 安装/同步依赖：`uv sync`
  - 新增依赖：`uv add <package>`（须先获明确确认）
- **开发与质检**：
  - 修改代码或 SQL 视图后，必须运行全量测试：`uv run pytest`
  - 所有单元测试必须 100% 离线可复现（使用 `httpx.MockTransport` 与 `tmp_path`），不得请求真实 Shopify 生产店铺，不得写入工作区 `data/warehouse.duckdb`。
- **提交前检查**：
  - 执行 `git status`，确认暂存区不含 `.env`、真实 `.csv` 或 `.duckdb` 文件；
  - 确认 `uv run pytest` 全绿后再执行 `git commit`。
