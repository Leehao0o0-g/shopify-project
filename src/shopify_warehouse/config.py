"""项目配置加载与校验模块（基于 pydantic-settings）。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局运行配置，自动读取环境变量与根目录 `.env` 文件。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Shopify 店铺与 API 配置（仅支持 GraphQL Admin API）
    shopify_shop_domain: str = Field(default="", description="店铺域名，如 demo.myshopify.com")
    shopify_api_version: str = Field(default="2026-10", description="GraphQL Admin API 版本")

    # 鉴权模式 A：2026 Dev Dashboard 新规 Client Credentials Grant
    shopify_client_id: str | None = Field(default=None, description="Dev Dashboard App Client ID")
    shopify_client_secret: str | None = Field(
        default=None, description="Dev Dashboard App Client Secret"
    )

    # 鉴权模式 B：Legacy Admin Custom App 静态令牌
    shopify_access_token: str | None = Field(
        default=None, description="Legacy 静态 Admin API Token（shpat_...）"
    )

    # 本地数据与缓存路径
    warehouse_db_path: Path = Field(
        default=Path("data/warehouse.duckdb"), description="DuckDB 单文件数仓路径"
    )
    imports_dir: Path = Field(default=Path("imports"), description="外部成本与广告 CSV 目录")
    token_cache_path: Path = Field(
        default=Path("data/.token_cache.json"), description="Client Credentials 令牌缓存文件路径"
    )

    # 财务估算参数（用于 v_daily_pnl）
    payment_fee_rate: float = Field(default=0.029, ge=0.0, le=1.0, description="支付通道比例费率")
    payment_fixed_fee_usd: float = Field(
        default=0.30, ge=0.0, description="支付通道单笔固定费（USD，不随汇率折算）"
    )
    shop_currency_to_usd_rate: float = Field(
        default=1.0,
        gt=0.0,
        allow_inf_nan=False,
        description=(
            "店铺记账币（Shopify shopMoney）兑美元汇率，必须大于 0。"
            "订单/退款/行项目原币 × 该汇率 = USD；成本 CSV、广告花费与固定手续费本身已是 USD，不再乘汇率。"
            "美元店保持 1.0。"
        ),
    )

    # GraphQL 限流与重试参数
    graphql_min_available_points: int = Field(
        default=200, ge=0, description="GraphQL 剩余积分安全阈值"
    )
    http_timeout_seconds: float = Field(default=30.0, gt=0.0, description="HTTP 请求超时秒数")
    http_max_retries: int = Field(default=5, ge=0, description="网络异常/429/5xx 最大重试次数")

    @field_validator("shopify_shop_domain", mode="before")
    @classmethod
    def _normalize_shop_domain(cls, value: object) -> str:
        """标准化店铺域名：去除协议头、首尾空白与尾部斜杠。"""
        if not value:
            return ""
        text = str(value).strip()
        for prefix in ("https://", "http://"):
            if text.lower().startswith(prefix):
                text = text[len(prefix) :]
        return text.rstrip("/")

    @field_validator(
        "shopify_client_id",
        "shopify_client_secret",
        "shopify_access_token",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> str | None:
        """将 `.env` 中的空字符串统一转为 None，避免误判已配置凭证。"""
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def auth_mode(self) -> Literal["client_credentials", "legacy_token", "unconfigured"]:
        """自动识别当前生效的鉴权模式（模式 A 优先于模式 B）。"""
        if self.shopify_client_id and self.shopify_client_secret:
            return "client_credentials"
        if self.shopify_access_token:
            return "legacy_token"
        return "unconfigured"

    @property
    def oauth_token_endpoint(self) -> str:
        """2026 Client Credentials Grant 令牌换取端点。"""
        return f"https://{self.shopify_shop_domain}/admin/oauth/access_token"

    @property
    def graphql_endpoint(self) -> str:
        """Shopify GraphQL Admin API 端点。"""
        return (
            f"https://{self.shopify_shop_domain}/admin/api/"
            f"{self.shopify_api_version}/graphql.json"
        )

    def require_shopify_config(self) -> None:
        """在执行远端同步前校验店铺域名与鉴权凭证是否完整。"""
        if not self.shopify_shop_domain:
            raise ValueError(
                "未配置 SHOPIFY_SHOP_DOMAIN，请在 .env 中填写例如 your-store.myshopify.com。"
            )
        if self.auth_mode == "unconfigured":
            raise ValueError(
                "未配置有效 Shopify 凭证：请配置模式 A（SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET）"
                "或模式 B（SHOPIFY_ACCESS_TOKEN）。"
            )
