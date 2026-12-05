"""DuckDB 本地数仓建表、幂等 Upsert、水位线管理与外部 CSV 融合模块。"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from shopify_warehouse.config import Settings
from shopify_warehouse.extractor import (
    CustomersExtractionResult,
    OrdersExtractionResult,
    ProductsExtractionResult,
)
from shopify_warehouse.views import create_analytics_views

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS warehouse_settings (
    id INTEGER PRIMARY KEY,
    payment_fee_rate DOUBLE NOT NULL,
    payment_fixed_fee_usd DOUBLE NOT NULL,
    shop_currency_to_usd_rate DOUBLE NOT NULL DEFAULT 1.0,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    resource VARCHAR PRIMARY KEY,
    last_updated_at VARCHAR,
    last_synced_at TIMESTAMP NOT NULL,
    last_row_count BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_orders (
    order_id VARCHAR PRIMARY KEY,
    order_name VARCHAR,
    customer_id VARCHAR,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    cancelled_at TIMESTAMP,
    currency_code VARCHAR,
    financial_status VARCHAR,
    fulfillment_status VARCHAR,
    gross_sales_usd DOUBLE,
    subtotal_usd DOUBLE,
    total_discounts_usd DOUBLE,
    shipping_revenue_usd DOUBLE,
    total_tax_usd DOUBLE,
    total_refunded_usd DOUBLE,
    first_landing_url VARCHAR,
    first_referrer_url VARCHAR,
    first_utm_source VARCHAR,
    first_utm_medium VARCHAR,
    first_utm_campaign VARCHAR,
    last_landing_url VARCHAR,
    last_referrer_url VARCHAR,
    last_utm_source VARCHAR,
    last_utm_medium VARCHAR,
    last_utm_campaign VARCHAR,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_order_line_items (
    line_item_id VARCHAR PRIMARY KEY,
    order_id VARCHAR NOT NULL,
    product_id VARCHAR,
    variant_id VARCHAR,
    sku VARCHAR,
    title VARCHAR,
    variant_title VARCHAR,
    quantity INTEGER,
    current_quantity INTEGER,
    original_total_usd DOUBLE,
    discounted_total_usd DOUBLE,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_refunds (
    refund_id VARCHAR PRIMARY KEY,
    order_id VARCHAR NOT NULL,
    created_at TIMESTAMP,
    note VARCHAR,
    currency_code VARCHAR,
    total_refunded_usd DOUBLE,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_refund_line_items (
    refund_line_key VARCHAR PRIMARY KEY,
    refund_id VARCHAR NOT NULL,
    order_id VARCHAR NOT NULL,
    line_item_id VARCHAR,
    sku VARCHAR,
    quantity INTEGER,
    subtotal_usd DOUBLE,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_products (
    product_id VARCHAR PRIMARY KEY,
    title VARCHAR,
    handle VARCHAR,
    status VARCHAR,
    product_type VARCHAR,
    vendor VARCHAR,
    total_inventory INTEGER,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_variants (
    variant_id VARCHAR PRIMARY KEY,
    product_id VARCHAR NOT NULL,
    sku VARCHAR,
    title VARCHAR,
    price_usd DOUBLE,
    compare_at_price_usd DOUBLE,
    inventory_quantity INTEGER,
    updated_at TIMESTAMP,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_customers (
    customer_id VARCHAR PRIMARY KEY,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    number_of_orders INTEGER,
    amount_spent_usd DOUBLE,
    currency_code VARCHAR,
    state VARCHAR,
    country_code VARCHAR,
    country VARCHAR,
    province VARCHAR,
    synced_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS ext_sku_costs (
    sku VARCHAR PRIMARY KEY,
    unit_cost_usd DOUBLE NOT NULL,
    shipping_cost_usd DOUBLE NOT NULL,
    fulfillment_cost_per_unit DOUBLE NOT NULL DEFAULT 0.0,
    notes VARCHAR,
    imported_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS ext_ad_spend (
    spend_date DATE NOT NULL,
    channel VARCHAR NOT NULL,
    campaign VARCHAR NOT NULL,
    spend_usd DOUBLE NOT NULL,
    imported_at TIMESTAMP NOT NULL
);
"""


@dataclass(slots=True)
class CsvImportSummary:
    """外部 CSV 导入执行汇总。"""

    sku_costs_found: bool
    sku_costs_rows: int
    ad_spend_found: bool
    ad_spend_rows: int
    missing_cost_skus: list[str]


def _utc_now_naive() -> datetime:
    """返回无时区信息的 UTC 当前时间，与 DuckDB TIMESTAMP 字段对齐。"""
    return datetime.now(UTC).replace(tzinfo=None)


def _parse_float(value: Any, default: float = 0.0) -> float:
    """将 CSV 单元格字符串安全解析为浮点数。"""
    if value is None:
        return default
    text = str(value).strip().replace(",", "")
    if not text:
        return default
    return float(text)


class WarehouseLoader:
    """DuckDB 本地数仓管理器，负责建表、幂等写入、CSV 融合与查询。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        db_path = settings.warehouse_db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = duckdb.connect(str(db_path))
        self.initialize()

    def __enter__(self) -> WarehouseLoader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """安全关闭 DuckDB 连接，释放文件锁（方便 DBeaver 读取）。"""
        self.conn.close()

    def initialize(self) -> None:
        """初始化物理表、写入财务核算参数并刷新分析视图。"""
        self.conn.execute(SCHEMA_DDL)
        self._ensure_column(
            "warehouse_settings",
            "shop_currency_to_usd_rate",
            "shop_currency_to_usd_rate DOUBLE DEFAULT 1.0",
        )
        self._ensure_column(
            "ext_sku_costs",
            "fulfillment_cost_per_unit",
            "fulfillment_cost_per_unit DOUBLE DEFAULT 0.0",
        )
        self.conn.execute(
            """
            INSERT OR REPLACE INTO warehouse_settings
                (id, payment_fee_rate, payment_fixed_fee_usd, shop_currency_to_usd_rate, updated_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            [
                self.settings.payment_fee_rate,
                self.settings.payment_fixed_fee_usd,
                self.settings.shop_currency_to_usd_rate,
                _utc_now_naive(),
            ],
        )
        create_analytics_views(self.conn)

    def _ensure_column(self, table: str, column: str, column_ddl: str) -> None:
        """为已有本地库补列。新库的 CREATE TABLE 已包含该列时为空操作。"""
        rows = self.conn.execute(f"PRAGMA table_info('{table}')").fetchall()
        existing = {str(row[1]) for row in rows}
        if column not in existing:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_ddl}")

    def get_watermark(self, resource: str) -> str | None:
        """读取指定资源的上一次增量同步水位线（ISO 字符串）。"""
        row = self.conn.execute(
            "SELECT last_updated_at FROM sync_state WHERE resource = ?",
            [resource],
        ).fetchone()
        return str(row[0]) if row and row[0] else None

    def set_watermark(self, resource: str, last_updated_at: str | None, row_count: int) -> None:
        """更新指定资源的增量水位线与同步统计。"""
        existing = self.get_watermark(resource)
        effective_ts = last_updated_at or existing
        self.conn.execute(
            """
            INSERT OR REPLACE INTO sync_state
                (resource, last_updated_at, last_synced_at, last_row_count)
            VALUES (?, ?, ?, ?)
            """,
            [resource, effective_ts, _utc_now_naive(), row_count],
        )

    def upsert_orders_batch(self, batch: OrdersExtractionResult) -> dict[str, int]:
        """幂等写入订单、行项目、退款与退款明细（同一事务提交）。"""
        now = _utc_now_naive()
        self.conn.execute("BEGIN TRANSACTION")
        try:
            if batch.orders:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_orders (
                        order_id, order_name, customer_id, created_at, updated_at, cancelled_at,
                        currency_code, financial_status, fulfillment_status,
                        gross_sales_usd, subtotal_usd, total_discounts_usd,
                        shipping_revenue_usd, total_tax_usd, total_refunded_usd,
                        first_landing_url, first_referrer_url,
                        first_utm_source, first_utm_medium, first_utm_campaign,
                        last_landing_url, last_referrer_url,
                        last_utm_source, last_utm_medium, last_utm_campaign,
                        synced_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?
                    )
                    """,
                    [
                        (
                            o["order_id"],
                            o["order_name"],
                            o["customer_id"],
                            o["created_at"],
                            o["updated_at"],
                            o["cancelled_at"],
                            o["currency_code"],
                            o["financial_status"],
                            o["fulfillment_status"],
                            o["gross_sales_usd"],
                            o["subtotal_usd"],
                            o["total_discounts_usd"],
                            o["shipping_revenue_usd"],
                            o["total_tax_usd"],
                            o["total_refunded_usd"],
                            o["first_landing_url"],
                            o["first_referrer_url"],
                            o["first_utm_source"],
                            o["first_utm_medium"],
                            o["first_utm_campaign"],
                            o["last_landing_url"],
                            o["last_referrer_url"],
                            o["last_utm_source"],
                            o["last_utm_medium"],
                            o["last_utm_campaign"],
                            now,
                        )
                        for o in batch.orders
                    ],
                )

            if batch.line_items:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_order_line_items (
                        line_item_id, order_id, product_id, variant_id, sku,
                        title, variant_title, quantity, current_quantity,
                        original_total_usd, discounted_total_usd, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            li["line_item_id"],
                            li["order_id"],
                            li["product_id"],
                            li["variant_id"],
                            li["sku"],
                            li["title"],
                            li["variant_title"],
                            li["quantity"],
                            li["current_quantity"],
                            li["original_total_usd"],
                            li["discounted_total_usd"],
                            now,
                        )
                        for li in batch.line_items
                    ],
                )

            if batch.refunds:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_refunds (
                        refund_id, order_id, created_at, note,
                        currency_code, total_refunded_usd, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rf["refund_id"],
                            rf["order_id"],
                            rf["created_at"],
                            rf["note"],
                            rf["currency_code"],
                            rf["total_refunded_usd"],
                            now,
                        )
                        for rf in batch.refunds
                    ],
                )

            if batch.refund_line_items:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_refund_line_items (
                        refund_line_key, refund_id, order_id, line_item_id,
                        sku, quantity, subtotal_usd, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rli["refund_line_key"],
                            rli["refund_id"],
                            rli["order_id"],
                            rli["line_item_id"],
                            rli["sku"],
                            rli["quantity"],
                            rli["subtotal_usd"],
                            now,
                        )
                        for rli in batch.refund_line_items
                    ],
                )

            self.set_watermark("orders", batch.max_updated_at, len(batch.orders))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        return {
            "orders": len(batch.orders),
            "line_items": len(batch.line_items),
            "refunds": len(batch.refunds),
            "refund_line_items": len(batch.refund_line_items),
        }

    def upsert_products_batch(self, batch: ProductsExtractionResult) -> dict[str, int]:
        """幂等写入商品主表与变体表。"""
        now = _utc_now_naive()
        self.conn.execute("BEGIN TRANSACTION")
        try:
            if batch.products:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_products (
                        product_id, title, handle, status, product_type, vendor,
                        total_inventory, created_at, updated_at, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            p["product_id"],
                            p["title"],
                            p["handle"],
                            p["status"],
                            p["product_type"],
                            p["vendor"],
                            p["total_inventory"],
                            p["created_at"],
                            p["updated_at"],
                            now,
                        )
                        for p in batch.products
                    ],
                )

            if batch.variants:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_variants (
                        variant_id, product_id, sku, title, price_usd,
                        compare_at_price_usd, inventory_quantity, updated_at, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            v["variant_id"],
                            v["product_id"],
                            v["sku"],
                            v["title"],
                            v["price_usd"],
                            v["compare_at_price_usd"],
                            v["inventory_quantity"],
                            v["updated_at"],
                            now,
                        )
                        for v in batch.variants
                    ],
                )

            self.set_watermark("products", batch.max_updated_at, len(batch.products))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        return {"products": len(batch.products), "variants": len(batch.variants)}

    def upsert_customers_batch(self, batch: CustomersExtractionResult) -> dict[str, int]:
        """幂等写入客户基础统计表。"""
        now = _utc_now_naive()
        self.conn.execute("BEGIN TRANSACTION")
        try:
            if batch.customers:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO raw_customers (
                        customer_id, created_at, updated_at, number_of_orders,
                        amount_spent_usd, currency_code, state,
                        country_code, country, province, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            c["customer_id"],
                            c["created_at"],
                            c["updated_at"],
                            c["number_of_orders"],
                            c["amount_spent_usd"],
                            c["currency_code"],
                            c["state"],
                            c["country_code"],
                            c["country"],
                            c["province"],
                            now,
                        )
                        for c in batch.customers
                    ],
                )

            self.set_watermark("customers", batch.max_updated_at, len(batch.customers))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        return {"customers": len(batch.customers)}

    def import_csv_files(self, imports_dir: Path | None = None) -> CsvImportSummary:
        """导入 `imports/sku_costs.csv` 与 `imports/ad_spend.csv`；缺失时保持空表不报错。"""
        target_dir = imports_dir or self.settings.imports_dir
        sku_csv = target_dir / "sku_costs.csv"
        ad_csv = target_dir / "ad_spend.csv"
        now = _utc_now_naive()

        sku_rows = 0
        ad_rows = 0

        self.conn.execute("BEGIN TRANSACTION")
        try:
            self.conn.execute("DELETE FROM ext_sku_costs")
            if sku_csv.exists():
                rows_to_insert: list[tuple[Any, ...]] = []
                with sku_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                    reader = csv.DictReader(fh)
                    for raw_row in reader:
                        row = {
                            (k or "").strip().lower(): (v or "").strip()
                            for k, v in raw_row.items()
                        }
                        sku = row.get("sku", "")
                        if not sku:
                            continue
                        rows_to_insert.append(
                            (
                                sku,
                                _parse_float(row.get("unit_cost_usd"), 0.0),
                                _parse_float(row.get("shipping_cost_usd"), 0.0),
                                _parse_float(row.get("fulfillment_cost_per_unit"), 0.0),
                                row.get("notes", ""),
                                now,
                            )
                        )
                if rows_to_insert:
                    self.conn.executemany(
                        """
                        INSERT OR REPLACE INTO ext_sku_costs
                            (sku, unit_cost_usd, shipping_cost_usd, fulfillment_cost_per_unit, notes, imported_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )
                    sku_rows = self.conn.execute(
                        "SELECT COUNT(*) FROM ext_sku_costs"
                    ).fetchone()[0]

            self.conn.execute("DELETE FROM ext_ad_spend")
            if ad_csv.exists():
                ad_insert: list[tuple[Any, ...]] = []
                with ad_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                    reader = csv.DictReader(fh)
                    for raw_row in reader:
                        row = {
                            (k or "").strip().lower(): (v or "").strip()
                            for k, v in raw_row.items()
                        }
                        spend_date = row.get("date", "")
                        if not spend_date:
                            continue
                        channel = (row.get("channel") or "other").lower()
                        campaign = row.get("campaign") or "(default)"
                        ad_insert.append(
                            (
                                spend_date,
                                channel,
                                campaign,
                                _parse_float(row.get("spend_usd"), 0.0),
                                now,
                            )
                        )
                if ad_insert:
                    self.conn.executemany(
                        """
                        INSERT INTO ext_ad_spend
                            (spend_date, channel, campaign, spend_usd, imported_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        ad_insert,
                    )
                    ad_rows = len(ad_insert)

            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        create_analytics_views(self.conn)
        missing_skus = self.get_missing_cost_skus()
        return CsvImportSummary(
            sku_costs_found=sku_csv.exists(),
            sku_costs_rows=sku_rows,
            ad_spend_found=ad_csv.exists(),
            ad_spend_rows=ad_rows,
            missing_cost_skus=missing_skus,
        )

    def get_missing_cost_skus(self) -> list[str]:
        """返回在库或已成交但尚未录入 `ext_sku_costs` 的全部 SKU 列表。"""
        rows = self.conn.execute(
            """
            SELECT sku
            FROM v_sku_performance
            WHERE cost_status = 'MISSING_COST'
            ORDER BY sku
            """
        ).fetchall()
        return [str(r[0]) for r in rows]

    def query(self, sql_text: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        """执行任意 SQL 查询并返回 `(列名列表, 数据行列表)`。"""
        cursor = self.conn.execute(sql_text)
        if cursor.description is None:
            return [], []
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        return columns, rows
