"""Comprehensive tests for Phase 6A: migrations, purchases, snapshots, demand/availability, forecasting, and replenishment."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from ml_inventory.adapters.mercadolivre.client import MercadoLivreClient
from ml_inventory.adapters.mercadolivre.credentials import MercadoLivreConfigStore
from ml_inventory.adapters.mercadolivre.sync import MercadoLivreSyncService
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application.imports import ImportService
from ml_inventory.application.replenishment import ReplenishmentService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    NivelSeguranca,
    StatusCompraFornecedor,
    StatusDisponibilidade,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoRetorno,
)
from ml_inventory.domain.errors import StateTransitionError, ValidationError
from ml_inventory.domain.forecasting import (
    DailyDemandPoint,
    SkuForecastInput,
    bootstrap_discrete_quantile,
    compute_censored_ewma,
    forecast_horizon_quantile,
    forecast_catalog_demand,
)
from ml_inventory.domain.models import (
    FullPositionEntry,
    KitComponentSpec,
    OrderItemInput,
    ParsedEstoqueFullReport,
    ParsedVendasBrReport,
    ParsedVendasBrRow,
    ShipmentItemInput,
)
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def _setup_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "phase6a.db"
    migrate_database(db_path)
    return db_path


def test_config_reposicao_defaults_and_updates(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)

    cfg = inv.get_replenishment_config()
    assert cfg.lead_time_full_dias == 12
    assert cfg.ciclo_reposicao_full_dias == 7
    assert cfg.lead_time_fornecedor_dias == 5
    assert cfg.ciclo_compra_dias == 7
    assert cfg.reserva_minima_casa == 0
    assert cfg.horizonte_padrao_semanas == 2
    assert cfg.nivel_seguranca_padrao == NivelSeguranca.NORMAL

    updated = inv.update_replenishment_config(
        lead_time_full_dias=14,
        ciclo_reposicao_full_dias=7,
        lead_time_fornecedor_dias=6,
        ciclo_compra_dias=10,
        reserva_minima_casa=3,
        horizonte_padrao_semanas=3,
        nivel_seguranca_padrao=NivelSeguranca.CONSERVADOR,
    )
    assert updated.lead_time_full_dias == 14
    assert updated.lead_time_fornecedor_dias == 6
    assert updated.ciclo_compra_dias == 10
    assert updated.reserva_minima_casa == 3
    assert updated.horizonte_padrao_semanas == 3
    assert updated.nivel_seguranca_padrao == NivelSeguranca.CONSERVADOR

    with pytest.raises(ValidationError):
        inv.update_replenishment_config(horizonte_padrao_semanas=5)
    with pytest.raises(ValidationError):
        inv.update_replenishment_config(reserva_minima_casa=-1)


def test_supplier_purchase_lifecycle_and_reversal_coherence(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)

    prod = inv.register_product(
        codigo_interno="CALCA-PRETA-M",
        nome="Calça Preta M",
        modelo="SKINNY",
        cor="PRETA",
        tamanho="M",
    )
    inv.record_opening(
        abertura_em="2026-12-01T09:00:00-03:00",
        physical_counts=[(prod.id, 10)],
    )

    # 1. Create purchase EM_CAMINHO -> does not change physical stock
    compra = inv.create_supplier_purchase(
        produto_id=prod.id,
        quantidade=15,
        pedido_em="2026-12-02T10:00:00-03:00",
        previsao_chegada_em="2026-12-07",
        observacoes="Pedido fábrica lote A",
    )
    assert compra.status == StatusCompraFornecedor.EM_CAMINHO
    assert compra.movimentacao_id is None
    assert inv.get_stock_balance(prod.id).fisico == 10

    # 2. Confirm arrival atomically -> posts ENTRADA_COMPRA and updates stock
    recebida = inv.confirm_supplier_purchase_receipt(
        compra_id=compra.id,
        recebida_em="2026-12-06T14:00:00-03:00",
    )
    assert recebida.status == StatusCompraFornecedor.RECEBIDA
    assert recebida.movimentacao_id is not None
    assert inv.get_stock_balance(prod.id).fisico == 25
    assert inv.confirm_supplier_purchase_receipt(
        compra_id=compra.id, recebida_em="2026-12-06T14:00:00-03:00"
    ).movimentacao_id == recebida.movimentacao_id
    assert inv.get_stock_balance(prod.id).fisico == 25

    with pytest.raises(StateTransitionError):
        inv.cancel_supplier_purchase(compra_id=compra.id)

    # 3. Reverse the ENTRADA_COMPRA directly via reverse_movement -> purchase reopens to EM_CAMINHO
    inv.reverse_movement(
        movimentacao_id=recebida.movimentacao_id,
        motivo="Lançamento duplicado",
        ocorrido_em="2026-12-06T15:00:00-03:00",
    )
    assert inv.get_stock_balance(prod.id).fisico == 10
    reopened = inv.get_supplier_purchase(compra.id)
    assert reopened.status == StatusCompraFornecedor.EM_CAMINHO
    assert reopened.recebida_em is None
    assert reopened.movimentacao_id is None

    # 4. Re-confirm, then reopen via reopen_supplier_purchase
    recebida2 = inv.confirm_supplier_purchase_receipt(
        compra_id=compra.id,
        recebida_em="2026-12-07T09:00:00-03:00",
    )
    assert inv.get_stock_balance(prod.id).fisico == 25
    reopened2 = inv.reopen_supplier_purchase(
        compra_id=compra.id,
        motivo="Chegou com quantidade errada",
        ocorrido_em="2026-12-07T10:00:00-03:00",
    )
    assert reopened2.status == StatusCompraFornecedor.EM_CAMINHO
    assert reopened2.movimentacao_id is None
    assert inv.get_stock_balance(prod.id).fisico == 10

    # 5. Cancel and reopen cancelled purchase
    cancelada = inv.cancel_supplier_purchase(compra_id=compra.id, motivo="Fornecedor sem tecido")
    assert cancelada.status == StatusCompraFornecedor.CANCELADA
    reopened3 = inv.reopen_supplier_purchase(compra_id=compra.id, motivo="Fornecedor confirmou envio")
    assert reopened3.status == StatusCompraFornecedor.EM_CAMINHO


def test_idempotent_snapshots_and_availability_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p1 = inv.register_product(codigo_interno="C-M", nome="Calça M", modelo="FLARE", cor="AZUL", tamanho="M")
    p2 = inv.register_product(codigo_interno="C-G", nome="Calça G", modelo="FLARE", cor="AZUL", tamanho="G")

    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p1.id, valor="MLB-M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p2.id, valor="MLB-G")
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=p1.id,
        anuncio_id="MLB1",
        variacao="M",
    )

    # Opening on Dec 03: p1=5, p2=0
    inv.record_opening(
        abertura_em="2026-12-03T09:00:00-03:00",
        physical_counts=[(p1.id, 5), (p2.id, 0)],
    )
    # Physical purchase on Dec 04 (twice on same day -> idempotent snapshot)
    inv.record_purchase(produto_id=p1.id, quantidade=3, ocorrido_em="2026-12-04T10:00:00-03:00")
    inv.record_purchase(produto_id=p1.id, quantidade=2, ocorrido_em="2026-12-04T16:00:00-03:00")

    snaps_dec04 = inv.list_daily_snapshots(produto_id=p1.id, start_date="2026-12-04", end_date="2026-12-04")
    assert len(snaps_dec04) == 1
    assert snaps_dec04[0].casa_disponivel == 10
    assert snaps_dec04[0].casa_status == StatusDisponibilidade.DISPONIVEL

    # Dec 05: PARCIAL Full lot observing ONLY p1 (p2 absent -> DESCONHECIDO!)
    imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_parcial.xlsx",
            arquivo_hash="hash_parcial_dec05",
            referencia_em="2026-12-05T12:00:00-03:00",
            total_linhas_lidas=1,
            entries=(FullPositionEntry(codigo_ml="MLB-M", aptas_venda=4, entrada_pendente=1),),
        ),
        abrangencia=AbrangenciaLoteFull.PARCIAL,
    )

    # Dec 06: COMPLETO Full lot with p1=3 and p2 omitted (complete zero -> RUPTURA_CONFIRMADA!)
    imp.confirm_parsed_report(
        ParsedEstoqueFullReport(
            nome_arquivo="full_completo.xlsx",
            arquivo_hash="hash_completo_dec06",
            referencia_em="2026-12-06T12:00:00-03:00",
            total_linhas_lidas=1,
            entries=(FullPositionEntry(codigo_ml="MLB-M", aptas_venda=3),),
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )

    # Also test ML API sync creates snapshot on Dec 08
    store = MercadoLivreConfigStore(tmp_path / "ml_creds.json")
    store.update(
        client_id="123456",
        client_secret="secret",
        redirect_uri="http://localhost:8765/ml/callback",
        access_token="tok",
        refresh_token="ref",
        token_expires_at="2099-01-01T00:00:00-03:00",
        seller_id="999",
        seller_nickname="LojaTeste",
    )

    class _FakeMLClient(MercadoLivreClient):
        def ensure_valid_access_token(self) -> str:
            return "tok"

        def list_seller_item_ids(self, seller_id: str) -> list[str]:
            return ["MLB1"]

        def get_items_details(self, item_ids: list[str]) -> list[dict[str, object]]:
            return [
                {
                    "id": "MLB1",
                    "inventory_id": "MLB-M",
                    "shipping": {"logistic_type": "fulfillment"},
                    "variations": [],
                }
            ]

        def get_fulfillment_stock(self, inventory_id: str) -> dict[str, object]:
            return {"available_quantity": 2, "not_available_quantity": 0, "not_available_detail": []}

        def search_orders(self, seller_id: str, *, date_from_iso: str) -> list[dict[str, object]]:
            return []

    sync = MercadoLivreSyncService(db_path, _FakeMLClient(store), store)
    res_sync = sync.sync_all()
    assert res_sync.success

    today_sp = datetime.now(SAO_PAULO_TZ).date()
    today_snaps = inv.list_daily_snapshots(start_date=today_sp, end_date=today_sp)
    assert len(today_snaps) == 2

    # Reconstruct availability from Dec 01 (pre-opening) to Dec 06
    avail = rep.build_daily_availability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 6),
    )
    p1_by_d = {r.data: r for r in avail[p1.id]}
    p2_by_d = {r.data: r for r in avail[p2.id]}

    # Pre-opening is always DESCONHECIDO
    assert p1_by_d[date(2026, 12, 1)].status_casa == StatusDisponibilidade.DESCONHECIDO
    assert p2_by_d[date(2026, 12, 2)].status_casa == StatusDisponibilidade.DESCONHECIDO

    # Post-opening Casa
    assert p1_by_d[date(2026, 12, 3)].status_casa == StatusDisponibilidade.DISPONIVEL
    assert p2_by_d[date(2026, 12, 3)].status_casa == StatusDisponibilidade.RUPTURA_CONFIRMADA

    # Dec 05 parcial lot: p1 DISPONIVEL, p2 DESCONHECIDO
    assert p1_by_d[date(2026, 12, 5)].status_full == StatusDisponibilidade.DISPONIVEL
    assert p1_by_d[date(2026, 12, 5)].full_aptas == 4
    assert p2_by_d[date(2026, 12, 5)].status_full == StatusDisponibilidade.DESCONHECIDO

    # Dec 06 completo lot: p1 DISPONIVEL (3), p2 RUPTURA_CONFIRMADA (0)
    assert p1_by_d[date(2026, 12, 6)].status_full == StatusDisponibilidade.DISPONIVEL
    assert p2_by_d[date(2026, 12, 6)].status_full == StatusDisponibilidade.RUPTURA_CONFIRMADA
    assert p2_by_d[date(2026, 12, 6)].full_aptas == 0


def test_daily_demand_extractor_kits_precorte_returns_cancellations_and_no_double_count(
    tmp_path: Path,
) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    rep = ReplenishmentService(db_path)

    calca_p = inv.register_product(codigo_interno="CALCA-P", nome="Calça P", modelo="BASIC", cor="PRETO", tamanho="P")
    calca_m = inv.register_product(codigo_interno="CALCA-M", nome="Calça M", modelo="BASIC", cor="PRETO", tamanho="M")

    # Kit 1: 2 calças P; Kit 2: 1 calça M + 1 faixa (untracked accessory)
    kit_2p = inv.register_kit(
        codigo_interno="KIT-2P",
        nome="Kit 2 Calças P",
        components=[KitComponentSpec(componente_produto_id=calca_p.id, quantidade=2, controla_estoque=True)],
    )
    kit_faixa = inv.register_kit(
        codigo_interno="KIT-M-FAIXA",
        nome="Kit Calça M + Faixa",
        components=[
            KitComponentSpec(componente_produto_id=calca_m.id, quantidade=1, controla_estoque=True),
            KitComponentSpec(componente_produto_id=None, quantidade=1, controla_estoque=False, nome_acessorio="Faixa"),
        ],
    )

    inv.record_opening(
        abertura_em="2026-12-01T09:00:00-03:00",
        physical_counts=[(calca_p.id, 30), (calca_m.id, 30)],
    )

    # 1. Pre-cutoff historical sale (Nov 15 at 23:30 -03:00 -> Nov 15 local SP date, even though Nov 16 UTC!)
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="PRE-1",
            chave_item_externa="PRE-1::1",
            data_venda="2026-11-16T02:30:00+00:00",  # 2026-11-15 23:30 America/Sao_Paulo
            canal=CanalLogistico.FULL,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=kit_2p.id,
        )
    )

    # 2. Pre-cutoff CASA sale of kit_faixa -> 1 calça M (accessory ignored)
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="PRE-2",
            chave_item_externa="PRE-2::1",
            data_venda="2026-11-20T14:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=kit_faixa.id,
        )
    )

    # 3. Post-cutoff CASA sale cancelled BEFORE dispatch -> excluded completely
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="CANC-1",
            chave_item_externa="CANC-1::1",
            data_venda="2026-12-02T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=5,
            estado_alvo=EstadoEstoqueItem.CANCELADO,
            produto_id=calca_p.id,
        )
    )

    # 4. Post-cutoff CASA kit_2p sale (2 kits = 4 calças P):
    #    1 returns VENDA_OK (deducted once!), 1 returns AVARIADA (stays consumption!), 2 delivered
    item_ret = inv.sync_order_item(
        OrderItemInput(
            numero_venda="RET-1",
            chave_item_externa="RET-1::1",
            data_venda="2026-12-03T11:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=kit_2p.id,
        )
    )
    inv.record_return_receipt(
        item_pedido_id=item_ret.id,
        produto_id=calca_p.id,
        tipo_retorno=TipoRetorno.VENDA_OK,
        quantidade=1,
        ocorrido_em="2026-12-05T10:00:00-03:00",
    )
    inv.record_return_receipt(
        item_pedido_id=item_ret.id,
        produto_id=calca_p.id,
        tipo_retorno=TipoRetorno.AVARIADA,
        quantidade=1,
        ocorrido_em="2026-12-05T10:05:00-03:00",
    )

    # 5. FULL item confirmed return VENDA_OK -> deducted, AVARIADA -> stays consumption
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="FULL-OK",
            chave_item_externa="FULL-OK::1",
            data_venda="2026-12-04T12:00:00-03:00",
            canal=CanalLogistico.FULL,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=calca_m.id,
        )
    )
    inv.confirm_return(
        chave_item_externa="FULL-OK::1",
        tipo_retorno=TipoRetorno.VENDA_OK,
        ocorrido_em="2026-12-06T12:00:00-03:00",
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="FULL-AV",
            chave_item_externa="FULL-AV::1",
            data_venda="2026-12-04T13:00:00-03:00",
            canal=CanalLogistico.FULL,
            quantidade_pedida=3,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            produto_id=calca_m.id,
        )
    )
    inv.confirm_return(
        chave_item_externa="FULL-AV::1",
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-06T13:00:00-03:00",
    )

    rows = rep.extract_daily_demand()
    by_key = {(r.data, r.produto_id, r.canal): r for r in rows}

    # Pre-cutoff local SP date check
    pre_cutoff_full = by_key[(date(2026, 11, 15), calca_p.id, CanalLogistico.FULL)]
    assert pre_cutoff_full.demanda_liquida == pre_cutoff_full.demanda_pre_corte == 2
    assert by_key[(date(2026, 11, 20), calca_m.id, CanalLogistico.CASA)].demanda_liquida == 2

    # Cancelled pre-dispatch must not appear
    assert (date(2026, 12, 2), calca_p.id, CanalLogistico.CASA) not in by_key

    # Mixed return on Dec 03: gross=4, VENDA_OK=1 (not double-counted!), AVARIADA stays consumption -> net=3
    dec03 = by_key[(date(2026, 12, 3), calca_p.id, CanalLogistico.CASA)]
    assert dec03.demanda_bruta == 4
    assert dec03.devolucoes_ok == 1
    assert dec03.demanda_liquida == 3

    # Full Dec 04 calca_m: gross=5, VENDA_OK=2, AVARIADA=3 stays -> net=3
    dec04 = by_key[(date(2026, 12, 4), calca_m.id, CanalLogistico.FULL)]
    assert dec04.demanda_bruta == 5
    assert dec04.devolucoes_ok == 2
    assert dec04.demanda_liquida == 3

    # Reversing the VENDA_OK return receipt restores net=4!
    receipts = inv.list_return_receipts(item_pedido_id=item_ret.id)
    ok_rec = next(r for r in receipts if r["tipo_retorno"] == "VENDA_OK")
    inv.reverse_movement(
        movimentacao_id=int(ok_rec["movimento_id"]),
        motivo="Conferência incorreta",
        ocorrido_em="2026-12-06T16:00:00-03:00",
    )
    rows_after_rev = rep.extract_daily_demand()
    by_key_after = {(r.data, r.produto_id, r.canal): r for r in rows_after_rev}
    assert by_key_after[(date(2026, 12, 3), calca_p.id, CanalLogistico.CASA)].demanda_liquida == 4

    # Historical pre-cutoff sales must NEVER invent availability
    avail_pre = rep.build_daily_availability(
        start_date=date(2026, 11, 15),
        end_date=date(2026, 11, 20),
    )
    assert all(r.status_casa == StatusDisponibilidade.DESCONHECIDO for r in avail_pre[calca_p.id])
    assert all(r.status_casa == StatusDisponibilidade.DESCONHECIDO for r in avail_pre[calca_m.id])


def test_forecasting_censored_ewma_shrinkage_share_and_deterministic_bootstrap() -> None:
    ref = date(2026, 12, 30)

    # 1. Censored EWMA ignores RUPTURA_CONFIRMADA and DESCONHECIDO
    obs = [
        (date(2026, 12, 1), 0.0, False),  # DESCONHECIDO
        (date(2026, 12, 2), 2.0, True),   # DISPONIVEL
        (date(2026, 12, 3), 0.0, False),  # RUPTURA_CONFIRMADA
        (date(2026, 12, 4), 2.0, True),   # DISPONIVEL
        (date(2026, 12, 5), 0.0, False),  # RUPTURA_CONFIRMADA
    ]
    rate, n_avail = compute_censored_ewma(obs, reference_date=date(2026, 12, 5))
    assert n_avail == 2
    assert rate == pytest.approx(2.0)

    # 2. Simultaneous share & hierarchical shrinkage (modelo, cor) x size curve
    pts_m: list[DailyDemandPoint] = []
    pts_g: list[DailyDemandPoint] = []
    pts_other_g: list[DailyDemandPoint] = []
    pts_other_m: list[DailyDemandPoint] = []
    for i in range(20):
        d = date(2026, 12, 1) + timedelta(days=i)
        if i < 10:
            # Simultaneous availability: Full=3, Casa=1 (share_full = 0.75)
            pts_m.append(
                DailyDemandPoint(d, 1, 3, StatusDisponibilidade.DISPONIVEL, StatusDisponibilidade.DISPONIVEL)
            )
        else:
            # Full stocked out! Buyers shift to Casa=4, Full=0 -> must NOT distort share_full=0.75!
            pts_m.append(
                DailyDemandPoint(d, 4, 0, StatusDisponibilidade.DISPONIVEL, StatusDisponibilidade.RUPTURA_CONFIRMADA)
            )
        pts_other_m.append(
            DailyDemandPoint(d, 1, 1, StatusDisponibilidade.DISPONIVEL, StatusDisponibilidade.DISPONIVEL)
        )
        pts_other_g.append(
            DailyDemandPoint(d, 2, 2, StatusDisponibilidade.DISPONIVEL, StatusDisponibilidade.DISPONIVEL)
        )

    # Low-sample SKU (same modelo/cor as pts_m, size G, only 1 available day with 0 sales)
    pts_g.append(
        DailyDemandPoint(date(2026, 12, 20), 0, 0, StatusDisponibilidade.DISPONIVEL, StatusDisponibilidade.DISPONIVEL)
    )

    skus = [
        SkuForecastInput(1, "SK-PRETO-M", "Calça Preta M", modelo="SKINNY", cor="PRETA", tamanho="M", has_full_channel=True, daily_points=tuple(pts_m)),
        SkuForecastInput(2, "SK-PRETO-G", "Calça Preta G", modelo="SKINNY", cor="PRETA", tamanho="G", has_full_channel=True, daily_points=tuple(pts_g)),
        SkuForecastInput(3, "SK-AZUL-M", "Calça Azul M", modelo="SKINNY", cor="AZUL", tamanho="M", has_full_channel=True, daily_points=tuple(pts_other_m)),
        SkuForecastInput(4, "SK-AZUL-G", "Calça Azul G", modelo="SKINNY", cor="AZUL", tamanho="G", has_full_channel=True, daily_points=tuple(pts_other_g)),
    ]
    summaries, _ = forecast_catalog_demand(skus, reference_date=date(2026, 12, 20))

    # Simultaneous share preserved at 0.75 despite 10 Full-stockout days!
    assert summaries[1].share_full == pytest.approx(0.75, rel=1e-3)
    assert summaries[1].base_share == "SIMULTANEA_SKU"
    assert summaries[1].dias_ruptura_full == 10

    # Shrinkage borrows from (SKINNY, PRETA) and size G curve (> 0 despite 0 own sales)
    assert summaries[2].taxa_diaria_ajustada > 1.5
    assert summaries[2].share_full == pytest.approx(0.75, rel=1e-3)

    # 3. Deterministic P80 / P90 block bootstrap
    daily_obs = [1.0, 2.0, 0.0, 3.0, 1.0, 4.0, 2.0, 0.0, 2.0, 1.0, 5.0, 1.0, 2.0, 3.0]
    rates = [2.0] * 14
    q80_a = bootstrap_discrete_quantile(daily_obs, rates, quantile=0.80, seed_key="sku1|14|NORMAL")
    q80_b = bootstrap_discrete_quantile(daily_obs, rates, quantile=0.80, seed_key="sku1|14|NORMAL")
    q90 = bootstrap_discrete_quantile(daily_obs, rates, quantile=0.90, seed_key="sku1|14|CONSERVADOR")
    assert q80_a == q80_b
    assert isinstance(q80_a, int) and isinstance(q90, int)
    assert q90 >= q80_a >= 28


def test_replenishment_transit_lost_sales_alert_home_cap_and_echelon(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    # Set clean config: lead Full=12, ciclo Full=7, lead forn=5, ciclo compra=7, reserva=2
    inv.update_replenishment_config(
        lead_time_full_dias=12,
        ciclo_reposicao_full_dias=7,
        lead_time_fornecedor_dias=5,
        ciclo_compra_dias=7,
        reserva_minima_casa=2,
        horizonte_padrao_semanas=2,
        nivel_seguranca_padrao=NivelSeguranca.NORMAL,
    )

    p = inv.register_product(
        codigo_interno="CALCA-TOP-M",
        nome="Calça Top M",
        modelo="TOP",
        cor="PRETA",
        tamanho="M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=p.id,
        valor="MLB-TOP",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=p.id,
        valor="TOP-M",
    )

    # Day 1 = 2026-12-01 opening with 20 units in Casa; send 8 in shipment REM-1 (leaving 12 in Casa)
    inv.record_opening(
        abertura_em="2026-12-01T08:00:00-03:00",
        physical_counts=[(p.id, 20)],
    )
    inv.create_shipment(
        codigo="REM-1",
        itens=[ShipmentItemInput(produto_id=p.id, quantidade_enviada=8, codigo_ml="MLB-TOP")],
        enviada_em="2026-12-01T09:00:00-03:00",
    )

    # Days 1..8: Full lot has 2 aptas, entrada_pendente=3 (divergent from remessa=8!), em_transferencia=2
    # -> reconciled Full transit = max(8, 3) + 2 = 10, divergencia_transito_full = True!
    # Record 2 Full sales/day and 0 Casa sales on Dec 01..Dec 08 (simultaneous DISPONIVEL!)
    for i in range(8):
        d_str = (date(2026, 12, 1) + timedelta(days=i)).isoformat()
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo=f"full_{i}.xlsx",
                arquivo_hash=f"full_hash_{i}",
                referencia_em=f"{d_str}T10:00:00-03:00",
                total_linhas_lidas=1,
                entries=(
                    FullPositionEntry(
                        codigo_ml="MLB-TOP",
                        aptas_venda=2,
                        entrada_pendente=3,
                        em_transferencia=2,
                    ),
                ),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )
        inv.sync_order_item(
            OrderItemInput(
                numero_venda=f"V-FULL-{i}-A",
                chave_item_externa=f"V-FULL-{i}-A::1",
                data_venda=f"{d_str}T12:00:00-03:00",
                canal=CanalLogistico.FULL,
                quantidade_pedida=2,
                estado_alvo=EstadoEstoqueItem.ENTREGUE,
                produto_id=p.id,
            )
        )

    plan_today = date(2026, 12, 8)
    plan1 = rep.generate_plan(today=plan_today)
    item1 = next(it for it in plan1.itens if it.produto_id == p.id)

    # Transit reconciliation + divergence flag
    assert item1.remessas_pendentes == 8
    assert item1.full_entrada_pendente == 3
    assert item1.full_em_transferencia == 2
    assert item1.transito_full_reconciliado == 10
    assert item1.divergencia_transito_full is True
    assert item1.divergencia_transito_detalhe is not None

    # Alert: Full has only 2 aptas at 2/day -> hits 0 on day 1 before arrival of transit -> alerta=True!
    assert item1.risco_ruptura_antes_chegada is True
    assert item1.dias_ate_zerar_full is not None and item1.dias_ate_zerar_full < 12

    # Lost sales check: projected stock at arrival >= 0 and need only covers post-arrival window (14 days for 2 weeks)
    assert item1.estoque_full_projetado_chegada >= 0
    assert item1.horizonte_full_dias == 26  # 12 + max(14, 7)
    assert item1.horizonte_compra_dias == 19  # 5 + max(14, 7)
    assert rep.generate_plan(today=plan_today, horizonte_semanas=1).itens[0].horizonte_full_dias == 19
    assert item1.necessidade_full > 0
    # Casa livre = 12, reserva = 2 -> max sendable today = 10
    assert item1.casa_disponivel_livre == 12
    assert item1.enviar_hoje == min(item1.necessidade_full, 10)
    assert item1.falta_para_completar_full == max(0, item1.necessidade_full - item1.enviar_hoje)
    without_reserve = rep.generate_plan(today=plan_today, reserva_minima_casa=0).itens[0]
    assert without_reserve.alvo_echelon_compra == item1.alvo_echelon_compra
    assert without_reserve.sugestao_compra == item1.sugestao_compra

    # Explanations in plain Portuguese
    assert item1.explicacao_demanda
    assert item1.explicacao_full
    assert item1.explicacao_compra
    assert "peça" in item1.explicacao_resumo.lower()

    # Echelon invariant 1: sending 6 pieces from Casa to Full keeps estoque_echelon invariant!
    # Wait: make Full entrada_pendente=0 so rem_pendentes (8+6=14) drives max(rem, ent)=14
    echelon_before = item1.estoque_echelon
    inv.create_shipment(
        codigo="REM-2",
        itens=[ShipmentItemInput(produto_id=p.id, quantidade_enviada=6, codigo_ml="MLB-TOP")],
        enviada_em="2026-12-08T14:00:00-03:00",
    )
    plan2 = rep.generate_plan(today=plan_today)
    item2 = next(it for it in plan2.itens if it.produto_id == p.id)
    assert item2.casa_disponivel_livre == 6  # 12 - 6
    assert item2.transito_full_reconciliado == 16  # max(14, 3) + 2
    assert item2.estoque_echelon == echelon_before  # 6 + 0 + 2 + 16 == 12 + 0 + 2 + 10 == 24!
    assert item2.necessidade_full < item1.necessidade_full
    assert item1.sugestao_compra <= item2.sugestao_compra <= item1.sugestao_compra + 2

    # Echelon invariant 2: creating a supplier purchase EM_CAMINHO reduces sugestao_compra
    compra_qty = max(1, item2.sugestao_compra)
    compra = inv.create_supplier_purchase(
        produto_id=p.id,
        quantidade=compra_qty,
        pedido_em="2026-12-08T15:00:00-03:00",
    )
    plan3 = rep.generate_plan(today=plan_today)
    item3 = next(it for it in plan3.itens if it.produto_id == p.id)
    assert item3.compras_em_caminho == compra_qty
    assert item3.estoque_echelon == echelon_before + compra_qty
    assert item3.sugestao_compra == 0

    # Echelon invariant 3: confirming supplier purchase receipt keeps estoque_echelon invariant
    inv.confirm_supplier_purchase_receipt(
        compra_id=compra.id,
        recebida_em="2026-12-08T17:00:00-03:00",
    )
    plan4 = rep.generate_plan(today=plan_today)
    item4 = next(it for it in plan4.itens if it.produto_id == p.id)
    assert item4.compras_em_caminho == 0
    assert item4.casa_disponivel_livre == 6 + compra_qty
    assert item4.estoque_echelon == item3.estoque_echelon
    assert item4.sugestao_compra == 0

    # Determinism check
    plan4_repeat = rep.generate_plan(today=plan_today)
    item4_repeat = next(it for it in plan4_repeat.itens if it.produto_id == p.id)
    assert item4_repeat == item4

    # Verify zero heavy scientific dependencies were imported
    for forbidden in ("pandas", "scipy", "sklearn"):
        assert forbidden not in sys.modules


def test_unobserved_and_stockout_days_stay_out_of_exposure() -> None:
    available = StatusDisponibilidade.DISPONIVEL
    stockout = StatusDisponibilidade.RUPTURA_CONFIRMADA
    unknown = StatusDisponibilidade.DESCONHECIDO
    start = date(2026, 11, 1)
    points = (
        DailyDemandPoint(start, 2, 0, unknown, unknown, demanda_pre_corte=2),
        DailyDemandPoint(start + timedelta(days=1), 50, 50, stockout, stockout),
        *(DailyDemandPoint(start + timedelta(days=3 + 2 * i), 1, 3, available, available)
          for i in range(7)),
    )
    reference = start + timedelta(days=16)
    summary_by_id, profile = forecast_catalog_demand(
        [SkuForecastInput(1, "CALCA", "Calça", has_full_channel=True, daily_points=points)],
        reference_date=reference,
    )
    summary = summary_by_id[1]
    assert summary.dias_disponiveis_total == summary.dias_disponiveis_simultaneos == 7
    assert summary.dias_ruptura_full == 1
    assert summary.taxa_diaria_bruta == pytest.approx(4)
    assert summary.share_full == pytest.approx(0.75)
    p80, _, method = forecast_horizon_quantile(
        summary, channel="TOTAL", start_date=reference, horizon_days=14,
        nivel_seguranca=NivelSeguranca.NORMAL, profile=profile,
    )
    p90, _, _ = forecast_horizon_quantile(
        summary, channel="TOTAL", start_date=reference, horizon_days=14,
        nivel_seguranca=NivelSeguranca.CONSERVADOR, profile=profile,
    )
    assert method == "QUANTIL_DISCRETO"
    assert p90 >= p80


def test_pre_cutoff_sales_inform_prior_without_confirming_stock() -> None:
    unknown = StatusDisponibilidade.DESCONHECIDO
    old_sale = DailyDemandPoint(date(2026, 11, 20), 4, 0, unknown, unknown, demanda_pre_corte=4)
    recent_sale = DailyDemandPoint(date(2026, 11, 25), 100, 0, unknown, unknown)
    summary_by_id, _ = forecast_catalog_demand(
        [SkuForecastInput(1, "CALCA", "Calça", daily_points=(old_sale, recent_sale))],
        reference_date=date(2026, 12, 1),
    )
    summary = summary_by_id[1]
    assert summary.dias_disponiveis_total == 0
    assert summary.taxa_diaria_bruta == 0
    assert summary.base_previsao == "HISTORICO_PRE_CORTE"
    assert summary.taxa_diaria_ajustada > 0.1
    assert summary.taxa_diaria_ajustada < 0.2


def test_pre_cutoff_prior_is_not_halved_by_zero_post_opening_peers() -> None:
    unknown = StatusDisponibilidade.DESCONHECIDO
    available = StatusDisponibilidade.DISPONIVEL
    pre_pts = tuple(
        DailyDemandPoint(date(2026, 11, 13) + timedelta(days=i), 1, 0, unknown, unknown, demanda_pre_corte=1)
        for i in range(28)
    )
    peer_zero_pts = tuple(
        DailyDemandPoint(date(2026, 12, 11) + timedelta(days=i), 0, 0, available, unknown)
        for i in range(5)
    )
    summaries, _ = forecast_catalog_demand(
        [
            SkuForecastInput(1, "PRETA-G", "Calça Preta G", modelo="LEGGING", cor="PRETA", tamanho="G", daily_points=pre_pts),
            SkuForecastInput(2, "PRETA-M", "Calça Preta M", modelo="LEGGING", cor="PRETA", tamanho="M", daily_points=peer_zero_pts),
        ],
        reference_date=date(2026, 12, 15),
        pre_cutoff_end=date(2026, 12, 10),
    )
    assert summaries[1].base_previsao == "HISTORICO_PRE_CORTE"
    assert summaries[1].taxa_diaria_ajustada == pytest.approx(1.0)


def test_unimported_post_opening_days_do_not_inject_zero_sales(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p1 = inv.register_product(codigo_interno="PRETA-G", nome="Calça Preta G", modelo="LEGGING", cor="PRETA", tamanho="G")
    p2 = inv.register_product(codigo_interno="AZUL-M", nome="Calça Azul M", modelo="LEGGING", cor="AZUL", tamanho="M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, produto_id=p1.id, valor="SKU-PRETA-G")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, produto_id=p2.id, valor="SKU-AZUL-M")

    # Opening on Dec 11 with physical stock in Casa
    inv.record_opening(
        abertura_em="2026-12-11T09:00:00-03:00",
        physical_counts=[(p1.id, 5), (p2.id, 5)],
    )

    # Import VENDAS_BR ending on Dec 10 (56 pre-cutoff Casa units over 28 days => 2.0/day)
    rows = tuple(
        ParsedVendasBrRow(
            row_number=i + 1,
            numero_venda=f"V-PRE-{i}",
            chave_item_externa=f"K-PRE-{i}",
            data_venda=f"{(date(2026, 11, 13) + timedelta(days=i)).isoformat()}T12:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            sku_bruto="SKU-PRETA-G",
            data_evento_efetivo=f"{(date(2026, 11, 13) + timedelta(days=i)).isoformat()}T12:00:00-03:00",
        )
        for i in range(28)
    )
    imp.confirm_parsed_report(
        ParsedVendasBrReport(
            nome_arquivo="vendas_pre.xlsx",
            arquivo_hash="hash_vendas_pre_10",
            data_referencia="2026-12-10T14:00:00-03:00",
            periodo_inicio="2026-11-13T12:00:00-03:00",
            periodo_fim="2026-12-10T14:00:00-03:00",
            total_linhas_lidas=28,
            pacotes_pai_ignorados=0,
            items=rows,
        )
    )

    plan_stale = rep.generate_plan(today=date(2026, 12, 15))
    item_p1 = next(it for it in plan_stale.itens if it.produto_id == p1.id)
    item_p2 = next(it for it in plan_stale.itens if it.produto_id == p2.id)
    assert item_p1.dias_disponiveis_total == 0
    assert item_p2.dias_disponiveis_total == 0
    assert item_p1.taxa_diaria_total == pytest.approx(2.0)

    # Now import a fresh VENDAS_BR covering through Dec 15 -> post-opening days enter observed availability
    imp.confirm_parsed_report(
        ParsedVendasBrReport(
            nome_arquivo="vendas_pos.xlsx",
            arquivo_hash="hash_vendas_pos_15",
            data_referencia="2026-12-15T12:00:00-03:00",
            periodo_inicio="2026-12-11T09:00:00-03:00",
            periodo_fim="2026-12-15T12:00:00-03:00",
            total_linhas_lidas=1,
            pacotes_pai_ignorados=0,
            items=(
                ParsedVendasBrRow(
                    row_number=1,
                    numero_venda="V-POS-1",
                    chave_item_externa="K-POS-1",
                    data_venda="2026-12-15T11:00:00-03:00",
                    canal=CanalLogistico.CASA,
                    quantidade_pedida=2,
                    estado_alvo=EstadoEstoqueItem.DESPACHADO,
                    sku_bruto="SKU-PRETA-G",
                    dispatch_evidence=True,
                    despachado_em="2026-12-15T11:00:00-03:00",
                    data_evento_efetivo="2026-12-15T11:00:00-03:00",
                ),
            ),
        )
    )
    plan_fresh = rep.generate_plan(today=date(2026, 12, 15))
    item_p1_fresh = next(it for it in plan_fresh.itens if it.produto_id == p1.id)
    assert item_p1_fresh.dias_disponiveis_total >= 5


def test_zero_casa_stock_suggests_purchase_even_when_full_has_excess_stock(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p = inv.register_product(codigo_interno="PRETA-G", nome="Calça Preta G", modelo="LEGGING", cor="PRETA", tamanho="G")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p.id, valor="MLB-PRETA-G")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, produto_id=p.id, valor="SKU-PRETA-G")

    # Opening on Dec 01 with 30 in Casa; keep Casa available all 14 days while selling 1/day Casa and 1/day Full
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(p.id, 30)])
    venda_rows: list[ParsedVendasBrRow] = []
    for i in range(14):
        d_str = (date(2026, 12, 1) + timedelta(days=i)).isoformat()
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo=f"full_cf_{i}.xlsx",
                arquivo_hash=f"hash_cf_{i}",
                referencia_em=f"{d_str}T09:00:00-03:00",
                total_linhas_lidas=1,
                entries=(FullPositionEntry(codigo_ml="MLB-PRETA-G", aptas_venda=40),),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )
        venda_rows.append(
            ParsedVendasBrRow(
                row_number=2 * i + 1,
                numero_venda=f"C-CF-{i}",
                chave_item_externa=f"KC-CF-{i}",
                data_venda=f"{d_str}T12:00:00-03:00",
                canal=CanalLogistico.CASA,
                quantidade_pedida=1,
                estado_alvo=EstadoEstoqueItem.DESPACHADO,
                sku_bruto="SKU-PRETA-G",
                dispatch_evidence=True,
                despachado_em=f"{d_str}T12:00:00-03:00",
                data_evento_efetivo=f"{d_str}T12:00:00-03:00",
            )
        )
        venda_rows.append(
            ParsedVendasBrRow(
                row_number=2 * i + 2,
                numero_venda=f"F-CF-{i}",
                chave_item_externa=f"KF-CF-{i}",
                data_venda=f"{d_str}T13:00:00-03:00",
                canal=CanalLogistico.FULL,
                quantidade_pedida=1,
                estado_alvo=EstadoEstoqueItem.ENTREGUE,
                sku_bruto="SKU-PRETA-G",
                data_evento_efetivo=f"{d_str}T13:00:00-03:00",
            )
        )
    imp.confirm_parsed_report(
        ParsedVendasBrReport(
            nome_arquivo="vendas_cf_14d.xlsx",
            arquivo_hash="hash_vendas_cf_14d",
            data_referencia="2026-12-14T23:00:00-03:00",
            periodo_inicio="2026-12-01T12:00:00-03:00",
            periodo_fim="2026-12-14T23:00:00-03:00",
            total_linhas_lidas=len(venda_rows),
            pacotes_pai_ignorados=0,
            items=tuple(venda_rows),
        )
    )

    # Zero out remaining Casa physical balance on Dec 15 (remaining 16 units shipped out / lost -> 0 in Casa),
    # while Full still has 40 aptas.
    inv.record_physical_count(
        produto_id=p.id,
        quantidade_contada=0,
        motivo="Zerando Casa para simular ruptura em Casa com sobra no Full",
        ocorrido_em="2026-12-15T08:00:00-03:00",
    )

    plan = rep.generate_plan(today=date(2026, 12, 15))
    item = next(it for it in plan.itens if it.produto_id == p.id)
    assert item.casa_disponivel == 0
    assert item.full_aptas == 40
    assert item.falta_para_completar_full == 0
    assert item.alvo_casa_compra > 0
    assert item.sugestao_compra == item.alvo_casa_compra
    assert "não atende vendas de Casa" in item.frase_compra
    assert "Canal Casa" in item.explicacao_compra

    # Supplier purchase EM_CAMINHO covers Casa suggestion and preserves invariant on arrival
    compra = inv.create_supplier_purchase(
        produto_id=p.id,
        quantidade=item.sugestao_compra,
        pedido_em="2026-12-15T09:00:00-03:00",
    )
    plan_ordered = rep.generate_plan(today=date(2026, 12, 15))
    item_ordered = next(it for it in plan_ordered.itens if it.produto_id == p.id)
    assert item_ordered.sugestao_compra == 0

    inv.confirm_supplier_purchase_receipt(compra_id=compra.id, recebida_em="2026-12-15T10:00:00-03:00")
    plan_received = rep.generate_plan(today=date(2026, 12, 15))
    item_received = next(it for it in plan_received.itens if it.produto_id == p.id)
    assert item_received.casa_disponivel == item.alvo_casa_compra
    assert 0 < item_received.sugestao_compra < item.sugestao_compra

    # Covering the L_forn consumption now enabled by early receipt drives suggestion to zero
    compra2 = inv.create_supplier_purchase(
        produto_id=p.id,
        quantidade=item_received.sugestao_compra,
        pedido_em="2026-12-15T11:00:00-03:00",
    )
    inv.confirm_supplier_purchase_receipt(compra_id=compra2.id, recebida_em="2026-12-15T12:00:00-03:00")
    plan_covered = rep.generate_plan(today=date(2026, 12, 15))
    item_covered = next(it for it in plan_covered.itens if it.produto_id == p.id)
    assert item_covered.sugestao_compra == 0


def test_full_horizon_scales_with_selected_weeks(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p = inv.register_product(codigo_interno="TOP-M", nome="Calça Top M", modelo="TOP", cor="PRETA", tamanho="M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p.id, valor="MLB-TOP-M")
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(p.id, 40)])

    for i in range(14):
        d_str = (date(2026, 12, 1) + timedelta(days=i)).isoformat()
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo=f"full_w_{i}.xlsx",
                arquivo_hash=f"hash_w_{i}",
                referencia_em=f"{d_str}T09:00:00-03:00",
                total_linhas_lidas=1,
                entries=(FullPositionEntry(codigo_ml="MLB-TOP-M", aptas_venda=10),),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )
        inv.sync_order_item(
            OrderItemInput(
                numero_venda=f"F-W-{i}",
                chave_item_externa=f"KF-W-{i}",
                data_venda=f"{d_str}T12:00:00-03:00",
                canal=CanalLogistico.FULL,
                quantidade_pedida=2,
                estado_alvo=EstadoEstoqueItem.ENTREGUE,
                produto_id=p.id,
            )
        )

    plan_1w = rep.generate_plan(today=date(2026, 12, 15), horizonte_semanas=1)
    plan_2w = rep.generate_plan(today=date(2026, 12, 15), horizonte_semanas=2)
    it1 = next(it for it in plan_1w.itens if it.produto_id == p.id)
    it2 = next(it for it in plan_2w.itens if it.produto_id == p.id)

    assert it1.horizonte_full_dias == 19  # 12 + max(7, 7)
    assert it2.horizonte_full_dias == 26  # 12 + max(14, 7)
    assert it2.alvo_full_pos_chegada > it1.alvo_full_pos_chegada
    assert it2.necessidade_full > it1.necessidade_full


def test_dormant_pre_cutoff_sku_is_flagged_for_review_and_zeroed(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p = inv.register_product(codigo_interno="VP-G", nome="Calça Legging Verde Petróleo G", modelo="Legging", cor="VERDE PETROLEO", tamanho="G")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, produto_id=p.id, valor="SKU-VP-G")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p.id, valor="MLB-VP-G")
    inv.record_opening(abertura_em="2026-12-11T08:00:00-03:00", physical_counts=[(p.id, 3)])

    # Sales only up to Jul 07 (~156 days dormant before Dec 10 cutoff)
    rows = tuple(
        ParsedVendasBrRow(
            row_number=i + 1,
            numero_venda=f"V-VP-{i}",
            chave_item_externa=f"K-VP-{i}",
            data_venda=f"{(date(2026, 6, 1) + timedelta(days=i)).isoformat()}T12:00:00-03:00",
            canal=CanalLogistico.CASA if i % 2 == 0 else CanalLogistico.FULL,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.ENTREGUE,
            sku_bruto="SKU-VP-G",
            data_evento_efetivo=f"{(date(2026, 6, 1) + timedelta(days=i)).isoformat()}T12:00:00-03:00",
        )
        for i in range(37)
    )
    imp.confirm_parsed_report(
        ParsedVendasBrReport(
            nome_arquivo="vendas_vp.xlsx",
            arquivo_hash="hash_vendas_vp",
            data_referencia="2026-12-10T14:00:00-03:00",
            periodo_inicio="2026-06-01T12:00:00-03:00",
            periodo_fim="2026-12-10T14:00:00-03:00",
            total_linhas_lidas=len(rows),
            pacotes_pai_ignorados=0,
            items=rows,
        )
    )

    plan = rep.generate_plan(today=date(2026, 12, 15))
    it = next(x for x in plan.itens if x.produto_id == p.id)
    assert it.base_previsao == "SEM_VENDAS_RECENTES"
    assert it.dias_sem_venda_pre_corte is not None and it.dias_sem_venda_pre_corte >= 150
    assert it.taxa_diaria_total == 0.0
    assert it.sugestao_compra == 0
    assert it.enviar_hoje == 0
    assert "revisar antes de repor" in it.explicacao_compra.lower()


def test_unilateral_pre_cutoff_protection_preserves_steady_channel_demand() -> None:
    unknown = StatusDisponibilidade.DESCONHECIDO
    pts: list[DailyDemandPoint] = []
    # First 90 days: steady 1 Casa + 2 Full per day (total 3/day)
    # Last 30 days before Dec 10: steady 1 Casa/day, Full drops to 0 (unobserved Full stockout)
    start = date(2026, 8, 12)
    for i in range(120):
        d = start + timedelta(days=i)
        casa_q = 1
        full_q = 2 if i < 90 else 0
        pts.append(DailyDemandPoint(d, casa_q, full_q, unknown, unknown, demanda_pre_corte=casa_q + full_q))

    summaries, _ = forecast_catalog_demand(
        [SkuForecastInput(1, "PRETO-G", "Calça Preta G", modelo="LEGGING", cor="PRETO", tamanho="G", has_full_channel=True, daily_points=tuple(pts))],
        reference_date=date(2026, 12, 15),
        pre_cutoff_end=date(2026, 12, 10),
    )
    assert summaries[1].taxa_diaria_ajustada >= 1.8


def test_single_simultaneous_day_and_short_block_bootstrap_safeguards() -> None:
    unknown = StatusDisponibilidade.DESCONHECIDO
    avail = StatusDisponibilidade.DISPONIVEL
    # Pre-cutoff: 20 Full + 20 Casa (share_full = 0.50); post-opening: ONLY 1 simultaneous day with 1 Casa, 0 Full
    pts = [
        DailyDemandPoint(date(2026, 11, 20) + timedelta(days=i), 2, 2, unknown, unknown, demanda_pre_corte=4)
        for i in range(10)
    ]
    pts.append(DailyDemandPoint(date(2026, 12, 11), 1, 0, avail, avail))

    summaries, profile = forecast_catalog_demand(
        [SkuForecastInput(1, "SK1", "Calça SK1", has_full_channel=True, daily_points=tuple(pts))],
        reference_date=date(2026, 12, 15),
        pre_cutoff_end=date(2026, 12, 10),
    )
    s = summaries[1]
    assert s.base_share == "SIMULTANEA_SKU"
    assert 0.30 < s.share_full < 0.70

    # Exactly 7 consecutive available days (1 block) must NOT trigger BOOTSTRAP_BLOCOS_7
    pts7 = tuple(DailyDemandPoint(date(2026, 12, 1) + timedelta(days=i), 1, 1, avail, avail) for i in range(7))
    sums7, prof7 = forecast_catalog_demand(
        [SkuForecastInput(2, "SK7", "Calça SK7", has_full_channel=True, daily_points=pts7)],
        reference_date=date(2026, 12, 7),
    )
    q80, _, method = forecast_horizon_quantile(
        sums7[2], channel="TOTAL", start_date=date(2026, 12, 7), horizon_days=14,
        nivel_seguranca=NivelSeguranca.NORMAL, profile=prof7,
    )
    q90, _, _ = forecast_horizon_quantile(
        sums7[2], channel="TOTAL", start_date=date(2026, 12, 7), horizon_days=14,
        nivel_seguranca=NivelSeguranca.CONSERVADOR, profile=prof7,
    )
    assert method == "QUANTIL_DISCRETO"
    assert q90 >= q80


def test_casa_purchase_deducts_enviar_hoje_and_counts_in_transit_once(tmp_path: Path) -> None:
    db_path = _setup_db(tmp_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    rep = ReplenishmentService(db_path)

    p = inv.register_product(codigo_interno="DUPLA-M", nome="Calça Legging Preta M", modelo="Legging", cor="PRETA", tamanho="M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, produto_id=p.id, valor="MLB-DUPLA-M")

    # 14 days of steady 1/day Casa and 1/day Full, ending with 10 units in Casa and 0 in Full
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(p.id, 24)])
    for i in range(14):
        d_str = (date(2026, 12, 1) + timedelta(days=i)).isoformat()
        imp.confirm_parsed_report(
            ParsedEstoqueFullReport(
                nome_arquivo=f"f_d_{i}.xlsx",
                arquivo_hash=f"h_d_{i}",
                referencia_em=f"{d_str}T09:00:00-03:00",
                total_linhas_lidas=1,
                entries=(FullPositionEntry(codigo_ml="MLB-DUPLA-M", aptas_venda=10 if i < 13 else 0),),
            ),
            abrangencia=AbrangenciaLoteFull.COMPLETO,
        )
        inv.sync_order_item(
            OrderItemInput(
                numero_venda=f"CD-{i}", chave_item_externa=f"KCD-{i}",
                data_venda=f"{d_str}T12:00:00-03:00", canal=CanalLogistico.CASA,
                quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.DESPACHADO,
                produto_id=p.id, despachado_em=f"{d_str}T12:00:00-03:00",
            )
        )
        inv.sync_order_item(
            OrderItemInput(
                numero_venda=f"FD-{i}", chave_item_externa=f"KFD-{i}",
                data_venda=f"{d_str}T13:00:00-03:00", canal=CanalLogistico.FULL,
                quantidade_pedida=1, estado_alvo=EstadoEstoqueItem.ENTREGUE,
                produto_id=p.id,
            )
        )

    plan = rep.generate_plan(today=date(2026, 12, 15))
    it = next(x for x in plan.itens if x.produto_id == p.id)
    assert it.casa_disponivel == 10
    assert it.enviar_hoje == 10
    assert it.falta_para_completar_full > 0
    assert it.sugestao_compra == it.alvo_casa_compra + it.falta_para_completar_full
    assert "Inclui" not in it.explicacao_compra and "completar o envio ao Full" in it.explicacao_compra

    # A supplier purchase larger than alvo_casa_compra offsets falta_para_completar_full without double counting
    inv.create_supplier_purchase(
        produto_id=p.id,
        quantidade=it.alvo_casa_compra + 3,
        pedido_em="2026-12-15T10:00:00-03:00",
    )
    plan2 = rep.generate_plan(today=date(2026, 12, 15))
    it2 = next(x for x in plan2.itens if x.produto_id == p.id)
    assert it2.sugestao_compra == max(0, it.sugestao_compra - (it.alvo_casa_compra + 3))
