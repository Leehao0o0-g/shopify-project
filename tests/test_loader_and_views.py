"""测试 DuckDB 幂等 Upsert 去重、外部 CSV 融合与内置 SQL 视图计算准确性。"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from pydantic import ValidationError

from shopify_warehouse.config import Settings
from shopify_warehouse.extractor import (
    CustomersExtractionResult,
    OrdersExtractionResult,
    ProductsExtractionResult,
)
from shopify_warehouse.loader import WarehouseLoader


def _sample_orders_batch() -> OrdersExtractionResult:
    return OrdersExtractionResult(
        orders=[
            {
                "order_id": "gid://shopify/Order/1",
                "order_name": "#1001",
                "customer_id": "gid://shopify/Customer/C1",
                "created_at": "2026-11-01T08:00:00",
                "updated_at": "2026-11-01T08:05:00",
                "cancelled_at": None,
                "currency_code": "USD",
                "financial_status": "PAID",
                "fulfillment_status": "FULFILLED",
                "gross_sales_usd": 100.00,
                "subtotal_usd": 100.00,
                "total_discounts_usd": 0.0,
                "shipping_revenue_usd": 0.0,
                "total_tax_usd": 0.0,
                "total_refunded_usd": 0.0,
                "first_landing_url": "https://vaulted.store/",
                "first_referrer_url": "https://www.tiktok.com/",
                "first_utm_source": "tiktok",
                "first_utm_medium": "organic",
                "first_utm_campaign": "pov_1",
                "last_landing_url": None,
                "last_referrer_url": None,
                "last_utm_source": None,
                "last_utm_medium": None,
                "last_utm_campaign": None,
            },
            {
                "order_id": "gid://shopify/Order/2",
                "order_name": "#1002",
                "customer_id": "gid://shopify/Customer/C1",  # 老客复购
                "created_at": "2026-11-01T16:00:00",
                "updated_at": "2026-11-01T16:30:00",
                "cancelled_at": None,
                "currency_code": "USD",
                "financial_status": "PARTIALLY_REFUNDED",
                "fulfillment_status": "FULFILLED",
                "gross_sales_usd": 50.00,
                "subtotal_usd": 50.00,
                "total_discounts_usd": 0.0,
                "shipping_revenue_usd": 0.0,
                "total_tax_usd": 0.0,
                "total_refunded_usd": 10.00,
                "first_landing_url": "https://vaulted.store/",
                "first_referrer_url": "https://www.tiktok.com/@vaulted",
                "first_utm_source": None,  # 测试从 referrer 归因到 tiktok
                "first_utm_medium": None,
                "first_utm_campaign": None,
                "last_landing_url": None,
                "last_referrer_url": None,
                "last_utm_source": None,
                "last_utm_medium": None,
                "last_utm_campaign": None,
            },
        ],
        line_items=[
            {
                "line_item_id": "gid://shopify/LineItem/101",
                "order_id": "gid://shopify/Order/1",
                "product_id": "gid://shopify/Product/P1",
                "variant_id": "gid://shopify/ProductVariant/V1",
                "sku": "SKU-A",
                "title": "30th Espeon Deck Box",
                "variant_title": "1 Box",
                "quantity": 2,
                "current_quantity": 2,
                "original_total_usd": 100.00,
                "discounted_total_usd": 100.00,
            },
            {
                "line_item_id": "gid://shopify/LineItem/201",
                "order_id": "gid://shopify/Order/2",
                "product_id": "gid://shopify/Product/P2",
                "variant_id": "gid://shopify/ProductVariant/V2",
                "sku": "SKU-B",
                "title": "Greninja Display Set",
                "variant_title": "1 Set",
                "quantity": 1,
                "current_quantity": 1,
                "original_total_usd": 50.00,
                "discounted_total_usd": 50.00,
            },
        ],
        refunds=[
            {
                "refund_id": "gid://shopify/Refund/R1",
                "order_id": "gid://shopify/Order/2",
                "created_at": "2026-11-01T18:00:00",
                "note": "shipping delay credit",
                "currency_code": "USD",
                "total_refunded_usd": 10.00,
            }
        ],
        refund_line_items=[
            {
                "refund_line_key": "gid://shopify/Refund/R1::gid://shopify/LineItem/201",
                "refund_id": "gid://shopify/Refund/R1",
                "order_id": "gid://shopify/Order/2",
                "line_item_id": "gid://shopify/LineItem/201",
                "sku": "SKU-B",
                "quantity": 0,  # 仅部分金额退款，货品未退回
                "subtotal_usd": 10.00,
            }
        ],
        pages_fetched=1,
        max_updated_at="2026-11-01T16:30:00Z",
    )


def _sample_products_batch() -> ProductsExtractionResult:
    return ProductsExtractionResult(
        products=[
            {
                "product_id": "gid://shopify/Product/P1",
                "title": "30th Espeon Deck Box",
                "handle": "espeon-deck",
                "status": "ACTIVE",
                "product_type": "TCG",
                "vendor": "Vaulted",
                "total_inventory": 10,
                "created_at": "2026-10-01T00:00:00",
                "updated_at": "2026-11-01T00:00:00",
            },
            {
                "product_id": "gid://shopify/Product/P2",
                "title": "Greninja Display Set",
                "handle": "greninja-display",
                "status": "ACTIVE",
                "product_type": "TCG",
                "vendor": "Vaulted",
                "total_inventory": 5,
                "created_at": "2026-10-01T00:00:00",
                "updated_at": "2026-11-01T00:00:00",
            },
            {
                "product_id": "gid://shopify/Product/P3",
                "title": "Ditto Blind Box",
                "handle": "ditto-blind-box",
                "status": "ACTIVE",
                "product_type": "Blind Box",
                "vendor": "Vaulted",
                "total_inventory": 8,
                "created_at": "2026-10-01T00:00:00",
                "updated_at": "2026-11-01T00:00:00",
            },
        ],
        variants=[
            {
                "variant_id": "gid://shopify/ProductVariant/V1",
                "product_id": "gid://shopify/Product/P1",
                "sku": "SKU-A",
                "title": "1 Box",
                "price_usd": 50.0,
                "compare_at_price_usd": 60.0,
                "inventory_quantity": 10,
                "updated_at": "2026-11-01T00:00:00",
            },
            {
                "variant_id": "gid://shopify/ProductVariant/V2",
                "product_id": "gid://shopify/Product/P2",
                "sku": "SKU-B",
                "title": "1 Set",
                "price_usd": 50.0,
                "compare_at_price_usd": None,
                "inventory_quantity": 5,
                "updated_at": "2026-11-01T00:00:00",
            },
            {
                "variant_id": "gid://shopify/ProductVariant/V3",
                "product_id": "gid://shopify/Product/P3",
                "sku": "SKU-NOCOST",
                "title": "Single Box",
                "price_usd": 23.0,
                "compare_at_price_usd": None,
                "inventory_quantity": 8,
                "updated_at": "2026-11-01T00:00:00",
            },
        ],
        pages_fetched=1,
        max_updated_at="2026-11-01T00:00:00Z",
    )


def test_duckdb_idempotent_upsert_deduplication(tmp_path: Path) -> None:
    """验证对同一批数据反复同步以及订单字段更新后，DuckDB 主键严格去重且水位线推进。"""
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=tmp_path / "imports",
    )

    with WarehouseLoader(settings) as loader:
        batch = _sample_orders_batch()
        loader.upsert_orders_batch(batch)
        # 模拟二次增量拉取到相同主键且订单 #1001 金额/状态发生更新
        batch_updated = _sample_orders_batch()
        batch_updated.orders[0]["fulfillment_status"] = "RESTOCKED"
        batch_updated.max_updated_at = "2026-11-02T09:00:00Z"
        loader.upsert_orders_batch(batch_updated)

        loader.upsert_products_batch(_sample_products_batch())
        loader.upsert_products_batch(_sample_products_batch())

        cust_batch = CustomersExtractionResult(
            customers=[
                {
                    "customer_id": "gid://shopify/Customer/C1",
                    "created_at": "2026-11-01T07:50:00",
                    "updated_at": "2026-11-01T16:30:00",
                    "number_of_orders": 2,
                    "amount_spent_usd": 150.0,
                    "currency_code": "USD",
                    "state": "ENABLED",
                    "country_code": "US",
                    "country": "United States",
                    "province": "California",
                }
            ],
            pages_fetched=1,
            max_updated_at="2026-11-01T16:30:00Z",
        )
        loader.upsert_customers_batch(cust_batch)
        loader.upsert_customers_batch(cust_batch)

        assert loader.conn.execute("SELECT COUNT(*) FROM raw_orders").fetchone()[0] == 2
        assert loader.conn.execute("SELECT COUNT(*) FROM raw_order_line_items").fetchone()[0] == 2
        assert loader.conn.execute("SELECT COUNT(*) FROM raw_refunds").fetchone()[0] == 1
        assert loader.conn.execute("SELECT COUNT(*) FROM raw_variants").fetchone()[0] == 3
        assert loader.conn.execute("SELECT COUNT(*) FROM raw_customers").fetchone()[0] == 1
        assert (
            loader.conn.execute(
                "SELECT fulfillment_status FROM raw_orders WHERE order_id = 'gid://shopify/Order/1'"
            ).fetchone()[0]
            == "RESTOCKED"
        )
        assert loader.get_watermark("orders") == "2026-11-02T09:00:00Z"


def test_views_without_csv_default_to_zero_and_warn_missing_skus(tmp_path: Path) -> None:
    """验证未放入外部 CSV 时视图不报错，COGS/广告费按 0 核算并准确提示缺失成本 SKU。"""
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=tmp_path / "empty_imports",
        payment_fee_rate=0.029,
        payment_fixed_fee_usd=0.30,
    )

    with WarehouseLoader(settings) as loader:
        loader.upsert_orders_batch(_sample_orders_batch())
        loader.upsert_products_batch(_sample_products_batch())
        summary = loader.import_csv_files()

        assert summary.sku_costs_found is False
        assert summary.ad_spend_found is False
        assert summary.missing_cost_skus == ["SKU-A", "SKU-B", "SKU-NOCOST"]

        cols, rows = loader.query("SELECT * FROM v_daily_pnl")
        pnl = dict(zip(cols, rows[0], strict=True))
        assert pnl["gross_revenue_usd"] == 150.00
        assert pnl["net_revenue_usd"] == 140.00
        assert pnl["cogs_usd"] == 0.00
        assert pnl["ad_spend_usd"] == 0.00
        # 支付通道费 = 150 * 0.029 + 2 * 0.30 = 4.95；净利 = 140 - 4.95 = 135.05
        assert pnl["estimated_payment_fee_usd"] == 4.95
        assert pnl["net_profit_usd"] == 135.05
        assert pnl["missing_cost_sku_count"] == 2


def test_daily_pnl_sku_and_channel_cohort_accuracy_with_csv(tmp_path: Path) -> None:
    """验证融合 sku_costs.csv 与 ad_spend.csv 后，净利、净利率、毛利与渠道复购全部精确。"""
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir(parents=True)

    (imports_dir / "sku_costs.csv").write_text(
        "sku,unit_cost_usd,shipping_cost_usd,notes\n"
        "SKU-A,20.00,5.00,Espeon\n"
        "SKU-B,15.00,4.00,Greninja\n",
        encoding="utf-8",
    )
    (imports_dir / "ad_spend.csv").write_text(
        "date,channel,campaign,spend_usd\n"
        "2026-11-01,tiktok,launch_us,15.00\n"
        "2026-11-01,meta,retarget,5.00\n"
        "2026-11-02,tiktok,launch_us,12.50\n",  # 2026-11-02 无成交但有广告费，须体现在 v_daily_pnl
        encoding="utf-8",
    )

    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=imports_dir,
        payment_fee_rate=0.029,
        payment_fixed_fee_usd=0.30,
    )

    with WarehouseLoader(settings) as loader:
        loader.upsert_orders_batch(_sample_orders_batch())
        loader.upsert_products_batch(_sample_products_batch())
        summary = loader.import_csv_files()

        assert summary.sku_costs_rows == 2
        assert summary.ad_spend_rows == 3
        assert summary.missing_cost_skus == ["SKU-NOCOST"]

        # 1. 验证 v_daily_pnl（按日期倒序：2026-11-02 在前，2026-11-01 在后）
        cols, rows = loader.query("SELECT * FROM v_daily_pnl")
        by_date = {str(dict(zip(cols, r, strict=True))["order_date"]): dict(zip(cols, r, strict=True)) for r in rows}

        # 2026-11-01 手算校验：
        # gross=150, refund=10, net_rev=140, aov=75
        # cogs = 2*20 + 1*15 = 55; shipping = 2*5 + 1*4 = 14
        # fee = 150*0.029 + 2*0.30 = 4.95; ad = 20
        # net_profit = 140 - 55 - 14 - 4.95 - 20 = 46.05; net_margin_pct = 46.05/140*100 = 32.89
        d1 = by_date["2026-11-01"]
        assert d1["order_count"] == 2
        assert d1["gross_revenue_usd"] == 150.00
        assert d1["refund_amount_usd"] == 10.00
        assert d1["net_revenue_usd"] == 140.00
        assert d1["aov_usd"] == 75.00
        assert d1["cogs_usd"] == 55.00
        assert d1["shipping_cost_usd"] == 14.00
        assert d1["estimated_payment_fee_usd"] == 4.95
        assert d1["ad_spend_usd"] == 20.00
        assert d1["net_profit_usd"] == 46.05
        assert d1["net_margin_pct"] == 32.89
        assert d1["missing_cost_sku_count"] == 0

        # 2026-11-02 纯广告花费无成交日：net_profit = -12.50
        d2 = by_date["2026-11-02"]
        assert d2["order_count"] == 0
        assert d2["ad_spend_usd"] == 12.50
        assert d2["net_profit_usd"] == -12.50

        # 2. 验证 v_sku_performance
        s_cols, s_rows = loader.query("SELECT * FROM v_sku_performance")
        skus = {dict(zip(s_cols, r, strict=True))["sku"]: dict(zip(s_cols, r, strict=True)) for r in s_rows}
        assert skus["SKU-A"]["units_sold"] == 2
        assert skus["SKU-A"]["gross_profit_usd"] == 50.00  # 100 - 2*20 - 2*5
        assert skus["SKU-A"]["current_price_usd"] == 50.00
        assert skus["SKU-A"]["cost_status"] == "OK"
        assert skus["SKU-B"]["refund_rate_pct"] == 20.00  # 10 / 50 * 100
        assert skus["SKU-B"]["gross_profit_usd"] == 21.00  # (50 - 10) - 15 - 4
        assert skus["SKU-NOCOST"]["cost_status"] == "MISSING_COST"
        assert skus["SKU-NOCOST"]["current_inventory"] == 8

        # 3. 验证 v_channel_cohort（两笔订单均归因至 tiktok，同客户 C1：1 新客单 + 1 复购单）
        c_cols, c_rows = loader.query("SELECT * FROM v_channel_cohort")
        assert len(c_rows) == 1
        cohort = dict(zip(c_cols, c_rows[0], strict=True))
        assert cohort["channel"] == "tiktok"
        assert cohort["order_count"] == 2
        assert cohort["unique_customers"] == 1
        assert cohort["new_customer_orders"] == 1
        assert cohort["repeat_customer_orders"] == 1
        assert cohort["new_customer_order_pct"] == 50.00
        assert cohort["repeat_customer_order_pct"] == 50.00
        assert cohort["repeat_customer_ratio_pct"] == 100.00
        assert cohort["net_revenue_usd"] == 140.00


def test_shop_currency_rate_rejects_zero_and_negative() -> None:
    """汇率必须严格大于 0，且拒绝 inf / NaN，避免配成 0 把营收乘没。"""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, shop_currency_to_usd_rate=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, shop_currency_to_usd_rate=-0.01)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, shop_currency_to_usd_rate=float("inf"))
    with pytest.raises(ValidationError):
        Settings(_env_file=None, shop_currency_to_usd_rate=float("nan"))


def test_legacy_csv_without_fulfillment_column_defaults_to_zero(tmp_path: Path) -> None:
    """旧版 sku_costs.csv 没有 fulfillment_cost_per_unit 时按 0 导入，不报错。"""
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    (imports_dir / "sku_costs.csv").write_text(
        "sku,unit_cost_usd,shipping_cost_usd,notes\nSKU-A,20.00,5.00,legacy\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=imports_dir,
    )
    with WarehouseLoader(settings) as loader:
        summary = loader.import_csv_files()
        assert summary.sku_costs_rows == 1
        row = loader.conn.execute(
            "SELECT fulfillment_cost_per_unit FROM ext_sku_costs WHERE sku = 'SKU-A'"
        ).fetchone()
        assert row is not None
        assert row[0] == 0.0


def test_fulfillment_cost_uses_unit_cost_net_quantity(tmp_path: Path) -> None:
    """尾程按采购成本的净件数计：扣退货件数，不含取消单；头程仍按下单件数。"""
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    (imports_dir / "sku_costs.csv").write_text(
        "sku,unit_cost_usd,shipping_cost_usd,fulfillment_cost_per_unit,notes\n"
        "SKU-A,10.00,1.00,3.00,a\n"
        "SKU-B,8.00,2.00,4.00,b\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=imports_dir,
        payment_fee_rate=0.0,
        payment_fixed_fee_usd=0.0,
        shop_currency_to_usd_rate=1.0,
    )
    batch = _sample_orders_batch()
    batch.orders = [
        {
            **batch.orders[0],
            "order_id": "gid://shopify/Order/1",
            "gross_sales_usd": 40.00,
            "subtotal_usd": 40.00,
            "total_refunded_usd": 10.00,
            "financial_status": "PARTIALLY_REFUNDED",
            "cancelled_at": None,
        },
        {
            **batch.orders[1],
            "order_id": "gid://shopify/Order/2",
            "customer_id": "gid://shopify/Customer/C2",
            "gross_sales_usd": 20.00,
            "subtotal_usd": 20.00,
            "total_refunded_usd": 0.0,
            "financial_status": "PAID",
            "cancelled_at": None,
        },
        {
            **batch.orders[0],
            "order_id": "gid://shopify/Order/3",
            "order_name": "#1003",
            "customer_id": "gid://shopify/Customer/C3",
            "gross_sales_usd": 100.00,
            "subtotal_usd": 100.00,
            "total_refunded_usd": 0.0,
            "financial_status": "PAID",
            "cancelled_at": "2026-11-01T12:00:00",
        },
    ]
    batch.line_items = [
        {**batch.line_items[0], "order_id": "gid://shopify/Order/1", "quantity": 2, "discounted_total_usd": 40.0},
        {**batch.line_items[1], "order_id": "gid://shopify/Order/2", "quantity": 1, "discounted_total_usd": 20.0},
        {
            **batch.line_items[0],
            "line_item_id": "gid://shopify/LineItem/301",
            "order_id": "gid://shopify/Order/3",
            "quantity": 5,
            "discounted_total_usd": 100.0,
        },
    ]
    batch.refunds = [
        {
            **batch.refunds[0],
            "order_id": "gid://shopify/Order/1",
            "total_refunded_usd": 10.0,
        }
    ]
    batch.refund_line_items = [
        {
            **batch.refund_line_items[0],
            "order_id": "gid://shopify/Order/1",
            "line_item_id": "gid://shopify/LineItem/101",
            "sku": "SKU-A",
            "quantity": 1,
            "subtotal_usd": 10.0,
        }
    ]

    with WarehouseLoader(settings) as loader:
        loader.upsert_orders_batch(batch)
        loader.import_csv_files()

        cols, rows = loader.query("SELECT * FROM v_daily_pnl")
        pnl = dict(zip(cols, rows[0], strict=True))
        # 取消单 #1003 不入账。净件数 A=2-1=1，B=1。
        # cogs=1*10+1*8=18；头程=2*1+1*2=4；尾程=1*3+1*4=7
        # net=60-10=50；profit=50-18-4-7=21
        assert pnl["gross_revenue_usd"] == 60.00
        assert pnl["cogs_usd"] == 18.00
        assert pnl["shipping_cost_usd"] == 4.00
        assert pnl["fulfillment_cost_usd"] == 7.00
        assert pnl["net_profit_usd"] == 21.00

        s_cols, s_rows = loader.query("SELECT * FROM v_sku_performance")
        skus = {dict(zip(s_cols, r, strict=True))["sku"]: dict(zip(s_cols, r, strict=True)) for r in s_rows}
        assert skus["SKU-A"]["units_sold"] == 2
        assert skus["SKU-A"]["units_refunded"] == 1
        assert skus["SKU-A"]["fulfillment_cost_per_unit"] == 3.00
        assert skus["SKU-A"]["fulfillment_cost_usd"] == 3.00
        assert skus["SKU-A"]["gross_profit_usd"] == 15.00  # 30 - 10 - 2 - 3
        assert skus["SKU-B"]["fulfillment_cost_usd"] == 4.00
        assert skus["SKU-B"]["shipping_cost_usd"] == 2.00
        assert "SKU-A" in skus and skus["SKU-A"]["units_sold"] != 7


def test_fx_converts_shop_money_but_not_usd_costs(tmp_path: Path) -> None:
    """汇率只折算店铺原币营收/退款；USD 成本、广告与固定手续费保持原值。"""
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    (imports_dir / "sku_costs.csv").write_text(
        "sku,unit_cost_usd,shipping_cost_usd,notes\n"
        "SKU-A,20.00,5.00,Espeon\n"
        "SKU-B,15.00,4.00,Greninja\n",
        encoding="utf-8",
    )
    (imports_dir / "ad_spend.csv").write_text(
        "date,channel,campaign,spend_usd\n"
        "2026-11-01,tiktok,launch_us,15.00\n"
        "2026-11-01,meta,retarget,5.00\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=imports_dir,
        payment_fee_rate=0.029,
        payment_fixed_fee_usd=0.30,
        shop_currency_to_usd_rate=2.0,
    )
    with WarehouseLoader(settings) as loader:
        loader.upsert_orders_batch(_sample_orders_batch())
        loader.upsert_products_batch(_sample_products_batch())
        loader.import_csv_files()

        cols, rows = loader.query("SELECT * FROM v_daily_pnl WHERE order_date = DATE '2026-11-01'")
        pnl = dict(zip(cols, rows[0], strict=True))
        # 店铺原币 150/10 × 2 = 300/20；成本与广告不乘。固定费仍是 2×0.30。
        # fee = 300*0.029 + 0.60 = 9.30
        # profit = 280 - 55 - 14 - 0 - 9.30 - 20 = 181.70
        assert pnl["gross_revenue_usd"] == 300.00
        assert pnl["refund_amount_usd"] == 20.00
        assert pnl["net_revenue_usd"] == 280.00
        assert pnl["cogs_usd"] == 55.00
        assert pnl["shipping_cost_usd"] == 14.00
        assert pnl["fulfillment_cost_usd"] == 0.00
        assert pnl["ad_spend_usd"] == 20.00
        assert pnl["estimated_payment_fee_usd"] == 9.30
        assert pnl["net_profit_usd"] == 181.70

        s_cols, s_rows = loader.query("SELECT * FROM v_sku_performance")
        skus = {dict(zip(s_cols, r, strict=True))["sku"]: dict(zip(s_cols, r, strict=True)) for r in s_rows}
        assert skus["SKU-A"]["gross_sales_usd"] == 200.00
        assert skus["SKU-A"]["unit_cost_usd"] == 20.00
        assert skus["SKU-A"]["current_price_usd"] == 100.00
        assert skus["SKU-B"]["refund_amount_usd"] == 20.00
        assert skus["SKU-B"]["refund_rate_pct"] == 20.00


def test_weekly_cohort_retention_and_same_week_repeat(tmp_path: Path) -> None:
    """周 cohort：同周复购记在 week 0，隔周回购买 week 1；取消单不进 cohort。"""
    settings = Settings(
        _env_file=None,
        warehouse_db_path=tmp_path / "warehouse.duckdb",
        imports_dir=tmp_path / "imports",
        shop_currency_to_usd_rate=1.0,
    )
    batch = _sample_orders_batch()
    later = {
        **batch.orders[0],
        "order_id": "gid://shopify/Order/9",
        "order_name": "#1009",
        "customer_id": "gid://shopify/Customer/C1",
        "created_at": "2026-11-08T09:00:00",
        "updated_at": "2026-11-08T09:00:00",
        "cancelled_at": None,
        "financial_status": "PAID",
        "gross_sales_usd": 30.00,
        "subtotal_usd": 30.00,
        "total_refunded_usd": 0.0,
    }
    cancelled = {
        **batch.orders[0],
        "order_id": "gid://shopify/Order/8",
        "order_name": "#1008",
        "customer_id": "gid://shopify/Customer/C9",
        "created_at": "2026-11-20T09:00:00",
        "updated_at": "2026-11-20T09:00:00",
        "cancelled_at": "2026-11-20T10:00:00",
        "financial_status": "PAID",
        "gross_sales_usd": 999.00,
        "total_refunded_usd": 0.0,
    }
    batch.orders.extend([later, cancelled])

    with WarehouseLoader(settings) as loader:
        loader.upsert_orders_batch(batch)
        cols, rows = loader.query("SELECT * FROM v_weekly_cohort ORDER BY week_index")
        weeks = [dict(zip(cols, row, strict=True)) for row in rows]
        assert [w["week_index"] for w in weeks] == [0, 1]
        assert all(w["cohort_customers"] == 1 for w in weeks)
        week0, week1 = weeks
        assert week0["active_customers"] == 1
        assert week0["order_count"] == 2
        assert week0["repeat_orders"] == 1
        assert week0["retention_pct"] == 100.00
        assert week0["net_revenue_usd"] == 140.00
        assert week1["order_count"] == 1
        assert week1["repeat_orders"] == 1
        assert week1["net_revenue_usd"] == 30.00
        assert week1["retention_pct"] == 100.00


def test_legacy_duckdb_schema_gains_rate_and_fulfillment_columns(tmp_path: Path) -> None:
    """已有旧库缺列时，打开数仓会补上汇率与尾程列，视图仍可创建。"""
    db_path = tmp_path / "warehouse.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE warehouse_settings (
            id INTEGER PRIMARY KEY,
            payment_fee_rate DOUBLE NOT NULL,
            payment_fixed_fee_usd DOUBLE NOT NULL,
            updated_at TIMESTAMP NOT NULL
        );
        CREATE TABLE ext_sku_costs (
            sku VARCHAR PRIMARY KEY,
            unit_cost_usd DOUBLE NOT NULL,
            shipping_cost_usd DOUBLE NOT NULL,
            notes VARCHAR,
            imported_at TIMESTAMP NOT NULL
        );
        """
    )
    conn.close()

    settings = Settings(
        _env_file=None,
        warehouse_db_path=db_path,
        imports_dir=tmp_path / "imports",
        shop_currency_to_usd_rate=1.5,
    )
    with WarehouseLoader(settings) as loader:
        rate = loader.conn.execute(
            "SELECT shop_currency_to_usd_rate FROM warehouse_settings WHERE id = 1"
        ).fetchone()
        assert rate is not None
        assert rate[0] == 1.5
        columns = [row[1] for row in loader.conn.execute("PRAGMA table_info('ext_sku_costs')").fetchall()]
        assert "fulfillment_cost_per_unit" in columns
        loader.query("SELECT * FROM v_daily_pnl")
        loader.query("SELECT * FROM v_weekly_cohort")

