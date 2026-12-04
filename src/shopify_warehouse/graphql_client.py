"""Shopify GraphQL Admin API 客户端（支持代理继承、积分限流等待与指数退避重试）。"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

import httpx

from shopify_warehouse.auth import TokenProvider
from shopify_warehouse.config import Settings


class ShopifyGraphQLError(RuntimeError):
    """Shopify GraphQL 请求或业务层错误。"""

    def __init__(self, message: str, *, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class ShopifyGraphQLClient:
    """生产级 Shopify GraphQL 客户端。

    特性：
    1. 默认构造 `httpx.Client(trust_env=True)`，自动兼容 Windows 本地代理环境变量。
    2. 解析 `extensions.cost.throttleStatus`，积分低于安全阈值时自动按 `restoreRate` 休眠。
    3. 针对网络抖动、HTTP 429、HTTP 5xx 与 GraphQL THROTTLED 错误执行指数退避重试。
    4. 针对模式 A 遇到 HTTP 401 时自动刷新令牌并重试一次。
    """

    def __init__(
        self,
        settings: Settings,
        token_provider: TokenProvider | None = None,
        *,
        http_client: httpx.Client | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        backoff_base_seconds: float = 1.0,
    ) -> None:
        self.settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=settings.http_timeout_seconds,
            trust_env=True,
        )
        self.token_provider = token_provider or TokenProvider(
            settings,
            http_client=self._client,
        )
        self._sleeper = sleeper
        self._backoff_base = backoff_base_seconds

    def __enter__(self) -> ShopifyGraphQLClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """仅关闭由本实例内部创建的 httpx.Client。"""
        if self._owns_client:
            self._client.close()

    def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行一条 GraphQL 查询并返回 `data` 字典。"""
        self.settings.require_shopify_config()
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        max_retries = self.settings.http_max_retries
        refreshed_on_401 = False

        for attempt in range(max_retries + 1):
            headers = self.token_provider.get_headers()
            try:
                response = self._client.post(
                    self.settings.graphql_endpoint,
                    json=payload,
                    headers=headers,
                )
            except httpx.TransportError as exc:
                if attempt >= max_retries:
                    raise ShopifyGraphQLError(
                        f"GraphQL 网络请求连续重试 {max_retries} 次仍失败：{exc}"
                    ) from exc
                self._sleeper(self._backoff_delay(attempt))
                continue

            # 2026 Client Credentials 令牌异常失效时，清缓存并刷新重试一次
            if (
                response.status_code == 401
                and self.settings.auth_mode == "client_credentials"
                and not refreshed_on_401
            ):
                refreshed_on_401 = True
                self.token_provider.invalidate()
                self.token_provider.get_access_token(force_refresh=True)
                continue

            # HTTP 429 或 5xx 服务端抖动：优先遵守 Retry-After，否则指数退避
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if attempt >= max_retries:
                    raise ShopifyGraphQLError(
                        f"Shopify GraphQL 返回 HTTP {response.status_code}，已超过最大重试次数。"
                    )
                delay = self._retry_after_or_backoff(response, attempt)
                self._sleeper(delay)
                continue

            if response.status_code >= 400:
                raise ShopifyGraphQLError(
                    f"Shopify GraphQL 请求失败（HTTP {response.status_code}）："
                    f"{response.text[:400]}"
                )

            try:
                body = response.json()
            except ValueError as exc:
                raise ShopifyGraphQLError("Shopify GraphQL 响应不是合法 JSON。") from exc

            throttle_status = self._extract_throttle_status(body)
            errors = body.get("errors") or []

            # GraphQL 层返回 THROTTLED：等待积分恢复后重试
            if errors and self._is_throttled_error(errors):
                if attempt >= max_retries:
                    raise ShopifyGraphQLError(
                        "Shopify GraphQL 持续触发 THROTTLED，已达到最大重试次数。",
                        errors=errors,
                    )
                delay = self._compute_throttle_wait(throttle_status, attempt)
                self._sleeper(delay)
                continue

            if errors:
                messages = "; ".join(str(err.get("message", err)) for err in errors)
                raise ShopifyGraphQLError(f"Shopify GraphQL 业务错误：{messages}", errors=errors)

            # 正常响应但剩余积分低于安全阈值：主动休眠后再交由上层继续翻页
            self._wait_if_low_bucket(throttle_status)

            data = body.get("data")
            if not isinstance(data, dict):
                raise ShopifyGraphQLError(f"Shopify GraphQL 响应缺少 data 字段：{body}")
            return data

        raise ShopifyGraphQLError("Shopify GraphQL 请求未能完成。")

    def _backoff_delay(self, attempt: int) -> float:
        """计算指数退避等待秒数。"""
        return float(self._backoff_base * (2**attempt))

    def _retry_after_or_backoff(self, response: httpx.Response, attempt: int) -> float:
        """优先使用响应头 Retry-After，解析失败时回退到指数退避。"""
        raw = response.headers.get("Retry-After")
        if raw:
            try:
                seconds = float(raw)
                if seconds > 0:
                    return seconds
            except ValueError:
                pass
        return self._backoff_delay(attempt)

    @staticmethod
    def _extract_throttle_status(body: dict[str, Any]) -> dict[str, Any] | None:
        """提取响应中的 extensions.cost.throttleStatus。"""
        extensions = body.get("extensions")
        if not isinstance(extensions, dict):
            return None
        cost = extensions.get("cost")
        if not isinstance(cost, dict):
            return None
        status = cost.get("throttleStatus")
        return status if isinstance(status, dict) else None

    @staticmethod
    def _is_throttled_error(errors: list[dict[str, Any]]) -> bool:
        """判断 GraphQL errors 是否属于限流错误。"""
        for err in errors:
            ext = err.get("extensions")
            if isinstance(ext, dict) and ext.get("code") == "THROTTLED":
                return True
            if "throttl" in str(err.get("message", "")).lower():
                return True
        return False

    def _compute_throttle_wait(
        self, throttle_status: dict[str, Any] | None, attempt: int
    ) -> float:
        """根据 throttleStatus 计算限流后的恢复等待时间。"""
        if throttle_status:
            available = float(throttle_status.get("currentlyAvailable", 0.0))
            restore_rate = float(throttle_status.get("restoreRate", 0.0))
            target = float(self.settings.graphql_min_available_points)
            if restore_rate > 0:
                needed = max(target - available, restore_rate)
                return round(math.ceil((needed / restore_rate) * 100) / 100 + 0.1, 3)
        return self._backoff_delay(attempt)

    def _wait_if_low_bucket(self, throttle_status: dict[str, Any] | None) -> None:
        """当剩余可用积分低于安全阈值时，按 restoreRate 主动等待恢复。"""
        if not throttle_status:
            return
        try:
            available = float(throttle_status.get("currentlyAvailable", 0.0))
            restore_rate = float(throttle_status.get("restoreRate", 0.0))
        except (TypeError, ValueError):
            return

        min_points = float(self.settings.graphql_min_available_points)
        if available < min_points and restore_rate > 0:
            needed = min_points - available
            wait_seconds = round(math.ceil((needed / restore_rate) * 100) / 100 + 0.1, 3)
            self._sleeper(wait_seconds)
