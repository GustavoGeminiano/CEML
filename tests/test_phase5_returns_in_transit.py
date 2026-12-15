"""Phase 5A tests: returns in transit tracking and 'Já chegou' arrival confirmation."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.backups import BackupService
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    CanalLogistico,
    EstadoEstoqueItem,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoRetorno,
)
from ml_inventory.domain.errors import StateTransitionError, ValidationError
from ml_inventory.domain.models import KitComponentSpec, OrderItemInput


def _build_vendas_xlsx(path: Path, rows: list[dict[str, object]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["Relatório de vendas"])
    ws.append(["Status das suas vendas em 9 de dezembro de 2026, às 14:00 hs."])
    ws.append(
        [
            "Vendas",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "Anúncios",
            None,
            None,
            None,
            "Compradores",
            None,
            "Envios",
            None,
            None,
        ]
    )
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
                r.get("titulo_anuncio", "Calça Legging"),
                r.get("variacao", ""),
                "COMPRADOR_SINTETICO",
                "000.000.000-00",
                r.get("forma_entrega", "Mercado Envios"),
                r.get("data_a_caminho", ""),
                r.get("data_entrega", ""),
            ]
        )
    wb.save(path)
    return path


def _setup_catalog(db_path: Path) -> tuple[InventoryService, dict[str, int]]:
    migrate_database(db_path)
    inv = InventoryService(db_path)
    preto_m = inv.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Legging Preto M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    kit_2 = inv.register_kit(
        codigo_interno="KIT-2-PRETO-M",
        nome="Kit 2 Calças Preto M",
        components=[
            KitComponentSpec(
                componente_produto_id=preto_m.id,
                quantidade=2,
                controla_estoque=True,
            )
        ],
    )
    kit_faixa = inv.register_kit(
        codigo_interno="KIT-PRETO-FAIXA",
        nome="Kit Calça Preto M + Faixa Fitness",
        components=[
            KitComponentSpec(
                componente_produto_id=preto_m.id,
                quantidade=1,
                controla_estoque=True,
            ),
            KitComponentSpec(
                componente_produto_id=None,
                quantidade=1,
                controla_estoque=False,
                nome_acessorio="Faixa Fitness",
            ),
        ],
    )
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        anuncio_id="MLB-PRETO-A",
        variacao="Preto | M",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        anuncio_id="MLB-PRETO-B",
        variacao="Preta M",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=kit_2.id,
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        valor="SKU-KIT2-PM",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=kit_faixa.id,
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        valor="SKU-KITFAIXA-PM",
        confirmado=True,
    )
    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(preto_m.id, 10)],
    )
    return inv, {"preto_m": preto_m.id, "kit_2": kit_2.id, "kit_faixa": kit_faixa.id}


def test_returns_in_transit_calculation_single_multiple_ads_kits_and_full_exclusion(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "returns_calc.db"
    inv, ids = _setup_catalog(db_path)
    preto_m_id = ids["preto_m"]

    # 1. Single CASA item (MLB-PRETO-A) dispatched then return opened -> 1 in transit
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-A1",
            chave_item_externa="ORD-A1::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m_id,
            anuncio_id_bruto="MLB-PRETO-A",
            variacao_bruta="Preto | M",
            data_evento_efetivo="2026-12-09T09:30:00-03:00",
            despachado_em="2026-12-09T09:30:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-A1",
            chave_item_externa="ORD-A1::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:00:00-03:00",
        )
    )
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 1

    # 2. Second listing (MLB-PRETO-B) for the same physical product -> +1 = 2 in transit
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-B1",
            chave_item_externa="ORD-B1::1",
            data_venda="2026-12-09T09:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m_id,
            anuncio_id_bruto="MLB-PRETO-B",
            variacao_bruta="Preta M",
            data_evento_efetivo="2026-12-09T09:35:00-03:00",
            despachado_em="2026-12-09T09:35:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-B1",
            chave_item_externa="ORD-B1::1",
            data_venda="2026-12-09T09:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:05:00-03:00",
        )
    )
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 2

    # 3. Kit of 2 pants -> +2 = 4 in transit
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT2",
            chave_item_externa="ORD-KIT2::1",
            data_venda="2026-12-09T09:10:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=ids["kit_2"],
            pertence_a_kit=True,
            data_evento_efetivo="2026-12-09T09:40:00-03:00",
            despachado_em="2026-12-09T09:40:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT2",
            chave_item_externa="ORD-KIT2::1",
            data_venda="2026-12-09T09:10:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=ids["kit_2"],
            pertence_a_kit=True,
            data_evento_efetivo="2026-12-09T10:10:00-03:00",
        )
    )
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 4

    # 4. Kit of 1 pant + 1 accessory band -> +1 = 5 in transit
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KITF",
            chave_item_externa="ORD-KITF::1",
            data_venda="2026-12-09T09:15:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=ids["kit_faixa"],
            pertence_a_kit=True,
            data_evento_efetivo="2026-12-09T09:45:00-03:00",
            despachado_em="2026-12-09T09:45:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KITF",
            chave_item_externa="ORD-KITF::1",
            data_venda="2026-12-09T09:15:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=ids["kit_faixa"],
            pertence_a_kit=True,
            data_evento_efetivo="2026-12-09T10:15:00-03:00",
        )
    )
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 5

    # 5. FULL order in DEVOLUCAO_ABERTA must NOT count toward Casa devolucoes_em_transito
    full_item = inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-FULL-RET",
            chave_item_externa="ORD-FULL-RET::1",
            data_venda="2026-12-09T09:20:00-03:00",
            canal=CanalLogistico.FULL,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:20:00-03:00",
        )
    )
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 5
    with pytest.raises(StateTransitionError, match="canal CASA"):
        inv.record_return_receipt(
            item_pedido_id=full_item.id,
            produto_id=preto_m_id,
            tipo_retorno=TipoRetorno.VENDA_OK,
            quantidade=1,
            ocorrido_em="2026-12-09T11:00:00-03:00",
        )


def test_chegou_certo_vs_chegou_com_avaria_stock_effects(tmp_path: Path) -> None:
    db_path = tmp_path / "ok_vs_damaged.db"
    inv, ids = _setup_catalog(db_path)
    preto_m_id = ids["preto_m"]

    # Dispatch 2 separate orders (1 unit each) -> fisico=8, disponivel=8
    item_ok = inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-OK",
            chave_item_externa="ORD-OK::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T09:20:00-03:00",
            despachado_em="2026-12-09T09:20:00-03:00",
        )
    )
    item_av = inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-AV",
            chave_item_externa="ORD-AV::1",
            data_venda="2026-12-09T09:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T09:25:00-03:00",
            despachado_em="2026-12-09T09:25:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-OK",
            chave_item_externa="ORD-OK::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:00:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-AV",
            chave_item_externa="ORD-AV::1",
            data_venda="2026-12-09T09:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:05:00-03:00",
        )
    )
    bal0 = inv.get_stock_balance(preto_m_id)
    assert (bal0.fisico, bal0.indisponivel, bal0.disponivel, bal0.devolucoes_em_transito) == (8, 0, 8, 2)

    # Confirm 1 unit as Chegou certo (VENDA_OK) -> disponivel increases by 1
    res_ok = inv.record_return_receipt(
        item_pedido_id=item_ok.id,
        produto_id=preto_m_id,
        tipo_retorno=TipoRetorno.VENDA_OK,
        quantidade=1,
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    assert res_ok.estado_estoque == EstadoEstoqueItem.DEVOLVIDO_FINAL
    assert res_ok.tipo_retorno == TipoRetorno.VENDA_OK
    bal1 = inv.get_stock_balance(preto_m_id)
    assert (bal1.fisico, bal1.indisponivel, bal1.disponivel, bal1.devolucoes_em_transito) == (9, 0, 9, 1)

    # Confirm 1 unit as Chegou com avaria (AVARIADA) -> fisico +1, indisponivel +1, disponivel UNCHANGED
    res_av = inv.record_return_receipt(
        item_pedido_id=item_av.id,
        produto_id=preto_m_id,
        tipo_retorno=TipoRetorno.AVARIADA,
        quantidade=1,
        ocorrido_em="2026-12-09T11:10:00-03:00",
    )
    assert res_av.estado_estoque == EstadoEstoqueItem.DEVOLVIDO_FINAL
    assert res_av.tipo_retorno == TipoRetorno.AVARIADA
    bal2 = inv.get_stock_balance(preto_m_id)
    assert (bal2.fisico, bal2.indisponivel, bal2.disponivel, bal2.devolucoes_em_transito) == (10, 1, 9, 0)


def test_partial_mixed_return_reimport_idempotency_and_receipt_reversal(tmp_path: Path) -> None:
    db_path = tmp_path / "partial_mixed.db"
    inv, ids = _setup_catalog(db_path)
    imp = ImportService(db_path)
    preto_m_id = ids["preto_m"]

    # Import dispatch of a 2-pant kit order, then return opened via Vendas BR
    xlsx_disp = _build_vendas_xlsx(
        tmp_path / "vendas_disp.xlsx",
        [
            {
                "numero_venda": "ORD-MIX-2",
                "data_venda": "9 de dezembro de 2026 09:00 hs.",
                "estado": "Enviado",
                "descricao_status": "Em trânsito",
                "pertence_kit": "Sim",
                "unidades": 1,
                "sku": "SKU-KIT2-PM",
                "anuncio_id": "MLB-KIT2-PM",
                "data_a_caminho": "9 de dezembro de 2026 09:30 hs.",
            }
        ],
    )
    p1 = imp.preview_xlsx_import(xlsx_disp)
    imp.confirm_xlsx_import(xlsx_disp)
    assert inv.get_stock_balance(preto_m_id).disponivel == 8

    xlsx_ret = _build_vendas_xlsx(
        tmp_path / "vendas_ret.xlsx",
        [
            {
                "numero_venda": "ORD-MIX-2",
                "data_venda": "9 de dezembro de 2026 09:00 hs.",
                "estado": "Devolução em andamento",
                "descricao_status": "Comprador devolvendo pacote",
                "pertence_kit": "Sim",
                "unidades": 1,
                "sku": "SKU-KIT2-PM",
                "anuncio_id": "MLB-KIT2-PM",
                "data_a_caminho": "9 de dezembro de 2026 09:30 hs.",
            }
        ],
    )
    p2 = imp.preview_xlsx_import(xlsx_ret)
    assert p2.atualizados == 1
    imp.confirm_xlsx_import(xlsx_ret)
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 2

    open_orders = inv.list_open_return_orders(preto_m_id)
    assert len(open_orders) == 1
    item_id = int(open_orders[0]["item_pedido_id"])

    # Over-receiving > pending raises ValidationError
    with pytest.raises(ValidationError, match="supera o saldo pendente"):
        inv.record_return_receipt(
            item_pedido_id=item_id,
            produto_id=preto_m_id,
            tipo_retorno=TipoRetorno.VENDA_OK,
            quantidade=3,
            ocorrido_em="2026-12-09T11:00:00-03:00",
        )

    # Receive 1 unit as Chegou certo -> 1 stays in transit, disponivel=9
    part1 = inv.record_return_receipt(
        item_pedido_id=item_id,
        produto_id=preto_m_id,
        tipo_retorno=TipoRetorno.VENDA_OK,
        quantidade=1,
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    assert part1.estado_estoque == EstadoEstoqueItem.DEVOLUCAO_ABERTA
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 1
    assert inv.get_stock_balance(preto_m_id).disponivel == 9

    # Re-importing Vendas BR while still DEVOLUCAO_ABERTA classifies as ja_importados
    xlsx_ret_again = _build_vendas_xlsx(
        tmp_path / "vendas_ret_again.xlsx",
        [
            {
                "numero_venda": "ORD-MIX-2",
                "data_venda": "9 de dezembro de 2026 09:00 hs.",
                "estado": "Devolução em andamento",
                "descricao_status": "Ainda a caminho",
                "pertence_kit": "Sim",
                "unidades": 1,
                "sku": "SKU-KIT2-PM",
                "anuncio_id": "MLB-KIT2-PM",
                "data_a_caminho": "9 de dezembro de 2026 09:30 hs.",
            }
        ],
    )
    p3 = imp.preview_xlsx_import(xlsx_ret_again)
    assert p3.ja_importados == 1
    assert p3.pendentes == 0
    imp.confirm_xlsx_import(xlsx_ret_again)
    assert inv.get_stock_balance(preto_m_id).devolucoes_em_transito == 1

    # Receive remaining 1 unit as Chegou com avaria -> closes to DEVOLVIDO_FINAL (mixed tipo_retorno=None)
    part2 = inv.record_return_receipt(
        item_pedido_id=item_id,
        produto_id=preto_m_id,
        tipo_retorno=TipoRetorno.AVARIADA,
        quantidade=1,
        ocorrido_em="2026-12-09T12:00:00-03:00",
    )
    assert part2.estado_estoque == EstadoEstoqueItem.DEVOLVIDO_FINAL
    assert part2.tipo_retorno is None
    bal_closed = inv.get_stock_balance(preto_m_id)
    assert (bal_closed.fisico, bal_closed.indisponivel, bal_closed.disponivel, bal_closed.devolucoes_em_transito) == (
        10,
        1,
        9,
        0,
    )

    # Reverse the damaged receipt -> reopens to DEVOLUCAO_ABERTA with 1 in transit again
    receipts = inv.list_return_receipts(produto_id=preto_m_id)
    damaged_rec = next(r for r in receipts if r["tipo_retorno"] == TipoRetorno.AVARIADA.value)
    inv.reverse_movement(
        movimentacao_id=int(damaged_rec["movimento_id"]),
        motivo="Conferido errado, peça estava OK",
        ocorrido_em="2026-12-09T12:15:00-03:00",
    )
    bal_rev = inv.get_stock_balance(preto_m_id)
    assert (bal_rev.fisico, bal_rev.indisponivel, bal_rev.disponivel, bal_rev.devolucoes_em_transito) == (
        9,
        0,
        9,
        1,
    )
    after_receipts = inv.list_return_receipts(produto_id=preto_m_id)
    rev_rec = next(r for r in after_receipts if r["id"] == damaged_rec["id"])
    assert rev_rec["estornado"] == 1
    assert rev_rec["estorno_id"] is not None
    assert inv.list_open_return_orders(preto_m_id)[0]["quantidade_pendente"] == 1


def test_web_ui_returns_htmx_detail_xlsx_and_backup_validation(tmp_path: Path) -> None:
    db_path = tmp_path / "web_returns.db"
    backup_dir = tmp_path / "backups"
    inv, ids = _setup_catalog(db_path)
    preto_m_id = ids["preto_m"]

    item = inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-WEB-RET",
            chave_item_externa="ORD-WEB-RET::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T09:20:00-03:00",
            despachado_em="2026-12-09T09:20:00-03:00",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-WEB-RET",
            chave_item_externa="ORD-WEB-RET::1",
            data_venda="2026-12-09T09:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=preto_m_id,
            data_evento_efetivo="2026-12-09T10:00:00-03:00",
        )
    )

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # 1. Stock table renders "Devoluções em Trânsito" and clickable button
    home = client.get("/estoque")
    assert home.status_code == 200
    assert "Devoluções em Trânsito" in home.text
    assert f'hx-get="/estoque/{preto_m_id}/devolucoes"' in home.text

    # 2. HTMX panel shows compact split "Já chegou" -> Qty / Certo / Avariado without extra inputs/help text
    panel = client.get(f"/estoque/{preto_m_id}/devolucoes")
    assert panel.status_code == 200
    assert "Já chegou" in panel.text
    assert "return-arrival-split" in panel.text
    assert ">Certo<" in panel.text
    assert ">Avariado<" in panel.text
    assert 'name="quantidade"' in panel.text
    assert "Chegou certo" in panel.text
    assert "Chegou com avaria" in panel.text
    assert "Chegou certo soma no Disponível em Casa" not in panel.text
    assert 'name="ocorrido_em"' not in panel.text
    assert 'name="motivo"' not in panel.text
    assert "ORD-WEB-RET" in panel.text
    assert "(VENDA_OK)" not in panel.text
    assert "(AVARIADA)" not in panel.text

    # 3. Missing tipo_retorno over HTMX returns inline 400 in modal, not full erro.html
    bad = client.post(
        f"/estoque/{preto_m_id}/devolucoes/{item.id}/receber",
        headers={"HX-Request": "true"},
        data={"quantidade": "1", "tipo_retorno": ""},
    )
    assert bad.status_code == 400
    assert "Escolha se a peça chegou certa ou chegou com avaria." in bad.text
    assert "<!DOCTYPE html>" not in bad.text

    # 4. Confirm 1 as Chegou certo via HTMX (omitting ocorrido_em and motivo) -> OOB swap updates stock table
    ok_resp = client.post(
        f"/estoque/{preto_m_id}/devolucoes/{item.id}/receber",
        headers={"HX-Request": "true"},
        data={"quantidade": "1", "tipo_retorno": "VENDA_OK"},
    )
    assert ok_resp.status_code == 200
    assert 'hx-swap-oob="innerHTML"' in ok_resp.text
    assert "chegou certo" in ok_resp.text
    assert "(VENDA_OK)" not in ok_resp.text
    bal1 = inv.get_stock_balance(preto_m_id)
    assert (bal1.fisico, bal1.indisponivel, bal1.disponivel, bal1.devolucoes_em_transito) == (9, 0, 9, 1)

    # 5. Export XLSX includes "Devoluções em Trânsito" == 1 while still pending
    xlsx_resp = client.get("/estoque/exportar.xlsx")
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(xlsx_resp.content))
    ws = wb["Estoque Atual"]
    headers = [ws.cell(row=4, column=c).value for c in range(1, ws.max_column + 1)]
    assert "Devoluções em Trânsito" in headers
    ret_col = headers.index("Devoluções em Trânsito") + 1
    assert ws.cell(row=5, column=ret_col).value == 1

    # 6. Product detail page renders compact split return controls without date/obs/help clutter
    detail = client.get(f"/produtos/{preto_m_id}")
    assert detail.status_code == 200
    assert "Devoluções em trânsito (em casa)" in detail.text
    assert "Já chegou" in detail.text
    assert "return-arrival-split" in detail.text
    assert ">Certo<" in detail.text
    assert ">Avariado<" in detail.text
    assert "Chegou certo soma no Disponível em Casa" not in detail.text
    assert 'name="ocorrido_em"' not in detail.text
    assert 'name="motivo"' not in detail.text

    # 7. Backup restore validation compares devolucoes_em_transito before closing
    bkp = BackupService(db_path, primary_backup_dir=backup_dir)
    run_res = bkp.run_backup(kind="manual")
    val_res = bkp.verify_backup_restore_isolated(run_res.primary_path)
    assert val_res.matches_active_db is True
    comp = next(c for c in val_res.sku_comparisons if c.codigo_interno == "CALCA-PRETO-M")
    assert comp.active_devolucoes_em_transito == 1
    assert comp.restored_devolucoes_em_transito == 1

    # 8. Confirm remaining 1 as Chegou com avaria -> avariado=1, disponivel stays 9, transit=0
    av_resp = client.post(
        f"/estoque/{preto_m_id}/devolucoes/{item.id}/receber",
        headers={"HX-Request": "true"},
        data={"quantidade": "1", "tipo_retorno": "AVARIADA", "ocorrido_em": "2026-12-09T11:30"},
    )
    assert av_resp.status_code == 200
    assert "chegou com avaria" in av_resp.text
    assert "(AVARIADA)" not in av_resp.text
    bal2 = inv.get_stock_balance(preto_m_id)
    assert (bal2.fisico, bal2.indisponivel, bal2.disponivel, bal2.devolucoes_em_transito) == (10, 1, 9, 0)


def test_v3_to_v4_migration_backfills_open_and_closed_returns(tmp_path: Path) -> None:
    db_path = tmp_path / "v3_backfill.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir, target_version=3)

    inv = InventoryService(db_path)
    preto_m = inv.register_product(codigo_interno="CALCA-PM", nome="Calça Preto M", cor="PRETO", tamanho="M")
    kit2 = inv.register_kit(
        codigo_interno="KIT-2-PM",
        nome="Kit 2 Calças",
        components=[KitComponentSpec(componente_produto_id=preto_m.id, quantidade=2, controla_estoque=True)],
    )
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(preto_m.id, 10)])

    # Populate legacy v3 pedidos, itens_pedido, and movimentacoes directly in SQL
    conn = connect_sqlite(db_path)
    try:
        ts = "2026-12-09T09:00:00-03:00"
        cur_p1 = conn.execute(
            """
            INSERT INTO pedidos (numero_venda, data_venda, canal, created_at, updated_at)
            VALUES ('ORD-V3-KIT', ?, 'CASA', ?, ?);
            """,
            (ts, ts, ts),
        )
        cur_i1 = conn.execute(
            """
            INSERT INTO itens_pedido (
                pedido_id, chave_item_externa, produto_id, canal,
                quantidade_pedida, fator_quantidade, estado_estoque,
                baixa_despacho_aplicada, despachado_em, pertence_a_kit,
                data_evento_efetivo, created_at, updated_at
            ) VALUES (?, 'ORD-V3-KIT::1', ?, 'CASA', 1, 1, 'DEVOLUCAO_ABERTA', 1, '2026-12-09T09:10:00-03:00', 1, '2026-12-09T09:20:00-03:00', ?, ?);
            """,
            (int(cur_p1.lastrowid), kit2.id, ts, ts),
        )
        kit_item_id = int(cur_i1.lastrowid)
        conn.execute(
            """
            INSERT INTO movimentacoes (
                produto_id, tipo, delta_fisico, delta_indisponivel,
                motivo, referencia_tipo, referencia_id, ocorrido_em, created_at
            ) VALUES (?, ?, -2, 0, 'Legacy v3 kit dispatch', 'item_pedido', ?, '2026-12-09T09:10:00-03:00', ?);
            """,
            (preto_m.id, TipoMovimentacao.VENDA_LOJA_DESPACHO.value, kit_item_id, ts),
        )

        cur_p2 = conn.execute(
            """
            INSERT INTO pedidos (numero_venda, data_venda, canal, created_at, updated_at)
            VALUES ('ORD-V3-CLOSED', ?, 'CASA', ?, ?);
            """,
            (ts, ts, ts),
        )
        cur_i2 = conn.execute(
            """
            INSERT INTO itens_pedido (
                pedido_id, chave_item_externa, produto_id, canal,
                quantidade_pedida, fator_quantidade, estado_estoque,
                baixa_despacho_aplicada, despachado_em, retorno_confirmado_em,
                tipo_retorno, pertence_a_kit, data_evento_efetivo, created_at, updated_at
            ) VALUES (?, 'ORD-V3-CLOSED::1', ?, 'CASA', 1, 1, 'DEVOLVIDO_FINAL', 1, '2026-12-09T09:15:00-03:00', '2026-12-09T09:30:00-03:00', 'AVARIADA', 0, '2026-12-09T09:30:00-03:00', ?, ?);
            """,
            (int(cur_p2.lastrowid), preto_m.id, ts, ts),
        )
        closed_item_id = int(cur_i2.lastrowid)
        conn.execute(
            """
            INSERT INTO movimentacoes (
                produto_id, tipo, delta_fisico, delta_indisponivel,
                motivo, referencia_tipo, referencia_id, ocorrido_em, created_at
            ) VALUES (?, ?, -1, 0, 'Legacy v3 dispatch', 'item_pedido', ?, '2026-12-09T09:15:00-03:00', ?);
            """,
            (preto_m.id, TipoMovimentacao.VENDA_LOJA_DESPACHO.value, closed_item_id, ts),
        )
        conn.execute(
            """
            INSERT INTO movimentacoes (
                produto_id, tipo, delta_fisico, delta_indisponivel,
                motivo, referencia_tipo, referencia_id, ocorrido_em, created_at
            ) VALUES (?, ?, 1, 1, 'Legacy v3 damaged', 'item_pedido', ?, '2026-12-09T09:30:00-03:00', ?);
            """,
            (preto_m.id, TipoMovimentacao.DEVOLUCAO_AVARIADA.value, closed_item_id, ts),
        )
        conn.commit()
    finally:
        conn.close()

    # Migrate v3 -> v4
    res_v4 = migrate_database(db_path, backup_dir=backup_dir, target_version=4)
    assert res_v4.previous_version == 3
    assert res_v4.current_version == 4

    conn = connect_sqlite(db_path)
    try:
        kit_comp = conn.execute(
            """
            SELECT ipc.* FROM itens_pedido_componentes ipc
            JOIN itens_pedido ip ON ip.id = ipc.item_pedido_id
            WHERE ip.chave_item_externa = 'ORD-V3-KIT::1';
            """
        ).fetchone()
        assert kit_comp is not None
        assert (
            int(kit_comp["quantidade_total"]),
            int(kit_comp["quantidade_recebida_ok"]),
            int(kit_comp["quantidade_recebida_avariada"]),
        ) == (2, 0, 0)

        closed_comp = conn.execute(
            "SELECT * FROM itens_pedido_componentes WHERE item_pedido_id = ?;",
            (closed_item_id,),
        ).fetchone()
        assert closed_comp is not None
        assert (
            int(closed_comp["quantidade_total"]),
            int(closed_comp["quantidade_recebida_ok"]),
            int(closed_comp["quantidade_recebida_avariada"]),
        ) == (1, 0, 1)
    finally:
        conn.close()

    bal = inv.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel, bal.devolucoes_em_transito) == (8, 1, 7, 2)


def test_full_destinations_and_ambiguous_triage(tmp_path):
    from ml_inventory.application.full_triage import Triagem, apply_triage

    database = tmp_path / "rotas.db"
    inv, ids = _setup_catalog(database)
    product = ids["preto_m"]
    def returned(order, units):
        return inv.sync_order_item(OrderItemInput(
            numero_venda=order, chave_item_externa=order, data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.FULL, quantidade_pedida=units, produto_id=product,
            sku_bruto="PM", estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
        ))

    home = returned("CASA1", 2)
    returned("FULL1", 1)
    returned("AMBIGUA", 2)
    inv.route_full_return(home.id, "CASA")
    assert inv.get_stock_balance(product).devolucoes_em_transito == 2
    line = ("AMBIGUA", "PM", "Product is once again available for sale")
    triage = Triagem("arquivo.xlsx", "hash", (("FULL1", *line[1:]), line, line))
    conn = connect_sqlite(database)
    try:
        assert apply_triage(conn, triage) == (1, 2)
        assert apply_triage(conn, triage) == (0, 2)
        conn.commit()
    finally:
        conn.close()
    assert inv.get_stock_balance(product).fisico == 10
    for condition in (TipoRetorno.VENDA_OK, TipoRetorno.AVARIADA):
        inv.record_return_receipt(item_pedido_id=home.id, produto_id=product, quantidade=1,
                                  tipo_retorno=condition, ocorrido_em="2026-12-09T12:00:00-03:00")
    balance = inv.get_stock_balance(product)
    assert (balance.fisico, balance.disponivel, balance.devolucoes_em_transito) == (12, 11, 0)
    assert [r["numero_venda"] for r in inv.list_unrouted_full_returns()] == ["AMBIGUA"]
