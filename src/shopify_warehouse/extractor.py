"""Shopify GraphQL Admin API 增量数据拉取模块（支持游标分页与水位线过滤）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from shopify_warehouse.graphql_client import ShopifyGraphQLClient

ORDERS_QUERY = """
query ExtractOrders($first: Int!, $after: String, $query: String) {
  orders(first: $first, after: $after, sortKey: UPDATED_AT, query: $query) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      name
      createdAt
      updatedAt
      cancelledAt
      currencyCode
      displayFinancialStatus
      displayFulfillmentStatus
      totalPriceSet { shopMoney { amount currencyCode } }
      subtotalPriceSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      totalRefundedSet { shopMoney { amount } }
      customer {
        id
      }
      customerJourneySummary {
        firstVisit {
          landingPage
          referrerUrl
          utmParameters {
            source
            medium
            campaign
          }
        }
        lastVisit {
          landingPage
          referrerUrl
          utmParameters {
            source
            medium
            campaign
          }
        }
      }
      lineItems(first: 100) {
        nodes {
          id
          sku
          title
          variantTitle
          quantity
          currentQuantity
          variant { id }
          product { id }
          originalTotalSet { shopMoney { amount } }
          discountedTotalSet { shopMoney { amount } }
        }
      }
      refunds(first: 20) {
        id
        createdAt
        note
        totalRefundedSet { shopMoney { amount currencyCode } }
        refundLineItems(first: 100) {
          nodes {
            quantity
            subtotalSet { shopMoney { amount } }
            lineItem {
              id
              sku
            }
          }
        }
      }
    }
  }
}
"""

PRODUCTS_QUERY = """
query ExtractProducts($first: Int!, $after: String, $query: String) {
  products(first: $first, after: $after, sortKey: UPDATED_AT, query: $query) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      title
      handle
      status
      productType
      vendor
      totalInventory
      createdAt
      updatedAt
      variants(first: 100) {
        nodes {
          id
          sku
          title
          price
          compareAtPrice
          inventoryQuantity
          updatedAt
        }
      }
    }
  }
}
"""

CUSTOMERS_QUERY = """
query ExtractCustomers($first: Int!, $after: String, $query: String) {
  customers(first: $first, after: $after, sortKey: UPDATED_AT, query: $query) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      createdAt
      updatedAt
      numberOfOrders
      amountSpent {
        amount
        currencyCode
      }
      state
      defaultAddress {
        countryCodeV2
        country
        province
      }
    }
  }
}
"""


@dataclass(slots=True)
class OrdersExtractionResult:
    """订单及关联明细/退款拉取结果。"""

    orders: list[dict[str, Any]] = field(default_factory=list)
    line_items: list[dict[str, Any]] = field(default_factory=list)
    refunds: list[dict[str, Any]] = field(default_factory=list)
    refund_line_items: list[dict[str, Any]] = field(default_factory=list)
    pages_fetched: int = 0
    max_updated_at: str | None = None


@dataclass(slots=True)
class ProductsExtractionResult:
    """商品与变体拉取结果。"""

    products: list[dict[str, Any]] = field(default_factory=list)
    variants: list[dict[str, Any]] = field(default_factory=list)
    pages_fetched: int = 0
    max_updated_at: str | None = None


@dataclass(slots=True)
class CustomersExtractionResult:
    """客户基础统计信息拉取结果（已脱敏，不含敏感 PII）。"""

    customers: list[dict[str, Any]] = field(default_factory=list)
    pages_fetched: int = 0
    max_updated_at: str | None = None


def _to_float(value: Any, default: float = 0.0) -> float:
    """将金额字符串安全转换为浮点数。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    """将数量字段安全转换为整数。"""
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _money_amount(money_bag: Any) -> float:
    """从 Shopify MoneyBag（{shopMoney: {amount}}）提取金额。"""
    if not isinstance(money_bag, dict):
        return 0.0
    shop_money = money_bag.get("shopMoney")
    if not isinstance(shop_money, dict):
        return 0.0
    return _to_float(shop_money.get("amount"), 0.0)


def _money_currency(money_bag: Any, fallback: str = "") -> str:
    """从 Shopify MoneyBag 提取币种代码。"""
    if not isinstance(money_bag, dict):
        return fallback
    shop_money = money_bag.get("shopMoney")
    if not isinstance(shop_money, dict):
        return fallback
    return str(shop_money.get("currencyCode") or fallback)


def build_updated_since_query(updated_since: str | None) -> str | None:
    """将起始日期或 ISO 时间戳转换为 Shopify Search Query。"""
    if not updated_since:
        return None
    cleaned = updated_since.strip()
    if not cleaned:
        return None
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        cleaned = f"{cleaned}T00:00:00Z"
    return f"updated_at:>='{cleaned}'"


def _update_max_ts(current: str | None, candidate: str | None) -> str | None:
    """比较 ISO-8601 UTC 时间字符串并保留最新水位线。"""
    if not candidate:
        return current
    if not current or candidate > current:
        return candidate
    return current


class ShopifyExtractor:
    """基于游标分页与 `updated_at` 增量的 Shopify 数据拉取器。"""

    def __init__(self, client: ShopifyGraphQLClient, *, page_size: int = 50) -> None:
        self.client = client
        self.page_size = page_size

    def extract_orders(
        self,
        *,
        updated_since: str | None = None,
        on_page: Callable[[int, int], None] | None = None,
    ) -> OrdersExtractionResult:
        """分页拉取订单、行项目、退款主表与退款明细。"""
        result = OrdersExtractionResult()
        search_query = build_updated_since_query(updated_since)
        cursor: str | None = None

        while True:
            data = self.client.execute(
                ORDERS_QUERY,
                variables={
                    "first": self.page_size,
                    "after": cursor,
                    "query": search_query,
                },
            )
            conn = data.get("orders") or {}
            nodes = conn.get("nodes") or []
            result.pages_fetched += 1

            for node in nodes:
                order_id = str(node["id"])
                updated_at = node.get("updatedAt")
                result.max_updated_at = _update_max_ts(result.max_updated_at, updated_at)

                journey = node.get("customerJourneySummary") or {}
                first_visit = journey.get("firstVisit") or {}
                last_visit = journey.get("lastVisit") or {}
                first_utm = first_visit.get("utmParameters") or {}
                last_utm = last_visit.get("utmParameters") or {}
                customer = node.get("customer") or {}

                currency = str(
                    node.get("currencyCode")
                    or _money_currency(node.get("totalPriceSet"), "USD")
                )

                result.orders.append(
                    {
                        "order_id": order_id,
                        "order_name": node.get("name"),
                        "customer_id": customer.get("id"),
                        "created_at": node.get("createdAt"),
                        "updated_at": updated_at,
                        "cancelled_at": node.get("cancelledAt"),
                        "currency_code": currency,
                        "financial_status": node.get("displayFinancialStatus"),
                        "fulfillment_status": node.get("displayFulfillmentStatus"),
                        "gross_sales_usd": _money_amount(node.get("totalPriceSet")),
                        "subtotal_usd": _money_amount(node.get("subtotalPriceSet")),
                        "total_discounts_usd": _money_amount(node.get("totalDiscountsSet")),
                        "shipping_revenue_usd": _money_amount(node.get("totalShippingPriceSet")),
                        "total_tax_usd": _money_amount(node.get("totalTaxSet")),
                        "total_refunded_usd": _money_amount(node.get("totalRefundedSet")),
                        "first_landing_url": first_visit.get("landingPage"),
                        "first_referrer_url": first_visit.get("referrerUrl"),
                        "first_utm_source": first_utm.get("source"),
                        "first_utm_medium": first_utm.get("medium"),
                        "first_utm_campaign": first_utm.get("campaign"),
                        "last_landing_url": last_visit.get("landingPage"),
                        "last_referrer_url": last_visit.get("referrerUrl"),
                        "last_utm_source": last_utm.get("source"),
                        "last_utm_medium": last_utm.get("medium"),
                        "last_utm_campaign": last_utm.get("campaign"),
                    }
                )

                for li in (node.get("lineItems") or {}).get("nodes") or []:
                    variant = li.get("variant") or {}
                    product = li.get("product") or {}
                    sku_val = (li.get("sku") or "").strip()
                    result.line_items.append(
                        {
                            "line_item_id": str(li["id"]),
                            "order_id": order_id,
                            "product_id": product.get("id"),
                            "variant_id": variant.get("id"),
                            "sku": sku_val or None,
                            "title": li.get("title"),
                            "variant_title": li.get("variantTitle"),
                            "quantity": _to_int(li.get("quantity"), 0),
                            "current_quantity": _to_int(
                                li.get("currentQuantity"), _to_int(li.get("quantity"), 0)
                            ),
                            "original_total_usd": _money_amount(li.get("originalTotalSet")),
                            "discounted_total_usd": _money_amount(li.get("discountedTotalSet")),
                        }
                    )

                for rf in node.get("refunds") or []:
                    refund_id = str(rf["id"])
                    result.refunds.append(
                        {
                            "refund_id": refund_id,
                            "order_id": order_id,
                            "created_at": rf.get("createdAt"),
                            "note": rf.get("note"),
                            "currency_code": _money_currency(
                                rf.get("totalRefundedSet"), currency
                            ),
                            "total_refunded_usd": _money_amount(rf.get("totalRefundedSet")),
                        }
                    )
                    for idx, rli in enumerate(
                        (rf.get("refundLineItems") or {}).get("nodes") or []
                    ):
                        li_ref = rli.get("lineItem") or {}
                        li_id = str(li_ref.get("id") or f"idx_{idx}")
                        sku_val = (li_ref.get("sku") or "").strip()
                        result.refund_line_items.append(
                            {
                                "refund_line_key": f"{refund_id}::{li_id}",
                                "refund_id": refund_id,
                                "order_id": order_id,
                                "line_item_id": li_ref.get("id"),
                                "sku": sku_val or None,
                                "quantity": _to_int(rli.get("quantity"), 0),
                                "subtotal_usd": _money_amount(rli.get("subtotalSet")),
                            }
                        )

            if on_page:
                on_page(result.pages_fetched, len(result.orders))

            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
            if not cursor:
                break

        return result

    def extract_products(
        self,
        *,
        updated_since: str | None = None,
        on_page: Callable[[int, int], None] | None = None,
    ) -> ProductsExtractionResult:
        """分页拉取商品与变体（SKU、价格、对比价、库存）。"""
        result = ProductsExtractionResult()
        search_query = build_updated_since_query(updated_since)
        cursor: str | None = None

        while True:
            data = self.client.execute(
                PRODUCTS_QUERY,
                variables={
                    "first": self.page_size,
                    "after": cursor,
                    "query": search_query,
                },
            )
            conn = data.get("products") or {}
            nodes = conn.get("nodes") or []
            result.pages_fetched += 1

            for node in nodes:
                product_id = str(node["id"])
                updated_at = node.get("updatedAt")
                result.max_updated_at = _update_max_ts(result.max_updated_at, updated_at)

                result.products.append(
                    {
                        "product_id": product_id,
                        "title": node.get("title"),
                        "handle": node.get("handle"),
                        "status": node.get("status"),
                        "product_type": node.get("productType"),
                        "vendor": node.get("vendor"),
                        "total_inventory": _to_int(node.get("totalInventory"), 0),
                        "created_at": node.get("createdAt"),
                        "updated_at": updated_at,
                    }
                )

                for var in (node.get("variants") or {}).get("nodes") or []:
                    sku_val = (var.get("sku") or "").strip()
                    compare_raw = var.get("compareAtPrice")
                    result.variants.append(
                        {
                            "variant_id": str(var["id"]),
                            "product_id": product_id,
                            "sku": sku_val or None,
                            "title": var.get("title"),
                            "price_usd": _to_float(var.get("price"), 0.0),
                            "compare_at_price_usd": (
                                _to_float(compare_raw) if compare_raw not in (None, "") else None
                            ),
                            "inventory_quantity": _to_int(var.get("inventoryQuantity"), 0),
                            "updated_at": var.get("updatedAt") or updated_at,
                        }
                    )

            if on_page:
                on_page(result.pages_fetched, len(result.products))

            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
            if not cursor:
                break

        return result

    def extract_customers(
        self,
        *,
        updated_since: str | None = None,
        on_page: Callable[[int, int], None] | None = None,
    ) -> CustomersExtractionResult:
        """分页拉取客户基础统计信息（仅保留分析字段，避免存储敏感个人隐私）。"""
        result = CustomersExtractionResult()
        search_query = build_updated_since_query(updated_since)
        cursor: str | None = None

        while True:
            data = self.client.execute(
                CUSTOMERS_QUERY,
                variables={
                    "first": self.page_size,
                    "after": cursor,
                    "query": search_query,
                },
            )
            conn = data.get("customers") or {}
            nodes = conn.get("nodes") or []
            result.pages_fetched += 1

            for node in nodes:
                updated_at = node.get("updatedAt")
                result.max_updated_at = _update_max_ts(result.max_updated_at, updated_at)
                amount_spent = node.get("amountSpent") or {}
                addr = node.get("defaultAddress") or {}

                result.customers.append(
                    {
                        "customer_id": str(node["id"]),
                        "created_at": node.get("createdAt"),
                        "updated_at": updated_at,
                        "number_of_orders": _to_int(node.get("numberOfOrders"), 0),
                        "amount_spent_usd": _to_float(amount_spent.get("amount"), 0.0),
                        "currency_code": amount_spent.get("currencyCode") or "USD",
                        "state": node.get("state"),
                        "country_code": addr.get("countryCodeV2"),
                        "country": addr.get("country"),
                        "province": addr.get("province"),
                    }
                )

            if on_page:
                on_page(result.pages_fetched, len(result.customers))

            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
            if not cursor:
                break

        return result
