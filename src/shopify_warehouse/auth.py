"""Shopify 鉴权双模式支持模块（兼容 2026 Client Credentials Grant 与 Legacy 静态令牌）。"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from shopify_warehouse.config import Settings

# 令牌到期前提前 10 分钟（600 秒）主动刷新，防止长耗时分页中途失效
REFRESH_BUFFER_SECONDS = 600
# Shopify Client Credentials 默认令牌有效期（24 小时）
DEFAULT_TOKEN_TTL_SECONDS = 86399


class ShopifyAuthError(RuntimeError):
    """Shopify 鉴权配置缺失或令牌换取失败异常。"""


@dataclass(slots=True)
class CachedToken:
    """本地持久化的访问令牌缓存结构。"""

    shop_domain: str
    client_id: str
    access_token: str
    expires_at: float

    def is_valid(self, now: float, buffer_seconds: int = REFRESH_BUFFER_SECONDS) -> bool:
        """判断令牌是否仍处于安全有效期内（距到期超过 buffer_seconds）。"""
        return bool(self.access_token) and now < (self.expires_at - buffer_seconds)


class TokenProvider:
    """自动识别双模式并管理 Shopify Admin API 访问令牌的生命周期。"""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        refresh_buffer_seconds: int = REFRESH_BUFFER_SECONDS,
    ) -> None:
        self.settings = settings
        self._external_client = http_client
        self._clock = clock
        self._refresh_buffer_seconds = refresh_buffer_seconds
        self._memory_cache: CachedToken | None = None

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        """获取当前可用的 Admin API Token。

        - 模式 A（client_credentials）：优先读取未临期的内存/本地文件缓存，
          到期前 10 分钟或 force_refresh=True 时自动换取新令牌并写回缓存。
        - 模式 B（legacy_token）：直接返回配置的静态令牌。
        """
        mode = self.settings.auth_mode
        if mode == "legacy_token":
            assert self.settings.shopify_access_token is not None
            return self.settings.shopify_access_token

        if mode != "client_credentials":
            raise ShopifyAuthError(
                "未检测到有效鉴权凭证，请配置 SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET "
                "或 SHOPIFY_ACCESS_TOKEN。"
            )

        if not self.settings.shopify_shop_domain:
            raise ShopifyAuthError("缺少 SHOPIFY_SHOP_DOMAIN，无法换取 Client Credentials 令牌。")

        now = self._clock()
        if not force_refresh:
            cached = self._load_valid_cache(now)
            if cached is not None:
                return cached.access_token

        fresh = self._fetch_client_credentials_token(now)
        self._memory_cache = fresh
        self._save_cache(fresh)
        return fresh.access_token

    def get_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """构建带鉴权信息的 GraphQL 请求头。"""
        token = self.get_access_token(force_refresh=force_refresh)
        return {
            "X-Shopify-Access-Token": token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def invalidate(self) -> None:
        """清除内存与本地文件中的缓存令牌（例如遇到 HTTP 401 时调用）。"""
        self._memory_cache = None
        cache_path = self.settings.token_cache_path
        if cache_path.exists():
            try:
                cache_path.unlink()
            except OSError:
                pass

    def _load_valid_cache(self, now: float) -> CachedToken | None:
        """依次检查内存缓存与磁盘缓存，确认店铺、Client ID 匹配且未临期。"""
        shop = self.settings.shopify_shop_domain
        client_id = self.settings.shopify_client_id or ""

        if (
            self._memory_cache is not None
            and self._memory_cache.shop_domain == shop
            and self._memory_cache.client_id == client_id
            and self._memory_cache.is_valid(now, self._refresh_buffer_seconds)
        ):
            return self._memory_cache

        cache_path = self.settings.token_cache_path
        if not cache_path.exists():
            return None

        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            cached = CachedToken(
                shop_domain=str(raw["shop_domain"]),
                client_id=str(raw["client_id"]),
                access_token=str(raw["access_token"]),
                expires_at=float(raw["expires_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

        if (
            cached.shop_domain == shop
            and cached.client_id == client_id
            and cached.is_valid(now, self._refresh_buffer_seconds)
        ):
            self._memory_cache = cached
            return cached
        return None

    def _save_cache(self, token: CachedToken) -> None:
        """将令牌原子写入本地缓存文件，降低并发或中断损坏风险。"""
        cache_path: Path = self.settings.token_cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(f"{cache_path.suffix}.tmp")
        tmp_path.write_text(
            json.dumps(asdict(token), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, cache_path)

    def _fetch_client_credentials_token(self, now: float) -> CachedToken:
        """按 2026 Dev Dashboard 新规换取令牌（严格不传递 scope 参数）。"""
        assert self.settings.shopify_client_id is not None
        assert self.settings.shopify_client_secret is not None

        payload = {
            "grant_type": "client_credentials",
            "client_id": self.settings.shopify_client_id,
            "client_secret": self.settings.shopify_client_secret,
        }

        if self._external_client is not None:
            response = self._post_token_request(self._external_client, payload)
        else:
            # 显式开启 trust_env=True，自动继承 Windows 系统 HTTP_PROXY / HTTPS_PROXY
            with httpx.Client(
                timeout=self.settings.http_timeout_seconds,
                trust_env=True,
            ) as client:
                response = self._post_token_request(client, payload)

        try:
            body = response.json()
        except ValueError as exc:
            raise ShopifyAuthError(
                f"Shopify OAuth 响应不是合法 JSON（HTTP {response.status_code}）。"
            ) from exc

        access_token = body.get("access_token")
        if not access_token:
            raise ShopifyAuthError(
                f"Shopify OAuth 响应缺少 access_token：{body}"
            )

        expires_in_raw = body.get("expires_in", DEFAULT_TOKEN_TTL_SECONDS)
        try:
            expires_in = float(expires_in_raw)
        except (TypeError, ValueError):
            expires_in = float(DEFAULT_TOKEN_TTL_SECONDS)

        return CachedToken(
            shop_domain=self.settings.shopify_shop_domain,
            client_id=self.settings.shopify_client_id,
            access_token=str(access_token),
            expires_at=now + expires_in,
        )

    def _post_token_request(
        self, client: httpx.Client, payload: dict[str, str]
    ) -> httpx.Response:
        """执行 OAuth POST 请求并校验 HTTP 状态码。"""
        try:
            response = client.post(
                self.settings.oauth_token_endpoint,
                data=payload,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            raise ShopifyAuthError(f"请求 Shopify OAuth 令牌接口网络异常：{exc}") from exc

        if response.status_code >= 400:
            raise ShopifyAuthError(
                f"Shopify OAuth 令牌换取失败（HTTP {response.status_code}）：{response.text[:300]}"
            )
        return response
