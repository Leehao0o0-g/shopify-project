"""内置核心 SQL 分析视图定义与初始化模块（DuckDB）。"""

from __future__ import annotations

import duckdb

VIEW_DAILY_PNL_SQL = """
CREATE OR REPLACE VIEW v_daily_pnl AS
WITH fx AS (
    SELECT COALESCE(MAX(shop_currency_to_usd_rate), 1.0) AS fx_rate
    FROM warehouse_settings
),
valid_orders AS (
    SELECT
        order_id,
        CAST(created_at AS DATE) AS order_date,
        -- raw_*_usd 存的是 Shopify shopMoney（店铺原币）；此处折成美元。成本与广告不在此乘汇率。
        COALESCE(gross_sales_usd, 0.0) * (SELECT fx_rate FROM fx) AS gross_sales_usd,
        COALESCE(total_refunded_usd, 0.0) * (SELECT fx_rate FROM fx) AS total_refunded_usd
    FROM raw_orders
    WHERE cancelled_at IS NULL
      AND UPPER(COALESCE(financial_status, '')) <> 'VOIDED'
),
refunded_item_qty AS (
    SELECT
        line_item_id,
        SUM(COALESCE(quantity, 0)) AS refunded_qty
    FROM raw_refund_line_items
    WHERE line_item_id IS NOT NULL
    GROUP BY line_item_id
),
order_item_costs AS (
    SELECT
        o.order_date,
        SUM(
            GREATEST(COALESCE(li.quantity, 0) - COALESCE(riq.refunded_qty, 0), 0)
            * COALESCE(c.unit_cost_usd, 0.0)
        ) AS cogs_usd,
        SUM(
            COALESCE(li.quantity, 0)
            * COALESCE(c.shipping_cost_usd, 0.0)
        ) AS shipping_cost_usd,
        -- 尾程口径与采购成本一致：有效订单上的净件数（下单件数 − 退货件数，小于 0 按 0），不乘汇率。
        SUM(
            GREATEST(COALESCE(li.quantity, 0) - COALESCE(riq.refunded_qty, 0), 0)
            * COALESCE(c.fulfillment_cost_per_unit, 0.0)
        ) AS fulfillment_cost_usd,
        COUNT(
            DISTINCT CASE
                WHEN li.sku IS NOT NULL AND TRIM(li.sku) <> '' AND c.sku IS NULL THEN li.sku
            END
        ) AS missing_cost_sku_count
    FROM valid_orders o
    LEFT JOIN raw_order_line_items li ON o.order_id = li.order_id
    LEFT JOIN refunded_item_qty riq ON li.line_item_id = riq.line_item_id
    LEFT JOIN ext_sku_costs c ON li.sku = c.sku
    GROUP BY o.order_date
),
daily_orders AS (
    SELECT
        order_date,
        COUNT(*) AS order_count,
        SUM(gross_sales_usd) AS gross_revenue_usd,
        SUM(total_refunded_usd) AS refund_amount_usd,
        SUM(gross_sales_usd - total_refunded_usd) AS net_revenue_usd
    FROM valid_orders
    GROUP BY order_date
),
daily_ads AS (
    SELECT
        spend_date AS order_date,
        SUM(COALESCE(spend_usd, 0.0)) AS ad_spend_usd
    FROM ext_ad_spend
    GROUP BY spend_date
),
fee_cfg AS (
    SELECT
        COALESCE(MAX(payment_fee_rate), 0.029) AS fee_rate,
        COALESCE(MAX(payment_fixed_fee_usd), 0.30) AS fixed_fee
    FROM warehouse_settings
),
merged AS (
    SELECT
        COALESCE(d.order_date, a.order_date) AS order_date,
        COALESCE(d.order_count, 0) AS order_count,
        COALESCE(d.gross_revenue_usd, 0.0) AS gross_revenue_usd,
        COALESCE(d.refund_amount_usd, 0.0) AS refund_amount_usd,
        COALESCE(d.net_revenue_usd, 0.0) AS net_revenue_usd,
        COALESCE(ic.cogs_usd, 0.0) AS cogs_usd,
        COALESCE(ic.shipping_cost_usd, 0.0) AS shipping_cost_usd,
        COALESCE(ic.fulfillment_cost_usd, 0.0) AS fulfillment_cost_usd,
        COALESCE(ic.missing_cost_sku_count, 0) AS missing_cost_sku_count,
        COALESCE(a.ad_spend_usd, 0.0) AS ad_spend_usd
    FROM daily_orders d
    FULL OUTER JOIN daily_ads a ON d.order_date = a.order_date
    LEFT JOIN order_item_costs ic ON COALESCE(d.order_date, a.order_date) = ic.order_date
)
SELECT
    m.order_date,
    m.order_count,
    ROUND(m.gross_revenue_usd, 2) AS gross_revenue_usd,
    ROUND(m.refund_amount_usd, 2) AS refund_amount_usd,
    ROUND(m.net_revenue_usd, 2) AS net_revenue_usd,
    ROUND(m.gross_revenue_usd / NULLIF(m.order_count, 0), 2) AS aov_usd,
    ROUND(m.cogs_usd, 2) AS cogs_usd,
    ROUND(m.shipping_cost_usd, 2) AS shipping_cost_usd,
    ROUND(m.fulfillment_cost_usd, 2) AS fulfillment_cost_usd,
    ROUND(m.gross_revenue_usd * f.fee_rate + m.order_count * f.fixed_fee, 2) AS estimated_payment_fee_usd,
    ROUND(m.ad_spend_usd, 2) AS ad_spend_usd,
    ROUND(
        m.net_revenue_usd
        - m.cogs_usd
        - m.shipping_cost_usd
        - m.fulfillment_cost_usd
        - (m.gross_revenue_usd * f.fee_rate + m.order_count * f.fixed_fee)
        - m.ad_spend_usd,
        2
    ) AS net_profit_usd,
    ROUND(
        (
            m.net_revenue_usd
            - m.cogs_usd
            - m.shipping_cost_usd
            - m.fulfillment_cost_usd
            - (m.gross_revenue_usd * f.fee_rate + m.order_count * f.fixed_fee)
            - m.ad_spend_usd
        ) * 100.0 / NULLIF(m.net_revenue_usd, 0),
        2
    ) AS net_margin_pct,
    m.missing_cost_sku_count
FROM merged m
CROSS JOIN fee_cfg f
ORDER BY m.order_date DESC;
"""

VIEW_SKU_PERFORMANCE_SQL = """
CREATE OR REPLACE VIEW v_sku_performance AS
WITH fx AS (
    SELECT COALESCE(MAX(shop_currency_to_usd_rate), 1.0) AS fx_rate
    FROM warehouse_settings
),
valid_orders AS (
    SELECT order_id
    FROM raw_orders
    WHERE cancelled_at IS NULL
      AND UPPER(COALESCE(financial_status, '')) <> 'VOIDED'
),
sales_by_sku AS (
    SELECT
        COALESCE(NULLIF(TRIM(li.sku), ''), '(NO-SKU)') AS sku,
        MAX(li.title) AS sold_title,
        SUM(COALESCE(li.quantity, 0)) AS units_sold,
        SUM(
            COALESCE(li.discounted_total_usd, li.original_total_usd, 0.0)
            * (SELECT fx_rate FROM fx)
        ) AS gross_sales_usd
    FROM raw_order_line_items li
    INNER JOIN valid_orders o ON li.order_id = o.order_id
    GROUP BY 1
),
refunds_by_sku AS (
    SELECT
        COALESCE(NULLIF(TRIM(COALESCE(rli.sku, li.sku)), ''), '(NO-SKU)') AS sku,
        SUM(COALESCE(rli.quantity, 0)) AS units_refunded,
        SUM(COALESCE(rli.subtotal_usd, 0.0) * (SELECT fx_rate FROM fx)) AS refund_amount_usd
    FROM raw_refund_line_items rli
    INNER JOIN valid_orders o ON rli.order_id = o.order_id
    LEFT JOIN raw_order_line_items li ON rli.line_item_id = li.line_item_id
    GROUP BY 1
),
catalog_by_sku AS (
    SELECT
        COALESCE(NULLIF(TRIM(v.sku), ''), '(NO-SKU)') AS sku,
        MAX(p.title) AS catalog_title,
        SUM(COALESCE(v.inventory_quantity, 0)) AS current_inventory,
        MAX(v.price_usd) * (SELECT fx_rate FROM fx) AS current_price_usd
    FROM raw_variants v
    LEFT JOIN raw_products p ON v.product_id = p.product_id
    GROUP BY 1
),
all_skus AS (
    SELECT sku FROM sales_by_sku
    UNION
    SELECT sku FROM catalog_by_sku
)
SELECT
    a.sku,
    COALESCE(cat.catalog_title, s.sold_title, '') AS product_title,
    COALESCE(s.units_sold, 0) AS units_sold,
    COALESCE(r.units_refunded, 0) AS units_refunded,
    ROUND(COALESCE(s.gross_sales_usd, 0.0), 2) AS gross_sales_usd,
    ROUND(COALESCE(r.refund_amount_usd, 0.0), 2) AS refund_amount_usd,
    ROUND(COALESCE(s.gross_sales_usd, 0.0) - COALESCE(r.refund_amount_usd, 0.0), 2) AS net_sales_usd,
    ROUND(
        COALESCE(r.refund_amount_usd, 0.0) * 100.0 / NULLIF(COALESCE(s.gross_sales_usd, 0.0), 0),
        2
    ) AS refund_rate_pct,
    ROUND(COALESCE(c.unit_cost_usd, 0.0), 2) AS unit_cost_usd,
    ROUND(COALESCE(c.shipping_cost_usd, 0.0), 2) AS shipping_cost_usd,
    ROUND(COALESCE(c.fulfillment_cost_per_unit, 0.0), 2) AS fulfillment_cost_per_unit,
    ROUND(
        GREATEST(COALESCE(s.units_sold, 0) - COALESCE(r.units_refunded, 0), 0)
        * COALESCE(c.fulfillment_cost_per_unit, 0.0),
        2
    ) AS fulfillment_cost_usd,
    ROUND(
        (COALESCE(s.gross_sales_usd, 0.0) - COALESCE(r.refund_amount_usd, 0.0))
        - (GREATEST(COALESCE(s.units_sold, 0) - COALESCE(r.units_refunded, 0), 0) * COALESCE(c.unit_cost_usd, 0.0))
        - (COALESCE(s.units_sold, 0) * COALESCE(c.shipping_cost_usd, 0.0))
        - (GREATEST(COALESCE(s.units_sold, 0) - COALESCE(r.units_refunded, 0), 0) * COALESCE(c.fulfillment_cost_per_unit, 0.0)),
        2
    ) AS gross_profit_usd,
    ROUND(COALESCE(cat.current_price_usd, 0.0), 2) AS current_price_usd,
    COALESCE(cat.current_inventory, 0) AS current_inventory,
    CASE
        WHEN a.sku = '(NO-SKU)' THEN 'NO_SKU'
        WHEN c.sku IS NULL THEN 'MISSING_COST'
        ELSE 'OK'
    END AS cost_status
FROM all_skus a
LEFT JOIN sales_by_sku s ON a.sku = s.sku
LEFT JOIN refunds_by_sku r ON a.sku = r.sku
LEFT JOIN catalog_by_sku cat ON a.sku = cat.sku
LEFT JOIN ext_sku_costs c ON a.sku = c.sku
ORDER BY net_sales_usd DESC, units_sold DESC, a.sku ASC;
"""

VIEW_CHANNEL_COHORT_SQL = """
CREATE OR REPLACE VIEW v_channel_cohort AS
WITH fx AS (
    SELECT COALESCE(MAX(shop_currency_to_usd_rate), 1.0) AS fx_rate
    FROM warehouse_settings
),
valid_orders AS (
    SELECT
        order_id,
        customer_id,
        created_at,
        COALESCE(gross_sales_usd, 0.0) * (SELECT fx_rate FROM fx) AS gross_sales_usd,
        (COALESCE(gross_sales_usd, 0.0) - COALESCE(total_refunded_usd, 0.0))
            * (SELECT fx_rate FROM fx) AS net_revenue_usd,
        LOWER(
            COALESCE(
                NULLIF(TRIM(first_utm_source), ''),
                NULLIF(TRIM(last_utm_source), ''),
                CASE
                    WHEN LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%tiktok%' THEN 'tiktok'
                    WHEN LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%instagram%' THEN 'instagram'
                    WHEN LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%facebook%'
                      OR LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%fb.%' THEN 'meta'
                    WHEN LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%google%' THEN 'google'
                    WHEN LOWER(COALESCE(first_referrer_url, last_referrer_url, '')) LIKE '%youtube%' THEN 'youtube'
                    WHEN NULLIF(TRIM(COALESCE(first_referrer_url, last_referrer_url, '')), '') IS NOT NULL THEN 'referral'
                    ELSE 'direct'
                END
            )
        ) AS channel
    FROM raw_orders
    WHERE cancelled_at IS NULL
      AND UPPER(COALESCE(financial_status, '')) <> 'VOIDED'
),
sequenced AS (
    SELECT
        *,
        CASE
            WHEN customer_id IS NULL THEN 1
            ELSE ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY created_at ASC, order_id ASC)
        END AS customer_order_seq
    FROM valid_orders
),
channel_customers AS (
    SELECT
        channel,
        customer_id,
        MAX(customer_order_seq) AS max_seq
    FROM sequenced
    WHERE customer_id IS NOT NULL
    GROUP BY channel, customer_id
),
repeat_customer_stats AS (
    SELECT
        channel,
        COUNT(*) AS identified_customers,
        SUM(CASE WHEN max_seq > 1 THEN 1 ELSE 0 END) AS repeat_customers
    FROM channel_customers
    GROUP BY channel
)
SELECT
    s.channel,
    COUNT(*) AS order_count,
    COALESCE(rc.identified_customers, 0) AS unique_customers,
    SUM(CASE WHEN s.customer_order_seq = 1 THEN 1 ELSE 0 END) AS new_customer_orders,
    SUM(CASE WHEN s.customer_order_seq > 1 THEN 1 ELSE 0 END) AS repeat_customer_orders,
    ROUND(
        SUM(CASE WHEN s.customer_order_seq = 1 THEN 1 ELSE 0 END) * 100.0 / NULLIF(COUNT(*), 0),
        2
    ) AS new_customer_order_pct,
    ROUND(
        SUM(CASE WHEN s.customer_order_seq > 1 THEN 1 ELSE 0 END) * 100.0 / NULLIF(COUNT(*), 0),
        2
    ) AS repeat_customer_order_pct,
    ROUND(
        COALESCE(rc.repeat_customers, 0) * 100.0 / NULLIF(COALESCE(rc.identified_customers, 0), 0),
        2
    ) AS repeat_customer_ratio_pct,
    ROUND(SUM(s.net_revenue_usd), 2) AS net_revenue_usd,
    ROUND(SUM(s.gross_sales_usd) / NULLIF(COUNT(*), 0), 2) AS aov_usd
FROM sequenced s
LEFT JOIN repeat_customer_stats rc ON s.channel = rc.channel
GROUP BY s.channel, rc.identified_customers, rc.repeat_customers
ORDER BY order_count DESC, net_revenue_usd DESC;
"""

VIEW_WEEKLY_COHORT_SQL = """
CREATE OR REPLACE VIEW v_weekly_cohort AS
WITH fx AS (
    SELECT COALESCE(MAX(shop_currency_to_usd_rate), 1.0) AS fx_rate
    FROM warehouse_settings
),
valid_orders AS (
    SELECT
        order_id,
        customer_id,
        created_at,
        CAST(DATE_TRUNC('week', CAST(created_at AS TIMESTAMP)) AS DATE) AS order_week,
        (COALESCE(gross_sales_usd, 0.0) - COALESCE(total_refunded_usd, 0.0))
            * (SELECT fx_rate FROM fx) AS net_revenue_usd
    FROM raw_orders
    WHERE cancelled_at IS NULL
      AND UPPER(COALESCE(financial_status, '')) <> 'VOIDED'
      AND customer_id IS NOT NULL
),
first_week AS (
    SELECT
        customer_id,
        MIN(order_week) AS cohort_week
    FROM valid_orders
    GROUP BY customer_id
),
sequenced AS (
    SELECT
        v.order_id,
        v.customer_id,
        v.created_at,
        v.order_week,
        v.net_revenue_usd,
        f.cohort_week,
        ROW_NUMBER() OVER (
            PARTITION BY v.customer_id
            ORDER BY v.created_at ASC, v.order_id ASC
        ) AS customer_order_seq
    FROM valid_orders v
    INNER JOIN first_week f ON v.customer_id = f.customer_id
),
cohort_size AS (
    SELECT cohort_week, COUNT(*) AS cohort_customers
    FROM first_week
    GROUP BY cohort_week
),
activity AS (
    SELECT
        cohort_week,
        order_week,
        DATE_DIFF('week', cohort_week, order_week) AS week_index,
        COUNT(DISTINCT customer_id) AS active_customers,
        COUNT(*) AS order_count,
        SUM(CASE WHEN customer_order_seq > 1 THEN 1 ELSE 0 END) AS repeat_orders,
        SUM(net_revenue_usd) AS net_revenue_usd
    FROM sequenced
    GROUP BY cohort_week, order_week
)
SELECT
    a.cohort_week,
    a.order_week,
    a.week_index,
    c.cohort_customers,
    a.active_customers,
    ROUND(a.active_customers * 100.0 / NULLIF(c.cohort_customers, 0), 2) AS retention_pct,
    a.order_count,
    a.repeat_orders,
    ROUND(a.net_revenue_usd, 2) AS net_revenue_usd
FROM activity a
INNER JOIN cohort_size c ON a.cohort_week = c.cohort_week
ORDER BY a.cohort_week DESC, a.week_index ASC;
"""


def create_analytics_views(conn: duckdb.DuckDBPyConnection) -> None:
    """在 DuckDB 中创建或刷新所有内置分析视图。"""
    conn.execute(VIEW_DAILY_PNL_SQL)
    conn.execute(VIEW_SKU_PERFORMANCE_SQL)
    conn.execute(VIEW_CHANNEL_COHORT_SQL)
    conn.execute(VIEW_WEEKLY_COHORT_SQL)
