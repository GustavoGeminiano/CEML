"""Comprehensive tests for CEFML v1.1.0 features (Casa/Full costs, whole-store finance, checklist, patrimony, PF, Resumo, ? help)."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import openpyxl
import pytest

from ml_inventory.adapters.sqlite import LATEST_SCHEMA_VERSION, connect_sqlite, get_user_version, migrate_database
from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_xlsx_bytes
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application import finance, personal_finance
from ml_inventory.application.finance_balance import balance
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import CanalLogistico, EstadoEstoqueItem, TipoIdentificadorExterno, TipoRetorno
from ml_inventory.domain.models import OrderItemInput


def _build_vendas_xlsx(rows_data: list[dict]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append([None, "Status das suas vendas em 16 de dezembro de 2026, às 12:00 hs."])
    ws.append([None] * 21)
    headers = [
        "N.º de venda",
        "Data de venda",
        "Depósito",
        "Estado",
        "Descrição do status",
        "Pacote de diversos produtos",
        "Pertence a um kit",
        "Unidades",
        "SKU",
        "# de anúncio",
        "Título do anúncio",
        "Variação",
        "Forma de entrega",
        "Data a caminho",
        "Data de entrega",
        "Receita por produtos (BRL)",
        "Receita por envio (BRL)",
        "Tarifa de venda e impostos (BRL)",
        "Tarifas de envio (BRL)",
        "Cancelamentos e reembolsos (BRL)",
        "Mês de faturamento das suas tarifas",
    ]
    ws.append(headers)
    for row in rows_data:
        ws.append([row.get(h, "") for h in headers])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_migration_v9_to_v10_and_cefml_defaults_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_v9.db"
    backup_dir = tmp_path / "backups"
    res9 = migrate_database(db_path, backup_dir=backup_dir, target_version=9)
    assert res9.current_version == 9

    inv = InventoryService(db_path)
    prod = inv.register_product(codigo_interno="CALCA-1", nome="Calça Legging Preta P", cor="PRETO", tamanho="P")

    res10 = migrate_database(db_path, backup_dir=backup_dir)
    assert res10.previous_version == 9
    assert res10.current_version == LATEST_SCHEMA_VERSION == 11
    assert res10.backup_path is not None and res10.backup_path.is_file()

    with closing(connect_sqlite(db_path)) as conn:
        assert get_user_version(conn) == 11
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in (
            "finance_cost_rules",
            "finance_external_cost",
            "finance_accounts",
            "finance_account_balances",
            "finance_month_patrimony",
            "pf_entries",
            "finance_vendas_br",
        ):
            assert expected in tables

        assert inv.get_product(prod.id).codigo_interno == "CALCA-1"

        finance.ensure_initial_cefml_defaults(conn)
        finance.ensure_initial_cefml_defaults(conn)
        conn.commit()

        rules = finance.list_cost_rules(conn)
        assert len(rules) == 1
        assert (rules[0]["casa_extra_cents"], rules[0]["full_extra_cents"]) == (200, 100)
        assert conn.execute("SELECT COUNT(*) FROM finance_accounts").fetchone()[0] == 4
        assert conn.execute("SELECT finance_start_month FROM configuracoes WHERE id=1").fetchone()[0] is not None


def test_casa_full_two_layer_cost_vigencia_and_return_reversals(tmp_path: Path) -> None:
    db_path = tmp_path / "casa_full.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    p = inv.register_product(codigo_interno="LEG-P", nome="Legging Preta P", cor="PRETO", tamanho="P")
    inv.record_opening(abertura_em="2026-10-01T08:00:00-03:00", physical_counts=[(p.id, 20)])

    with closing(connect_sqlite(db_path)) as conn:
        finance.ensure_initial_cefml_defaults(conn)
        finance.save_cost(conn, [p.id], "2026-10-01", "30,00")
        finance.save_cost_rules(conn, "2026-12-01", "2,50", "1,50")
        conn.commit()

    # November orders: Casa = 30+2=32 (3200), Full = 30+2+1=33 (3300)
    inv.sync_order_item(OrderItemInput(
        numero_venda="NOV-CASA", chave_item_externa="NOV-CASA::1",
        data_venda="2026-11-10T10:00:00-03:00", canal=CanalLogistico.CASA,
        quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=8000, receita_fonte="VENDAS_BR",
    ))
    inv.sync_order_item(OrderItemInput(
        numero_venda="NOV-FULL-TO-CASA", chave_item_externa="NOV-FULL-TO-CASA::1",
        data_venda="2026-11-11T10:00:00-03:00", canal=CanalLogistico.FULL,
        quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=8000, receita_fonte="VENDAS_BR",
    ))
    inv.sync_order_item(OrderItemInput(
        numero_venda="NOV-FULL-TO-FULL", chave_item_externa="NOV-FULL-TO-FULL::1",
        data_venda="2026-11-12T10:00:00-03:00", canal=CanalLogistico.FULL,
        quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=8000, receita_fonte="VENDAS_BR",
    ))
    # December orders: Casa = 30+2.50=32.50 (3250), Full = 30+2.50+1.50=34.00 (3400)
    inv.sync_order_item(OrderItemInput(
        numero_venda="DEC-CASA", chave_item_externa="DEC-CASA::1",
        data_venda="2026-12-05T10:00:00-03:00", canal=CanalLogistico.CASA,
        quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=8000, receita_fonte="VENDAS_BR",
    ))
    inv.sync_order_item(OrderItemInput(
        numero_venda="DEC-FULL", chave_item_externa="DEC-FULL::1",
        data_venda="2026-12-06T10:00:00-03:00", canal=CanalLogistico.FULL,
        quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=8000, receita_fonte="VENDAS_BR",
    ))

    with closing(connect_sqlite(db_path)) as conn:
        nov = balance(conn, "2026-11")
        assert nov["cogs"] == 3200 + 3300 + 3300
        assert nov["by_channel"]["CASA"]["cogs"] == 3200
        assert nov["by_channel"]["FULL"]["cogs"] == 6600

        dec = balance(conn, "2026-12")
        assert dec["cogs"] == 3250 + 3400

        # Return NOV-FULL-TO-CASA as VENDA_OK routed to CASA -> reverses ONLY Casa cost (3200)
        conn.execute(
            """UPDATE itens_pedido SET estado_estoque='DEVOLVIDO_FINAL', destino_devolucao='CASA',
               tipo_retorno='VENDA_OK', retorno_confirmado_em='2026-11-20T12:00:00-03:00'
               WHERE chave_item_externa='NOV-FULL-TO-CASA::1'"""
        )
        # Return NOV-FULL-TO-FULL as VENDA_OK routed to FULL -> reverses Full cost (3300)
        conn.execute(
            """UPDATE itens_pedido SET estado_estoque='DEVOLVIDO_FINAL', destino_devolucao='FULL',
               tipo_retorno='VENDA_OK', retorno_confirmado_em='2026-11-21T12:00:00-03:00'
               WHERE chave_item_externa='NOV-FULL-TO-FULL::1'"""
        )
        conn.commit()
        nov_after = balance(conn, "2026-11")
        assert nov_after["cogs_reversals"] == 3200 + 3300
        assert nov_after["cogs"] == (3200 + 3300 + 3300) - (3200 + 3300)

        # December remains unaffected by November returns and keeps new rules
        assert balance(conn, "2026-12")["cogs"] == 3250 + 3400


def test_whole_store_out_of_scope_enters_finance_with_zero_stock_impact(tmp_path: Path) -> None:
    db_path = tmp_path / "whole_store.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    calca = inv.register_product(codigo_interno="CALCA-P", nome="Calça Legging P", cor="PRETO", tamanho="P")
    biquini = inv.register_product(
        codigo_interno="BIQ-1", nome="Biquíni Cortininha", fora_de_escopo=True, controla_estoque=False, ativo=False
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=calca.id, anuncio_id="MLB100", variacao="Preto P",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=biquini.id, anuncio_id="MLB200", variacao="Azul M", fora_de_escopo=True,
    )
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(calca.id, 10)])

    xlsx_bytes = _build_vendas_xlsx([
        {
            "N.º de venda": "V100",
            "Data de venda": "5 de dezembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "CALCA-P",
            "# de anúncio": "MLB100",
            "Título do anúncio": "Calça Legging Preta P",
            "Variação": "Preto P",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "5 de dezembro de 2026 14:00 hs.",
            "Data de entrega": "7 de dezembro de 2026 15:00 hs.",
            "Receita por produtos (BRL)": "70,00",
            "Tarifa de venda e impostos (BRL)": "-10,00",
            "Tarifas de envio (BRL)": "-8,00",
            "Mês de faturamento das suas tarifas": "Dezembro 2026",
        },
        {
            "N.º de venda": "V200",
            "Data de venda": "6 de dezembro de 2026 11:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 2,
            "SKU": "BIQ-1",
            "# de anúncio": "MLB200",
            "Título do anúncio": "Biquíni Cortininha",
            "Variação": "Azul M",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "6 de dezembro de 2026 15:00 hs.",
            "Data de entrega": "8 de dezembro de 2026 16:00 hs.",
            "Receita por produtos (BRL)": "120,00",
            "Tarifa de venda e impostos (BRL)": "-18,00",
            "Tarifas de envio (BRL)": "+3,83",
            "Mês de faturamento das suas tarifas": "Dezembro 2026",
        },
        {
            "N.º de venda": "V201",
            "Data de venda": "9 de dezembro de 2026 11:00 hs.",
            "Depósito": "Loja",
            "Estado": "Em devolução",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "BIQ-1",
            "# de anúncio": "MLB200",
            "Título do anúncio": "Biquíni Cortininha",
            "Variação": "Azul M",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "9 de dezembro de 2026 15:00 hs.",
            "Receita por produtos (BRL)": "60,00",
            "Mês de faturamento das suas tarifas": "Dezembro 2026",
        },
    ])
    report = parse_xlsx_bytes(xlsx_bytes, filename="vendas.xlsx")
    res = imp.confirm_parsed_report(report)
    assert res.fora_escopo_registrados == 2

    # Stock overview stays strictly pants-only with zero movements for Biquini
    overview = inv.list_stock_overview()
    assert [row["product"].id for row in overview] == [calca.id]
    assert inv.get_stock_balance(calca.id).fisico == 9

    with closing(connect_sqlite(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM movimentacoes WHERE produto_id=?", (biquini.id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM itens_pedido WHERE produto_id=?", (biquini.id,)).fetchone()[0] == 2

        finance.ensure_initial_cefml_defaults(conn)
        finance.save_cost(conn, [calca.id], "2026-12-01", "30,00")
        finance.import_fees(conn, report, "2026-12")
        conn.commit()

        dec_missing = balance(conn, "2026-12")
        assert dec_missing["revenue"] == 7000 + 12000 + 6000
        assert dec_missing["credits"] == 383
        assert dec_missing["fees"] == 1000 + 800 + 1800
        assert len(dec_missing["external_items_missing_cost"]) == 1
        assert dec_missing["external_items_missing_cost"][0]["anuncio_id"] == "MLB200"

    # Register external cost via web UI endpoint
    with TestClient(create_app(db_path, run_startup_tasks=True), base_url="http://127.0.0.1:8765") as client:
        resp = client.post(
            "/financeiro/custo-externo",
            data={
                "month": "2026-12",
                "anuncio_id": "MLB200",
                "label": "Biquíni Cortininha",
                "start": "2026-12-01",
                "amount": "20,00",
                "usa_extras_globais": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

    with closing(connect_sqlite(db_path)) as conn:
        dec_ok = balance(conn, "2026-12")
        # Calca: 30+2=32 (1 unit), Biquini: (20+2)*3 units = 6600 -> total 9800
        assert dec_ok["cogs"] == 3200 + 6600
        assert dec_ok["external_items_missing_cost"] == []


def test_vendas_br_packages_bonuses_and_refunds_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "packages.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    c1 = inv.register_product(codigo_interno="C1", nome="Calça 1", cor="PRETO", tamanho="P")
    c2 = inv.register_product(codigo_interno="C2", nome="Calça 2", cor="AZUL", tamanho="M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, produto_id=c1.id, anuncio_id="MLB1", variacao="Preto P")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, produto_id=c2.id, anuncio_id="MLB2", variacao="Azul M")
    inv.record_opening(abertura_em="2026-11-01T08:00:00-03:00", physical_counts=[(c1.id, 10), (c2.id, 10)])

    xlsx_bytes = _build_vendas_xlsx([
        {
            "N.º de venda": "PKG-900",
            "Data de venda": "10 de novembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Pacote de 2 produtos",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "10 de novembro de 2026 14:00 hs.",
            "Data de entrega": "12 de novembro de 2026 14:00 hs.",
            "Tarifas de envio (BRL)": "-14,50",
            "Mês de faturamento das suas tarifas": "Novembro 2026",
        },
        {
            "N.º de venda": "V901",
            "Data de venda": "10 de novembro de 2026 10:00 hs.",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Receita por produtos (BRL)": "60,00",
            "Tarifa de venda e impostos (BRL)": "-6,00",
            "Mês de faturamento das suas tarifas": "Novembro 2026",
        },
        {
            "N.º de venda": "V902",
            "Data de venda": "10 de novembro de 2026 10:00 hs.",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C2",
            "# de anúncio": "MLB2",
            "Variação": "Azul M",
            "Receita por produtos (BRL)": "70,00",
            "Tarifa de venda e impostos (BRL)": "-7,00",
            "Mês de faturamento das suas tarifas": "Novembro 2026",
        },
        {
            "N.º de venda": "CANC-1",
            "Data de venda": "15 de novembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Cancelada",
            "Descrição do status": "Cancelada antes do envio",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Forma de entrega": "Correios e pontos de envio",
            "Receita por produtos (BRL)": "50,00",
            "Cancelamentos e reembolsos (BRL)": "-50,00",
            "Tarifas de envio (BRL)": "+3,83",
            "Mês de faturamento das suas tarifas": "Novembro 2026",
        },
    ])
    report = parse_xlsx_bytes(xlsx_bytes, filename="pkg.xlsx")
    assert len(report.pacotes_financeiro) == 1
    assert report.pacotes_financeiro[0].tarifa_envio_centavos == -1450
    imp.confirm_parsed_report(report)

    with closing(connect_sqlite(db_path)) as conn:
        first_count = finance.import_fees(conn, report, "2026-11")
        second_count = finance.import_fees(conn, report, "2026-11")
        assert first_count == second_count == 5
        nov = balance(conn, "2026-11")
        assert nov["fees"] == 1450 + 600 + 700
        assert nov["credits"] == 383
        assert nov["refunds"] == 5000


def test_post_ads_look_checklist_patrimony_and_pf_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "cefml_full.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    p = inv.register_product(codigo_interno="CALCA-G", nome="Calça Legging G", cor="PRETO", tamanho="G")
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(p.id, 10)])
    inv.sync_order_item(OrderItemInput(
        numero_venda="V-DEC-1", chave_item_externa="V-DEC-1::1",
        data_venda="2026-12-02T10:00:00-03:00", canal=CanalLogistico.CASA,
        quantidade_pedida=2, estado_alvo=EstadoEstoqueItem.ENTREGUE, produto_id=p.id,
        receita_produtos_centavos=20000, receita_fonte="VENDAS_BR",
    ))

    with TestClient(create_app(db_path, run_startup_tasks=True), base_url="http://127.0.0.1:8765") as client:
        # 1) Set product cost = 30,00 (+ 2,00 Casa default -> 32,00)
        client.post("/financeiro/custos", data={"month": "2026-12", "product": str(p.id), "start": "2026-12-01", "amount": "30,00"})

        # 2) Legacy Ads names normalize to Publicidade (ML Ads); LOOK goes to purchase (Cash only)
        client.post("/financeiro/lancamento", data={
            "month": "2026-12", "day": "2026-12-05", "kind": "expense",
            "description": "Campanha Natal", "category": "PUBLICI", "amount": "50,00", "origin": "ads-1",
        })
        client.post("/financeiro/lancamento", data={
            "month": "2026-12", "day": "2026-12-06", "kind": "expense",
            "description": "Ads Direto", "category": "Ads Direto", "amount": "10,00", "origin": "ads-2",
        })
        client.post("/financeiro/lancamento", data={
            "month": "2026-12", "day": "2026-12-10", "kind": "purchase",
            "description": "LOOK", "category": "Fornecedor (LOOK)", "amount": "952,48",
            "paid_on": "2026-12-10", "origin": "look-1",
        })

        # 3) Checklist: 1 fixed (Aluguel) + 2 variable (DAS, Luz)
        client.post("/financeiro/conta-modelo", data={
            "month": "2026-12", "description": "Aluguel", "category": "Aluguel",
            "start": "2026-12-01", "amount": "100,00",
        })
        client.post("/financeiro/conta-modelo", data={
            "month": "2026-12", "description": "DAS", "category": "Impostos (DAS)",
            "start": "2026-12-01", "is_variable": "1",
        })
        client.post("/financeiro/conta-modelo", data={
            "month": "2026-12", "description": "Luz", "category": "Energia / Luz",
            "start": "2026-12-01", "is_variable": "1",
        })

        with closing(connect_sqlite(db_path)) as conn:
            chk_before = finance.checklist_for_month(conn, "2026-12")
            assert (chk_before["total"], chk_before["filled"], chk_before["pending_variable"]) == (3, 1, 2)
            # Variable templates must NOT create zero entries before filled
            assert balance(conn, "2026-12")["expenses"] == 6000 + 10000

        client.post("/financeiro/checklist-salvar", data={
            "month": "2026-12", "template_origin": "conta:das", "amount": "40,00", "paid_on": "2026-12-20",
        })
        client.post("/financeiro/checklist-salvar", data={
            "month": "2026-12", "template_origin": "conta:luz", "amount": "20,00",
        })

        # 4) Save account balances (Patrimony) and confirm close
        with closing(connect_sqlite(db_path)) as conn:
            acc_id = conn.execute("SELECT id FROM finance_accounts WHERE name='Mercado Pago'").fetchone()[0]
        client.post("/financeiro/saldos", data={
            "month": "2026-12", f"account_{acc_id}": "1000,00", "extra_stock": "200,00", "notes": "Fechamento",
        })
        client.post("/financeiro/close", data={"month": "2026-12", "reason": "Fechado OK"})

        with closing(connect_sqlite(db_path)) as conn:
            dec = balance(conn, "2026-12")
            # Revenue 20000 - COGS 6400 (2 * 3200) = 13600 margin_before_ads
            assert dec["cogs"] == 6400
            assert dec["ads_expenses"] == 6000
            assert dec["margin_before_ads"] == 13600
            assert dec["post_ads_result"] == 7600
            assert dec["operating_expenses"] == 10000 + 4000 + 2000
            assert dec["result"] == 7600 - 16000
            # LOOK (95248) + DAS paid (4000) in cash payments, NOT in result
            assert dec["purchases"] == 95248
            assert dec["payments"] == 95248 + 4000
            pat = finance.patrimony_summary(conn, "2026-12")
            # 8 physical pants remaining * 3200 = 25600 + 20000 extra_stock + 100000 accounts = 145600
            assert pat["stock_valuation"]["casa_units"] == 8
            assert pat["stock_valuation"]["total_calcas_cents"] == 25600
            assert pat["total_patrimony_cents"] == 145600
            assert not finance.page(conn, "2026-12")["stale"]

        # 5) Personal Finances (/pessoal): CRUD + filter + zero leak into closed PJ month!
        p1 = client.post("/pessoal/novo", data={
            "month": "2026-12", "day": "2026-12-12", "kind": "expense",
            "description": "Ração", "category": "Pet Shop", "amount": "85,00",
        }, follow_redirects=False)
        assert p1.status_code == 303
        client.post("/pessoal/novo", data={
            "month": "2026-12", "day": "2026-12-13", "kind": "expense",
            "description": "Capinha", "category": "Shopee", "amount": "35,00",
        })
        with closing(connect_sqlite(db_path)) as conn:
            pf_sum = personal_finance.month_summary(conn, "2026-12")
            assert pf_sum["total_expenses"] == 12000
            entry_id = pf_sum["entries"][0]["id"]
            # Closed PJ month MUST NOT become stale or change!
            pj_page = finance.page(conn, "2026-12")
            assert pj_page["closed"] and not pj_page["stale"]

        client.post(f"/pessoal/{entry_id}/editar", data={
            "month": "2026-12", "day": "2026-12-13", "kind": "expense",
            "description": "Capinha Celular", "category": "Shopee", "amount": "45,00",
        })
        pf_filtered = client.get("/pessoal?month=2026-12&categoria=Pet%20Shop")
        assert pf_filtered.status_code == 200
        assert "Ração" in pf_filtered.text and "Capinha Celular" not in pf_filtered.text

        client.post(f"/pessoal/{entry_id}/excluir", data={"month": "2026-12"})
        with closing(connect_sqlite(db_path)) as conn:
            assert personal_finance.month_summary(conn, "2026-12")["total_expenses"] == 8500

        # 6) Resumo & Contextual ? help dialog across routes
        resumo = client.get("/resumo")
        assert resumo.status_code == 200
        assert "Resumo Geral do CEFML" in resumo.text
        assert "R$ 85,00" in resumo.text
        assert "http://" not in resumo.text and "https://" not in resumo.text

        for route, expected_help in (
            ("/", "Resumo Geral do CEFML"),
            ("/estoque", "Estoque Atual (Calças)"),
            ("/financeiro", "Financeiro da Loja (PJ)"),
            ("/pessoal", "Finanças Pessoais (PF)"),
            ("/importacao", "Importação de Planilhas"),
        ):
            r = client.get(route)
            assert r.status_code == 200
            assert 'id="page-help-btn"' in r.text
            assert 'id="page-help-dialog"' in r.text
            assert expected_help in r.text
            assert "http://" not in r.text and "https://" not in r.text
