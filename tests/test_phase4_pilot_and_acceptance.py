"""Phase 4 acceptance tests: all 7 Section 8 scenarios, Pilot vs Real separation, and isolated restore validation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from io import BytesIO
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.cli.main import main as cli_main
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.adapters.web.paths import APP_DIR_NAME, PILOT_DIR_NAME, resolve_data_dir, resolve_db_path
from ml_inventory.application.backups import BackupService
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    ModoBase,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoRecebimento,
    TipoRetorno,
)
from ml_inventory.domain.errors import MigrationError, ValidationError
from ml_inventory.domain.models import KitComponentSpec, ShipmentItemInput


def _vendas_xlsx(path: Path, rows: list[dict[str, object]], *, banner: str | None = None) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["Relatório de vendas"])
    ws.append([banner or "Status das suas vendas em 9 de dezembro de 2026, às 12:00 hs."])
    ws.append(["Vendas", None, None, None, None, None, None, None, "Anúncios", None, None, None, "Compradores", None, "Envios"])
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
                r.get("deposito", " "),
                r.get("estado", ""),
                r.get("descricao_status", ""),
                r.get("pacote_diversos", "Não"),
                r.get("pertence_kit", "Não"),
                r.get("unidades", ""),
                r.get("sku", ""),
                r.get("anuncio_id", ""),
                r.get("titulo_anuncio", "Calça Sintética"),
                r.get("variacao", ""),
                "COMPRADOR_SINTETICO",
                "000.000.000-00",
                r.get("forma_entrega", " "),
                r.get("data_a_caminho", ""),
                r.get("data_entrega", ""),
            ]
        )
    wb.save(path)
    return path


def _full_xlsx(path: Path, entries: list[dict[str, object]], *, updated_banner: str) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resumo"
    ws.append(["Relatório geral de estoque"])
    ws.append([updated_banner])
    ws.append(
        [
            "Código ML",
            "SKU",
            "Anúncios com este produto",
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
                int(e.get("entrada_pendente", 0)),
                int(e.get("em_transferencia", 0)),
                int(e.get("devolvidas_comprador", 0)),
                int(e.get("aptas_venda", 0)),
                int(e.get("nao_aptas_venda", 0)),
                int(e.get("temporariamente_nao_aptas", 0)),
            ]
        )
    wb.save(path)
    return path


def _setup_pilot_base(tmp_path: Path) -> tuple[Path, InventoryService, ImportService, dict[str, int]]:
    db_path = tmp_path / "sec8_pilot.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    inv.ensure_initial_modo_base(ModoBase.PILOTO_TESTE)
    imp = ImportService(db_path)

    preto_m = inv.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Legging Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    azul_g = inv.register_product(
        codigo_interno="CALCA-AZUL-G",
        nome="Calça Jogger Azul G",
        modelo="Jogger",
        cor="AZUL",
        tamanho="G",
    )
    kit_2 = inv.register_kit(
        codigo_interno="KIT-2-PRETO-M",
        nome="Kit 2 Calças Pretas M",
        components=[
            KitComponentSpec(componente_produto_id=preto_m.id, quantidade=2, controla_estoque=True)
        ],
    )
    kit_faixa = inv.register_kit(
        codigo_interno="KIT-1-PRETO-M-FAIXA",
        nome="Kit 1 Calça Preta M + 1 Faixa",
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

    # Two distinct ads converging to the same physical PRETO M
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB1001",
        variacao="Preto | M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB1002",
        variacao="Cor: Preto | Tamanho: M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=preto_m.id,
        valor="MLC-PRETO-M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=azul_g.id,
        anuncio_id="MLB2001",
        variacao="Azul | G",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=azul_g.id,
        valor="MLC-AZUL-G",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=kit_2.id,
        valor="SKU-KIT-2",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=kit_faixa.id,
        valor="SKU-KIT-FAIXA",
    )

    inv.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(preto_m.id, 10), (azul_g.id, 6)],
    )
    return db_path, inv, imp, {
        "preto_m": preto_m.id,
        "azul_g": azul_g.id,
        "kit_2": kit_2.id,
        "kit_faixa": kit_faixa.id,
    }


# ---------------------------------------------------------------------------
# Section 8 Mandatory Scenarios (1 to 7) via XLSX + End-to-End Services
# ---------------------------------------------------------------------------


def test_sec8_scenario_1_explanation_10_to_6_via_xlsx_and_shipment(tmp_path: Path) -> None:
    """Cenário 1: Abertura 10, reserva 2 em anúncios distintos, despacho 2, envio 2 ao Full = 6; recebimento zera trânsito."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    # Step 1: Reserve 2 units in two different ads (MLB1001 and MLB1002) for the same PRETO M
    f_res = _vendas_xlsx(
        tmp_path / "s1_res.xlsx",
        [
            {
                "numero_venda": "S1-001",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            },
            {
                "numero_venda": "S1-002",
                "data_venda": "9 de dezembro de 2026 10:10 hs.",
                "deposito": "Loja",
                "estado": "Pronto para enviar",
                "unidades": 1,
                "anuncio_id": "MLB1002",
                "variacao": "Cor: Preto | Tamanho: M",
                "forma_entrega": "Mercado Envios",
            },
        ],
    )
    imp.confirm_xlsx_import(f_res)
    bal = inv.get_stock_balance(pm)
    assert (bal.fisico, bal.reservado, bal.disponivel, bal.em_transito_full) == (10, 2, 8, 0)

    # Step 2: Dispatch both via subsequent Vendas BR + send 2 to Full
    f_disp = _vendas_xlsx(
        tmp_path / "s1_disp.xlsx",
        [
            {
                "numero_venda": "S1-001",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 11:00 hs.",
            },
            {
                "numero_venda": "S1-002",
                "data_venda": "9 de dezembro de 2026 10:10 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 1,
                "anuncio_id": "MLB1002",
                "variacao": "Cor: Preto | Tamanho: M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 11:05 hs.",
                "data_entrega": "9 de dezembro de 2026 15:00 hs.",
            },
        ],
        banner="Status das suas vendas em 9 de dezembro de 2026, às 16:00 hs.",
    )
    imp.confirm_xlsx_import(f_disp)
    rem = inv.create_shipment(
        codigo="REM-S1",
        itens=[ShipmentItemInput(produto_id=pm, quantidade_enviada=2, codigo_ml="MLC-PRETO-M")],
        enviada_em="2026-12-09T16:30:00-03:00",
    )
    bal_mid = inv.get_stock_balance(pm)
    assert (bal_mid.fisico, bal_mid.reservado, bal_mid.disponivel, bal_mid.em_transito_full) == (6, 0, 6, 2)

    txt = inv.format_stock_explanation_text(inv.explain_stock(pm))
    assert "10 no início" in txt and "− 2 vendas" in txt and "− 2 envios ao Full" in txt and "= 6 em casa" in txt

    # Step 3: Confirm Full receipt zeroes transit
    inv.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=pm,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=2,
        recebido_em="2026-12-10T10:00:00-03:00",
    )
    bal_end = inv.get_stock_balance(pm)
    assert (bal_end.fisico, bal_end.em_transito_full) == (6, 0)


def test_sec8_scenario_2_kits_via_xlsx(tmp_path: Path) -> None:
    """Cenário 2: Kit 2 calças reduz 2 unidades; kit 1 calça + 1 faixa reduz 1 calça sem erro."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    f_kits = _vendas_xlsx(
        tmp_path / "s2_kits.xlsx",
        [
            {
                "numero_venda": "S2-KIT2",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "pertence_kit": "Sim",
                "unidades": 1,
                "sku": "SKU-KIT-2",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
            {
                "numero_venda": "S2-FAIXA",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "pertence_kit": "Sim",
                "unidades": 1,
                "sku": "SKU-KIT-FAIXA",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:35 hs.",
            },
        ],
    )
    res = imp.confirm_xlsx_import(f_kits)
    assert res.novos_aplicados == 2
    assert res.pendencias_abertas == 0
    assert inv.get_stock_balance(pm).fisico == 7  # 10 - 2 - 1


def test_sec8_scenario_3_opening_cutoff_mixed_xlsx(tmp_path: Path) -> None:
    """Cenário 3: Importação mista com pedido despachado antes do corte (só histórico) e pedido aberto no corte (reserva + baixa única)."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    f_mix = _vendas_xlsx(
        tmp_path / "s3_mix.xlsx",
        [
            {
                "numero_venda": "S3-PRE-HIST",
                "data_venda": "9 de dezembro de 2026 07:30 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 4,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 08:15 hs.",
                "data_entrega": "9 de dezembro de 2026 08:50 hs.",
            },
            {
                "numero_venda": "S3-PRE-OPEN",
                "data_venda": "9 de dezembro de 2026 08:30 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            },
        ],
    )
    imp.confirm_xlsx_import(f_mix)
    bal = inv.get_stock_balance(pm)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 2, 8)

    # Dispatch S3-PRE-OPEN -> deducts 2 once
    f_disp = _vendas_xlsx(
        tmp_path / "s3_disp.xlsx",
        [
            {
                "numero_venda": "S3-PRE-OPEN",
                "data_venda": "9 de dezembro de 2026 08:30 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:00 hs.",
            },
        ],
        banner="Status das suas vendas em 9 de dezembro de 2026, às 13:00 hs.",
    )
    imp.confirm_xlsx_import(f_disp)
    bal_after = inv.get_stock_balance(pm)
    assert (bal_after.fisico, bal_after.reservado, bal_after.disponivel) == (8, 0, 8)


def test_sec8_scenario_4_direct_jump_and_manual_dispatch_idempotency(tmp_path: Path) -> None:
    """Cenário 4: Salto direto (NOVO -> DESPACHADO) + confirmação manual depois reconfirmada por .xlsx sem duplicar baixa."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    f1 = _vendas_xlsx(
        tmp_path / "s4_1.xlsx",
        [
            {
                "numero_venda": "S4-JUMP",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:20 hs.",
            },
            {
                "numero_venda": "S4-MANUAL",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Status ambíguo desconhecido",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            },
        ],
    )
    res1 = imp.confirm_xlsx_import(f1)
    assert res1.pendencias_abertas == 1
    assert inv.get_stock_balance(pm).fisico == 8  # -2 from S4-JUMP

    pend = inv.list_pendencias(StatusPendencia.ABERTA)[0]
    imp.resolve_pending_dispatch(
        int(pend["id"]), dispatched=True, ocorrido_em="2026-12-09T11:00:00-03:00"
    )
    assert inv.get_stock_balance(pm).fisico == 7  # -1 manual

    # Later XLSX confirms S4-MANUAL as Entregue -> MUST NOT double-deduct!
    f2 = _vendas_xlsx(
        tmp_path / "s4_2.xlsx",
        [
            {
                "numero_venda": "S4-MANUAL",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 11:00 hs.",
                "data_entrega": "9 de dezembro de 2026 15:00 hs.",
            }
        ],
        banner="Status das suas vendas em 9 de dezembro de 2026, às 16:00 hs.",
    )
    imp.confirm_xlsx_import(f2)
    assert inv.get_stock_balance(pm).fisico == 7


def test_sec8_scenario_5_package_cart_logistics_inheritance(tmp_path: Path) -> None:
    """Cenário 5: Pacote com 2 itens onde só a linha-mãe traz a logística Full/Casa."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)

    f_pkg = _vendas_xlsx(
        tmp_path / "s5_pkg.xlsx",
        [
            {
                "numero_venda": "PKG-CASA",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "estado": "Pacote de 2 produtos",
                "pacote_diversos": " ",
                "forma_entrega": "Correios e pontos de envio",
            },
            {
                "numero_venda": "PKG-CASA-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "estado": "Etiqueta impressa",
                "pacote_diversos": "Sim",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
            },
            {
                "numero_venda": "PKG-CASA-2",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "estado": "Etiqueta impressa",
                "pacote_diversos": "Sim",
                "unidades": 2,
                "anuncio_id": "MLB2001",
                "variacao": "Azul | G",
            },
            {
                "numero_venda": "PKG-FULL",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "estado": "Pacote de 2 produtos",
                "pacote_diversos": " ",
                "forma_entrega": "Mercado Envios Full",
            },
            {
                "numero_venda": "PKG-FULL-1",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "estado": "Entregue",
                "pacote_diversos": "Sim",
                "unidades": 3,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
            },
            {
                "numero_venda": "PKG-FULL-2",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "estado": "Entregue",
                "pacote_diversos": "Sim",
                "unidades": 1,
                "anuncio_id": "MLB2001",
                "variacao": "Azul | G",
            },
        ],
    )
    res = imp.confirm_xlsx_import(f_pkg)
    assert res.pacotes_pai_ignorados == 2
    assert res.novos_aplicados == 4
    assert inv.get_stock_balance(ids["preto_m"]).reservado == 1
    assert inv.get_stock_balance(ids["preto_m"]).fisico == 10
    assert inv.get_stock_balance(ids["azul_g"]).reservado == 2
    assert inv.get_stock_balance(ids["azul_g"]).fisico == 6


def test_sec8_scenario_6_pre_cancel_and_damaged_return(tmp_path: Path) -> None:
    """Cenário 6: Cancelamento pré-despacho libera reserva; devolução avariada aumenta físico e indisponível mantendo disponível."""
    _, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    f1 = _vendas_xlsx(
        tmp_path / "s6_1.xlsx",
        [
            {
                "numero_venda": "S6-CANC",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            },
            {
                "numero_venda": "S6-RET",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
        ],
    )
    imp.confirm_xlsx_import(f1)
    assert (inv.get_stock_balance(pm).fisico, inv.get_stock_balance(pm).reservado) == (9, 2)

    f2 = _vendas_xlsx(
        tmp_path / "s6_2.xlsx",
        [
            {
                "numero_venda": "S6-CANC",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Cancelada",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            },
            {
                "numero_venda": "S6-RET",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Devolução em andamento",
                "unidades": 1,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
                "data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
        ],
        banner="Status das suas vendas em 9 de dezembro de 2026, às 14:00 hs.",
    )
    imp.confirm_xlsx_import(f2)
    bal_pre = inv.get_stock_balance(pm)
    assert (bal_pre.fisico, bal_pre.reservado, bal_pre.indisponivel, bal_pre.disponivel) == (9, 0, 0, 9)

    ret_item = next(
        it for it in inv.list_eligible_return_items() if it["numero_venda"] == "S6-RET"
    )
    inv.confirm_return(
        chave_item_externa=str(ret_item["chave_item_externa"]),
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-10T10:00:00-03:00",
        motivo="Costura rasgada",
    )
    bal_after = inv.get_stock_balance(pm)
    assert (bal_after.fisico, bal_after.reservado, bal_after.indisponivel, bal_after.disponivel) == (
        10,
        0,
        1,
        9,
    )


def test_sec8_scenario_7_temporal_protection_full_lots_atomicity_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cenário 7: Relatório antigo não reverte; Full parcial não zera ausentes; falha faz rollback; backup preserva todos saldos."""
    db_path, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]

    # 1) Temporal protection
    imp.confirm_xlsx_import(
        _vendas_xlsx(
            tmp_path / "s7_new.xlsx",
            [
                {
                    "numero_venda": "S7-ORD",
                    "data_venda": "9 de dezembro de 2026 10:00 hs.",
                    "deposito": "Loja",
                    "estado": "Entregue",
                    "unidades": 1,
                    "anuncio_id": "MLB1001",
                    "variacao": "Preto | M",
                    "forma_entrega": "Mercado Envios",
                    "data_a_caminho": "9 de dezembro de 2026 11:00 hs.",
                    "data_entrega": "9 de dezembro de 2026 15:00 hs.",
                }
            ],
            banner="Status das suas vendas em 9 de dezembro de 2026, às 16:00 hs.",
        )
    )
    res_old = imp.confirm_xlsx_import(
        _vendas_xlsx(
            tmp_path / "s7_old.xlsx",
            [
                {
                    "numero_venda": "S7-ORD",
                    "data_venda": "9 de dezembro de 2026 10:00 hs.",
                    "deposito": "Loja",
                    "estado": "Etiqueta impressa",
                    "unidades": 1,
                    "anuncio_id": "MLB1001",
                    "variacao": "Preto | M",
                    "forma_entrega": "Mercado Envios",
                }
            ],
            banner="Status das suas vendas em 9 de dezembro de 2026, às 10:30 hs.",
        )
    )
    assert res_old.ja_importados_ignorados == 1
    assert inv.get_stock_balance(pm).fisico == 9

    # 2) Partial Full lot does not zero absent codes
    imp.confirm_xlsx_import(
        _full_xlsx(
            tmp_path / "s7_full_comp.xlsx",
            [
                {"codigo_ml": "MLC-PRETO-M", "aptas_venda": 5},
                {"codigo_ml": "MLC-AZUL-G", "aptas_venda": 8},
            ],
            updated_banner="Atualizado em 9 de dezembro de 2026 às 16h00 h.",
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )
    imp.confirm_xlsx_import(
        _full_xlsx(
            tmp_path / "s7_full_part.xlsx",
            [{"codigo_ml": "MLC-PRETO-M", "aptas_venda": 7}],
            updated_banner="Atualizado em 9 de dezembro de 2026 às 18h00 h.",
        ),
        abrangencia=AbrangenciaLoteFull.PARCIAL,
    )
    full_map = {s.codigo_ml: s.aptas_venda for s in inv.get_latest_full_positions()}
    assert full_map == {"MLC-PRETO-M": 7, "MLC-AZUL-G": 8}

    # 3) Mid-import failure performs complete atomic rollback
    f_fail = _vendas_xlsx(
        tmp_path / "s7_fail.xlsx",
        [
            {
                "numero_venda": "S7-FAIL-1",
                "data_venda": "9 de dezembro de 2026 19:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2,
                "anuncio_id": "MLB1001",
                "variacao": "Preto | M",
                "forma_entrega": "Mercado Envios",
            }
        ],
    )

    def boom(*args, **kwargs):
        raise RuntimeError("Simulated mid-import crash")

    monkeypatch.setattr(imp.inventory, "_sync_order_item_in_conn", boom)
    with pytest.raises(RuntimeError, match="Simulated mid-import crash"):
        imp.confirm_xlsx_import(f_fail)
    monkeypatch.undo()
    assert inv.get_stock_balance(pm).fisico == 9

    # 4) Backup + isolated restore validation preserves every SKU balance & Full position
    bak = BackupService(db_path, primary_backup_dir=tmp_path / "backups")
    run_res = bak.run_backup(kind="manual", rotate=True, verify_restore=True)
    assert run_res.restore_validation is not None
    assert run_res.restore_validation.matches_active_db is True
    assert run_res.restore_validation.skus_checked == 2
    assert run_res.restore_validation.full_codes_checked == 2


# ---------------------------------------------------------------------------
# Phase 4 Specific Features: Pilot vs Real, Secondary Drive & Isolated Restore
# ---------------------------------------------------------------------------


def test_pilot_vs_real_separation_paths_db_and_cross_mode_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CONTROLE_ESTOQUE_DATA_DIR", raising=False)
    monkeypatch.delenv("ML_INVENTORY_DATA_DIR", raising=False)
    monkeypatch.delenv("CONTROLE_ESTOQUE_MODO", raising=False)

    monkeypatch.setattr("ml_inventory.adapters.web.paths.sys.platform", "win32")
    local_app = tmp_path / "LocalApp"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert resolve_data_dir(modo="real") == local_app / APP_DIR_NAME
    assert resolve_data_dir(modo="piloto") == local_app / PILOT_DIR_NAME

    monkeypatch.setenv("CONTROLE_ESTOQUE_MODO", "PILOTO_TESTE")
    assert resolve_data_dir() == local_app / PILOT_DIR_NAME

    monkeypatch.setenv("CONTROLE_ESTOQUE_DATA_DIR", str(tmp_path / "configured"))
    monkeypatch.setenv("CONTROLE_ESTOQUE_DB_PATH", str(tmp_path / "existing.db"))
    assert resolve_db_path(modo="real") == tmp_path / "existing.db"
    assert resolve_db_path(modo="piloto") == tmp_path / "configured" / PILOT_DIR_NAME / "inventory-piloto.db"

    # Database separation & cross-mode guard
    real_db = tmp_path / "real.db"
    pilot_db = tmp_path / "pilot.db"
    migrate_database(real_db)
    migrate_database(pilot_db)

    inv_real = InventoryService(real_db)
    inv_real.ensure_initial_modo_base(ModoBase.REAL)
    with pytest.raises(ValidationError, match="não pode ser aberto como PILOTO_TESTE"):
        inv_real.ensure_initial_modo_base(ModoBase.PILOTO_TESTE)

    inv_pilot = InventoryService(pilot_db)
    inv_pilot.ensure_initial_modo_base(ModoBase.PILOTO_TESTE)
    assert inv_pilot.get_config()["modo_base"] == "PILOTO_TESTE"

    # Web UI shows distinct badges/banners for PILOTO_TESTE vs REAL
    app_pilot = create_app(pilot_db, primary_backup_dir=tmp_path / "bak_p", run_startup_tasks=False)
    client_pilot = TestClient(app_pilot, base_url="http://127.0.0.1:8765")
    resp_p = client_pilot.get("/estoque")
    assert resp_p.status_code == 200
    assert "PILOTO / TESTE" in resp_p.text
    assert "Modo Piloto / Teste" in resp_p.text

    app_real = create_app(real_db, primary_backup_dir=tmp_path / "bak_r", run_startup_tasks=False)
    client_real = TestClient(app_real, base_url="http://127.0.0.1:8765")
    resp_r = client_real.get("/estoque")
    assert resp_r.status_code == 200
    assert "BASE REAL" not in resp_r.text
    assert "PILOTO / TESTE" not in resp_r.text
    assert "Modo Piloto / Teste" not in resp_r.text

    # Prevent overwriting REAL DB with a PILOTO_TESTE backup
    pilot_bak = BackupService(pilot_db, primary_backup_dir=tmp_path / "bak_p").run_backup(
        kind="manual", verify_restore=False
    )
    with pytest.raises(MigrationError, match="PILOTO_TESTE"):
        BackupService(real_db, primary_backup_dir=tmp_path / "bak_r").restore_from_backup(
            pilot_bak.primary_path
        )


def test_isolated_backup_restore_validation_per_sku_and_cli_without_mutating_active_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, inv, imp, ids = _setup_pilot_base(tmp_path)
    pm = ids["preto_m"]
    ag = ids["azul_g"]

    # Populate reserved, damaged, in-transit, and dated Full positions
    imp.confirm_xlsx_import(
        _vendas_xlsx(
            tmp_path / "vendas_state.xlsx",
            [
                {
                    "numero_venda": "ISO-RES",
                    "data_venda": "9 de dezembro de 2026 10:00 hs.",
                    "deposito": "Loja",
                    "estado": "Etiqueta impressa",
                    "unidades": 2,
                    "anuncio_id": "MLB1001",
                    "variacao": "Preto | M",
                    "forma_entrega": "Mercado Envios",
                },
                {
                    "numero_venda": "ISO-DISP",
                    "data_venda": "9 de dezembro de 2026 10:15 hs.",
                    "deposito": "Loja",
                    "estado": "A caminho",
                    "unidades": 1,
                    "anuncio_id": "MLB2001",
                    "variacao": "Azul | G",
                    "forma_entrega": "Mercado Envios",
                },
            ],
        )
    )
    ret_iso = next(
        it for it in inv.list_eligible_return_items() if it["numero_venda"] == "ISO-DISP"
    )
    inv.confirm_return(
        chave_item_externa=str(ret_iso["chave_item_externa"]),
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    inv.create_shipment(
        codigo="REM-ISO-1",
        itens=[ShipmentItemInput(produto_id=pm, quantidade_enviada=3, codigo_ml="MLC-PRETO-M")],
        enviada_em="2026-12-09T11:30:00-03:00",
    )
    imp.confirm_xlsx_import(
        _full_xlsx(
            tmp_path / "full_iso.xlsx",
            [
                {"codigo_ml": "MLC-PRETO-M", "aptas_venda": 11, "nao_aptas_venda": 1},
                {"codigo_ml": "MLC-AZUL-G", "aptas_venda": 4},
            ],
            updated_banner="Atualizado em 9 de dezembro de 2026 às 15h00 h.",
        ),
        abrangencia=AbrangenciaLoteFull.COMPLETO,
    )

    sec_dir = tmp_path / "gdrive_sync"
    inv.configure_backup_folder(str(sec_dir))
    bak_dir = tmp_path / "backups"
    bak = BackupService(db_path, primary_backup_dir=bak_dir)
    run_res = bak.run_backup(kind="manual", rotate=True, verify_restore=True)
    assert run_res.secondary_path is not None and run_res.secondary_path.exists()
    assert run_res.restore_validation is not None
    assert run_res.restore_validation.matches_active_db is True

    # Snapshot active DB sha256 before isolated check
    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    # Validate secondary copy via Web UI route & CLI
    app = create_app(db_path, primary_backup_dir=bak_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    ui_val = client.post(
        "/backup/validar-restauracao",
        data={"caminho": str(run_res.secondary_path)},
    )
    assert ui_val.status_code == 200
    assert "Validação de restauração isolada" in ui_val.text
    assert "CALCA-PRETO-M" in ui_val.text
    assert "CALCA-AZUL-G" in ui_val.text
    assert "Idêntico" in ui_val.text

    assert (
        cli_main(
            [
                "verify-restore",
                "--db",
                str(db_path),
                "--backup",
                str(run_res.secondary_path),
                "--strict-match",
            ]
        )
        == 0
    )
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["matches_active_db"] is True
    assert cli_out["skus_checked"] == 2
    assert cli_out["full_codes_checked"] == 2

    # Active DB bytes must remain 100% unchanged
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

    # Now mutate active DB and verify isolated restore detects exact SKU divergence without touching active DB
    inv.record_purchase(produto_id=pm, quantidade=5, ocorrido_em="2026-12-09T17:00:00-03:00")
    after_mut_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    val_div = bak.verify_backup_restore_isolated(run_res.primary_path)
    assert val_div.integrity_ok is True
    assert val_div.foreign_keys_ok is True
    assert val_div.matches_active_db is False
    assert any("CALCA-PRETO-M" in d and "fisico" in d for d in val_div.divergences)
    pm_cmp = next(c for c in val_div.sku_comparisons if c.codigo_interno == "CALCA-PRETO-M")
    assert pm_cmp.active_fisico == 12
    assert pm_cmp.restored_fisico == 7
    assert pm_cmp.matches is False
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == after_mut_sha

    assert (
        cli_main(
            [
                "verify-restore",
                "--db",
                str(db_path),
                "--backup",
                str(run_res.primary_path),
                "--strict-match",
            ]
        )
        == 3
    )
    capsys.readouterr()


def test_secondary_backup_folder_guards_and_opening_preserves_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "open_ui.db"
    bak_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=bak_dir)
    inv = InventoryService(db_path)
    prod = inv.register_product(codigo_interno="CALCA-ROSA-P", nome="Calça Rosa P")

    app = create_app(db_path, primary_backup_dir=bak_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Reject same path as primary_backup_dir or db dir
    same_bak = client.post(
        "/backup/configurar-secundaria",
        data={"pasta_backup": str(bak_dir)},
    )
    assert same_bak.status_code == 400
    assert "pasta externa" in same_bak.text

    # Reject regular file path
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("x", encoding="utf-8")
    bad_file = client.post(
        "/backup/configurar-secundaria",
        data={"pasta_backup": str(regular_file)},
    )
    assert bad_file.status_code == 400

    # A submitted profile field cannot change which database is open.
    ab_resp = client.post(
        "/configuracoes/abertura",
        data={
            "abertura_em": "2026-12-09T09:00",
            "modo_base": "PILOTO_TESTE",
            "motivo": "Contagem piloto inicial",
            "abertura_produto_id": [str(prod.id)],
            "abertura_fisico": ["12"],
            "abertura_indisponivel": ["1"],
        },
        follow_redirects=True,
    )
    assert ab_resp.status_code == 200
    assert "BASE REAL" not in ab_resp.text
    assert "PILOTO / TESTE" not in ab_resp.text
    assert inv.get_config()["modo_base"] == "REAL"
    bal = inv.get_stock_balance(prod.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (12, 1, 11)


def test_windows_workflow_and_pilot_guide_artifacts() -> None:
    root = Path(__file__).resolve().parents[1]
    wf = root / ".github" / "workflows" / "windows-build.yml"
    guide = root / "GUIA_PILOTO_WINDOWS.md"

    assert wf.exists()
    wf_text = wf.read_text(encoding="utf-8")
    assert "windows-latest" in wf_text
    assert "pytest" in wf_text
    assert "ControleEstoqueML.spec" in wf_text
    assert "upload-artifact" in wf_text
    assert "path: dist/ControleEstoqueML.exe" in wf_text

    assert guide.exists()
    g_text = guide.read_text(encoding="utf-8")
    for required in (
        "ControleEstoqueML.exe",
        "Área de trabalho",
        "OneDrive",
        "Google Drive",
        "abertura",
        "Importar planilhas",
        "Registrar envio ao Full",
        "Conferir estoque",
        "--piloto",
    ):
        assert required in g_text
