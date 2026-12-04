"""测试 GraphQL 游标分页、extensions.cost.throttleStatus 限流休眠与 429/5xx/401 重试。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from shopify_warehouse.auth import TokenProvider
from shopify_warehouse.config import Settings
from shopify_warehouse.extractor import ShopifyExtractor
from shopify_warehouse.graphql_client import ShopifyGraphQLClient


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    base = {
        "_env_file": None,
        "shopify_shop_domain": "vaulted-test.myshopify.com",
        "shopify_api_version": "2026-10",
        "shopify_access_token": "shpat_test_token",
        "token_cache_path": tmp_path / ".token_cache.json",
        "graphql_min_available_points": 200,
        "http_max_retries": 4,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_default_httpx_client_enables_trust_env(tmp_path: Path) -> None:
    """确保默认构建的 httpx.Client 显式开启 trust_env=True 以兼容 Windows 系统代理。"""
    settings = _make_settings(tmp_path)
    with ShopifyGraphQLClient(settings) as gql_client:
        assert gql_client._client._trust_env is True


def test_cursor_pagination_and_throttle_status_wait(tmp_path: Path) -> None:
    """验证订单两页游标分页拉取，以及剩余积分低于 200 时按 restoreRate 自动休眠。"""
    seen_cursors: list[str | None] = []
    seen_queries: list[str | None] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/admin/api/2026-10/graphql.json"
        assert request.headers["X-Shopify-Access-Token"] == "shpat_test_token"
        body = json.loads(request.content.decode("utf-8"))
        variables = body.get("variables") or {}
        cursor = variables.get("after")
        seen_cursors.append(cursor)
        seen_queries.append(variables.get("query"))

        if cursor is None:
            # 第 1 页：剩余积分 50 < 200，restoreRate=50 -> 需等待 (200-50)/50 + 0.1 = 3.1s
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orders": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor_page_2"},
                            "nodes": [
                                {
                                    "id": "gid://shopify/Order/1001",
                                    "name": "#1001",
                                    "createdAt": "2026-11-01T10:00:00Z",
                                    "updatedAt": "2026-11-01T10:05:00Z",
                                    "cancelledAt": None,
                                    "currencyCode": "USD",
                                    "displayFinancialStatus": "PAID",
                                    "displayFulfillmentStatus": "FULFILLED",
                                    "totalPriceSet": {"shopMoney": {"amount": "49.00", "currencyCode": "USD"}},
                                    "subtotalPriceSet": {"shopMoney": {"amount": "49.00"}},
                                    "totalDiscountsSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalShippingPriceSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalTaxSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalRefundedSet": {"shopMoney": {"amount": "0.00"}},
                                    "customer": {"id": "gid://shopify/Customer/1"},
                                    "customerJourneySummary": {
                                        "firstVisit": {
                                            "landingPage": "https://vaulted.store/?utm_source=tiktok",
                                            "referrerUrl": "https://www.tiktok.com/",
                                            "utmParameters": {
                                                "source": "tiktok",
                                                "medium": "social",
                                                "campaign": "pov_launch",
                                            },
                                        },
                                        "lastVisit": None,
                                    },
                                    "lineItems": {
                                        "nodes": [
                                            {
                                                "id": "gid://shopify/LineItem/11",
                                                "sku": "SKU-ESPEON",
                                                "title": "Espeon Deck Box",
                                                "variantTitle": "1 Box",
                                                "quantity": 1,
                                                "currentQuantity": 1,
                                                "variant": {"id": "gid://shopify/ProductVariant/111"},
                                                "product": {"id": "gid://shopify/Product/11"},
                                                "originalTotalSet": {"shopMoney": {"amount": "49.00"}},
                                                "discountedTotalSet": {"shopMoney": {"amount": "49.00"}},
                                            }
                                        ]
                                    },
                                    "refunds": [],
                                }
                            ],
                        }
                    },
                    "extensions": {
                        "cost": {
                            "throttleStatus": {
                                "maximumAvailable": 2000.0,
                                "currentlyAvailable": 50.0,
                                "restoreRate": 50.0,
                            }
                        }
                    },
                },
            )

        # 第 2 页：积分充足，无后续分页
        return httpx.Response(
            200,
            json={
                "data": {
                    "orders": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "id": "gid://shopify/Order/1002",
                                "name": "#1002",
                                "createdAt": "2026-11-02T12:00:00Z",
                                "updatedAt": "2026-11-02T12:15:00Z",
                                "cancelledAt": None,
                                "currencyCode": "USD",
                                "displayFinancialStatus": "PARTIALLY_REFUNDED",
                                "displayFulfillmentStatus": "FULFILLED",
                                "totalPriceSet": {"shopMoney": {"amount": "38.00", "currencyCode": "USD"}},
                                "subtotalPriceSet": {"shopMoney": {"amount": "38.00"}},
                                "totalDiscountsSet": {"shopMoney": {"amount": "0.00"}},
                                "totalShippingPriceSet": {"shopMoney": {"amount": "0.00"}},
                                "totalTaxSet": {"shopMoney": {"amount": "0.00"}},
                                "totalRefundedSet": {"shopMoney": {"amount": "10.00"}},
                                "customer": {"id": "gid://shopify/Customer/1"},
                                "customerJourneySummary": None,
                                "lineItems": {
                                    "nodes": [
                                        {
                                            "id": "gid://shopify/LineItem/22",
                                            "sku": "SKU-GRENINJA",
                                            "title": "Greninja Display Set",
                                            "variantTitle": "1 Set",
                                            "quantity": 1,
                                            "currentQuantity": 1,
                                            "variant": {"id": "gid://shopify/ProductVariant/222"},
                                            "product": {"id": "gid://shopify/Product/22"},
                                            "originalTotalSet": {"shopMoney": {"amount": "38.00"}},
                                            "discountedTotalSet": {"shopMoney": {"amount": "38.00"}},
                                        }
                                    ]
                                },
                                "refunds": [
                                    {
                                        "id": "gid://shopify/Refund/9001",
                                        "createdAt": "2026-11-03T08:00:00Z",
                                        "note": "partial refund",
                                        "totalRefundedSet": {"shopMoney": {"amount": "10.00", "currencyCode": "USD"}},
                                        "refundLineItems": {"nodes": []},
                                    }
                                ],
                            }
                        ],
                    }
                },
                "extensions": {
                    "cost": {
                        "throttleStatus": {
                            "maximumAvailable": 2000.0,
                            "currentlyAvailable": 1900.0,
                            "restoreRate": 100.0,
                        }
                    }
                },
            },
        )

    settings = _make_settings(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        gql = ShopifyGraphQLClient(
            settings,
            http_client=http_client,
            sleeper=sleeps.append,
        )
        extractor = ShopifyExtractor(gql, page_size=1)
        result = extractor.extract_orders(updated_since="2026-11-01")

    assert seen_cursors == [None, "cursor_page_2"]
    assert seen_queries == ["updated_at:>='2026-11-01T00:00:00Z'", "updated_at:>='2026-11-01T00:00:00Z'"]
    assert result.pages_fetched == 2
    assert len(result.orders) == 2
    assert len(result.line_items) == 2
    assert len(result.refunds) == 1
    assert result.max_updated_at == "2026-11-02T12:15:00Z"
    assert result.orders[0]["first_utm_source"] == "tiktok"
    # 断言第 1 页积分不足时触发了精准限流休眠
    assert len(sleeps) == 1
    assert sleeps[0] == 3.1


def test_retries_on_transport_error_429_503_and_graphql_throttled(tmp_path: Path) -> None:
    """验证网络抖动、HTTP 429（Retry-After）、HTTP 503 与 GraphQL THROTTLED 均可自动退避重试并成功。"""
    attempt = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise httpx.ReadTimeout("模拟网络抖动", request=request)
        if attempt == 2:
            return httpx.Response(429, headers={"Retry-After": "2.5"}, text="rate limited")
        if attempt == 3:
            return httpx.Response(503, text="service unavailable")
        if attempt == 4:
            return httpx.Response(
                200,
                json={
                    "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
                    "extensions": {
                        "cost": {
                            "throttleStatus": {
                                "currentlyAvailable": 0.0,
                                "restoreRate": 100.0,
                            }
                        }
                    },
                },
            )
        return httpx.Response(200, json={"data": {"shop": {"name": "Vaulted Collectibles"}}})

    settings = _make_settings(tmp_path, http_max_retries=5)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        gql = ShopifyGraphQLClient(
            settings,
            http_client=http_client,
            sleeper=sleeps.append,
            backoff_base_seconds=0.5,
        )
        data = gql.execute("{ shop { name } }")

    assert data == {"shop": {"name": "Vaulted Collectibles"}}
    assert attempt == 5
    # 依次对应：attempt0 退避 0.5s、429 Retry-After 2.5s、attempt2 退避 2.0s、THROTTLED 2.1s
    assert sleeps == [0.5, 2.5, 2.0, 2.1]


def test_auto_refresh_on_401_in_client_credentials_mode(tmp_path: Path) -> None:
    """模式 A 遇到 HTTP 401 时，应自动失效旧缓存、重新换取令牌并成功完成 GraphQL 请求。"""
    oauth_calls = 0
    gql_tokens_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls
        if request.url.path == "/admin/oauth/access_token":
            oauth_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"shpat_cc_{oauth_calls}", "expires_in": 86400},
            )

        token = request.headers["X-Shopify-Access-Token"]
        gql_tokens_seen.append(token)
        if token == "shpat_cc_1":
            return httpx.Response(401, text="Unauthorized")
        return httpx.Response(200, json={"data": {"ok": True}})

    settings = Settings(
        _env_file=None,
        shopify_shop_domain="cc-retry.myshopify.com",
        shopify_client_id="cid",
        shopify_client_secret="csec",
        shopify_access_token=None,
        token_cache_path=tmp_path / ".token_cache.json",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        provider = TokenProvider(settings, http_client=http_client)
        gql = ShopifyGraphQLClient(settings, token_provider=provider, http_client=http_client)
        data = gql.execute("{ ok }")

    assert data == {"ok": True}
    assert oauth_calls == 2
    assert gql_tokens_seen == ["shpat_cc_1", "shpat_cc_2"]
