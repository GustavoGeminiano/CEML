"""Tests for CEML UX optimizations: auto-grouping, batch pendencias, matrix view, quick import, charts & cloud backup."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.adapters.web.view_helpers import visible_code
from ml_inventory.application.backups import BackupService
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    StatusPendencia,
    TipoIdentificadorExterno,
)
from ml_inventory.domain.models import FullPositionEntry, OrderItemInput, ParsedEstoqueFullReport


def _vendas_bytes(rows: list[dict[str, object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["Relatório de vendas"])
    ws.append(["Status das suas vendas em 10 de dezembro de 2026, às 12:00 hs."])
    ws.append(["Vendas"] + [None] * 7 + ["Anúncios"] + [None] * 3 + ["Compradores", None, "Envios", None, None])
    ws.append(
        [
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
            "Dados pessoais ou da empresa",
            "CPF",
            "Forma de entrega",
            "Data a caminho",
            "Data de entrega",
        ]
    )
    for r in rows:
        ws.append(
            [
                r.get("numero_venda", ""),
                r.get("data_venda", ""),
                r.get("deposito", "Loja"),
                r.get("estado", ""),
                r.get("descricao_status", ""),
                r.get("pacote_diversos", "Não"),
                r.get("pertence_kit", "Não"),
                r.get("unidades", 1),
                r.get("sku", ""),
                r.get("anuncio_id", ""),
                r.get("titulo_anuncio", "Calça"),
                r.get("variacao", ""),
                "COMPRADOR",
                "000.000.000-00",
                r.get("forma_entrega", "Mercado Envios"),
                r.get("data_a_caminho", ""),
                r.get("data_entrega", ""),
            ]
        )
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _full_bytes(entries: list[dict[str, object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resumo"
    ws.append(["Relatório geral de estoque"])
    ws.append(["Atualizado em 10 de dezembro de 2026 às 16h00 h."])
    ws.append(
        [
            "Código ML",
            "SKU",
            "Anúncios com este produto",
            "Produto",
            "Entrada pendente",
            "Em transferência",
            "Devolvidas pelo comprador",
            "Aptas para venda",
            "Não aptas para venda",
            "Temporariamente não aptas para venda",
        ]
    )
    for e in entries:
        ws.append(
            [
                e["codigo_ml"],
                e.get("sku", ""),
                e.get("anuncios", ""),
                e.get("produto", ""),
                int(e.get("entrada_pendente", 0)),
                int(e.get("em_transferencia", 0)),
                int(e.get("devolvidas_comprador", 0)),
                int(e.get("aptas_venda", 0)),
                int(e.get("nao_aptas_venda", 0)),
                int(e.get("temporariamente_nao_aptas", 0)),
            ]
        )
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _app_client(tmp_path: Path, name: str = "ux.db") -> tuple[Path, InventoryService, ImportService, TestClient]:
    db = tmp_path / name
    migrate_database(db, backup_dir=tmp_path / "backups")
    inv = InventoryService(db)
    imp = ImportService(db)
    client = TestClient(
        create_app(db, primary_backup_dir=tmp_path / "backups", run_startup_tasks=False),
        base_url="http://127.0.0.1:8765",
    )
    return db, inv, imp, client


def test_visible_code_hides_rel_prefixes_only() -> None:
    assert visible_code("REL-ABCDEF123456") == ""
    assert visible_code("rel-var-123") == ""
    assert visible_code("CALCA-PRETO-M") == "CALCA-PRETO-M"
    assert visible_code(None) == ""


def test_auto_group_suggestions_create_and_merge_and_hide_rel_codes(tmp_path: Path) -> None:
    _, inv, _, client = _app_client(tmp_path, "groups_auto.db")
    p1 = inv.register_product(
        codigo_interno="REL-111AAA",
        nome="Calça Legging Academia Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    p2 = inv.register_product(
        codigo_interno="REL-222BBB",
        nome="Calça Legging Zero Transparência Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    # Existing group for Fúcsia G + one extra ungrouped Fúcsia G
    fg1 = inv.register_product(
        codigo_interno="MANUAL-FG-1",
        nome="Calça Legging Fúcsia G",
        modelo="Legging",
        cor="FÚCSIA",
        tamanho="G",
    )
    fg2 = inv.register_product(
        codigo_interno="REL-333CCC",
        nome="Calça Legging Bolso Fúcsia G",
        modelo="Legging",
        cor="FÚCSIA",
        tamanho="G",
    )
    inv.create_product_group(nome="Calça Legging Fúcsia G", produto_ids=[fg1.id])
    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(p1.id, 5), (fg1.id, 7)],
    )

    page = client.get("/grupos")
    assert page.status_code == 200
    assert "Agrupamento automático sugerido (Cor + Tamanho)" in page.text
    assert "Calça Legging Preto M" in page.text
    assert "Adicionar ao grupo existente" in page.text
    assert "REL-111AAA" not in page.text
    assert "REL-222BBB" not in page.text
    assert "MANUAL-FG-1" in page.text

    resp = client.post("/grupos/sugestoes/aplicar", data={"mode": "all"}, follow_redirects=True)
    assert resp.status_code == 200
    assert "1 grupo(s) criado(s)" in resp.text
    assert "1 peça(s) adicionada(s)" in resp.text
    assert inv.list_ungrouped_products(include_inactive=True) == []
    assert len(inv.list_product_groups()) == 2


def test_zero_balance_full_items_skip_pendencia_and_reapply_closes_old_zero(tmp_path: Path) -> None:
    db, inv, imp, _ = _app_client(tmp_path, "full_zero.db")
    mapped = inv.register_product(codigo_interno="CALCA-PM", nome="Calça Preta M", cor="PRETO", tamanho="M")
    inv.add_external_link(
        produto_id=mapped.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="FULL-OK",
    )
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(mapped.id, 10)])

    res = imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_zero.xlsx",
            arquivo_hash="h-zero-1",
            referencia_em="2026-12-10T10:00:00-03:00",
            total_linhas_lidas=3,
            entries=(
                FullPositionEntry(codigo_ml="FULL-OK", aptas_venda=4),
                FullPositionEntry(codigo_ml="FULL-ZERO-NEW", aptas_venda=0),
                FullPositionEntry(codigo_ml="FULL-NONZERO-NEW", aptas_venda=3),
            ),
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )
    assert res.pendencias_abertas == 1
    snaps = {s.codigo_ml: s for s in inv.get_latest_full_positions()}
    assert set(snaps) == {"FULL-OK", "FULL-ZERO-NEW", "FULL-NONZERO-NEW"}
    assert snaps["FULL-ZERO-NEW"].produto_id is None
    open_pends = inv.list_pendencias(StatusPendencia.ABERTA)
    assert [p["codigo_ml_bruto"] for p in open_pends] == ["FULL-NONZERO-NEW"]

    # Simulate an older pre-existing pendencia whose latest Full row has 0 stock -> reapply ignores it
    from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction

    with connect_sqlite(db) as conn, transaction(conn):
        conn.execute(
            """
            INSERT INTO pendencias (
                tipo, status, importacao_id, codigo_ml_bruto, descricao,
                payload_json, chave_referencia, origem_relatorio, created_at, updated_at
            ) VALUES ('VINCULO_PRODUTO', 'ABERTA', ?, 'FULL-ZERO-NEW', 'Antiga zerada',
                      ?, 'ESTOQUE_FULL::FULL-ZERO-NEW', 'ESTOQUE_FULL', ?, ?);
            """,
            (
                res.importacao_id,
                '{"origin":"ESTOQUE_FULL","codigo_ml":"FULL-ZERO-NEW"}',
                "2026-12-10T10:00:00-03:00",
                "2026-12-10T10:00:00-03:00",
            ),
        )
    reapplied = imp.reapply_open_pendencias()
    assert reapplied.resolvidas == 1
    assert [p["codigo_ml_bruto"] for p in inv.list_pendencias(StatusPendencia.ABERTA)] == ["FULL-NONZERO-NEW"]


def test_grouped_pendencias_auto_link_calcas_batch_oos_and_historical_archive(tmp_path: Path) -> None:
    _, inv, imp, client = _app_client(tmp_path, "pend_batch.db")
    preto_g = inv.register_product(
        codigo_interno="CALCA-PG", nome="Calça Legging Preto G", modelo="Legging", cor="PRETO", tamanho="G"
    )
    marrom_g = inv.register_product(
        codigo_interno="CALCA-MG", nome="Calça Legging Marrom G", modelo="Legging", cor="MARROM", tamanho="G"
    )
    inv.record_opening(
        abertura_em="2026-12-11T10:00:00-03:00",
        physical_counts=[(preto_g.id, 20), (marrom_g.id, 15)],
    )

    vendas = _vendas_bytes(
        [
            # 2 vendas da mesma variação de calça com SKUs editados no mesmo anúncio+variação
            {
                "numero_venda": "V-CALCA-1",
                "data_venda": "12 de dezembro de 2026 10:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 11:00 hs.",
                "anuncio_id": "MLB1001",
                "titulo_anuncio": "Calça Legging Feminina Academia Com Bolso",
                "variacao": "Cor : Preto | Tamanho : G",
                "sku": "SKU-ANTIGO-1",
            },
            {
                "numero_venda": "V-CALCA-2",
                "data_venda": "12 de dezembro de 2026 12:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 13:00 hs.",
                "anuncio_id": "MLB1001",
                "titulo_anuncio": "Calça Legging Feminina Academia Com Bolso",
                "variacao": "Cor : Preto | Tamanho : G",
                "sku": "SKU-NOVO-2",
            },
            # SKU reaproveitado em cores diferentes (Marrom G vs Preto G)
            {
                "numero_venda": "V-CALCA-3",
                "data_venda": "12 de dezembro de 2026 14:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 15:00 hs.",
                "anuncio_id": "MLB1002",
                "titulo_anuncio": "Calça Legging Cós Alto Grossa Fitness",
                "variacao": "Cor : Marrom | Tamanho : G",
                "sku": "SKU-REUSO",
            },
            {
                "numero_venda": "V-CALCA-4",
                "data_venda": "12 de dezembro de 2026 14:10 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 15:10 hs.",
                "anuncio_id": "MLB1003",
                "titulo_anuncio": "Calça Legging Cós Alto Grossa Fitness",
                "variacao": "Cor : Preto | Tamanho : G",
                "sku": "SKU-REUSO",
            },
            # Outro produto (biquíni) com 2 variações no mesmo anúncio
            {
                "numero_venda": "V-BIQ-1",
                "data_venda": "12 de dezembro de 2026 14:30 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 15:30 hs.",
                "anuncio_id": "MLB2001",
                "titulo_anuncio": "Biquíni Fita Bronzeamento Praia",
                "variacao": "Cor : Preto | Tamanho : Único",
                "sku": "BIQ-1",
            },
            {
                "numero_venda": "V-BIQ-2",
                "data_venda": "12 de dezembro de 2026 14:40 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 15:40 hs.",
                "anuncio_id": "MLB2001",
                "titulo_anuncio": "Biquíni Fita Bronzeamento Praia",
                "variacao": "Cor : Branco | Tamanho : Único",
                "sku": "BIQ-2",
            },
            # Kit composto (deve ficar fora do auto-vínculo de calças)
            {
                "numero_venda": "V-KIT-1",
                "data_venda": "12 de dezembro de 2026 15:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "12 de dezembro de 2026 16:00 hs.",
                "anuncio_id": "MLB3001",
                "titulo_anuncio": "Kit Legging + 3 Meias Lupo Preto G",
                "variacao": "Cor : Preto | Tamanho : G",
                "sku": "KIT-1",
            },
            # Troca histórica anterior à abertura (11/12) -> aviso histórico, não entra no badge
            {
                "numero_venda": "V-TROCA-ANTIGA",
                "data_venda": "5 de dezembro de 2026 10:00 hs.",
                "estado": "Troca entregue.",
                "anuncio_id": "MLB1001",
                "titulo_anuncio": "Calça Legging Feminina Academia Com Bolso",
                "variacao": "Cor : Preto | Tamanho : G",
                "sku": "SKU-NOVO-2",
            },
        ]
    )

    quick = client.post(
        "/importar/rapido",
        files=[("arquivos", ("vendas.xlsx", vendas, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
    )
    assert quick.status_code == 200

    # Badge must count grouped unique links (MLB1001, MLB1002, MLB1003, MLB2001 x2, MLB3001) = 6, NOT 7 + 1 historical!
    pend_page = client.get("/pendencias")
    assert pend_page.status_code == 200
    assert "2 vendas agrupadas" in pend_page.text
    assert "Auto-vincular calças pendentes (3 variação(ões) · 4 venda(s))" in pend_page.text
    assert "Avisos históricos anteriores à abertura (1)" in pend_page.text

    # 1. Auto-link calças -> links MLB1001/MLB1003 to preto_g and MLB1002 to marrom_g without creating duplicates!
    r_auto = client.post("/pendencias/auto-vincular-calcas", follow_redirects=True)
    assert r_auto.status_code == 200
    assert "3 variação(ões) vinculada(s)" in r_auto.text
    assert "4 pendência(s) resolvida(s)" in r_auto.text
    assert len(inv.list_products()) == 2
    assert inv.get_stock_balance(preto_g.id).fisico == 17  # 20 - 3
    assert inv.get_stock_balance(marrom_g.id).fisico == 14  # 15 - 1

    # 2. Mark whole listing MLB2001 as out-of-scope
    r_listing = client.post(
        "/pendencias/lote/fora-de-escopo",
        data={"anuncio_id": "MLB2001"},
        follow_redirects=True,
    )
    assert r_listing.status_code == 200
    assert "Anúncio MLB2001 marcado como fora de escopo: 2 pendência(s) resolvida(s)" in r_listing.text

    # 3. Archive historical pre-opening notices
    r_hist = client.post("/pendencias/lote/ignorar-historicos", follow_redirects=True)
    assert r_hist.status_code == 200
    assert "1 aviso(s) histórico(s) anterior(es) à abertura arquivado(s)." in r_hist.text

    # Only the kit remains open!
    remaining = inv.list_pendencias(StatusPendencia.ABERTA)
    assert len(remaining) == 1
    assert remaining[0]["anuncio_id"] == "MLB3001"


def test_estoque_today_summary_facets_matrix_and_contagem_grid(tmp_path: Path) -> None:
    _, inv, _, client = _app_client(tmp_path, "matrix_view.db")
    p_pm = inv.register_product(
        codigo_interno="REL-PM1", nome="Calça Legging Preto M", modelo="Legging", cor="PRETO", tamanho="M"
    )
    p_ag = inv.register_product(
        codigo_interno="CALCA-AG", nome="Calça Jogger Azul G", modelo="Jogger", cor="AZUL", tamanho="G"
    )
    p_sem = inv.register_product(
        codigo_interno="CALCA-SEM", nome="Calça Especial", modelo="Especial"
    )
    inv.record_opening(
        abertura_em="2026-12-08T08:00:00-03:00",
        physical_counts=[(p_pm.id, 2), (p_ag.id, 10), (p_sem.id, 3)],
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-DAY-1",
            chave_item_externa="ORD-DAY-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=p_pm.id,
        )
    )

    home = client.get("/estoque")
    assert home.status_code == 200
    assert 'class="topbar-nav"' in home.text
    assert 'href="/remessas"' not in home.text
    assert "Abastecer Full" in home.text
    assert "Repor com fornecedor" in home.text
    assert "Conferir hoje" in home.text
    assert "REL-PM1" not in home.text
    assert "CALCA-AG" in home.text

    grid_resp = client.get("/estoque/tabela", params={"cor": "Preto", "visao": "grade"})
    assert grid_resp.status_code == 200
    assert "matrix-table" in grid_resp.text
    assert "Preto" in grid_resp.text
    assert "Azul" not in grid_resp.text

    grid_all = client.get("/estoque/tabela", params={"visao": "grade"})
    assert grid_all.status_code == 200
    assert "Outras peças sem cor ou tamanho definidos" in grid_all.text
    assert "Calça Especial" in grid_all.text

    contagem = client.get("/contagem")
    assert contagem.status_code == 200
    assert 'id="contagem-filtros"' in contagem.text
    assert 'id="contagem-grade"' in contagem.text
    assert f'data-grid-produto-id="{p_pm.id}"' in contagem.text


def test_quick_import_multiple_files_identical_and_pre_opening_catalog(tmp_path: Path) -> None:
    _, inv, _, client = _app_client(tmp_path, "quick_import.db")
    full_bytes = _full_bytes(
        [
            {
                "codigo_ml": "FULL-PM-1",
                "sku": "SKU-PM",
                "produto": "Calça Legging Preto M",
                "aptas_venda": 8,
            }
        ]
    )
    vendas_bytes = _vendas_bytes(
        [
            {
                "numero_venda": "V-QUICK-1",
                "data_venda": "10 de dezembro de 2026 10:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "10 de dezembro de 2026 11:00 hs.",
                "anuncio_id": "MLB700",
                "titulo_anuncio": "Calça Legging Preto M",
                "variacao": "Cor : Preto | Tamanho : M",
                "sku": "SKU-PM",
            }
        ]
    )

    # Pre-opening multi-file quick import: Full imports + Vendas registers catalog cleanly
    first = client.post(
        "/importar/rapido",
        files=[
            ("arquivos", ("vendas.xlsx", vendas_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("arquivos", ("full.xlsx", full_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
    )
    assert first.status_code == 200
    assert "Resumo da atualização rápida" in first.text
    assert "Fazer contagem inicial" in first.text
    prods = inv.list_products()
    assert len(prods) == 1

    # Record opening and re-upload both: vendas applies order, identical full is handled smoothly
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(prods[0].id, 10)])
    second = client.post(
        "/importar/rapido",
        files=[
            ("arquivos", ("vendas.xlsx", vendas_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("arquivos", ("full.xlsx", full_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
    )
    assert second.status_code == 200
    assert "Arquivo idêntico ao já importado" in second.text
    assert inv.get_stock_balance(prods[0].id).fisico == 9


def test_graficos_checkbox_picker_and_backup_cloud_suggestions(
    tmp_path: Path, monkeypatch
) -> None:
    _, inv, _, client = _app_client(tmp_path, "graf_bkp.db")
    p = inv.register_product(
        codigo_interno="REL-GR123", nome="Calça Legging Rosa M", modelo="Legging", cor="ROSA", tamanho="M"
    )
    inv.record_opening(abertura_em="2026-12-08T08:00:00-03:00", physical_counts=[(p.id, 10)])
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-GRAF-1",
            chave_item_externa="ORD-GRAF-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=p.id,
            receita_produtos_centavos=24000,
            receita_fonte="VENDAS_BR",
        )
    )

    graf = client.get("/graficos", params={"start": "2026-12-08", "end": "2026-12-10", "product_ids": str(p.id)})
    assert graf.status_code == 200
    assert 'id="chart-product-search"' in graf.text
    assert 'type="checkbox" name="product_ids"' in graf.text
    assert 'data-days="365"' in graf.text
    assert "REL-GR123" not in graf.text

    fake_home = tmp_path / "fake_home"
    onedrive = fake_home / "OneDrive"
    onedrive.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    monkeypatch.delenv("OneDriveCommercial", raising=False)

    suggestions = BackupService.detect_cloud_backup_suggestions()
    assert len(suggestions) == 1
    assert suggestions[0]["label"] == "OneDrive"
    assert suggestions[0]["path"] == str(onedrive / "Backups-CEML")

    bkp_page = client.get("/backup")
    assert bkp_page.status_code == 200
    assert "Pasta na nuvem encontrada" in bkp_page.text
    assert f'value="{onedrive / "Backups-CEML"}"' in bkp_page.text


def test_report_import_auto_groups_same_variant_and_adds_future_skus(tmp_path: Path) -> None:
    _, inv, _, client = _app_client(tmp_path, "auto_group_import.db")
    xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    first_vendas = _vendas_bytes(
        [
            {
                "numero_venda": "V-AG-1",
                "data_venda": "8 de dezembro de 2026 09:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "8 de dezembro de 2026 10:00 hs.",
                "anuncio_id": "MLB111",
                "titulo_anuncio": "Calça Legging Academia Preta M",
                "variacao": "Cor : Preto | Tamanho : M",
                "sku": "SKU-PRETO-M-1",
            },
            {
                "numero_venda": "V-AG-2",
                "data_venda": "8 de dezembro de 2026 09:30 hs.",
                "estado": "Entregue",
                "data_a_caminho": "8 de dezembro de 2026 10:30 hs.",
                "anuncio_id": "MLB112",
                "titulo_anuncio": "Calça Legging Zero Transparência Preta M",
                "variacao": "Cor : Preto | Tamanho : M",
                "sku": "SKU-PRETO-M-2",
            },
            {
                "numero_venda": "V-AG-3",
                "data_venda": "8 de dezembro de 2026 10:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "8 de dezembro de 2026 11:00 hs.",
                "anuncio_id": "MLB113",
                "titulo_anuncio": "Calça Legging Azul G",
                "variacao": "Cor : Azul | Tamanho : G",
                "sku": "SKU-AZUL-G-1",
            },
        ]
    )

    r1 = client.post("/importar/rapido", files=[("arquivos", ("vendas1.xlsx", first_vendas, xlsx_mime))])
    assert r1.status_code == 200
    groups = inv.list_product_groups()
    assert len(groups) == 1
    assert groups[0].nome == "Calça Legging Preto M"
    assert len(groups[0].members) == 2
    assert len(inv.list_stock_overview()) == 2

    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(groups[0].produto_principal_id, 10)],
    )

    second_vendas = _vendas_bytes(
        [
            {
                "numero_venda": "V-AG-4",
                "data_venda": "10 de dezembro de 2026 11:00 hs.",
                "estado": "Entregue",
                "data_a_caminho": "10 de dezembro de 2026 12:00 hs.",
                "anuncio_id": "MLB114",
                "titulo_anuncio": "Calça Legging Bolso Lateral Preta M",
                "variacao": "Cor : Preto | Tamanho : M",
                "sku": "SKU-PRETO-M-3",
            }
        ]
    )
    r2 = client.post("/importar/rapido", files=[("arquivos", ("vendas2.xlsx", second_vendas, xlsx_mime))])
    assert r2.status_code == 200
    groups_after = inv.list_product_groups()
    assert len(groups_after) == 1
    assert groups_after[0].nome == "Calça Legging Preto M"
    assert len(groups_after[0].members) == 3
    assert inv.get_stock_balance(groups_after[0].produto_principal_id).fisico == 9


def test_auto_group_startup_respects_manual_ungroup_and_skips_multiple_counts(tmp_path: Path) -> None:
    db, inv, _, _ = _app_client(tmp_path, "startup_autogroup.db")
    pg1 = inv.register_product(
        codigo_interno="REL-PG-1",
        nome="Calça Legging Academia Preta G",
        modelo="Legging",
        cor="PRETO",
        tamanho="G",
    )
    inv.register_product(
        codigo_interno="REL-PG-2",
        nome="Calça Legging Bolso Preta G",
        modelo="Legging",
        cor="PRETO",
        tamanho="G",
    )
    fm1 = inv.register_product(
        codigo_interno="REL-FM-1",
        nome="Calça Legging Academia Fúcsia M",
        modelo="Legging",
        cor="FÚCSIA",
        tamanho="M",
    )
    fm2 = inv.register_product(
        codigo_interno="REL-FM-2",
        nome="Calça Legging Cós Alto Fúcsia M",
        modelo="Legging",
        cor="FÚCSIA",
        tamanho="M",
    )
    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(pg1.id, 4), (fm1.id, 3), (fm2.id, 5)],
    )

    with TestClient(
        create_app(db, primary_backup_dir=tmp_path / "backups", run_startup_tasks=True),
        base_url="http://127.0.0.1:8765",
    ) as client:
        groups = inv.list_product_groups()
        assert len(groups) == 1
        assert groups[0].nome == "Calça Legging Preto G"
        assert len(groups[0].members) == 2

        contagem_html = client.get("/contagem").text
        assert 'id="contagem-sugestoes-grupos"' in contagem_html
        assert "Inclui grupo(s) com mais de uma peça já contada" in contagem_html

        estoque_html = client.get("/estoque").text
        assert 'id="estoque-sugestoes-grupos"' in estoque_html
        assert "Inclui grupo(s) com mais de uma peça já contada" in estoque_html

        apply_resp = client.post(
            "/grupos/sugestoes/aplicar",
            data={"mode": "pending", "redirect_to": "/contagem"},
            follow_redirects=False,
        )
        assert apply_resp.status_code == 303
        assert apply_resp.headers["location"].startswith("/contagem?")

        all_groups = inv.list_product_groups()
        assert {g.nome for g in all_groups} == {"Calça Legging Preto G", "Calça Legging Fúcsia M"}
        preto_g_gid = next(g.id for g in all_groups if g.nome == "Calça Legging Preto G")

        dissolve_resp = client.post(f"/grupos/{preto_g_gid}/excluir", follow_redirects=False)
        assert dissolve_resp.status_code == 303

    with TestClient(
        create_app(db, primary_backup_dir=tmp_path / "backups", run_startup_tasks=True),
        base_url="http://127.0.0.1:8765",
    ) as client2:
        groups_after_restart = inv.list_product_groups()
        assert [g.nome for g in groups_after_restart] == ["Calça Legging Fúcsia M"]

        assert 'id="contagem-sugestoes-grupos"' not in client2.get("/contagem").text
        assert 'id="estoque-sugestoes-grupos"' not in client2.get("/estoque").text
        assert "Calça Legging Preto G" in client2.get("/grupos").text
