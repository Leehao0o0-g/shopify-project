"""测试 CLI 命令（import-csv / report / sql）的端到端行为与 CSV 导出。"""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from shopify_warehouse.cli import app
from shopify_warehouse.config import Settings
from shopify_warehouse.loader import WarehouseLoader
from tests.test_loader_and_views import _sample_orders_batch, _sample_products_batch

runner = CliRunner()


def test_cli_import_report_export_and_custom_sql(tmp_path: Path, monkeypatch) -> None:
    """验证命令行 import-csv、report --export 与 sql 命令正常执行。"""
    db_path = tmp_path / "data" / "warehouse.duckdb"
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir(parents=True)
    export_dir = tmp_path / "exports"

    (imports_dir / "sku_costs.csv").write_text(
        "sku,unit_cost_usd,shipping_cost_usd,notes\nSKU-A,20,5,ok\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("WAREHOUSE_DB_PATH", str(db_path))
    monkeypatch.setenv("IMPORTS_DIR", str(imports_dir))
    monkeypatch.setenv("PAYMENT_FEE_RATE", "0.029")
    monkeypatch.setenv("PAYMENT_FIXED_FEE_USD", "0.30")

    # 预置订单与商品样本数据
    with WarehouseLoader(Settings(_env_file=None)) as loader:
        loader.upsert_orders_batch(_sample_orders_batch())
        loader.upsert_products_batch(_sample_products_batch())

    res_import = runner.invoke(app, ["import-csv"])
    assert res_import.exit_code == 0, res_import.output
    assert "SKU-B" in res_import.output  # 应提示未录入成本的 SKU 告警

    res_report = runner.invoke(app, ["report", "all", "--export", str(export_dir)])
    assert res_report.exit_code == 0, res_report.output
    assert (export_dir / "v_daily_pnl.csv").exists()
    assert (export_dir / "v_sku_performance.csv").exists()
    assert (export_dir / "v_channel_cohort.csv").exists()

    res_sql = runner.invoke(app, ["sql", "SELECT COUNT(*) AS cnt FROM raw_orders"])
    assert res_sql.exit_code == 0, res_sql.output
    assert "2" in res_sql.output
    assert "汇率防呆" not in res_report.output


def test_report_warns_when_foreign_currency_keeps_default_rate(tmp_path: Path, monkeypatch) -> None:
    """订单原币非 USD 且汇率仍为 1.0 时提示，但不阻断报表。"""
    db_path = tmp_path / "warehouse.duckdb"
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    monkeypatch.setenv("WAREHOUSE_DB_PATH", str(db_path))
    monkeypatch.setenv("IMPORTS_DIR", str(imports_dir))
    monkeypatch.delenv("SHOP_CURRENCY_TO_USD_RATE", raising=False)

    batch = _sample_orders_batch()
    for order in batch.orders:
        order["currency_code"] = "JPY"
    with WarehouseLoader(Settings(_env_file=None)) as loader:
        loader.upsert_orders_batch(batch)

    warned = runner.invoke(app, ["report", "pnl", "--limit", "5"])
    assert warned.exit_code == 0, warned.output
    assert "汇率防呆" in warned.output
    assert "JPY" in warned.output

    monkeypatch.setenv("SHOP_CURRENCY_TO_USD_RATE", "0.0067")
    quiet = runner.invoke(app, ["report", "pnl", "--limit", "5"])
    assert quiet.exit_code == 0, quiet.output
    assert "汇率防呆" not in quiet.output
