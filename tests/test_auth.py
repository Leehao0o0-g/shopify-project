"""测试双模式鉴权：2026 Client Credentials Grant 换取/缓存/提前 10 分钟刷新与 Legacy 静态令牌。"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from shopify_warehouse.auth import ShopifyAuthError, TokenProvider
from shopify_warehouse.config import Settings


class FakeClock:
    """可控时钟，用于精准验证提前 10 分钟刷新窗口。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_client_credentials_grant_fetches_caches_and_refreshes_before_expiry(
    tmp_path: Path,
) -> None:
    """验证模式 A：不传 scope、写盘缓存、未临期复用、到期前 10 分钟内自动刷新。"""
    calls: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://demo-shop.myshopify.com/admin/oauth/access_token"
        form = parse_qs(request.content.decode("utf-8"))
        # 2026 Shopify 新规硬要求：不要传 scope 参数
        assert "scope" not in form
        assert form["grant_type"] == ["client_credentials"]
        assert form["client_id"] == ["cid_2026"]
        assert form["client_secret"] == ["csec_2026"]
        calls.append(form)
        idx = len(calls)
        return httpx.Response(
            200,
            json={"access_token": f"shpat_dynamic_{idx}", "expires_in": 86400},
        )

    clock = FakeClock(1_800_000_000.0)
    cache_file = tmp_path / "data" / ".token_cache.json"
    settings = Settings(
        _env_file=None,
        shopify_shop_domain="https://demo-shop.myshopify.com/",
        shopify_client_id="cid_2026",
        shopify_client_secret="csec_2026",
        token_cache_path=cache_file,
    )
    assert settings.auth_mode == "client_credentials"
    assert settings.shopify_shop_domain == "demo-shop.myshopify.com"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TokenProvider(settings, http_client=client, clock=clock)

        # 1. 首次请求应调用 OAuth 接口并落盘缓存
        tok1 = provider.get_access_token()
        assert tok1 == "shpat_dynamic_1"
        assert len(calls) == 1
        assert cache_file.exists()
        disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
        assert disk_data["access_token"] == "shpat_dynamic_1"

        # 2. 前进 23 小时 40 分钟（距离到期还有 20 分钟 > 10 分钟缓冲）：应复用缓存，不发新请求
        clock.advance(23 * 3600 + 40 * 60)
        # 用新实例模拟命令行再次启动，验证磁盘缓存生效
        provider_restarted = TokenProvider(settings, http_client=client, clock=clock)
        assert provider_restarted.get_access_token() == "shpat_dynamic_1"
        assert len(calls) == 1

        # 3. 再前进 11 分钟（距离到期仅剩 9 分钟 <= 10 分钟缓冲）：应自动刷新获取第 2 个令牌
        clock.advance(11 * 60)
        tok2 = provider_restarted.get_access_token()
        assert tok2 == "shpat_dynamic_2"
        assert len(calls) == 2
        disk_data_2 = json.loads(cache_file.read_text(encoding="utf-8"))
        assert disk_data_2["access_token"] == "shpat_dynamic_2"


def test_legacy_static_token_mode_skips_oauth(tmp_path: Path) -> None:
    """验证模式 B：配置 SHOPIFY_ACCESS_TOKEN 时直接使用静态令牌且不发 OAuth 请求。"""
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    settings = Settings(
        _env_file=None,
        shopify_shop_domain="legacy-shop.myshopify.com",
        shopify_access_token="shpat_legacy_static_token",
        token_cache_path=tmp_path / ".token_cache.json",
    )
    assert settings.auth_mode == "legacy_token"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TokenProvider(settings, http_client=client)
        headers = provider.get_headers()
        assert headers["X-Shopify-Access-Token"] == "shpat_legacy_static_token"
        assert called is False
        assert not (tmp_path / ".token_cache.json").exists()


def test_unconfigured_auth_raises_error(tmp_path: Path) -> None:
    """未配置任何凭证时应抛出清晰的 ShopifyAuthError。"""
    settings = Settings(
        _env_file=None,
        shopify_shop_domain="empty.myshopify.com",
        token_cache_path=tmp_path / ".token_cache.json",
    )
    assert settings.auth_mode == "unconfigured"
    provider = TokenProvider(settings)
    with pytest.raises(ShopifyAuthError):
        provider.get_access_token()
