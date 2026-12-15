from contextlib import closing
from datetime import datetime

from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite.connection import connect_sqlite
from ml_inventory.adapters.sqlite.migrations import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.finance import page
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def test_finance_upgrade_recurring_cash_and_close(tmp_path):
    path = tmp_path / "pilot.db"
    migrate_database(path, target_version=7)
    upgrade = migrate_database(path)
    assert upgrade.backup_path.is_file()
    with TestClient(create_app(path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        assert client.get("/financeiro?month=bad").status_code == 400
        assert client.get("/financeiro?month=2025-01").status_code == 200
        expense = dict(month="2025-01", day="2025-01-31", kind="expense",
                       origin="aluguel", amount="20,50", description="Aluguel", recurring="on")
        for _ in range(2):
            assert client.post("/financeiro/lancamento", data=expense).status_code == 200
        purchase = dict(month="2025-02", day="2025-02-01", kind="purchase", origin="nf-17",
                        amount="100", paid_on="2025-03-01", description="Mercadoria")
        client.post("/financeiro/lancamento", data=purchase)
        client.post("/financeiro/close", data={"month": "2025-02"})
        with closing(connect_sqlite(path)) as conn:
            feb = page(conn, "2025-02")
            assert feb["closed"] and not feb["stale"]
            assert feb["b"]["expenses"] == 2050 and feb["b"]["payments"] == 0
            assert any(e["day"] == "2025-02-28" for e in feb["entries"])
            assert page(conn, "2025-03")["b"]["payments"] == 10000
        client.post("/financeiro/lancamento", data=purchase | {"amount": "90"})
        assert "Revisão necessária" in client.get("/financeiro?month=2025-02").text
        client.post("/financeiro/reopen", data={"month": "2025-02", "reason": "Nota corrigida"})
        client.post("/financeiro/close", data={"month": "2025-02"})
        with closing(connect_sqlite(path)) as conn:
            feb = page(conn, "2025-02")
            assert [v["event"] for v in feb["versions"]] == ["Fechado", "Reaberto", "Fechado"]
            assert feb["versions"][-1]["data"]["balance"]["purchases"] == 10000
            assert feb["b"]["purchases"] == 9000


def test_multi_product_cost_and_unknown(tmp_path):
    path = tmp_path / "finance.db"
    migrate_database(path)
    with closing(connect_sqlite(path)) as conn:
        for code in ("A", "B"):
            conn.execute("INSERT INTO produtos(codigo_interno,nome,created_at,updated_at) VALUES (?,?,'','')", (code,code))
    with TestClient(create_app(path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        form = dict(month="2025-01", start="2025-01-02", amount="0", product=["1","2"])
        client.post("/financeiro/custos", data=form)
        client.post("/financeiro/custos", data=form | {"amount":"", "start":"2025-02-01"})
        client.post("/financeiro/custos", data=form | {"amount":"NaN"})
    with closing(connect_sqlite(path)) as conn:
        assert [tuple(r) for r in conn.execute("SELECT product_id,cents FROM finance_cost ORDER BY valid_from,product_id")] == [(1,0),(2,0),(1,None),(2,None)]


def test_end_recurring_series_preserves_existing_and_stops_future_months(tmp_path):
    path = tmp_path / "recurring.db"
    migrate_database(path)
    with TestClient(create_app(path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        client.post(
            "/financeiro/lancamento",
            data={
                "month": "2026-01",
                "day": "2026-01-10",
                "kind": "expense",
                "origin": "internet",
                "description": "Internet",
                "category": "Fixas",
                "amount": "120,00",
                "recurring": "on",
            },
        )
        # Materialize Feb before ending the series at Feb
        assert "Internet" in client.get("/financeiro?month=2026-02").text
        end_resp = client.post(
            "/financeiro/encerrar-serie",
            data={"month": "2026-02", "origin": "internet", "end_month": "2026-02"},
            follow_redirects=False,
        )
        assert end_resp.status_code == 303

        # Mar must NOT generate a new recurring occurrence
        with closing(connect_sqlite(path)) as conn:
            assert page(conn, "2026-02")["b"]["expenses"] == 12000
            assert page(conn, "2026-03")["b"]["expenses"] == 0


def test_finance_tarifas_empty_inbox_and_valid_vendas_br_import(tmp_path):
    from io import BytesIO
    import openpyxl

    path = tmp_path / "tarifas.db"
    migrate_database(path)
    with closing(connect_sqlite(path)) as conn:
        conn.execute("INSERT INTO produtos(id,codigo_interno,nome,created_at,updated_at) VALUES (1,'P1','Legging Preta M','','')")
        conn.execute("INSERT INTO pedidos(id,numero_venda,data_venda,canal,created_at,updated_at) VALUES (1,'2001','2026-02-05T10:00:00-03:00','CASA','','')")
        conn.execute(
            """INSERT INTO itens_pedido(id,pedido_id,chave_item_externa,produto_id,anuncio_id_bruto,canal,quantidade_pedida,estado_estoque,created_at,updated_at)
               VALUES (1,1,'2001::1',1,'MLB100','CASA',1,'ENTREGUE','','')"""
        )
        conn.commit()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append([
        "N.º de venda", "Data de venda", "Depósito", "Estado",
        "Pacote de diversos produtos", "Pertence a um kit", "Unidades",
        "SKU", "# de anúncio", "Variação",
        "Forma de entrega", "Data a caminho", "Data de entrega",
        "Tarifa de venda e impostos (BRL)", "Tarifas de envio (BRL)",
        "Mês de faturamento das suas tarifas",
    ])
    ws.append([
        "2001", "5 de fevereiro de 2026 10:00 hs.", "Loja", "Entregue",
        "Não", "Não", 1,
        "P1", "MLB100", "Preto M",
        "Correios e pontos de envio", "5 de fevereiro de 2026 11:00 hs.", "7 de fevereiro de 2026 15:00 hs.",
        "-18,50", "-12,00", "Fevereiro 2026",
    ])
    buf = BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    with TestClient(create_app(path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        missing_resp = client.post("/financeiro/tarifas", data={"month": "2026-02"}, follow_redirects=True)
        assert missing_resp.status_code == 200
        assert "Envie uma planilha" in missing_resp.text

        save_inbox = client.post(
            "/importar/arquivos/vendas/salvar",
            files={"arquivo": ("vendas_fev.xlsx", xlsx_bytes)},
        )
        assert save_inbox.status_code == 200

        ok1 = client.post("/financeiro/tarifas", data={"month": "2026-02"}, follow_redirects=True)
        assert ok1.status_code == 200
        assert "2 tarifas identificadas" in ok1.text
        assert "R$ 30,50" in ok1.text

        # Re-importing the exact same month stays idempotent
        client.post("/financeiro/tarifas", data={"month": "2026-02"})
        with closing(connect_sqlite(path)) as conn:
            assert page(conn, "2026-02")["b"]["fees"] == 3050


def test_finance_invalid_month_post_redirects_cleanly_and_renders_formula(tmp_path):
    path = tmp_path / "ui_finance.db"
    migrate_database(path)
    with closing(connect_sqlite(path)) as conn:
        conn.execute("INSERT INTO produtos(id,codigo_interno,nome,cor,tamanho,created_at,updated_at) VALUES (1,'CALCA-M','Calça Legging','Preto','M','','')")
        conn.commit()

    with TestClient(create_app(path, run_startup_tasks=False), base_url="http://127.0.0.1") as client:
        bad_post = client.post(
            "/financeiro/lancamento",
            data={"month": "invalido", "day": "2026-01-01", "kind": "expense", "origin": "x", "description": "Teste", "amount": "10"},
            follow_redirects=False,
        )
        assert bad_post.status_code == 303
        assert "month=" not in bad_post.headers["location"]
        followed = client.get(bad_post.headers["location"])
        assert followed.status_code == 200
        assert "Informe uma data válida" in followed.text

        page_resp = client.get("/financeiro?month=2026-02")
        assert page_resp.status_code == 200
        assert "fin-period-stepper-month" in page_resp.text
        assert "fin-period-stepper-year" in page_resp.text
        assert ">Fevereiro<" in page_resp.text
        assert ">2026<" in page_resp.text
        assert 'type="hidden" name="month" value="2026-02"' in page_resp.text
        assert 'aria-label="Mês anterior"' in page_resp.text
        assert 'aria-label="Próximo mês"' in page_resp.text
        assert 'aria-label="Ano anterior"' in page_resp.text
        assert 'aria-label="Próximo ano"' in page_resp.text
        assert 'id="fin-competencia" type="month"' not in page_resp.text
        assert 'type="month" name="month"' not in page_resp.text
        assert ">Competência</label>" not in page_resp.text
        assert "Vendas − reembolsos + créditos − custo das peças vendidas − taxas e demais despesas = resultado estimado" in page_resp.text
        assert 'name="product" value="1"' in page_resp.text
        assert "http://" not in page_resp.text and "https://" not in page_resp.text

        now_sp = datetime.now(SAO_PAULO_TZ)
        pt_months = [
            "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
            "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
        ]
        expected_month_code = now_sp.strftime("%Y-%m")
        expected_month_name = pt_months[now_sp.month - 1]
        default_resp = client.get("/financeiro")
        assert default_resp.status_code == 200
        assert f'type="hidden" name="month" value="{expected_month_code}"' in default_resp.text
        assert f'data-fin-stepper="month" data-value="{now_sp.month}"' in default_resp.text
        assert f'data-fin-stepper="year" data-value="{now_sp.year}"' in default_resp.text
        assert f">{expected_month_name}<" in default_resp.text
        assert f">{now_sp.year}<" in default_resp.text
        assert "syncPeriod();" in default_resp.text
        assert "http://" not in default_resp.text and "https://" not in default_resp.text
