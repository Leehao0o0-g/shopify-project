"""Shopify Local Warehouse 命令行入口（typer + rich）。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from shopify_warehouse.config import Settings
from shopify_warehouse.extractor import ShopifyExtractor
from shopify_warehouse.graphql_client import ShopifyGraphQLClient
from shopify_warehouse.loader import WarehouseLoader

app = typer.Typer(
    name="shopify-warehouse",
    help="轻量、100% 本地免费运行的 Shopify 数据仓库与 SQL 分析管道（DuckDB + GraphQL 2026-10）。",
    no_args_is_help=True,
)
console = Console()

REPORT_VIEWS: dict[str, tuple[str, str]] = {
    "pnl": ("v_daily_pnl", "每日损益与真实净利润（v_daily_pnl）"),
    "sku": ("v_sku_performance", "SKU 销量、毛利与库存表现（v_sku_performance）"),
    "channel": ("v_channel_cohort", "渠道归因与新老客复购（v_channel_cohort）"),
    "weekly": ("v_weekly_cohort", "周度复购留存（v_weekly_cohort）"),
}


def _render_table(title: str, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
    """使用 rich 将查询结果格式化打印到终端。"""
    table = Table(title=title, show_lines=False, header_style="bold cyan")
    for col in columns:
        table.add_column(col, overflow="fold")

    if not rows:
        console.print(f"[yellow]{title}：当前暂无数据。[/yellow]")
        return

    for row in rows:
        table.add_row(*["" if val is None else str(val) for val in row])
    console.print(table)


def _export_to_csv(output_path: Path, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
    """将结果集以 UTF-8-SIG 编码导出为 CSV（兼容 Windows Excel 直接双击打开不乱码）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        writer.writerows(rows)


def _print_missing_cost_warning(missing_skus: list[str]) -> None:
    """当存在未录入采购成本的 SKU 时给出明确提醒。"""
    if not missing_skus:
        return
    preview = ", ".join(missing_skus[:8])
    suffix = f" 等共 {len(missing_skus)} 个 SKU" if len(missing_skus) > 8 else f"（共 {len(missing_skus)} 个 SKU）"
    console.print(
        f"[bold yellow]提示：[/bold yellow]检测到 {len(missing_skus)} 个 SKU 尚未在 "
        f"`imports/sku_costs.csv` 中录入成本，当前 COGS/运费按 0 计算：{preview}{suffix}"
    )


def _warn_if_foreign_currency_uses_identity_rate(loader: WarehouseLoader) -> None:
    """原币不是 USD 且汇率仍为默认 1.0 时提示，不中断命令。"""
    if loader.settings.shop_currency_to_usd_rate != 1.0:
        return
    rows = loader.conn.execute(
        """
        SELECT DISTINCT UPPER(TRIM(currency_code)) AS currency_code
        FROM raw_orders
        WHERE currency_code IS NOT NULL
          AND TRIM(currency_code) <> ''
        """
    ).fetchall()
    foreign = sorted({str(row[0]) for row in rows if row[0] and str(row[0]) != "USD"})
    if not foreign:
        return
    console.print(
        "[bold yellow]汇率防呆：[/bold yellow]检测到订单原币为 "
        f"{', '.join(foreign)}，但 SHOP_CURRENCY_TO_USD_RATE 仍是默认 1.0。"
        "营收会按 1:1 当成美元，再与美元成本、广告费和固定手续费相减。"
        "请把店铺币兑美元汇率改成大于 0 的实际值后重新执行。"
    )


@app.command()
def sync(
    full_refresh: bool = typer.Option(
        False, "--full-refresh", help="忽略本地水位线，全量重新同步所有历史数据。"
    ),
    since: str | None = typer.Option(
        None, "--since", help="手动指定起始日期（YYYY-MM-DD 或 ISO 时间戳），覆盖本地水位线。"
    ),
    resources: str = typer.Option(
        "orders,products,customers",
        "--resources",
        help="逗号分隔要同步的资源：orders,products,customers。",
    ),
    skip_csv: bool = typer.Option(
        False, "--skip-csv", help="跳过自动扫描导入 imports/ 下的外部 CSV。"
    ),
) -> None:
    """执行 Shopify GraphQL 增量同步，并幂等写入本地 DuckDB 数仓。"""
    settings = Settings()
    try:
        settings.require_shopify_config()
    except ValueError as exc:
        console.print(f"[bold red]配置错误：[/bold red]{exc}")
        raise typer.Exit(code=1) from exc

    target_resources = [r.strip().lower() for r in resources.split(",") if r.strip()]
    valid_resources = {"orders", "products", "customers"}
    invalid = [r for r in target_resources if r not in valid_resources]
    if invalid:
        console.print(f"[bold red]不支持的资源类型：[/bold red]{', '.join(invalid)}")
        raise typer.Exit(code=1)

    console.print(
        f"[bold green]开始同步[/bold green] 店铺=[cyan]{settings.shopify_shop_domain}[/cyan] "
        f"API=[cyan]{settings.shopify_api_version}[/cyan] 鉴权模式=[cyan]{settings.auth_mode}[/cyan]"
    )

    summary_rows: list[tuple[str, str, int, str, str]] = []

    with WarehouseLoader(settings) as loader, ShopifyGraphQLClient(settings) as client:
        extractor = ShopifyExtractor(client)

        for res_name in target_resources:
            if full_refresh:
                effective_since = None
            elif since:
                effective_since = since
            else:
                effective_since = loader.get_watermark(res_name)

            mode_label = effective_since or "全量（无水位线）"

            with console.status(f"[bold cyan]正在同步 {res_name}（起点：{mode_label}）...[/bold cyan]"):
                if res_name == "orders":
                    batch = extractor.extract_orders(updated_since=effective_since)
                    counts = loader.upsert_orders_batch(batch)
                    detail = (
                        f"orders={counts['orders']}, items={counts['line_items']}, "
                        f"refunds={counts['refunds']}"
                    )
                    summary_rows.append(
                        (
                            "orders",
                            mode_label,
                            batch.pages_fetched,
                            detail,
                            batch.max_updated_at or loader.get_watermark("orders") or "-",
                        )
                    )
                elif res_name == "products":
                    batch_p = extractor.extract_products(updated_since=effective_since)
                    counts_p = loader.upsert_products_batch(batch_p)
                    detail = f"products={counts_p['products']}, variants={counts_p['variants']}"
                    summary_rows.append(
                        (
                            "products",
                            mode_label,
                            batch_p.pages_fetched,
                            detail,
                            batch_p.max_updated_at or loader.get_watermark("products") or "-",
                        )
                    )
                elif res_name == "customers":
                    batch_c = extractor.extract_customers(updated_since=effective_since)
                    counts_c = loader.upsert_customers_batch(batch_c)
                    detail = f"customers={counts_c['customers']}"
                    summary_rows.append(
                        (
                            "customers",
                            mode_label,
                            batch_c.pages_fetched,
                            detail,
                            batch_c.max_updated_at or loader.get_watermark("customers") or "-",
                        )
                    )

        _render_table(
            "Shopify 增量同步汇总",
            ["资源", "同步起点", "拉取页数", "写入明细", "最新水位线"],
            summary_rows,
        )

        if not skip_csv:
            csv_summary = loader.import_csv_files()
            console.print(
                f"外部 CSV 刷新完成：sku_costs={csv_summary.sku_costs_rows} 行，"
                f"ad_spend={csv_summary.ad_spend_rows} 行。"
            )
            _print_missing_cost_warning(csv_summary.missing_cost_skus)

        _warn_if_foreign_currency_uses_identity_rate(loader)


@app.command("import-csv")
def import_csv(
    imports_dir: Path | None = typer.Option(
        None, "--dir", help="指定外部 CSV 目录（默认读取 .env 中的 IMPORTS_DIR）。"
    ),
) -> None:
    """扫描并导入 imports/ 目录下的 sku_costs.csv 与 ad_spend.csv 到 DuckDB。"""
    settings = Settings()
    with WarehouseLoader(settings) as loader:
        summary = loader.import_csv_files(imports_dir)
        _warn_if_foreign_currency_uses_identity_rate(loader)

    rows = [
        (
            "sku_costs.csv",
            "已导入" if summary.sku_costs_found else "未找到（已建空表兜底）",
            summary.sku_costs_rows,
        ),
        (
            "ad_spend.csv",
            "已导入" if summary.ad_spend_found else "未找到（已建空表兜底）",
            summary.ad_spend_rows,
        ),
    ]
    _render_table("外部 CSV 导入结果", ["文件", "状态", "导入行数"], rows)
    _print_missing_cost_warning(summary.missing_cost_skus)


@app.command()
def report(
    view: str = typer.Argument(
        "all",
        help="要输出的报表视图：all | pnl | sku | channel | weekly。",
    ),
    limit: int = typer.Option(30, "--limit", min=1, help="每张报表最多展示行数。"),
    export: Path | None = typer.Option(
        None,
        "--export",
        help="导出 CSV 路径：单视图传 .csv 文件路径，all 模式传目录路径。",
    ),
) -> None:
    """查询内置分析视图，在终端渲染经营报表并可选导出 CSV。"""
    key = view.strip().lower()
    if key == "all":
        targets = ["pnl", "sku", "channel", "weekly"]
    elif key in REPORT_VIEWS:
        targets = [key]
    else:
        console.print(f"[bold red]未知报表类型：[/bold red]{view}（支持 all / pnl / sku / channel / weekly）")
        raise typer.Exit(code=1)

    settings = Settings()
    with WarehouseLoader(settings) as loader:
        for item in targets:
            view_name, title = REPORT_VIEWS[item]
            columns, rows = loader.query(f"SELECT * FROM {view_name} LIMIT {int(limit)}")
            _render_table(title, columns, rows)

            if export is not None:
                if len(targets) == 1 and export.suffix.lower() == ".csv":
                    out_file = export
                else:
                    out_file = export / f"{view_name}.csv"
                _export_to_csv(out_file, columns, rows)
                console.print(f"[green]已导出 CSV：[/green]{out_file}")

        _print_missing_cost_warning(loader.get_missing_cost_skus())
        _warn_if_foreign_currency_uses_identity_rate(loader)


@app.command()
def sql(
    query: str = typer.Argument(..., help="要执行的 DuckDB SQL 查询语句。"),
    export: Path | None = typer.Option(None, "--export", help="可选：将查询结果导出为 CSV。"),
) -> None:
    """直接对本地 warehouse.duckdb 执行自定义 SQL 查询并输出结果表。"""
    settings = Settings()
    with WarehouseLoader(settings) as loader:
        try:
            columns, rows = loader.query(query)
        except Exception as exc:
            console.print(f"[bold red]SQL 执行失败：[/bold red]{exc}")
            raise typer.Exit(code=1) from exc

    if not columns:
        console.print("[green]SQL 执行成功（无返回结果集）。[/green]")
        return

    _render_table("自定义 SQL 查询结果", columns, rows)
    if export is not None:
        _export_to_csv(export, columns, rows)
        console.print(f"[green]已导出 CSV：[/green]{export}")


def main() -> None:
    """命令行主入口。"""
    app()
