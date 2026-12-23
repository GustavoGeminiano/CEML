"""UI smoke tests for the CEML visual design system across all pages."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app


def test_ceml_shell_routes_and_offline_tokens(tmp_path: Path) -> None:
    db_path = tmp_path / "ceml_ui.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert "--yellow-ml: #FFE600" in css.text
        assert ".page-stage::before" in css.text
        assert ".sales-chart .chart-tooltip" in css.text
        assert ".sales-chart .chart-tooltip[hidden]" in css.text
        assert ".topbar-nav" in css.text
        assert ".matrix-table" in css.text
        assert ".return-arrival-split" in css.text
        assert ".return-arrival-form" in css.text
        assert ".fin-period-stepper" in css.text
        assert ".drawer-footer" in css.text
        assert ".drawer-version" in css.text
        assert ".drawer-shutdown-btn" in css.text
        assert "scroll-padding-block-start" in css.text
        assert "@media (hover: hover)" in css.text
        assert "@media (prefers-reduced-motion: reduce)" in css.text
        assert "@media (forced-colors: active)" in css.text
        assert ".mobile-bottom-nav" in css.text
        assert ".fin-tabs-bar" in css.text
        assert "tabular-nums" in css.text
        assert "transition: all" not in css.text
        assert "border-left: 3px solid var(--primary)" not in css.text
        assert "http://" not in css.text and "https://" not in css.text

        fin_tabs_js = client.get("/static/finance-tabs.js")
        assert fin_tabs_js.status_code == 200
        assert "data-fin-tablist" in fin_tabs_js.text
        assert "http://" not in fin_tabs_js.text and "https://" not in fin_tabs_js.text

        charts_js = client.get("/static/sales-charts.js")
        assert charts_js.status_code == 200
        assert "chart-area" in charts_js.text
        assert "chart-tooltip" in charts_js.text
        assert "chart-hit" in charts_js.text
        assert "chart-guide" in charts_js.text

        quick_js = client.get("/static/quick-import.js")
        assert quick_js.status_code == 200
        assert "quick-import-dropzone" in quick_js.text

        help_js = client.get("/static/help-dialog.js")
        assert help_js.status_code == 200
        assert "page-help-dialog" in help_js.text

        routes = [
            "/",
            "/resumo",
            "/estoque",
            "/financeiro",
            "/pessoal",
            "/graficos",
            "/reposicao",
            "/contagem",
            "/remessas",
            "/pendencias",
            "/importar",
            "/movimentacoes",
            "/estorno",
            "/cadastros",
            "/cadastros/api",
            "/integracoes/mercadolivre",
            "/backup",
            "/atualizacoes",
        ]
        for route in routes:
            resp = client.get(route)
            assert resp.status_code == 200, f"GET {route} failed with {resp.status_code}"
            assert '<span class="brand-wordmark" translate="no">CEFML</span>' in resp.text
            assert 'id="page-help-btn"' in resp.text
            assert 'id="page-help-dialog"' in resp.text
            assert "BASE REAL" not in resp.text
            assert 'class="drawer-footer"' in resp.text
            assert 'class="drawer-version"' in resp.text
            assert 'href="/atualizacoes"' in resp.text
            assert 'action="/encerrar"' in resp.text
            assert '<meta name="theme-color" content="#FFE600">' in resp.text
            assert 'href="#conteudo-principal"' in resp.text
            assert 'class="page-stage"' in resp.text

        for offline_route in ("/", "/resumo", "/estoque", "/reposicao", "/financeiro", "/pessoal", "/atualizacoes"):
            resp = client.get(offline_route)
            assert "http://" not in resp.text and "https://" not in resp.text

        fin_page = client.get("/financeiro")
        assert fin_page.status_code == 200
        assert 'role="tablist"' in fin_page.text
        assert 'role="tab"' in fin_page.text
        assert 'role="tabpanel"' in fin_page.text
        assert "finance-tabs.js" in fin_page.text
        assert 'class="mobile-bottom-nav"' in fin_page.text
