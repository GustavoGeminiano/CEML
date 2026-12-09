"""Tests for Phase 1 stock domain and transactional service invariants."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoRecebimento,
    TipoRetorno,
)
from ml_inventory.domain.errors import (
    DuplicateError,
    NotFoundError,
    ReversalError,
    StateTransitionError,
    ValidationError,
)
from ml_inventory.domain.models import (
    FullPositionEntry,
    KitComponentSpec,
    OrderItemInput,
    ShipmentItemInput,
)


@pytest.fixture()
def svc(tmp_path: Path) -> InventoryService:
    db_path = tmp_path / "test_stock.db"
    migrate_database(db_path)
    return InventoryService(db_path)


def test_opening_cutoff_and_historical_dispatch_behavior(svc: InventoryService) -> None:
    preto_m = svc.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Preta M",
        cor="PRETO",
        tamanho="M",
    )

    # Naive timestamp must be rejected
    with pytest.raises(ValidationError, match="timezone-aware"):
        svc.record_opening(
            abertura_em="2026-12-09T09:00:00",
            physical_counts=[(preto_m.id, 10)],
        )

    svc.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(preto_m.id, 10)],
    )

    # Duplicate opening must be rejected
    with pytest.raises(DuplicateError):
        svc.record_opening(
            abertura_em="2026-12-09T09:05:00-03:00",
            physical_counts=[(preto_m.id, 10)],
        )

    # 1) Pre-cutoff order ALREADY dispatched -> history only, zero stock effect
    hist_item = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-HIST-001",
            chave_item_externa="ORD-HIST-001::1",
            data_venda="2026-12-09T08:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )
    assert hist_item.historico_pre_corte is True
    assert hist_item.baixa_despacho_aplicada is False
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 0, 10)

    # Re-importing the same pre-cutoff order as ENTREGUE still has zero home stock effect
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-HIST-001",
            chave_item_externa="ORD-HIST-001::1",
            data_venda="2026-12-09T08:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=preto_m.id,
        )
    )
    assert svc.get_stock_balance(preto_m.id).fisico == 10

    # 2) Pre-cutoff order NOT YET dispatched at opening -> opens as RESERVADO, deducts once on dispatch
    open_pre_item = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-PRE-OPEN-002",
            chave_item_externa="ORD-PRE-OPEN-002::1",
            data_venda="2026-12-09T08:30:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=preto_m.id,
        )
    )
    assert open_pre_item.historico_pre_corte is False
    assert open_pre_item.estado_estoque == EstadoEstoqueItem.RESERVADO
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)

    # Dispatching it deducts 2 once
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-PRE-OPEN-002",
            chave_item_externa="ORD-PRE-OPEN-002::1",
            data_venda="2026-12-09T08:30:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (8, 0, 8)

    # 3) Post-cutoff FULL channel order -> zero home stock effect
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-FULL-003",
            chave_item_externa="ORD-FULL-003::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.FULL,
            quantidade_pedida=4,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (8, 0, 8)


def test_late_report_of_pre_opening_dispatch_releases_reservation(svc: InventoryService) -> None:
    pants = svc.register_product(codigo_interno="PANTS", nome="Pants")
    svc.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(pants.id, 10)]
    )
    reservation = OrderItemInput(
        numero_venda="ORDER",
        chave_item_externa="ORDER::1",
        data_venda="2026-12-09T08:00:00-03:00",
        canal=CanalLogistico.CASA,
        quantidade_pedida=2,
        estado_alvo=EstadoEstoqueItem.RESERVADO,
        produto_id=pants.id,
    )
    svc.sync_order_item(reservation)
    assert svc.get_stock_balance(pants.id).reservado == 2

    dispatch = svc.sync_order_item(
        replace(
            reservation,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            data_evento_efetivo="2026-12-09T08:45:00-03:00",
        )
    )
    assert dispatch.historico_pre_corte
    assert not dispatch.baixa_despacho_aplicada
    balance = svc.get_stock_balance(pants.id)
    assert (balance.fisico, balance.reservado, balance.disponivel) == (10, 0, 10)


def test_multiple_preto_m_listings_and_10_to_6_scenario(svc: InventoryService) -> None:
    preto_m = svc.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Preta M",
        cor="PRETO",
        tamanho="M",
    )
    link1 = svc.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB9000000001",
        variacao="Preto | M",
    )
    link2 = svc.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB9000000002",
        variacao="Cor: Preto | Tamanho: M",
    )
    svc.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=preto_m.id,
        valor="SKU-SYN-PRETO-M",
    )
    svc.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=preto_m.id,
        valor="MLC-SYN-PRETO-M",
    )
    svc.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.VARIATION_ID,
        produto_id=preto_m.id,
        valor="VAR-SYN-999",
    )

    assert len(svc.list_external_links_for_product(preto_m.id)) == 5
    resolved = svc.resolve_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        anuncio_id="mlb9000000002",
        variacao="  cor: PRETO |   tamanho: m ",
    )
    assert resolved is not None and resolved.produto_id == preto_m.id

    svc.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(preto_m.id, 10)],
    )

    # Reserve 1 via listing 1 and 1 via listing 2
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-1001",
            chave_item_externa="ORD-1001::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=link1.produto_id,
            vinculo_id=link1.id,
        )
    )
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-1002",
            chave_item_externa="ORD-1002::1",
            data_venda="2026-12-09T10:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=link2.produto_id,
            vinculo_id=link2.id,
        )
    )

    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)
    assert [r["numero_venda"] for r in svc.list_reserving_orders(preto_m.id)] == ["ORD-1001", "ORD-1002"]

    # Manual dispatch on ORD-1001 + XLSX dispatch on ORD-1002 + idempotent re-confirmation
    svc.confirm_manual_dispatch(
        chave_item_externa="ORD-1001::1",
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    # Re-confirming via spreadsheet sync must NOT double-deduct
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-1001",
            chave_item_externa="ORD-1001::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )
    # Older report claiming ORD-1001 is RESERVADO must NOT regress state
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-1001",
            chave_item_externa="ORD-1001::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=preto_m.id,
        )
    )
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-1002",
            chave_item_externa="ORD-1002::1",
            data_venda="2026-12-09T10:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )

    # Send 2 units to Full -> 10 - 2 sold - 2 sent to Full = 6 at home, 2 in transit
    rem = svc.create_shipment(
        codigo="REM-SYN-001",
        itens=[ShipmentItemInput(produto_id=preto_m.id, quantidade_enviada=2, codigo_ml="MLC-SYN-PRETO-M")],
        enviada_em="2026-12-09T12:00:00-03:00",
    )
    assert rem.total_pendente == 2

    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel, bal.em_transito_full) == (6, 0, 6, 2)

    explanation = svc.explain_stock(preto_m.id)
    assert explanation.saldo_inicial == 10
    assert explanation.deltas_por_tipo[TipoMovimentacao.VENDA_LOJA_DESPACHO.value] == -2
    assert explanation.deltas_por_tipo[TipoMovimentacao.REMESSA_FULL_SAIDA.value] == -2
    assert explanation.saldo_atual == 6

    # Partial receipt of 1, then final receipt of 1 zeroes transit
    rem_p1 = svc.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=preto_m.id,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=1,
        recebido_em="2026-12-10T10:00:00-03:00",
    )
    assert rem_p1.total_pendente == 1
    assert svc.get_stock_balance(preto_m.id).em_transito_full == 1

    rem_p2 = svc.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=preto_m.id,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=1,
        recebido_em="2026-12-10T14:00:00-03:00",
    )
    assert rem_p2.total_pendente == 0
    assert svc.get_stock_balance(preto_m.id).em_transito_full == 0


def test_both_kits_expansion_direct_dispatch_and_cancellation(svc: InventoryService) -> None:
    preto_m = svc.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Preta M",
        cor="PRETO",
        tamanho="M",
    )
    kit_2_pants = svc.register_kit(
        codigo_interno="KIT-2-CALCAS-PRETO-M",
        nome="Kit 2 Calças Pretas M",
        components=[
            KitComponentSpec(componente_produto_id=preto_m.id, quantidade=2, controla_estoque=True)
        ],
    )
    kit_pant_band = svc.register_kit(
        codigo_interno="KIT-CALCA-FAIXA-PRETO-M",
        nome="Kit 1 Calça Preta M + 1 Faixa Fitness",
        components=[
            KitComponentSpec(componente_produto_id=preto_m.id, quantidade=1, controla_estoque=True),
            KitComponentSpec(
                componente_produto_id=None,
                nome_acessorio="Faixa Fitness",
                quantidade=1,
                controla_estoque=False,
            ),
        ],
    )

    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(preto_m.id, 10)])

    # Reserve 1x Kit 2 pants -> reserves 2 pants
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT-1",
            chave_item_externa="ORD-KIT-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=kit_2_pants.id,
            pertence_a_kit=True,
        )
    )
    # Reserve 1x Kit 1 pant + 1 band -> reserves 1 pant (band untracked)
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT-2",
            chave_item_externa="ORD-KIT-2::1",
            data_venda="2026-12-09T10:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=kit_pant_band.id,
            pertence_a_kit=True,
        )
    )

    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 3, 7)

    # Cancel Kit 2 order before dispatch -> releases 1 reserved pant
    svc.cancel_order_item(chave_item_externa="ORD-KIT-2::1", ocorrido_em="2026-12-09T10:20:00-03:00")
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)

    # Dispatch Kit 1 -> deducts 2 physical pants
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT-1",
            chave_item_externa="ORD-KIT-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=kit_2_pants.id,
            pertence_a_kit=True,
        )
    )
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (8, 0, 8)

    # Direct dispatch (NOVO -> DESPACHADO) of Kit 1 pant + 1 band -> deducts 1 physical pant atomically
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT-3",
            chave_item_externa="ORD-KIT-3::1",
            data_venda="2026-12-09T11:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=kit_pant_band.id,
            pertence_a_kit=True,
        )
    )
    bal = svc.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (7, 0, 7)


def test_returns_counting_and_once_only_coherent_reversals(svc: InventoryService) -> None:
    prod = svc.register_product(codigo_interno="CALCA-AZUL-M", nome="Calça Azul M", cor="AZUL", tamanho="M")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 5)])

    # Direct dispatch of 2 units
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-RET-1",
            chave_item_externa="ORD-RET-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=prod.id,
        )
    )
    assert svc.get_stock_balance(prod.id).fisico == 3

    # Open return has NO physical impact before physical confirmation
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-RET-1",
            chave_item_externa="ORD-RET-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=prod.id,
        )
    )
    assert svc.get_stock_balance(prod.id).fisico == 3

    # Confirm damaged return -> increases fisico (+2) and indisponivel (+2), disponivel stays 3
    svc.confirm_return(
        chave_item_externa="ORD-RET-1::1",
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-10T10:00:00-03:00",
    )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (5, 2, 3)

    # Idempotent re-confirm with same condition; conflict with different condition
    svc.confirm_return(
        chave_item_externa="ORD-RET-1::1",
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-10T10:01:00-03:00",
    )
    with pytest.raises(StateTransitionError):
        svc.confirm_return(
            chave_item_externa="ORD-RET-1::1",
            tipo_retorno=TipoRetorno.VENDA_OK,
            ocorrido_em="2026-12-10T10:02:00-03:00",
        )

    # Cannot reverse dispatch while unreversed return exists
    movs = svc.list_movements(prod.id)
    dispatch_mov = next(m for m in movs if m.tipo == TipoMovimentacao.VENDA_LOJA_DESPACHO)
    return_mov = next(m for m in movs if m.tipo == TipoMovimentacao.DEVOLUCAO_AVARIADA)

    with pytest.raises(ReversalError, match="unreversed return"):
        svc.reverse_movement(
            movimentacao_id=dispatch_mov.id,
            motivo="Teste incoerência",
            ocorrido_em="2026-12-10T11:00:00-03:00",
        )

    # Reverse return -> restores item to DEVOLUCAO_ABERTA and clears damaged balance
    rev = svc.reverse_movement(
        movimentacao_id=return_mov.id,
        motivo="Lançada como avariada por engano",
        ocorrido_em="2026-12-10T11:05:00-03:00",
    )
    assert rev.delta_fisico == -2 and rev.delta_indisponivel == -2
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (3, 0, 3)

    # Once-only reversal enforcement
    with pytest.raises(ReversalError, match="already been reversed"):
        svc.reverse_movement(
            movimentacao_id=return_mov.id,
            motivo="Segunda tentativa",
            ocorrido_em="2026-12-10T11:06:00-03:00",
        )
    with pytest.raises(ReversalError, match="cannot itself be reversed"):
        svc.reverse_movement(
            movimentacao_id=rev.id,
            motivo="Estorno de estorno",
            ocorrido_em="2026-12-10T11:07:00-03:00",
        )

    # Now confirm as sellable return -> fisico (+2) and disponivel (+2)
    svc.confirm_return(
        chave_item_externa="ORD-RET-1::1",
        tipo_retorno=TipoRetorno.VENDA_OK,
        ocorrido_em="2026-12-10T11:10:00-03:00",
    )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (5, 0, 5)

    # Physical count requires non-empty reason and computes delta from counted shelf value
    with pytest.raises(ValidationError, match="motivo"):
        svc.record_physical_count(
            produto_id=prod.id,
            quantidade_contada=4,
            motivo="   ",
            ocorrido_em="2026-12-10T12:00:00-03:00",
        )

    cnt_mov = svc.record_physical_count(
        produto_id=prod.id,
        quantidade_contada=4,
        motivo="Conferência semanal prateleira",
        ocorrido_em="2026-12-10T12:00:00-03:00",
    )
    assert cnt_mov.delta_fisico == -1
    assert cnt_mov.quantidade_contada == 4
    assert svc.get_stock_balance(prod.id).fisico == 4


def test_negative_stock_visibility_without_blocking_and_full_lots(svc: InventoryService) -> None:
    prod = svc.register_product(codigo_interno="CALCA-VERDE-G", nome="Calça Verde G", cor="VERDE", tamanho="G")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 1)])

    # Outflow before purchase arrives: succeeds without blocking, flags negative stock
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-NEG-1",
            chave_item_externa="ORD-NEG-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=prod.id,
        )
    )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.disponivel, bal.alerta_estoque_negativo) == (-2, -2, True)
    assert any(m.alerta_estoque_negativo for m in svc.list_movements(prod.id))
    assert len(svc.list_pendencias(StatusPendencia.ABERTA)) == 1

    # Purchase resolves negative balance
    svc.record_purchase(
        produto_id=prod.id,
        quantidade=5,
        ocorrido_em="2026-12-09T11:00:00-03:00",
        motivo="Entrada nota fornecedor",
    )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.disponivel, bal.alerta_estoque_negativo) == (3, 3, False)

    # Full position lots: duplicate codigo_ml within one lot rejected; partial vs complete behavior
    with pytest.raises(DuplicateError):
        svc.record_full_position_lot(
            referencia_em="2026-12-09T12:00:00-03:00",
            abrangencia=AbrangenciaLoteFull.COMPLETO,
            entries=[
                FullPositionEntry(codigo_ml="MLC-SYN-1", aptas_venda=4, produto_id=prod.id),
                FullPositionEntry(codigo_ml="MLC-SYN-1", aptas_venda=2, produto_id=prod.id),
            ],
        )

    svc.record_full_position_lot(
        referencia_em="2026-12-09T12:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[
            FullPositionEntry(codigo_ml="MLC-SYN-1", aptas_venda=4, produto_id=prod.id),
            FullPositionEntry(codigo_ml="MLC-SYN-2", aptas_venda=7),
        ],
    )
    # Partial lot updates only MLC-SYN-1 while keeping MLC-SYN-2 visible
    svc.record_full_position_lot(
        referencia_em="2026-12-09T14:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.PARCIAL,
        entries=[FullPositionEntry(codigo_ml="MLC-SYN-1", aptas_venda=6, produto_id=prod.id)],
    )
    snaps = {s.codigo_ml: s.aptas_venda for s in svc.get_latest_full_positions()}
    assert snaps == {"MLC-SYN-1": 6, "MLC-SYN-2": 7}

    # Complete lot supersedes earlier lots
    svc.record_full_position_lot(
        referencia_em="2026-12-09T16:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[FullPositionEntry(codigo_ml="MLC-SYN-1", aptas_venda=5, produto_id=prod.id)],
    )
    snaps_complete = {s.codigo_ml: s.aptas_venda for s in svc.get_latest_full_positions()}
    assert snaps_complete == {"MLC-SYN-1": 5}


def test_atomic_rollback_on_mid_operation_failure(svc: InventoryService) -> None:
    prod = svc.register_product(codigo_interno="CALCA-MARSALA-G", nome="Calça Marsala G")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 10)])

    # Second item references a non-existent product -> entire shipment must roll back!
    with pytest.raises(NotFoundError):
        svc.create_shipment(
            codigo="REM-FAIL-001",
            itens=[
                ShipmentItemInput(produto_id=prod.id, quantidade_enviada=3),
                ShipmentItemInput(produto_id=999999, quantidade_enviada=1),
            ],
            enviada_em="2026-12-09T10:00:00-03:00",
        )

    assert svc.get_stock_balance(prod.id).fisico == 10
    assert svc.get_stock_balance(prod.id).em_transito_full == 0

    conn = connect_sqlite(svc.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM remessas;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM itens_remessa;").fetchone()[0] == 0
    finally:
        conn.close()


def test_pre_cutoff_sale_dispatched_after_opening_vs_historical_dispatch(
    svc: InventoryService,
) -> None:
    prod = svc.register_product(codigo_interno="CALCA-PRETO-P", nome="Calça Preta P")
    svc.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(prod.id, 10)],
    )

    # 1) First-seen pre-cutoff sale WITH known effective dispatch AFTER opening -> deducts once
    post_dispatch = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-PRE-POST-1",
            chave_item_externa="ORD-PRE-POST-1::1",
            data_venda="2026-12-09T08:15:00-03:00",
            data_evento_efetivo="2026-12-09T10:30:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=prod.id,
        )
    )
    assert post_dispatch.historico_pre_corte is False
    assert post_dispatch.baixa_despacho_aplicada is True
    assert svc.get_stock_balance(prod.id).fisico == 8

    # 2) First-seen pre-cutoff sale WITH known effective dispatch BEFORE opening -> historical only
    hist_known = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-PRE-HIST-2",
            chave_item_externa="ORD-PRE-HIST-2::1",
            data_venda="2026-12-09T07:00:00-03:00",
            data_evento_efetivo="2026-12-09T08:45:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=prod.id,
        )
    )
    assert hist_known.historico_pre_corte is True
    assert hist_known.baixa_despacho_aplicada is False
    assert svc.get_stock_balance(prod.id).fisico == 8

    # 3) First-seen pre-cutoff sale WITHOUT effective dispatch evidence -> documented fallback to data_venda
    hist_fallback = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-PRE-FALLBACK-3",
            chave_item_externa="ORD-PRE-FALLBACK-3::1",
            data_venda="2026-12-09T08:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=prod.id,
        )
    )
    assert hist_fallback.historico_pre_corte is True
    assert hist_fallback.baixa_despacho_aplicada is False
    assert svc.get_stock_balance(prod.id).fisico == 8


def test_reserved_to_devolucao_aberta_requires_dispatch_evidence_and_event_ordering(
    svc: InventoryService,
) -> None:
    prod = svc.register_product(codigo_interno="CALCA-PRETO-G", nome="Calça Preta G")
    svc.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(prod.id, 10)],
    )

    # Reserve 2 units
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-RES-RET-1",
            chave_item_externa="ORD-RES-RET-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=prod.id,
        )
    )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)

    # Attempting RESERVADO -> DEVOLUCAO_ABERTA without dispatch evidence must fail and keep reserve intact
    with pytest.raises(StateTransitionError, match="without prior dispatch"):
        svc.sync_order_item(
            OrderItemInput(
                numero_venda="ORD-RES-RET-1",
                chave_item_externa="ORD-RES-RET-1::1",
                data_venda="2026-12-09T10:00:00-03:00",
                data_evento_efetivo="2026-12-09T11:00:00-03:00",
                canal=CanalLogistico.CASA,
                quantidade_pedida=2,
                estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                produto_id=prod.id,
            )
        )
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)

    # Explicit manual confirmation applies dispatch deduction coherently while entering DEVOLUCAO_ABERTA
    ret_open = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-RES-RET-1",
            chave_item_externa="ORD-RES-RET-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T11:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=prod.id,
            confirmacao_manual=True,
        )
    )
    assert ret_open.estado_estoque == EstadoEstoqueItem.DEVOLUCAO_ABERTA
    assert ret_open.baixa_despacho_aplicada is True
    bal = svc.get_stock_balance(prod.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (8, 0, 8)

    # Event ordering with known dates + manual/direct idempotency:
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-ORD-2",
            chave_item_externa="ORD-ORD-2::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=prod.id,
        )
    )
    svc.confirm_manual_dispatch(
        chave_item_externa="ORD-ORD-2::1",
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    assert svc.get_stock_balance(prod.id).fisico == 7

    # Stale ENTREGUE carrying an event date earlier than manual dispatch (10:30 < 11:00) is ignored
    stale = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-ORD-2",
            chave_item_externa="ORD-ORD-2::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T10:30:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=prod.id,
        )
    )
    assert stale.estado_estoque == EstadoEstoqueItem.DESPACHADO

    # Re-syncing DESPACHADO (with earlier date or no date) remains idempotent without double-deducting
    idem = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-ORD-2",
            chave_item_externa="ORD-ORD-2::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=prod.id,
        )
    )
    assert idem.estado_estoque == EstadoEstoqueItem.DESPACHADO
    assert svc.get_stock_balance(prod.id).fisico == 7

    # Newer ENTREGUE (12:00) advances without double-deducting
    delivered = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-ORD-2",
            chave_item_externa="ORD-ORD-2::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T12:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=prod.id,
        )
    )
    assert delivered.estado_estoque == EstadoEstoqueItem.ENTREGUE
    assert svc.get_stock_balance(prod.id).fisico == 7

    # Cancelled item ignores older-dated RESERVADO report instead of raising
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-CANC-3",
            chave_item_externa="ORD-CANC-3::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=prod.id,
        )
    )
    svc.cancel_order_item(
        chave_item_externa="ORD-CANC-3::1",
        ocorrido_em="2026-12-09T12:00:00-03:00",
    )
    still_cancelled = svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-CANC-3",
            chave_item_externa="ORD-CANC-3::1",
            data_venda="2026-12-09T10:00:00-03:00",
            data_evento_efetivo="2026-12-09T10:30:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=prod.id,
        )
    )
    assert still_cancelled.estado_estoque == EstadoEstoqueItem.CANCELADO
