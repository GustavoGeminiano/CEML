import json
from datetime import date, timedelta

from ml_inventory.domain.enums import StatusDisponibilidade as S
from ml_inventory.domain.forecasting import DailyDemandPoint, SkuForecastInput
from ml_inventory.domain.forecast_validation import run_backtest


def test_walk_forward_and_serialization():
    start = date(2023, 1, 1)
    points = tuple(DailyDemandPoint(start + timedelta(days=i), 2, 0, S.DISPONIVEL, S.DISPONIVEL) for i in range(100))
    sku = SkuForecastInput(1, 'A', 'A', daily_points=points)
    result = run_backtest([sku], max_folds=2)
    assert len(result['results']) == 8
    assert all(r['windows'] == 2 for r in result['results'])
    assert json.loads(json.dumps(result)) == result
    changed = tuple(p if p.data <= start + timedelta(days=78) else DailyDemandPoint(p.data, 20, 0, S.DISPONIVEL, S.DISPONIVEL) for p in points)
    other = run_backtest([SkuForecastInput(1, 'A', 'A', daily_points=changed)], horizons=(21,), max_folds=1)
    before = run_backtest([sku], horizons=(21,), max_folds=1)['results']
    after = other['results']
    assert all(abs((a['bias'] * a['actual'] + a['actual']) / a['windows'] - (b['bias'] * b['actual'] + b['actual']) / b['windows']) < 1e-6 for a, b in zip(before, after))


def test_insufficient_and_censored():
    start = date(2024, 1, 1)
    points = tuple(DailyDemandPoint(start + timedelta(days=i), 1, 0, S.RUPTURA_CONFIRMADA if i == 39 else S.DISPONIVEL, S.DISPONIVEL) for i in range(40))
    result = run_backtest([SkuForecastInput(1, 'A', 'A', daily_points=points)], horizons=(7,), max_folds=1)
    assert not result['results']
    assert result['skipped']['censored_window'] == 1


def test_two_years_seasonal_series_compares_both_channels():
    start = date(2023, 1, 1)
    points = []
    for offset in range(730):
        day = start + timedelta(days=offset)
        season = 3 if day.month in {1, 2, 11, 12} else 0
        weekend = int(day.weekday() >= 5)
        points.append(DailyDemandPoint(day, 1 + season + weekend, 2 + season, S.DISPONIVEL, S.DISPONIVEL))
    result = run_backtest([SkuForecastInput(1, "A", "A", has_full_channel=True, daily_points=tuple(points))])
    assert len(result["fold_cutoffs"]) == 8
    assert {row["channel"] for row in result["results"]} == {"CASA", "FULL"}
    assert {row["horizon"] for row in result["results"]} == {7, 14, 21, 28}
    assert result["annual_seasonality"]["status"] == "evaluated"
    assert result["annual_seasonality"]["evaluated_windows"] > 0
    assert all(0 <= row["coverage_p80"] <= row["coverage_p90"] <= 1 for row in result["results"])
    pairs = {}
    for row in result["results"]:
        key = (row["channel"], row["turnover_group"], row["horizon"], row["calendar"])
        pairs.setdefault(key, []).append(row)
    assert all(len(rows) == 2 and rows[0]["actual"] == rows[1]["actual"] for rows in pairs.values())


def test_one_year_compares_weekly_calendar_when_availability_is_confirmed():
    start = date(2025, 1, 1)
    points = tuple(
        DailyDemandPoint(start + timedelta(days=i), 1, 0, S.DISPONIVEL, S.DESCONHECIDO)
        for i in range(365)
    )
    sku = SkuForecastInput(1, "A", "A", daily_points=points)
    report = run_backtest([sku], max_folds=1)
    assert report["annual_seasonality"]["status"] == "insufficient_evidence"
    assert report["annual_seasonality"]["evaluated_windows"] == 0
    assert {row["calendar"] for row in report["results"]} == {"weekly"}


def test_pre_opening_sales_do_not_create_available_training_days(tmp_path):
    from ml_inventory.adapters.sqlite.migrations import migrate_database
    from ml_inventory.application.replenishment import ReplenishmentService
    from ml_inventory.application.services import InventoryService
    from ml_inventory.domain.enums import CanalLogistico, EstadoEstoqueItem
    from ml_inventory.domain.models import OrderItemInput

    database = tmp_path / "estoque.db"
    migrate_database(database)
    inv = InventoryService(database)
    product = inv.register_product(codigo_interno="CALCA-M", nome="Calça M")
    inv.record_opening(abertura_em="2026-01-01T08:00:00-03:00", physical_counts=[(product.id, 20)])
    inv.sync_order_item(OrderItemInput(
        numero_venda="1",
        chave_item_externa="sale-1",
        data_venda="2025-01-05T11:00:00-03:00",
        canal=CanalLogistico.CASA,
        quantidade_pedida=2,
        estado_alvo=EstadoEstoqueItem.ENTREGUE,
        produto_id=product.id,
    ))
    series = ReplenishmentService(database).load_backtest_series(
        start_date=date(2025, 1, 1), end_date=date(2025, 12, 31)
    )
    assert len(series[0].daily_points) == 365
    assert all(p.status_casa == S.DESCONHECIDO for p in series[0].daily_points)
    assert inv.get_stock_balance(product.id).fisico == 20
    report = run_backtest(series, max_folds=1)
    assert report["results"] == []
    assert report["skipped"] == {"insufficient_history": 4}
    assert report["availability_coverage"]["CASA"][S.DESCONHECIDO.value] == 365
    assert report["availability_coverage"]["CASA"]["recorded_units_on_censored_days"] == 2


def test_cli_reads_local_stock_history_without_changing_the_database(tmp_path, capsys):
    from ml_inventory.adapters.cli.main import main
    from ml_inventory.adapters.sqlite.migrations import migrate_database
    from ml_inventory.application.replenishment import ReplenishmentService
    from ml_inventory.application.services import InventoryService
    from ml_inventory.domain.enums import CanalLogistico, EstadoEstoqueItem
    from ml_inventory.domain.models import OrderItemInput

    database = tmp_path / "estoque.db"
    migrate_database(database)
    inv = InventoryService(database)
    product = inv.register_product(codigo_interno="CALCA-M", nome="Calça M")
    inv.record_opening(abertura_em="2025-01-01T08:00:00-03:00", physical_counts=[(product.id, 200)])
    start = date(2025, 1, 1)
    for offset in range(50):
        day = start + timedelta(days=offset)
        sale_time = f"{day}T12:00:00-03:00"
        inv.sync_order_item(OrderItemInput(
            numero_venda=str(offset + 1),
            chave_item_externa=f"sale-{offset}",
            data_venda=sale_time,
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=product.id,
            despachado_em=sale_time,
        ))

    end = start + timedelta(days=49)
    (sku,) = ReplenishmentService(database).load_backtest_series(start_date=start, end_date=end)
    assert len(sku.daily_points) == 50
    assert all(point.demanda_casa == 1 and point.status_casa == S.DISPONIVEL for point in sku.daily_points)
    assert not sku.has_full_channel
    before = database.read_bytes()
    assert main(["validar-previsao", "--db", str(database), "--inicio", str(start), "--fim", str(end)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["diagnostic_only"]
    assert output["results"]
    assert database.read_bytes() == before
