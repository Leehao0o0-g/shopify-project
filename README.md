# Shopify Local Warehouse（本地轻量免费数仓与 SQL 分析管道）

一套 **100% 本地免费运行、零常驻服务、零端口占用** 的 Shopify 数据仓库与财务/运营 SQL 分析管道：

- **数仓引擎**：[DuckDB](https://duckdb.org/) 单文件列式 OLAP 引擎（`data/warehouse.duckdb`），秒级聚合百万行订单，可直接被 DBeaver 等工具只读连接。
- **官方最新接口**：严格使用 **Shopify GraphQL Admin API `2026-10`**，内置 `extensions.cost.throttleStatus` 积分限流休眠与 429 / 5xx / 网络抖动指数退避重试。
- **双模式鉴权**：原生支持 **2026 Dev Dashboard 新规（Client Credentials Grant，24 小时令牌提前 10 分钟自动刷新）** 与 **Legacy Custom App 静态令牌**。
- **Windows 代理友好**：`httpx` 默认开启 `trust_env=True`，自动继承系统 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量。
- **真实净利核算**：将 Shopify 订单/退款/库存与本地 `imports/sku_costs.csv`（采购与运费）和 `imports/ad_spend.csv`（TikTok / Meta / Google 广告费）自动融合，一键输出每日真实净利润、SKU 毛利与渠道复购。

---

## 1. 快速上手

### 环境准备（Python 3.11+ 与 uv）

```powershell
# 1. 进入项目目录并创建本地 .venv 安装全部依赖
cd <你的项目目录>\shopify-local-warehouse
uv sync

# 2. 复制环境变量模板并填写真实店铺凭证
Copy-Item .env.example .env
```

> 若未将 `uv` 加入系统 `PATH`，可直接使用 `%USERPROFILE%\.local\bin\uv.exe sync`（PowerShell 中为 `$env:USERPROFILE\.local\bin\uv.exe sync`），或通过 `.venv\Scripts\python.exe -m shopify_warehouse ...` 运行。

### 常用命令一览

```powershell
# 1. 增量同步订单、商品/变体与客户（自动记录水位线并刷新 CSV 与视图）
uv run python -m shopify_warehouse sync

# 仅全量重拉，或指定起始日期重拉
uv run python -m shopify_warehouse sync --full-refresh
uv run python -m shopify_warehouse sync --since 2026-11-01

# 2. 单独导入本地成本与广告花费 CSV（放入 imports/sku_costs.csv 与 imports/ad_spend.csv）
uv run python -m shopify_warehouse import-csv

# 3. 终端查看经营报表（pnl / sku / channel / weekly / all），并可选导出 CSV
uv run python -m shopify_warehouse report
uv run python -m shopify_warehouse report pnl --limit 30 --export data/exports/daily_pnl.csv
uv run python -m shopify_warehouse report weekly --limit 30
uv run python -m shopify_warehouse report all --export data/exports

# 4. 直接对本地 DuckDB 执行任意自定义 SQL
uv run python -m shopify_warehouse sql "SELECT * FROM v_daily_pnl LIMIT 14"
```

---

## 2. 环境变量说明（`.env`）

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `SHOPIFY_SHOP_DOMAIN` | 同步时必填 | — | 店铺主域名，例如 `your-store.myshopify.com`（自动清理协议头与斜杠） |
| `SHOPIFY_API_VERSION` | 否 | `2026-10` | Shopify GraphQL Admin API 版本 |
| `SHOPIFY_CLIENT_ID` | 模式 A 必填 | — | 2026 Dev Dashboard 应用 Client ID（与 Secret 同时配置时优先启用模式 A） |
| `SHOPIFY_CLIENT_SECRET` | 模式 A 必填 | — | 2026 Dev Dashboard 应用 Client Secret（令牌自动缓存至 `data/.token_cache.json`，到期前 10 分钟自动刷新） |
| `SHOPIFY_ACCESS_TOKEN` | 模式 B 必填 | — | Legacy Custom App 静态令牌（`shpat_...`），未配置模式 A 时自动生效 |
| `WAREHOUSE_DB_PATH` | 否 | `data/warehouse.duckdb` | DuckDB 本地数仓文件路径 |
| `IMPORTS_DIR` | 否 | `imports` | 外部成本与广告账单 CSV 目录 |
| `PAYMENT_FEE_RATE` | 否 | `0.029` | 支付通道比例费率（无量纲，乘在**已折成 USD** 的营收上） |
| `PAYMENT_FIXED_FEE_USD` | 否 | `0.30` | 支付通道单笔固定费用（**已是 USD**，不乘汇率） |
| `SHOP_CURRENCY_TO_USD_RATE` | 否 | `1.0` | 店铺原币兑美元汇率，**必须 > 0**。只折算 Shopify `shopMoney`；美元店保持 `1.0` |
| `GRAPHQL_MIN_AVAILABLE_POINTS` | 否 | `200` | GraphQL 剩余积分低于该阈值时按 `restoreRate` 自动休眠等待 |
| `HTTP_PROXY` / `HTTPS_PROXY` | 否 | 继承系统 | 本地代理地址，如 `http://127.0.0.1:7890` |

---

## 3. 外部成本与广告 CSV 融合

在 `imports/templates/` 下已提供标准表头示例文件，复制到 `imports/` 根目录并填入真实数据后运行 `import-csv` 即可（**`imports/*.csv` 已被 `.gitignore` 严格忽略，不会被误提交**）：

- **`imports/sku_costs.csv`**：`sku,unit_cost_usd,shipping_cost_usd,fulfillment_cost_per_unit,notes`
  - `unit_cost_usd` / `shipping_cost_usd` / `fulfillment_cost_per_unit` 全部按 **USD** 录入，不乘 `SHOP_CURRENCY_TO_USD_RATE`。
  - `fulfillment_cost_per_unit` 为可选列。旧 CSV 没有该列时按 `0.0` 导入，不报错。
  - 件数口径与采购成本 `unit_cost_usd` 相同：只统计未取消且非 `VOIDED` 的订单，件数 = `max(下单件数 − 退货件数, 0)`。只退金额、不退件数时，尾程仍按原件数计。头程 `shipping_cost_usd` 仍按下单件数计，不扣退货件数。
- **`imports/ad_spend.csv`**：`date,channel,campaign,spend_usd`（`spend_usd` 已是 USD，不乘汇率）

> 如果暂未放入上述 CSV，系统会自动创建空表 `ext_sku_costs` 和 `ext_ad_spend` 兜底，保证所有 SQL 视图正常运行（COGS、头程、尾程与广告费默认按 `0` 计算，并在终端明确提示尚未录入成本的 SKU 数量）。

### 币种口径（汇率 ≠ 1 时禁止跨币种加减）

抽取层写入的 `raw_orders` / `raw_order_line_items` / `raw_refunds` / `raw_refund_line_items` 金额来自 Shopify `shopMoney`（**店铺原币**），列名沿用历史 `*_usd`。`raw_variants.price_usd` 同样是店铺原币，只在 `v_sku_performance.current_price_usd` 中乘汇率后对外输出。`raw_customers.amount_spent_usd` 也是店铺原币，**当前没有任何分析视图读取或折算它**，查询该表时仍是原币，不要把它直接和已折 USD 的损益相加。

分析视图里实际参与加减的金额：

| 来源 | 汇率处理 |
| :--- | :--- |
| 订单营收、退款、行项目销售额 | 店铺原币 × `SHOP_CURRENCY_TO_USD_RATE` |
| `v_sku_performance.current_price_usd` | 变体标价 × 汇率，已在外层 SELECT 输出 |
| `raw_customers.amount_spent_usd` | **不乘汇率**，保留店铺原币 |
| `ext_sku_costs` 的采购 / 头程 / 尾程 | 已是 USD，不乘 |
| `ext_ad_spend.spend_usd` | 已是 USD，不乘 |
| `PAYMENT_FEE_RATE` | 比例，乘在已折 USD 的营收上 |
| `PAYMENT_FIXED_FEE_USD` | 已是 USD，按订单笔数相加，不乘 |

`SHOP_CURRENCY_TO_USD_RATE=1.0`（默认）时，店铺原币折算为恒等，美元店结果与未启用汇率时一致。若库内订单 `currency_code` 不是 `USD`（例如 `JPY`、`EUR`）而汇率仍是 `1.0`，`sync`、`import-csv` 和 `report` 会打出黄色防呆提示，**不中断**。修改汇率后，下一次上述命令会把新汇率写入 `warehouse_settings`。汇率配成 `0`、负数、`inf` 或 `NaN` 会在启动时直接校验失败。

---

## 4. 内置表与分析视图架构

- **原始与状态表**：`sync_state`、`warehouse_settings`、`raw_orders`、`raw_order_line_items`、`raw_refunds`、`raw_refund_line_items`、`raw_products`、`raw_variants`、`raw_customers`、`ext_sku_costs`、`ext_ad_spend`
- **分析视图**：
  1. `v_daily_pnl`：按日汇总成交单量、总营收、退款额、净营收、客单价（AOV）、SKU 采购成本、头程运费、**尾程 `fulfillment_cost_usd`**、预估支付通道费、广告花费、**真实净利润与净利率（%）**，以及当日缺失成本 SKU 计数。营收与退款已折 USD；成本、广告、固定手续费按 USD 直接相减。
  2. `v_sku_performance`：按 SKU 汇总销量、退货件数、销售额（USD）、退款额（USD）、退款率、单位采购、头程、**单件尾程与尾程合计**、毛利额、**`current_price_usd`（变体标价已折 USD）**、当前库存与 `cost_status`（`OK` / `MISSING_COST` 告警）。尾程与采购成本共用净件数。
  3. `v_channel_cohort`：按 UTM / 来源网址归因（`tiktok` / `meta` / `instagram` / `google` / `direct` 等）统计成交单量、识别客户数、新客单占比、复购单占比、复购客户占比、净营收（USD）与客单价。
  4. `v_weekly_cohort`：按客户首单所在周为 cohort，统计之后各周的活跃客户数、留存率、订单数、复购单数与净营收（USD）。取消单与 `VOIDED` 不进入 cohort。`report weekly` 可查看。

---

## 5. 使用 DBeaver 可视化连接本地 DuckDB

1. 下载并打开免费社区版 **DBeaver Community**。
2. 点击左上角 **新建连接（New Database Connection）** → 搜索并选择 **DuckDB**（首次使用点击“下载驱动”即可自动拉取官方 JDBC 驱动）。
3. 在 **Path** 一栏选择本项目的绝对路径：
   `<你的项目目录>\shopify-local-warehouse\data\warehouse.duckdb`（即项目内相对路径 `data/warehouse.duckdb`）
4. **重要提示（文件锁）**：DuckDB 写操作会短暂占用文件锁。如果你希望在运行 `sync` 的同时用 DBeaver 浏览，建议在 DBeaver 连接属性（Driver properties）里将 `access_mode` 设为 `READ_ONLY`；或在执行 `sync` 前先断开 DBeaver 读写连接。
5. 连接成功后，在左侧展开 `main` → `Views` 即可直接查看或导出 `v_daily_pnl`、`v_sku_performance`、`v_channel_cohort`、`v_weekly_cohort`。

---

## 6. 常用 SQL 分析示例

```sql
-- 1. 查看最近 14 天真实净利润与 ROI（净营收 / 广告花费）
SELECT
    order_date,
    order_count,
    net_revenue_usd,
    cogs_usd + shipping_cost_usd + fulfillment_cost_usd AS product_and_freight_usd,
    ad_spend_usd,
    net_profit_usd,
    net_margin_pct,
    ROUND(net_revenue_usd / NULLIF(ad_spend_usd, 0), 2) AS mer_roas
FROM v_daily_pnl
ORDER BY order_date DESC
LIMIT 14;

-- 2. 找出尚未录入采购成本、但已经产生销量或有库存的 SKU
SELECT sku, product_title, units_sold, gross_sales_usd, current_inventory
FROM v_sku_performance
WHERE cost_status = 'MISSING_COST'
ORDER BY gross_sales_usd DESC;

-- 3. 对比各引流渠道的新客拉新与老客复购贡献
SELECT
    channel,
    order_count,
    new_customer_order_pct,
    repeat_customer_order_pct,
    repeat_customer_ratio_pct,
    net_revenue_usd,
    aov_usd
FROM v_channel_cohort
ORDER BY net_revenue_usd DESC;

-- 4. 按月汇总损益与累计净利润
SELECT
    STRFTIME(order_date, '%Y-%m') AS month,
    SUM(order_count) AS orders,
    ROUND(SUM(net_revenue_usd), 2) AS net_revenue,
    ROUND(SUM(ad_spend_usd), 2) AS ad_spend,
    ROUND(SUM(net_profit_usd), 2) AS net_profit,
    ROUND(SUM(net_profit_usd) * 100.0 / NULLIF(SUM(net_revenue_usd), 0), 2) AS net_margin_pct
FROM v_daily_pnl
GROUP BY 1
ORDER BY 1 DESC;
```

---

## 7. 运行本地测试

```powershell
uv run pytest -v
```
