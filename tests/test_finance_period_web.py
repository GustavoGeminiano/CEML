"""Web UI and validation tests for GET /financeiro month and De/Até date-range modes."""

from __future__ import annotations

from contextlib import closing
from datetime import date
from pathlib import Path
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

import ml_inventory.adapters.web.app as web_app
from ml_inventory.adapters.sqlite.connection import connect_sqlite
from ml_inventory.adapters.sqlite.migrations import migrate_database
from ml_inventory.application import finance

_TEMPLATES_DIR = Path(web_app.__file__).resolve().parent / "templates"


def _sample_balance(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "revenue": 150000,
        "refunds": 10000,
        "cogs": 50000,
        "fees": 22000,
        "expenses": 18000,
        "receipts": 120000,
        "payments": 35000,
        "credits": 5000,
        "purchases": 15000,
        "cogs_reversals": 2000,
        "discounts": 4000,
        "report_adjustment": 1250,
        "items": [],
        "incomplete": [],
        "net_revenue": 140000,
        "ml_net_payout": 120250,  # 140000 + 5000 - 22000 - 4000 + 1250
        "cancelled_count": 2,
        "cancelled_revenue": 25000,
        "gross_revenue": 175000,
        "gross_units": 17,
        "gross_orders": 12,
        "last_sale_date": "2026-12-24",
        "fee_breakdown": {"Tarifa de venda": 14000, "Frete líquido": 8000},
        "mismatch_details": [],
        "has_vendas_br_finance": True,
        "margin_before_ads": 70250,
        "ads_expenses": 6000,
        "post_ads_result": 64250,
        "ads_pct_revenue": 4.2857,
        "operating_expenses": 12000,
        "result": 52250,
        "margin": 37.3214,
        "cash_result": 85000,
        "pending": [
            "Venda 9001: confira o cancelamento no extrato.",
            "Conferir 1 venda(s) na Vendas BR com diferença entre as colunas e o Total (BRL).",
        ],
        "products": [
            {"product_id": 1, "name": "Calça Legging Preta M", "revenue": 150000, "cogs": 50000}
        ],
        "by_channel": {
            "CASA": {"revenue": 90000, "cogs": 30000, "units": 9},
            "FULL": {"revenue": 60000, "cogs": 20000, "units": 6},
        },
        "expenses_by_category": [
            {"category": "Publicidade (ML Ads)", "cents": 6000, "is_ads": True},
            {"category": "Aluguel", "cents": 12000, "is_ads": False},
        ],
        "external_items_missing_cost": [],
        "before_start_month": False,
        "finance_start_month": "2026-01",
    }
    data.update(overrides)
    return data


def _sample_previous_balance(**overrides: Any) -> dict[str, Any]:
    return _sample_balance(
        revenue=100000,
        refunds=5000,
        fees=15000,
        credits=2000,
        discounts=1500,
        report_adjustment=-500,
        cogs=32000,
        ads_expenses=4000,
        operating_expenses=10000,
        expenses=14000,
        net_revenue=95000,
        ml_net_payout=80000,
        margin_before_ads=48000,
        post_ads_result=44000,
        result=34000,
        cancelled_count=0,
        cancelled_revenue=0,
        gross_revenue=100000,
        gross_units=10,
        gross_orders=8,
        last_sale_date="2026-11-30",
        fee_breakdown={"Tarifa de venda": 15000},
        mismatch_details=[],
        pending=[],
        **overrides,
    )


def _main_content(html: str) -> str:
    match = re.search(r"<main\b[^>]*>(.*?)</main>", html, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1) if match else html


def test_financeiro_template_includes_conferencia_above_hero_cards() -> None:
    source = (_TEMPLATES_DIR / "financeiro.html").read_text(encoding="utf-8")
    inc_pos = source.index("{% include 'finance_conferencia.html' %}")
    hero_pos = source.index('class="finance-hero-grid"')
    between = source[inc_pos:hero_pos].strip()
    assert inc_pos < hero_pos
    assert between.splitlines()[0].strip() == "{% include 'finance_conferencia.html' %}"
    assert "finance-metric" not in between


def test_financeiro_month_mode_preserved_with_conferencia_and_range_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "month_mode.db"
    migrate_database(db_path)

    called_period: list[tuple[date, date]] = []

    def fake_period_page(conn: Any, start: date, end: date) -> dict[str, Any]:
        called_period.append((start, end))
        raise AssertionError("period_page must not be called in month mode")

    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get("/financeiro?month=2026-12")
        assert resp.status_code == 200
        assert not called_period

        html = resp.text
        # Preserved month selector and JS
        assert "fin-period-stepper-month" in html
        assert "fin-period-stepper-year" in html
        assert 'type="hidden" name="month" value="2026-12"' in html
        assert "syncPeriod();" in html
        assert "finance-tabs.js" in html

        # New De/Até range form with default ISO values
        assert 'id="fin-date-range-form"' in html
        assert 'name="start"' in html and 'value="2026-12-01"' in html
        assert 'name="end"' in html

        # All 5 tabs preserved in month mode
        for tab_id in ("fin-tab-resumo", "fin-tab-contas", "fin-tab-lancamentos", "fin-tab-custos", "fin-tab-patrimonio"):
            assert f'id="{tab_id}"' in html
        assert "fin-fechamento" in html
        assert "fin-conferencia" in html

        # Conferência partial appears right above result cards using b and money macro
        conf_pos = html.index('aria-label="Conferência com o Mercado Livre"')
        hero_pos = html.index('class="finance-hero-grid"')
        assert conf_pos < hero_pos
        assert "Vendas brutas registradas" in html

        # Revenue differentiation & payout decomposition
        assert "Faturamento sem cancelamentos" in html
        assert "Bruto (com cancelamentos integrais)" in html
        assert "Concluídas do ML" in html
        assert "Descontos (Vendas BR)" in html
        assert "Ajuste não classificado (Vendas BR)" in html
        assert "Descontos da Vendas BR" in html
        assert "Ajuste / diferença não classificada da Vendas BR" in html

        # Offline only
        assert "http://" not in html and "https://" not in html


def test_financeiro_period_mode_readonly_comparison_and_decomposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "period_mode.db"
    migrate_database(db_path)

    captured_calls: list[tuple[date, date]] = []
    entries = [
        {
            "id": 10,
            "day": "2026-12-12",
            "description": "Publicidade ML Ads",
            "kind": "expense",
            "category": "Publicidade (ML Ads)",
            "cents": 6000,
            "paid_on": "2026-12-15",
            "origin": "manual:ads-dez",
        }
    ]

    def fake_page(conn: Any, month: str) -> dict[str, Any]:
        raise AssertionError("page() must not be called in period mode")

    def fake_period_page(conn: Any, start: date, end: date) -> dict[str, Any]:
        assert isinstance(start, date) and isinstance(end, date)
        captured_calls.append((start, end))
        return {
            "b": _sample_balance(),
            "previous": _sample_previous_balance(),
            "entries": entries,
            "month": "2026-12",
            "previous_month": "07/11/2026 a 30/11/2026",
        }

    monkeypatch.setattr(finance, "page", fake_page)
    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get("/financeiro?start=2026-12-01&end=2026-12-24")
        assert resp.status_code == 200
        assert captured_calls == [(date(2026, 12, 1), date(2026, 12, 24))]

        html = resp.text
        main_html = _main_content(html)

        # Read-only mode: zero POST forms inside main content, no closing/editing UI
        assert not re.search(r'<form\b[^>]*method=["\']post["\']', main_html, flags=re.IGNORECASE)
        for forbidden in (
            "Mês fechado",
            "Mês aberto",
            "Revisão necessária",
            'id="fin-fechamento"',
            'id="fin-conferencia"',
            'id="fin-tab-contas"',
            'id="fin-tab-custos"',
            'id="fin-tab-patrimonio"',
            "Acompanhamento Pós-Ads (últimos meses)",
            "Importar tarifas e bonificações",
            "/financeiro/excluir-lancamento",
            "/financeiro/lancamento",
            "/financeiro/close",
            "/financeiro/reopen",
        ):
            assert forbidden not in html, f"Unexpected read-only violation: {forbidden}"

        # Period context and equal-length comparison label (01-24 dez vs 07-30 nov)
        assert "01/12/2026 a 24/12/2026" in html
        assert "07/11/2026 a 30/11/2026" in html
        assert "24 dias · somente leitura" in html
        assert 'href="/financeiro?month=2026-12"' in html
        assert 'value="2026-12-01"' in html
        assert 'value="2026-12-24"' in html

        # Conferência partial rendered directly above result cards with b & money macro
        conf_pos = html.index('aria-label="Conferência com o Mercado Livre"')
        hero_pos = html.index('class="finance-hero-grid"')
        assert conf_pos < hero_pos
        assert "Vendas brutas registradas" in html

        # Financial summary, pending alerts, discounts, adjustment, revenue distinction
        assert "R$ 1.500,00" in html  # Faturamento sem cancelamentos
        assert "R$ 1.750,00" in html  # Bruto (1500 + 250 cancelamentos)
        assert "2 cancelamento(s) integral(is)" in html
        assert "Concluídas do ML" in html
        assert "R$ 1.202,50" in html  # ml_net_payout
        assert "R$ 40,00" in html     # discounts
        assert "+R$ 12,50" in html    # positive report_adjustment
        assert "R$ -5,00" in html     # previous negative report_adjustment
        assert "Venda 9001: confira o cancelamento no extrato." in html
        assert "Publicidade ML Ads" in html
        assert "manual:ads-dez" in html

        # Tabs JS and month selector JS preserved
        assert 'role="tablist"' in html
        assert 'id="fin-tab-resumo"' in html
        assert 'id="fin-tab-lancamentos"' in html
        assert "finance-tabs.js" in html
        assert "syncPeriod();" in html

        # Offline only
        assert "http://" not in html and "https://" not in html


def test_financeiro_period_mode_real_backend_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "real_period.db"
    migrate_database(db_path)
    with closing(connect_sqlite(db_path)) as conn:
        conn.execute(
            """INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
               VALUES ('2026-12-10', 'expense', 'DAS Dez', 'Impostos (DAS)', 4000, '2026-12-15', 'manual:das-dez')"""
        )
        conn.execute(
            """INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
               VALUES ('2026-11-20', 'expense', 'Luz Nov', 'Energia / Luz', 1500, '2026-11-25', 'manual:luz-nov')"""
        )
        conn.commit()

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get("/financeiro?start=2026-12-01&end=2026-12-24")
        assert resp.status_code == 200
        html = resp.text
        assert "01/12/2026 a 24/12/2026" in html
        assert "07/11/2026 a 30/11/2026" in html
        assert "DAS Dez" in html
        assert "R$ 40,00" in html
        assert "R$ 15,00" in html
        assert "Luz Nov" not in html
        assert "http://" not in html and "https://" not in html


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-24", "2026-12-24"),  # single day inclusive
        ("2026-11-20", "2026-12-10"),  # cross-month inclusive
        ("2024-01-01", "2024-12-31"),  # 366 days inclusive (leap year max)
    ],
)
def test_financeiro_period_mode_accepts_boundary_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, end: str
) -> None:
    db_path = tmp_path / "boundary.db"
    migrate_database(db_path)

    captured: list[tuple[date, date]] = []

    def fake_period_page(conn: Any, s: date, e: date) -> dict[str, Any]:
        captured.append((s, e))
        return {
            "b": _sample_balance(pending=[], cancelled_count=0, cancelled_revenue=0, gross_revenue=150000),
            "previous": _sample_previous_balance(),
            "entries": [],
            "month": e.strftime("%Y-%m"),
            "previous_month": "Período anterior",
        }

    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get(f"/financeiro?start={start}&end={end}")
        assert resp.status_code == 200
        assert captured == [(date.fromisoformat(start), date.fromisoformat(end))]
        assert "Sem pendências identificadas neste período." in resp.text


@pytest.mark.parametrize(
    "query",
    [
        "start=2026-12-01",
        "end=2026-12-24",
        "start=2026-12-1&end=2026-12-24",
        "start=01/12/2026&end=24/12/2026",
        "start=2026-02-30&end=2026-03-01",
        "start=bad&end=2026-12-24",
        "start=2026-12-25&end=2026-12-24",
        "start=2024-01-01&end=2025-01-01",  # 367 days inclusive
        "start=2025-01-01&end=2026-01-02",  # 367 days inclusive
    ],
)
def test_financeiro_period_mode_rejects_invalid_dates_with_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    db_path = tmp_path / "invalid.db"
    migrate_database(db_path)

    def fake_period_page(conn: Any, s: date, e: date) -> dict[str, Any]:
        raise AssertionError("period_page must not be called for invalid input")

    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get(f"/financeiro?{query}")
        assert resp.status_code == 400
        assert "Período inválido" in resp.text


def test_financeiro_empty_start_end_falls_back_to_month_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "empty_range.db"
    migrate_database(db_path)

    def fake_period_page(conn: Any, s: date, e: date) -> dict[str, Any]:
        raise AssertionError("period_page must not be called when start/end are empty")

    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get("/financeiro?month=2026-12&start=&end=")
        assert resp.status_code == 200
        assert 'id="fin-tab-contas"' in resp.text
        assert 'id="fin-fechamento"' in resp.text


def test_financeiro_period_mode_propagates_value_error_as_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "domain_err.db"
    migrate_database(db_path)

    def fake_period_page(conn: Any, s: date, e: date) -> dict[str, Any]:
        raise ValueError("Intervalo rejeitado pela camada de aplicação.")

    monkeypatch.setattr(finance, "period_page", fake_period_page)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        resp = client.get("/financeiro?start=2026-12-01&end=2026-12-24")
        assert resp.status_code == 400
        assert "Intervalo rejeitado pela camada de aplicação." in resp.text


def test_financeiro_responsive_styles_and_tabs_js(tmp_path: Path) -> None:
    db_path = tmp_path / "styles.db"
    migrate_database(db_path)

    with TestClient(web_app.create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert ".fin-range-bar" in css.text
        assert ".fin-range-form" in css.text
        assert ".finance-revenue-breakdown" in css.text
        assert ".cefml-cascade-note" in css.text
        assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in css.text
        assert "transition: all" not in css.text
        assert "http://" not in css.text and "https://" not in css.text

        tabs_js = client.get("/static/finance-tabs.js")
        assert tabs_js.status_code == 200
        assert "data-fin-tablist" in tabs_js.text
        assert "sessionStorage" in tabs_js.text
        assert "http://" not in tabs_js.text and "https://" not in tabs_js.text
