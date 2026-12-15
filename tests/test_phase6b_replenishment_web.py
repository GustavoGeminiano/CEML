"""Comprehensive tests for Phase 6B: /reposicao UI, HTMX partial, alerts, purchases, config, XLSX export, and /remessas prefill."""

from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.imports import ImportService
from ml_inventory.application.replenishment import (
    ReplenishmentService,
    split_replenishment_lists,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    NivelSeguranca,
    StatusCompraFornecedor,
    TipoIdentificadorExterno,
    TipoMovimentacao,
)
from ml_inventory.domain.models import (
    FullPositionEntry,
    OrderItemInput,
    ParsedEstoqueFullReport,
)
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def _seed_replenishment_store(
    tmp_path: Path,
    *,
    name: str = "phase6b.db",
    with_opening: bool = True,
    full_days_ago: int | None = 0,
    create_open_shipment: bool = False,
) -> tuple[Path, Path, InventoryService, TestClient, dict[str, int]]:
    db_path = tmp_path / name
    backup_dir = tmp_path / f"{name}_backups"
    migrate_database(db_path, backup_dir=backup_dir)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    p_fast = inv.register_product(
        codigo_interno="CALCA-PRETA-M",
        nome="Calça Legging Preta M",
        modelo="Legging",
        cor="PRETA",
        tamanho="M",
    )
    p_limited = inv.register_product(
        codigo_interno="CALCA-VINHO-G",
        nome="Calça Flare Vinho G",
        modelo="Flare",
        cor="VINHO",
        tamanho="G",
    )
    p_covered = inv.register_product(
        codigo_interno="CALCA-AZUL-P",
        nome="Calça Jogger Azul P",
        modelo="Jogger",
        cor="AZUL",
        tamanho="P",
    )

    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=p_fast.id,
        valor="MLC-PRETA-M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=p_limited.id,
        valor="MLC-VINHO-G",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=p_covered.id,
        valor="MLC-AZUL-P",
    )

    now = datetime.now(SAO_PAULO_TZ).replace(hour=10, minute=0, second=0, microsecond=0)
    open_dt = now - timedelta(days=20)
    if with_opening:
        inv.record_opening(
            abertura_em=open_dt.isoformat(),
            physical_counts=[(p_fast.id, 28), (p_limited.id, 4), (p_covered.id, 50)],
        )

        # Seed steady historical demand + Full availability over the last 14 days
        for day_offset in range(14, 0, -1):
            day_dt = (now - timedelta(days=day_offset)).replace(hour=10, minute=0)
            sale_dt = day_dt.replace(hour=14)
            imp.confirm_parsed_report(
                ParsedEstoqueFullReport(
                    nome_arquivo=f"full_hist_{day_offset}.xlsx",
                    arquivo_hash=f"hash_full_hist_{day_offset}_{name}",
                    referencia_em=day_dt.isoformat(),
                    total_linhas_lidas=3,
                    entries=(
                        FullPositionEntry(codigo_ml="MLC-PRETA-M", aptas_venda=10),
                        FullPositionEntry(codigo_ml="MLC-VINHO-G", aptas_venda=5),
                        FullPositionEntry(codigo_ml="MLC-AZUL-P", aptas_venda=50),
                    ),
                ),
                abrangencia=AbrangenciaLoteFull.COMPLETO,
            )
            # p_fast sells 2/day in Full and 1/day in Casa
            inv.sync_order_item(
                OrderItemInput(
                    numero_venda=f"V-FAST-F-{day_offset}",
                    chave_item_externa=f"K-FAST-F-{day_offset}",
                    data_venda=sale_dt.isoformat(),
                    canal=CanalLogistico.FULL,
                    quantidade_pedida=2,
                    estado_alvo=EstadoEstoqueItem.ENTREGUE,
                    produto_id=p_fast.id,
                    data_evento_efetivo=sale_dt.isoformat(),
                )
            )
            inv.sync_order_item(
                OrderItemInput(
                    numero_venda=f"V-FAST-C-{day_offset}",
                    chave_item_externa=f"K-FAST-C-{day_offset}",
                    data_venda=sale_dt.isoformat(),
                    canal=CanalLogistico.CASA,
                    quantidade_pedida=1,
                    estado_alvo=EstadoEstoqueItem.ENTREGUE,
                    produto_id=p_fast.id,
                    despachado_em=sale_dt.isoformat(),
                    data_evento_efetivo=sale_dt.isoformat(),
                )
            )
            # p_limited sells 2/day in Full (every 2 days) -> needs Full replenishment
            if day_offset % 2 == 0:
                inv.sync_order_item(
                    OrderItemInput(
                        numero_venda=f"V-LIM-F-{day_offset}",
                        chave_item_externa=f"K-LIM-F-{day_offset}",
                        data_venda=sale_dt.isoformat(),
                        canal=CanalLogistico.FULL,
                        quantidade_pedida=2,
                        estado_alvo=EstadoEstoqueItem.ENTREGUE,
                        produto_id=p_limited.id,
                        data_evento_efetivo=sale_dt.isoformat(),
                    )
                )

    if full_days_ago is not None:
        full_ref = now - timedelta(days=full_days_ago)
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo="full_seed.xlsx",
                arquivo_hash=f"hash_full_{full_days_ago}_{name}",
                referencia_em=full_ref.isoformat(),
                total_linhas_lidas=3,
                entries=(
                    # Low Full stock -> triggers "Risco de faltar antes da chegada" + send to Full
                    FullPositionEntry(
                        codigo_ml="MLC-PRETA-M",
                        aptas_venda=2,
                        entrada_pendente=0,
                    ),
                    # Zero Full stock + limited Casa stock -> triggers falta_para_completar_full
                    FullPositionEntry(
                        codigo_ml="MLC-VINHO-G",
                        aptas_venda=0,
                        entrada_pendente=1 if create_open_shipment else 0,
                    ),
                    # Plenty of stock -> covered
                    FullPositionEntry(
                        codigo_ml="MLC-AZUL-P",
                        aptas_venda=40,
                        entrada_pendente=0,
                    ),
                ),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    return db_path, backup_dir, inv, client, {
        "fast": p_fast.id,
        "limited": p_limited.id,
        "covered": p_covered.id,
    }


def test_menu_reposicao_closed_config_details_and_no_http_urls(tmp_path: Path) -> None:
    _, _, _, client, _ = _seed_replenishment_store(tmp_path)

    for route in ("/estoque", "/reposicao", "/reposicao/painel", "/remessas"):
        resp = client.get(route)
        assert resp.status_code == 200
        assert "http://" not in resp.text and "https://" not in resp.text

    page = client.get("/reposicao")
    assert 'href="/reposicao"' in page.text
    assert "Planejar Reposição" in page.text
    assert 'action="/reposicao/config"' in page.text
    assert "<details class=\"card details-card\">" in page.text
    assert "<details class=\"card details-card\" open" not in page.text
    for field_name in (
        "lead_time_full_dias",
        "ciclo_reposicao_full_dias",
        "lead_time_fornecedor_dias",
        "ciclo_compra_dias",
        "reserva_minima_casa",
        "horizonte_padrao_semanas",
        "nivel_seguranca_padrao",
    ):
        assert f'name="{field_name}"' in page.text


def test_reposicao_filters_htmx_partial_get_fallback_and_responsive_tables(tmp_path: Path) -> None:
    db_path, _, _, client, _ = _seed_replenishment_store(tmp_path)

    # Full page GET with default and explicit filters (standard GET fallback)
    page_default = client.get("/reposicao")
    assert page_default.status_code == 200
    assert 'hx-get="/reposicao/painel"' in page_default.text
    assert 'class="responsive-table"' in page_default.text
    assert 'data-label="Casa"' in page_default.text
    assert 'data-label="Sugestão de Casa"' in page_default.text
    assert 'data-label="Full"' in page_default.text
    assert 'data-label="Sugestão do Full"' in page_default.text
    assert "Por quê?" not in page_default.text
    assert "<h2>Enviar ao Full</h2>" not in page_default.text
    assert "<h2>Comprar para Casa</h2>" not in page_default.text
    assert "<h2>Plano de reposição</h2>" in page_default.text
    assert "Risco de faltar antes da chegada" in page_default.text
    assert "Calça Legging Preta M" in page_default.text
    assert "Calça Flare Vinho G" in page_default.text

    page_4_cons = client.get("/reposicao?semanas=4&nivel=CONSERVADOR")
    assert page_4_cons.status_code == 200
    assert "4 semana(s) (28 dias)" in page_4_cons.text
    assert "Mais seguro" in page_4_cons.text

    # HTMX partial returns fragment only (no base.html shell) and renders each SKU only once in unified table
    partial_1 = client.get("/reposicao/painel?semanas=1&nivel=NORMAL")
    assert partial_1.status_code == 200
    assert "<!DOCTYPE html>" not in partial_1.text
    assert "1 semana(s) (7 dias)" in partial_1.text
    assert partial_1.text.count("Calça Legging Preta M") == 1

    partial_4 = client.get("/reposicao/painel?semanas=4&nivel=CONSERVADOR")
    assert partial_4.status_code == 200
    assert "<!DOCTYPE html>" not in partial_4.text
    assert "4 semana(s) (28 dias)" in partial_4.text
    assert "Mais seguro" in partial_4.text

    # Compare calculated targets via ReplenishmentService
    rep = ReplenishmentService(db_path)
    plan_1 = rep.generate_plan(horizonte_semanas=1, nivel_seguranca=NivelSeguranca.NORMAL)
    plan_4 = rep.generate_plan(horizonte_semanas=4, nivel_seguranca=NivelSeguranca.CONSERVADOR)
    by_id_1 = {item.produto_id: item for item in plan_1.itens}
    by_id_4 = {item.produto_id: item for item in plan_4.itens}
    fast_id = next(item.produto_id for item in plan_1.itens if item.codigo_interno == "CALCA-PRETA-M")
    assert by_id_4[fast_id].sugestao_compra > by_id_1[fast_id].sugestao_compra

    # Invalid query params handled cleanly without 500
    bad_partial = client.get("/reposicao/painel?semanas=9&nivel=NORMAL")
    assert bad_partial.status_code == 400
    assert "1, 2, 3 ou 4 semanas" in bad_partial.text

    bad_page = client.get("/reposicao?semanas=2&nivel=ERRADO")
    assert bad_page.status_code == 400
    assert "Normal ou Mais seguro" in bad_page.text


def test_reposicao_conditional_alerts(tmp_path: Path) -> None:
    # 1. Missing abertura, missing Full position, and open VINCULO_PRODUTO pendência
    db_path, _, inv, client, ids = _seed_replenishment_store(
        tmp_path,
        name="alerts.db",
        with_opening=False,
        full_days_ago=None,
    )
    # Create an open VINCULO_PRODUTO pendência via unmapped Full position report (works even before opening)
    imp = ImportService(db_path)
    now = datetime.now(SAO_PAULO_TZ).replace(hour=10, minute=0, second=0, microsecond=0)

    # First check missing abertura + missing Full position before any Full import
    resp_no_full = client.get("/reposicao")
    assert resp_no_full.status_code == 200
    assert "Base sem data de abertura" in resp_no_full.text
    assert "Posição do Full ausente" in resp_no_full.text

    # Add an unmapped codigo_ml via Full partial report -> opens VINCULO_PRODUTO pendência
    imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_unmapped.xlsx",
            arquivo_hash="hash_full_unmapped",
            referencia_em=(now - timedelta(days=5)).isoformat(),
            total_linhas_lidas=1,
            entries=(FullPositionEntry(codigo_ml="MLC-DESCONHECIDO", aptas_venda=3),),
        ),
        abrangencia=AbrangenciaLoteFull.PARCIAL,
    )
    resp = client.get("/reposicao")
    assert resp.status_code == 200
    assert "Base sem data de abertura" in resp.text
    assert "Pendências de vínculo em aberto" in resp.text
    assert "Posição do Full desatualizada" in resp.text

    # 2. Now add opening, resolve/test stale Full position + shipment diverging from Full entrada_pendente
    inv.record_opening(
        abertura_em=(now - timedelta(days=10)).isoformat(),
        physical_counts=[(ids["fast"], 20), (ids["limited"], 10), (ids["covered"], 20)],
    )
    imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_stale.xlsx",
            arquivo_hash="hash_full_stale",
            referencia_em=(now - timedelta(days=5)).isoformat(),
            total_linhas_lidas=1,
            entries=(
                FullPositionEntry(
                    codigo_ml="MLC-PRETA-M",
                    aptas_venda=2,
                    entrada_pendente=0,
                ),
            ),
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )
    from ml_inventory.domain.models import ShipmentItemInput

    inv.create_shipment(
        codigo="REM-DIV-1",
        itens=[ShipmentItemInput(produto_id=ids["fast"], quantidade_enviada=3, codigo_ml="MLC-PRETA-M")],
        enviada_em=(now - timedelta(days=1)).isoformat(),
    )

    resp2 = client.get("/reposicao/painel")
    assert resp2.status_code == 200
    assert "Base sem data de abertura" not in resp2.text
    assert "Posição do Full ausente" not in resp2.text
    assert "Posição do Full desatualizada" in resp2.text
    assert "Divergência de trânsito para o Full" in resp2.text


def test_remessas_shortcut_prefills_only_positive_enviar_hoje_until_post(tmp_path: Path) -> None:
    db_path, _, inv, client, ids = _seed_replenishment_store(tmp_path, name="shortcut.db")
    rep = ReplenishmentService(db_path)
    plan = rep.generate_plan(horizonte_semanas=2, nivel_seguranca=NivelSeguranca.NORMAL)
    enviar_full, _ = split_replenishment_lists(plan)
    expected_positive = {item.produto_id: item.enviar_hoje for item in enviar_full if item.enviar_hoje > 0}
    assert ids["fast"] in expected_positive
    assert ids["limited"] in expected_positive
    assert ids["covered"] not in expected_positive

    reposicao_resp = client.get("/reposicao")
    assert reposicao_resp.status_code == 200
    assert "/remessas?origem=reposicao&semanas=2&nivel=NORMAL#nova-remessa" in reposicao_resp.text

    before_fast = inv.get_stock_balance(ids["fast"])
    before_limited = inv.get_stock_balance(ids["limited"])
    before_shipments = inv.list_shipments()

    # GET /remessas with origem=reposicao must prefill without mutating DB
    prefill_resp = client.get("/remessas?origem=reposicao&semanas=2&nivel=NORMAL")
    assert prefill_resp.status_code == 200
    assert "Pré-preenchido com" in prefill_resp.text
    assert prefill_resp.text.count('class="grid-3 remessa-item-row"') == len(expected_positive)
    assert f'<option value="{ids["fast"]}" selected>' in prefill_resp.text
    assert f'<option value="{ids["limited"]}" selected>' in prefill_resp.text
    assert f'<option value="{ids["covered"]}" selected>' not in prefill_resp.text
    assert f'value="{expected_positive[ids["fast"]]}"' in prefill_resp.text
    assert f'value="{expected_positive[ids["limited"]]}"' in prefill_resp.text
    assert 'value="MLC-PRETA-M"' in prefill_resp.text

    # No shipment created yet on GET
    assert len(inv.list_shipments()) == len(before_shipments)
    assert inv.get_stock_balance(ids["fast"]).fisico == before_fast.fisico
    assert inv.get_stock_balance(ids["limited"]).fisico == before_limited.fisico

    # Commit via existing POST /remessas
    now_str = datetime.now(SAO_PAULO_TZ).strftime("%Y-%m-%dT%H:%M")
    post_resp = client.post(
        "/remessas",
        data={
            "codigo": "REM-PLANO-01",
            "enviada_em": now_str,
            "observacoes": "Reposição planejada",
            "produto_id": [str(ids["fast"]), str(ids["limited"])],
            "quantidade_enviada": [
                str(expected_positive[ids["fast"]]),
                str(expected_positive[ids["limited"]]),
            ],
            "codigo_ml": ["MLC-PRETA-M", "MLC-VINHO-G"],
        },
        follow_redirects=True,
    )
    assert post_resp.status_code == 200
    assert "Remessa REM-PLANO-01 registrada" in post_resp.text
    assert inv.get_stock_balance(ids["fast"]).fisico == before_fast.fisico - expected_positive[ids["fast"]]
    assert inv.get_stock_balance(ids["fast"]).em_transito_full == expected_positive[ids["fast"]]
    assert inv.get_stock_balance(ids["limited"]).fisico == before_limited.fisico - expected_positive[ids["limited"]]


def test_reposicao_xlsx_export_matches_lists(tmp_path: Path) -> None:
    db_path, _, inv, client, ids = _seed_replenishment_store(tmp_path, name="export.db")
    inv.create_supplier_purchase(
        produto_id=ids["fast"],
        quantidade=4,
        pedido_em=datetime.now(SAO_PAULO_TZ),
    )
    rep = ReplenishmentService(db_path)
    plan = rep.generate_plan(horizonte_semanas=3, nivel_seguranca=NivelSeguranca.CONSERVADOR)
    enviar_full, comprar_casa = split_replenishment_lists(plan)
    assert enviar_full and comprar_casa

    resp = client.get("/reposicao/exportar.xlsx?semanas=3&nivel=CONSERVADOR")
    assert resp.status_code == 200
    assert (
        resp.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "plano_reposicao_3sem_" in resp.headers["content-disposition"]

    wb = openpyxl.load_workbook(BytesIO(resp.content))
    assert wb.sheetnames == ["Enviar ao Full", "Comprar para Casa"]

    ws_full = wb["Enviar ao Full"]
    full_rows = list(ws_full.iter_rows(min_row=5, values_only=True))
    assert [r[0] for r in full_rows] == [item.codigo_interno for item in enviar_full]
    for row, item in zip(full_rows, enviar_full, strict=True):
        assert row[5] == item.full_aptas + item.transito_full_reconciliado
        assert row[8] == item.necessidade_full
        assert row[9] == item.enviar_hoje
        assert row[11] == item.falta_para_completar_full
        expected_risk = "Risco de faltar antes da chegada" if item.risco_ruptura_antes_chegada else "Não"
        assert row[12] == expected_risk
        assert row[14] == item.frase_envio

    ws_buy = wb["Comprar para Casa"]
    buy_rows = list(ws_buy.iter_rows(min_row=5, values_only=True))
    assert [r[0] for r in buy_rows] == [item.codigo_interno for item in comprar_casa]
    for row, item in zip(buy_rows, comprar_casa, strict=True):
        assert row[5] == item.estoque_echelon - item.compras_em_caminho
        assert row[9] == item.compras_em_caminho
        assert row[11] == item.sugestao_compra
        assert row[12] == item.frase_compra

    bad_export = client.get("/reposicao/exportar.xlsx?semanas=9")
    assert bad_export.status_code == 400


def test_supplier_purchases_flow_preserves_filters_and_updates_plan(tmp_path: Path) -> None:
    db_path, _, inv, client, ids = _seed_replenishment_store(tmp_path, name="purchases.db")
    rep = ReplenishmentService(db_path)

    def _sugestao_fast() -> int:
        plan = rep.generate_plan(horizonte_semanas=3, nivel_seguranca=NivelSeguranca.CONSERVADOR)
        return next(i.sugestao_compra for i in plan.itens if i.produto_id == ids["fast"])

    sug_inicial = _sugestao_fast()
    assert sug_inicial >= 7

    bad_filters = client.post(
        "/reposicao/compras",
        data={"produto_id": str(ids["fast"]), "quantidade": "4", "semanas": "9"},
    )
    assert bad_filters.status_code == 400
    assert inv.list_supplier_purchases() == []

    # 1. Create purchase EM_CAMINHO with filters semanas=3&nivel=CONSERVADOR
    eta_str = (datetime.now(SAO_PAULO_TZ).date() + timedelta(days=5)).isoformat()
    create_resp = client.post(
        "/reposicao/compras",
        data={
            "produto_id": str(ids["fast"]),
            "quantidade": "4",
            "previsao_chegada_em": eta_str,
            "observacoes": "Pedido fornecedor ABC",
            "semanas": "3",
            "nivel": "CONSERVADOR",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    parsed_loc = urlparse(create_resp.headers["location"])
    qs = parse_qs(parsed_loc.query)
    assert parsed_loc.path == "/reposicao"
    assert qs["semanas"] == ["3"]
    assert qs["nivel"] == ["CONSERVADOR"]

    page_after_create = client.get(create_resp.headers["location"])
    assert page_after_create.status_code == 200
    assert "Pedido fornecedor ABC" in page_after_create.text
    assert "3 semana(s) (21 dias)" in page_after_create.text
    assert "Mais seguro" in page_after_create.text
    assert _sugestao_fast() == sug_inicial - 4

    compras = inv.list_supplier_purchases(status=StatusCompraFornecedor.EM_CAMINHO)
    assert len(compras) == 1
    compra_id = compras[0].id
    fisico_antes = inv.get_stock_balance(ids["fast"]).fisico
    for suffix in ("chegou", "cancelar"):
        invalid_action = client.post(
            f"/reposicao/compras/{compra_id}/{suffix}", data={"nivel": "ERRADO"}
        )
        assert invalid_action.status_code == 400
        assert inv.get_supplier_purchase(compra_id).status == StatusCompraFornecedor.EM_CAMINHO
        assert inv.get_stock_balance(ids["fast"]).fisico == fisico_antes

    # 2. Confirm arrival -> posts ENTRADA_COMPRA, keeps filters, updates stock
    chegou_resp = client.post(
        f"/reposicao/compras/{compra_id}/chegou",
        data={"semanas": "3", "nivel": "CONSERVADOR"},
        follow_redirects=False,
    )
    assert chegou_resp.status_code == 303
    qs2 = parse_qs(urlparse(chegou_resp.headers["location"]).query)
    assert qs2["semanas"] == ["3"]
    assert qs2["nivel"] == ["CONSERVADOR"]

    assert inv.get_supplier_purchase(compra_id).status == StatusCompraFornecedor.RECEBIDA
    assert inv.get_stock_balance(ids["fast"]).fisico == fisico_antes + 4
    movs = inv.list_movements(produto_id=ids["fast"])
    assert any(
        m.tipo == TipoMovimentacao.ENTRADA_COMPRA and m.referencia_id == compra_id
        for m in movs
    )
    # Echelon remains unchanged (4 moved from compras_em_caminho to casa_disponivel)
    assert _sugestao_fast() == sug_inicial - 4

    # 3. Second purchase -> cancel it -> keeps filters and restores suggestion
    client.post(
        "/reposicao/compras",
        data={
            "produto_id": str(ids["fast"]),
            "quantidade": "3",
            "semanas": "3",
            "nivel": "CONSERVADOR",
        },
        follow_redirects=False,
    )
    assert _sugestao_fast() == sug_inicial - 7
    compra2_id = inv.list_supplier_purchases(status=StatusCompraFornecedor.EM_CAMINHO)[0].id

    cancel_resp = client.post(
        f"/reposicao/compras/{compra2_id}/cancelar",
        data={"motivo": "Sem estoque no fornecedor", "semanas": "3", "nivel": "CONSERVADOR"},
        follow_redirects=False,
    )
    assert cancel_resp.status_code == 303
    qs3 = parse_qs(urlparse(cancel_resp.headers["location"]).query)
    assert qs3["semanas"] == ["3"]
    assert qs3["nivel"] == ["CONSERVADOR"]
    assert inv.get_supplier_purchase(compra2_id).status == StatusCompraFornecedor.CANCELADA
    assert _sugestao_fast() == sug_inicial - 4

    # 4. Error handling on invalid inputs / nonexistent purchase
    bad_qty = client.post(
        "/reposicao/compras",
        data={"produto_id": str(ids["fast"]), "quantidade": "0"},
    )
    assert bad_qty.status_code == 400
    assert "maior que zero" in bad_qty.text

    not_found = client.post("/reposicao/compras/999999/chegou")
    assert not_found.status_code == 404


def test_reposicao_config_update_persists_and_validates(tmp_path: Path) -> None:
    _, _, inv, client, ids = _seed_replenishment_store(tmp_path, name="config.db")

    resp = client.post(
        "/reposicao/config",
        data={
            "lead_time_full_dias": "14",
            "ciclo_reposicao_full_dias": "10",
            "lead_time_fornecedor_dias": "6",
            "ciclo_compra_dias": "8",
            "reserva_minima_casa": "2",
            "horizonte_padrao_semanas": "3",
            "nivel_seguranca_padrao": "CONSERVADOR",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Parâmetros e prazos da reposição atualizados com sucesso." in resp.text
    assert "3 semana(s) (21 dias)" in resp.text
    assert "Mais seguro" in resp.text

    cfg = inv.get_replenishment_config()
    assert cfg.lead_time_full_dias == 14
    assert cfg.ciclo_reposicao_full_dias == 10
    assert cfg.lead_time_fornecedor_dias == 6
    assert cfg.ciclo_compra_dias == 8
    assert cfg.reserva_minima_casa == 2
    assert cfg.horizonte_padrao_semanas == 3
    assert cfg.nivel_seguranca_padrao == NivelSeguranca.CONSERVADOR

    filtered = client.get("/reposicao?semanas=1&nivel=NORMAL")
    assert re.search(r'name="semanas" value="1" checked', filtered.text)
    assert re.search(r'name="nivel" value="NORMAL" checked', filtered.text)
    assert re.search(r'<option value="3" selected>3 semanas</option>', filtered.text)
    assert re.search(r'<option value="CONSERVADOR" selected>Mais seguro</option>', filtered.text)

    # Reserve of 2 in Casa caps enviar_hoje for limited SKU (which has 4 in Casa -> max 2 to send)
    plan = ReplenishmentService(inv.db_path).generate_plan()
    limited_item = next(i for i in plan.itens if i.produto_id == ids["limited"])
    assert limited_item.enviar_hoje <= 2

    # Invalid config values return 400 without corrupting saved settings
    bad_cfg = client.post(
        "/reposicao/config",
        data={
            "lead_time_full_dias": "14",
            "ciclo_reposicao_full_dias": "10",
            "lead_time_fornecedor_dias": "6",
            "ciclo_compra_dias": "8",
            "reserva_minima_casa": "-1",
            "horizonte_padrao_semanas": "3",
            "nivel_seguranca_padrao": "NORMAL",
        },
    )
    assert bad_cfg.status_code == 400
    assert inv.get_replenishment_config().reserva_minima_casa == 2


def test_reposicao_hides_red_risk_when_covered_by_full_transit(tmp_path: Path) -> None:
    db_path = tmp_path / "transit_covered.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    marsala = inv.register_product(
        codigo_interno="CALCA-MARSALA-M",
        nome="Calça Legging Marsala M",
        modelo="Legging",
        cor="MARSALA",
        tamanho="M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=marsala.id,
        valor="MLC-MARSALA-M",
    )

    now = datetime.now(SAO_PAULO_TZ).replace(hour=10, minute=0, second=0, microsecond=0)
    open_dt = now - timedelta(days=20)
    inv.record_opening(abertura_em=open_dt.isoformat(), physical_counts=[(marsala.id, 3)])

    for day_offset in range(14, 0, -1):
        sale_dt = now - timedelta(days=day_offset)
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo=f"full_hist_{day_offset}.xlsx",
                arquivo_hash=f"hash_m_hist_{day_offset}",
                referencia_em=sale_dt.replace(hour=9).isoformat(),
                total_linhas_lidas=1,
                entries=(FullPositionEntry(codigo_ml="MLC-MARSALA-M", aptas_venda=4),),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )
    sale_dt = now - timedelta(days=10)
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="V-MARSALA-10",
            chave_item_externa="K-MARSALA-10",
            data_venda=sale_dt.replace(hour=14).isoformat(),
            canal=CanalLogistico.FULL,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=marsala.id,
            data_evento_efetivo=sale_dt.replace(hour=14).isoformat(),
        )
    )

    imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_transit.xlsx",
            arquivo_hash="hash_m_transit",
            referencia_em=now.isoformat(),
            total_linhas_lidas=1,
            entries=(FullPositionEntry(codigo_ml="MLC-MARSALA-M", aptas_venda=0, entrada_pendente=8),),
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )

    plan = ReplenishmentService(db_path).generate_plan()
    item = next(it for it in plan.itens if it.produto_id == marsala.id)
    assert item.risco_ruptura_antes_chegada is True
    assert item.necessidade_full == 0
    assert item.sugestao_compra == 0

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    resp = client.get("/reposicao/painel")
    assert resp.status_code == 200
    assert "Nenhuma reposição ou compra necessária neste horizonte." in resp.text
    assert "Ver peças sem reposição sugerida (1)" in resp.text
    assert "Calça Legging Marsala M" in resp.text
    assert "Aguardando entrada no Full" in resp.text
    assert "Risco de faltar antes da chegada" not in resp.text
    assert "row-alert" not in resp.text
