"""Tests for Phase 2 XLSX readers, preview/confirm transactional engine, Full snapshots, and pending queue."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import openpyxl
import pytest

from ml_inventory.adapters.cli.main import main as cli_main
from ml_inventory.adapters.spreadsheets.xlsx_reports import (
    detect_xlsx_report_kind,
    inspect_xlsx_headers,
    parse_estoque_full_xlsx,
    parse_vendas_br_xlsx,
)
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoImportacao,
    TipoPendencia,
    TipoRetorno,
)
from ml_inventory.domain.errors import DuplicateError, SpreadsheetParseError, ValidationError
from ml_inventory.domain.models import KitComponentSpec, ShipmentItemInput
from ml_inventory.domain.normalization import parse_portuguese_datetime_sao_paulo

_VENDAS_HEADERS_FULL = [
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
    # PII section headers (must never be persisted or leaked)
    "Dados pessoais ou da empresa",
    "CPF",
    "Endereço",
    "Cidade",
    "CEP",
    # Envios
    "Forma de entrega",
    "Data a caminho",
    "Data de entrega",
    "Número de rastreamento",
    "URL de acompanhamento",
    # Devoluções
    "Unidades",
    "Forma de entrega",
    "Data a caminho",
    "Data de entrega",
    "Revisado pelo Mercado Livre",
    "Data de revisão",
    "Resultado",
    "Destino",
]

_VENDAS_GROUPS_FULL = [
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
    None,
    None,
    None,
    "Envios",
    None,
    None,
    None,
    None,
    "Devoluções",
    None,
    None,
    None,
    None,
    None,
    None,
    None,
]


def _build_vendas_br_xlsx(
    path: Path,
    rows: list[dict[str, object]],
    *,
    report_banner: str = "Vendas  Status das suas vendas em 9 de dezembro de 2026, às 12:00 hs.",
    sheet_name: str = "Vendas BR",
) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(["Neste relatório, você encontra as informações das suas vendas."])
    ws.append(["Link auxiliar"])
    ws.append([report_banner])
    ws.append(_VENDAS_GROUPS_FULL)
    ws.append(_VENDAS_HEADERS_FULL)

    for r in rows:
        ws.append(
            [
                r.get("numero_venda", ""),
                r.get("data_venda", ""),
                r.get("deposito", " "),
                r.get("estado", ""),
                r.get("descricao_status", " "),
                r.get("pacote_diversos", "Não"),
                r.get("pertence_kit", "Não"),
                r.get("unidades", ""),
                r.get("sku", ""),
                r.get("anuncio_id", ""),
                r.get("titulo_anuncio", ""),
                r.get("variacao", ""),
                r.get("pii_nome", "SENTINEL_BUYER_NAME"),
                r.get("pii_cpf", "999.888.777-66"),
                r.get("pii_endereco", "SENTINEL_RUA_SECRETA_123"),
                r.get("pii_cidade", "SENTINEL_CIDADE"),
                r.get("pii_cep", "01001-000"),
                r.get("envio_forma_entrega", " "),
                r.get("envio_data_a_caminho", " "),
                r.get("envio_data_entrega", " "),
                r.get("pii_rastreio", "SENTINEL_TRACK_999"),
                r.get("pii_url", "https://sentinel.example/track/999"),
                r.get("dev_unidades", " "),
                r.get("dev_forma_entrega", " "),
                r.get("dev_data_a_caminho", " "),
                r.get("dev_data_entrega", " "),
                r.get("dev_revisado", " "),
                r.get("dev_data_revisao", " "),
                r.get("dev_resultado", " "),
                r.get("dev_destino", " "),
            ]
        )
    wb.save(path)
    return path


def _build_estoque_full_xlsx(
    path: Path,
    entries: list[dict[str, object]],
    *,
    updated_banner: str = "Atualizado em 9 de dezembro de 2026 às 14h30 h.",
    include_temp_subcols: bool = True,
    include_footer_total: bool = True,
    sheet_name: str = "Resumo",
) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(["Relatório geral de estoque"])
    ws.append([updated_banner])
    ws.append(["Como ler este relatório"])
    for _ in range(5):
        ws.append([])

    ws.append(
        [
            "Código ML",
            "Código universal",
            "SKU",
            "Anúncios com este produto",
            "Produto",
            None,
            None,
            None,
            "Unidades a caminho do Full",
            None,
            None,
            "Unidades no Full",
        ]
    )
    ws.append(
        [
            None,
            None,
            None,
            None,
            None,
            "Entrada pendente",
            "Em transferência",
            "Devolvidas pelo comprador",
            "Aptas para venda",
            "Não aptas para venda",
            "Temporariamente não aptas para venda\nEnquanto voltam a estar à venda...",
            None,
            None,
            "Entrada pendente",
        ]
    )
    if include_temp_subcols:
        ws.append(
            [
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "Extraviadas \n(em busca)",
                "Em revisão",
                "Vendas canceladas",
                None,
            ]
        )

    total_aptas = 0
    for e in entries:
        aptas = int(e.get("aptas_venda", 0))
        total_aptas += aptas
        if include_temp_subcols:
            ws.append(
                [
                    e["codigo_ml"],
                    "N/A",
                    e.get("sku", ""),
                    e.get("anuncios", ""),
                    e.get("produto", "Calça"),
                    float(e.get("entrada_pendente", 0)),
                    float(e.get("em_transferencia", 0)),
                    float(e.get("devolvidas_comprador", 0)),
                    float(aptas),
                    float(e.get("nao_aptas_venda", 0)),
                    float(e.get("extraviadas", 0)),
                    float(e.get("em_revisao", 0)),
                    float(e.get("vendas_canceladas", 0)),
                    float(e.get("entrada_pendente", 0)),
                ]
            )
        else:
            ws.append(
                [
                    e["codigo_ml"],
                    "N/A",
                    e.get("sku", ""),
                    e.get("anuncios", ""),
                    e.get("produto", "Calça"),
                    float(e.get("entrada_pendente", 0)),
                    float(e.get("em_transferencia", 0)),
                    float(e.get("devolvidas_comprador", 0)),
                    float(aptas),
                    float(e.get("nao_aptas_venda", 0)),
                    float(e.get("temporariamente_nao_aptas", 0)),
                    None,
                    None,
                    float(e.get("entrada_pendente", 0)),
                ]
            )

    if include_footer_total:
        ws.append([None, None, None, None, None, None, None, None, float(total_aptas)])

    wb.save(path)
    return path


def _setup_catalog(tmp_path: Path) -> tuple[Path, InventoryService, ImportService, dict[str, int]]:
    db_path = tmp_path / "phase2.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    preto_m = inv.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Preta M",
        cor="PRETO",
        tamanho="M",
    )
    azul_g = inv.register_product(
        codigo_interno="CALCA-AZUL-G",
        nome="Calça Azul G",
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
        codigo_interno="KIT-PRETO-M-FAIXA",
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
    oos_meia = inv.register_product(
        codigo_interno="OOS-MEIA",
        nome="Meia Fora de Escopo",
        fora_de_escopo=True,
        controla_estoque=False,
        ativo=False,
    )

    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB9000001",
        variacao="Cor: Preto | Tamanho: M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=preto_m.id,
        valor="SKU-PRETO-M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=preto_m.id,
        valor="MLC-PRETO-M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=azul_g.id,
        valor="SKU-AZUL-G",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=azul_g.id,
        valor="MLC-AZUL-G",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=kit_2.id,
        valor="SKU-KIT-2-PM",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=kit_faixa.id,
        valor="SKU-KIT-FAIXA",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=oos_meia.id,
        valor="SKU-OOS-MEIA",
        fora_de_escopo=True,
    )

    inv.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(preto_m.id, 20), (azul_g.id, 10)],
    )
    return db_path, inv, imp, {
        "preto_m": preto_m.id,
        "azul_g": azul_g.id,
        "kit_2": kit_2.id,
        "kit_faixa": kit_faixa.id,
        "oos_meia": oos_meia.id,
    }


def test_header_autodetection_and_portuguese_dates_timezone(tmp_path: Path) -> None:
    vendas_path = _build_vendas_br_xlsx(
        tmp_path / "relatorio_1.xlsx",
        [
            {
                "numero_venda": "20001",
                "data_venda": "8 de dezembro de 2026 19:56 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Preto | M",
            }
        ],
        sheet_name="PlanilhaExportada",
    )
    full_path = _build_estoque_full_xlsx(
        tmp_path / "relatorio_2.xlsx",
        [{"codigo_ml": "MLC-PRETO-M", "sku": "SKU-PRETO-M", "aptas_venda": 5}],
        updated_banner="Atualizado em 9 de dezembro às 10h39 h.",
    )

    # Decoy Cost Report with "Resumo" sheet must NOT be detected as Estoque Geral Full
    decoy_path = tmp_path / "custos.xlsx"
    wb_d = openpyxl.Workbook()
    ws_d = wb_d.active
    ws_d.title = "Resumo"
    ws_d.append(["Custos pelo serviço de armazenamento no Full"])
    ws_d.append(["Tipo de produto", "Tamanho da unidade", "Total"])
    wb_d.save(decoy_path)

    assert detect_xlsx_report_kind(vendas_path)[0] == TipoImportacao.VENDAS_BR
    assert detect_xlsx_report_kind(full_path)[0] == TipoImportacao.ESTOQUE_FULL
    assert inspect_xlsx_headers(decoy_path).report_kind == "UNKNOWN"
    with pytest.raises(SpreadsheetParseError):
        detect_xlsx_report_kind(decoy_path)

    # Portuguese date normalization -> America/Sao_Paulo (-03:00), including yearless dec->jan rollover
    from datetime import datetime
    from ml_inventory.domain.normalization import SAO_PAULO_TZ

    dt_dec = parse_portuguese_datetime_sao_paulo(
        "9 de dezembro às 10h39 h.",
        reference_now=datetime(2027, 1, 2, 8, 0, tzinfo=SAO_PAULO_TZ),
    )
    assert dt_dec.isoformat() == "2026-12-09T10:39:00-03:00"

    dt_mar = parse_portuguese_datetime_sao_paulo("8 de março de 2026 09:05 hs.")
    assert dt_mar.isoformat() == "2026-03-08T09:05:00-03:00"

    parsed_v = parse_vendas_br_xlsx(vendas_path)
    assert parsed_v.data_referencia == "2026-12-09T12:00:00-03:00"
    assert parsed_v.items[0].data_venda == "2026-12-08T19:56:00-03:00"


def test_pii_is_never_persisted_or_leaked_in_preview_db_or_errors(tmp_path: Path) -> None:
    db_path, _, imp, _ = _setup_catalog(tmp_path)

    vendas_path = _build_vendas_br_xlsx(
        tmp_path / "vendas_pii.xlsx",
        [
            {
                "numero_venda": "20001",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1.0,
                "sku": "SKU-DESCONHECIDO",
                "anuncio_id": "MLB7777777",
                "variacao": "Roxo | P",
            }
        ],
    )

    preview = imp.preview_xlsx_import(vendas_path)
    preview_text = json.dumps(
        {
            "detalhes": list(preview.detalhes_pendentes),
            "arquivo": preview.nome_arquivo,
        },
        ensure_ascii=False,
    )
    for sentinel in (
        "SENTINEL_BUYER_NAME",
        "999.888.777-66",
        "SENTINEL_RUA_SECRETA_123",
        "SENTINEL_CIDADE",
        "01001-000",
        "SENTINEL_TRACK_999",
        "sentinel.example",
    ):
        assert sentinel not in preview_text

    imp.confirm_xlsx_import(vendas_path)
    conn = connect_sqlite(db_path)
    try:
        for table in ("importacoes", "pedidos", "itens_pedido", "pendencias"):
            dump = json.dumps([dict(r) for r in conn.execute(f"SELECT * FROM {table};").fetchall()])
            for sentinel in (
                "SENTINEL_BUYER_NAME",
                "999.888.777-66",
                "SENTINEL_RUA_SECRETA_123",
                "SENTINEL_CIDADE",
                "01001-000",
                "SENTINEL_TRACK_999",
                "sentinel.example",
            ):
                assert sentinel not in dump
    finally:
        conn.close()

    # Invalid row error must also never contain buyer PII
    bad_path = _build_vendas_br_xlsx(
        tmp_path / "bad_date.xlsx",
        [
            {
                "numero_venda": "20002",
                "data_venda": "data-invalida",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1.0,
            }
        ],
    )
    with pytest.raises(SpreadsheetParseError) as exc_info:
        parse_vendas_br_xlsx(bad_path)
    assert "SENTINEL_" not in str(exc_info.value)


def test_packages_inheritance_kits_cutoff_and_read_only_preview(tmp_path: Path) -> None:
    db_path, inv, imp, pids = _setup_catalog(tmp_path)

    vendas_path = _build_vendas_br_xlsx(
        tmp_path / "vendas_mistas.xlsx",
        [
            # 1) Historical pre-cutoff already dispatched -> 0 stock impact
            {
                "numero_venda": "ORD-HIST-1",
                "data_venda": "8 de dezembro de 2026 18:00 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 3.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_forma_entrega": "Correios e pontos de envio",
                "envio_data_a_caminho": "9 de dezembro de 2026 07:30 hs.",
                "envio_data_entrega": "9 de dezembro de 2026 08:45 hs.",
            },
            # 2) Pre-cutoff still open (Etiqueta impressa) -> opens as RESERVADO (reserves 2)
            {
                "numero_venda": "ORD-PRE-OPEN-2",
                "data_venda": "9 de dezembro de 2026 08:30 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_forma_entrega": "Correios e pontos de envio",
            },
            # 3) Post-cutoff direct dispatch (NOVO -> DESPACHADO) of Kit 2 pants -> deducts 2
            {
                "numero_venda": "ORD-KIT2-3",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "pertence_kit": "Sim",
                "unidades": 1.0,
                "sku": "SKU-KIT-2-PM",
                "anuncio_id": "MLB9000010",
                "variacao": "Kit 2",
                "envio_forma_entrega": "Correios e pontos de envio",
                "envio_data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
            # 4) Post-cutoff Kit 1 pant + 1 untracked band reserved -> reserves 1
            {
                "numero_venda": "ORD-KITF-4",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "deposito": "Loja",
                "estado": "Vamos enviar o pacote amanhã",
                "pertence_kit": "Sim",
                "unidades": 1.0,
                "sku": "SKU-KIT-FAIXA",
                "anuncio_id": "MLB9000011",
                "variacao": "Kit Faixa",
                "envio_forma_entrega": "Correios e pontos de envio",
            },
            # 5) Package parent (FULL) + 2 children without Depósito/Forma -> inherit FULL, no duplicate!
            {
                "numero_venda": "PKG-FULL-PARENT",
                "data_venda": "9 de dezembro de 2026 10:20 hs.",
                "deposito": " ",
                "estado": "Pacote de 2 produtos",
                "pacote_diversos": " ",
                "unidades": "",
                "envio_forma_entrega": "Mercado Envios Full",
            },
            {
                "numero_venda": "PKG-FULL-C1",
                "data_venda": "9 de dezembro de 2026 10:20 hs.",
                "deposito": " ",
                "estado": "Entregue",
                "pacote_diversos": "Sim",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_forma_entrega": " ",
            },
            {
                "numero_venda": "PKG-FULL-C2",
                "data_venda": "9 de dezembro de 2026 10:20 hs.",
                "deposito": " ",
                "estado": "Entregue",
                "pacote_diversos": "Sim",
                "unidades": 1.0,
                "sku": "SKU-AZUL-G",
                "anuncio_id": "MLB9000002",
                "variacao": "Azul | G",
                "envio_forma_entrega": " ",
            },
            # 6) Package parent (CASA) + 2 children inheriting CASA
            {
                "numero_venda": "PKG-CASA-PARENT",
                "data_venda": "9 de dezembro de 2026 10:25 hs.",
                "deposito": " ",
                "estado": "Pacote de 2 produtos",
                "pacote_diversos": " ",
                "unidades": "",
                "envio_forma_entrega": "Correios e pontos de envio",
            },
            {
                "numero_venda": "PKG-CASA-C1",
                "data_venda": "9 de dezembro de 2026 10:25 hs.",
                "deposito": " ",
                "estado": "Etiqueta impressa",
                "pacote_diversos": "Sim",
                "unidades": 1.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_forma_entrega": " ",
            },
            {
                "numero_venda": "PKG-CASA-C2",
                "data_venda": "9 de dezembro de 2026 10:25 hs.",
                "deposito": " ",
                "estado": "Etiqueta impressa",
                "pacote_diversos": "Sim",
                "unidades": 1.0,
                "sku": "SKU-AZUL-G",
                "anuncio_id": "MLB9000002",
                "variacao": "Azul | G",
                "envio_forma_entrega": " ",
            },
            # 7) Out-of-scope item
            {
                "numero_venda": "ORD-OOS-5",
                "data_venda": "9 de dezembro de 2026 10:30 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2.0,
                "sku": "SKU-OOS-MEIA",
                "anuncio_id": "MLB9000099",
                "variacao": "Branca",
                "envio_forma_entrega": "Correios e pontos de envio",
            },
        ],
    )

    # Read-only preview must not touch SQLite
    preview = imp.preview_xlsx_import(vendas_path)
    assert preview.tipo == TipoImportacao.VENDAS_BR
    assert preview.ja_importado_identico is False
    assert preview.periodo_inicio == "2026-12-08T18:00:00-03:00"
    assert preview.periodo_fim == "2026-12-09T10:30:00-03:00"
    assert preview.pacotes_pai_ignorados == 2
    assert preview.total_itens == 9
    assert (preview.novos, preview.atualizados, preview.ja_importados, preview.fora_escopo, preview.pendentes) == (
        8,
        0,
        0,
        1,
        0,
    )

    conn = connect_sqlite(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM importacoes;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM itens_pedido;").fetchone()[0] == 0
    finally:
        conn.close()

    # Confirm import
    res = imp.confirm_xlsx_import(vendas_path)
    assert res.novos_aplicados == 8
    assert res.fora_escopo_registrados == 1
    assert res.pacotes_pai_ignorados == 2

    # Check balances:
    # PRETO-M started at 20:
    # - ORD-HIST-1 (pre-cutoff delivered): 0
    # - ORD-PRE-OPEN-2 (pre-cutoff open): +2 reserved
    # - ORD-KIT2-3 (direct dispatch kit 2): -2 fisico -> 18
    # - ORD-KITF-4 (kit 1 + band reserved): +1 reserved
    # - PKG-FULL-C1 (FULL): 0 home impact
    # - PKG-CASA-C1 (CASA package child): +1 reserved
    bal_pm = inv.get_stock_balance(pids["preto_m"])
    assert (bal_pm.fisico, bal_pm.reservado, bal_pm.disponivel) == (18, 4, 14)

    # AZUL-G started at 10:
    # - PKG-FULL-C2 (FULL): 0
    # - PKG-CASA-C2 (CASA): +1 reserved
    bal_ag = inv.get_stock_balance(pids["azul_g"])
    assert (bal_ag.fisico, bal_ag.reservado, bal_ag.disponivel) == (10, 1, 9)

    # Verify package parent never inserted into pedidos/itens_pedido and children carry pacote_id
    conn = connect_sqlite(db_path)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM pedidos WHERE numero_venda = 'PKG-FULL-PARENT';"
            ).fetchone()[0]
            == 0
        )
        c1 = conn.execute(
            "SELECT canal, pacote_id, eh_pacote FROM pedidos WHERE numero_venda = 'PKG-FULL-C1';"
        ).fetchone()
        assert (c1["canal"], c1["pacote_id"], c1["eh_pacote"]) == ("FULL", "PKG-FULL-PARENT", 1)
    finally:
        conn.close()

    # Identical re-import is rejected and preview marks ja_importado_identico=True
    preview_again = imp.preview_xlsx_import(vendas_path)
    assert preview_again.ja_importado_identico is True
    assert preview_again.ja_importados == 9
    with pytest.raises(DuplicateError):
        imp.confirm_xlsx_import(vendas_path)


def test_temporal_protection_manual_dispatch_and_pre_post_cancel_return(tmp_path: Path) -> None:
    db_path, inv, imp, pids = _setup_catalog(tmp_path)

    # Import 1: 3 CASA orders reserved
    f1 = _build_vendas_br_xlsx(
        tmp_path / "f1.xlsx",
        [
            {
                "numero_venda": "ORD-M-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
            {
                "numero_venda": "ORD-C-PRE-2",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 3.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
            {
                "numero_venda": "ORD-C-POST-3",
                "data_venda": "9 de dezembro de 2026 10:10 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 1.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
        ],
    )
    imp.confirm_xlsx_import(f1)
    assert (inv.get_stock_balance(pids["preto_m"]).fisico, inv.get_stock_balance(pids["preto_m"]).reservado) == (19, 5)

    # Manual dispatch confirmation on ORD-M-1 -> deducts 2 once (fisico=17, reservado=3)
    inconclusive = _build_vendas_br_xlsx(
        tmp_path / "inconclusive.xlsx",
        [{
            "numero_venda": "ORD-M-1",
            "data_venda": "9 de dezembro de 2026 10:00 hs.",
            "deposito": "Loja",
            "estado": "Status inconclusivo",
            "unidades": 2,
            "sku": "SKU-PRETO-M",
            "anuncio_id": "MLB9000001",
            "variacao": "Cor: Preto | Tamanho: M",
        }],
        report_banner="Status das suas vendas em 9 de dezembro de 2026, às 12:15 hs.",
    )
    assert imp.confirm_xlsx_import(inconclusive).pendencias_abertas == 1
    pending = inv.list_pendencias(StatusPendencia.ABERTA)
    assert len(pending) == 1
    assert pending[0]["tipo"] == "CONFIRMACAO_DESPACHO"
    imp.resolve_pending_dispatch(
        int(pending[0]["id"]),
        dispatched=True,
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    assert (inv.get_stock_balance(pids["preto_m"]).fisico, inv.get_stock_balance(pids["preto_m"]).reservado) == (17, 3)

    # Import 2:
    # - ORD-M-1 still says "A caminho" at 11:30 -> must NOT double-deduct!
    # - ORD-C-PRE-2 is cancelled pre-dispatch -> releases 3 reserved!
    # - ORD-C-POST-3 is cancelled AFTER dispatch -> goes to DEVOLUCAO_AMBIGUA pendencia (no auto-return!)
    # - ORD-RET-NEW-4 appears first time post-cutoff already in return -> goes to DEVOLUCAO_AMBIGUA pendencia!
    f2 = _build_vendas_br_xlsx(
        tmp_path / "f2.xlsx",
        [
            {
                "numero_venda": "ORD-M-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_data_a_caminho": "9 de dezembro de 2026 11:30 hs.",
            },
            {
                "numero_venda": "ORD-C-PRE-2",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Cancelada",
                "unidades": 3.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
            {
                "numero_venda": "ORD-C-POST-3",
                "data_venda": "9 de dezembro de 2026 10:10 hs.",
                "deposito": "Loja",
                "estado": "Cancelada",
                "unidades": 1.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_data_a_caminho": "9 de dezembro de 2026 10:30 hs.",
            },
            {
                "numero_venda": "ORD-RET-NEW-4",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "deposito": "Loja",
                "estado": "Devolução em andamento",
                "unidades": 1.0,
                "sku": "SKU-AZUL-G",
                "anuncio_id": "MLB9000002",
                "variacao": "Azul | G",
                "dev_unidades": 1.0,
            },
        ],
    )
    res2 = imp.confirm_xlsx_import(f2)
    assert res2.atualizados_aplicados == 1  # ORD-C-PRE-2 cancelled pre-dispatch
    assert res2.ja_importados_ignorados == 1  # ORD-M-1 already DESPACHADO
    assert res2.pendencias_abertas == 2  # ORD-C-POST-3 & ORD-RET-NEW-4

    bal_pm = inv.get_stock_balance(pids["preto_m"])
    assert (bal_pm.fisico, bal_pm.reservado, bal_pm.disponivel) == (17, 0, 17)

    # Import 3 (older overlapping report claiming ORD-M-1 is "Etiqueta impressa" and ORD-C-PRE-2 is "Etiqueta impressa")
    f_older = _build_vendas_br_xlsx(
        tmp_path / "f_older.xlsx",
        [
            {
                "numero_venda": "ORD-M-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
            {
                "numero_venda": "ORD-C-PRE-2",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 3.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
        ],
    )
    prev_older = imp.preview_xlsx_import(f_older)
    assert (prev_older.novos, prev_older.atualizados, prev_older.ja_importados, prev_older.pendentes) == (
        0,
        0,
        1,  # ORD-M-1 ignored (DESPACHADO > RESERVADO)
        1,  # ORD-C-PRE-2 cannot revert from CANCELADO -> flagged conflict
    )

    # Resolve pending post-dispatch return (ORD-C-POST-3) as AVARIADA -> +1 fisico, +1 indisponivel
    open_pends = inv.list_pendencias(StatusPendencia.ABERTA)
    p_post3 = next(p for p in open_pends if "ORD-C-POST-3" in str(p["chave_referencia"]))
    p_ret4 = next(p for p in open_pends if "ORD-RET-NEW-4" in str(p["chave_referencia"]))

    imp.resolve_pending_return(
        int(p_post3["id"]),
        had_dispatch=True,
        tipo_retorno=TipoRetorno.AVARIADA,
        ocorrido_em="2026-12-10T09:00:00-03:00",
    )
    bal_pm = inv.get_stock_balance(pids["preto_m"])
    assert (bal_pm.fisico, bal_pm.indisponivel, bal_pm.disponivel) == (18, 1, 17)

    # Resolve ORD-RET-NEW-4 as had_dispatch=True, VENDA_OK -> deducts 1 dispatch then adds +1 return = 10
    imp.resolve_pending_return(
        int(p_ret4["id"]),
        had_dispatch=True,
        tipo_retorno=TipoRetorno.VENDA_OK,
        ocorrido_em="2026-12-10T09:10:00-03:00",
    )
    bal_ag = inv.get_stock_balance(pids["azul_g"])
    assert (bal_ag.fisico, bal_ag.indisponivel, bal_ag.disponivel) == (10, 0, 10)


def test_snapshot_ordering_cutoff_and_unclassified_exclusion(tmp_path: Path) -> None:
    _, inv, imp, pids = _setup_catalog(tmp_path)
    sale = {
        "numero_venda": "SYN-CUTOFF",
        "data_venda": "8 de dezembro de 2026 14:00 hs.",
        "deposito": "Loja",
        "unidades": 1,
        "sku": "SKU-PRETO-M",
        "anuncio_id": "MLB9000001",
        "variacao": "Cor: Preto | Tamanho: M",
    }
    imp.confirm_xlsx_import(_build_vendas_br_xlsx(
        tmp_path / "reserved.xlsx", [{**sale, "estado": "Etiqueta impressa"}]
    ))
    older = _build_vendas_br_xlsx(
        tmp_path / "older.xlsx",
        [{**sale, "estado": "Cancelada"}],
        report_banner="Status das suas vendas em 9 de dezembro de 2026, às 11:00 hs.",
    )
    assert imp.confirm_xlsx_import(older).ja_importados_ignorados == 1
    assert inv.get_stock_balance(pids["preto_m"]).reservado == 1

    imp.confirm_xlsx_import(_build_vendas_br_xlsx(
        tmp_path / "delivered.xlsx",
        [{
            **sale,
            "estado": "Entregue",
            "envio_data_a_caminho": "8 de dezembro de 2026 16:00 hs.",
            "envio_data_entrega": "9 de dezembro de 2026 13:00 hs.",
        }],
        report_banner="Status das suas vendas em 9 de dezembro de 2026, às 14:00 hs.",
    ))
    balance = inv.get_stock_balance(pids["preto_m"])
    assert (balance.fisico, balance.reservado) == (20, 0)

    unclassified = _build_vendas_br_xlsx(
        tmp_path / "unclassified.xlsx",
        [{**sale, "numero_venda": "SYN-EXCLUDED", "deposito": "", "estado": "",
          "anuncio_id": "MLB9999998", "sku": "SYN-EXCLUDED"}],
    )
    assert imp.confirm_xlsx_import(unclassified).pendencias_abertas == 1
    unclassified.unlink()
    pending = inv.list_pendencias(StatusPendencia.ABERTA)
    assert len(pending) == 1
    assert imp.resolve_pending_link(int(pending[0]["id"]), fora_de_escopo=True).resolvidas == 1
    assert not inv.list_pendencias(StatusPendencia.ABERTA)


def test_full_official_snapshots_complete_partial_no_sales_deduction_and_pending_reapply_without_file(
    tmp_path: Path,
) -> None:
    db_path, inv, imp, pids = _setup_catalog(tmp_path)

    # Create an open shipment to Full (2 units of PRETO-M)
    rem = inv.create_shipment(
        codigo="REM-P2-001",
        itens=[ShipmentItemInput(produto_id=pids["preto_m"], quantidade_enviada=2, codigo_ml="MLC-PRETO-M")],
        enviada_em="2026-12-09T09:30:00-03:00",
    )
    assert inv.get_stock_balance(pids["preto_m"]).fisico == 18
    assert inv.get_stock_balance(pids["preto_m"]).em_transito_full == 2

    # 1) Full complete snapshot with 2 known codes + 1 unlinked code (MLC-UNLINKED-9)
    full_1 = _build_estoque_full_xlsx(
        tmp_path / "full_1.xlsx",
        [
            {
                "codigo_ml": "MLC-PRETO-M",
                "sku": "SKU-PRETO-M",
                "aptas_venda": 7,
                "nao_aptas_venda": 1,
                "extraviadas": 1,
                "em_revisao": 2,
                "vendas_canceladas": 0,
                "entrada_pendente": 0,
                "em_transferencia": 0,
                "devolvidas_comprador": 1,
            },
            {
                "codigo_ml": "MLC-AZUL-G",
                "sku": "SKU-AZUL-G",
                "aptas_venda": 4,
                "entrada_pendente": 3,
            },
            {
                "codigo_ml": "MLC-UNLINKED-9",
                "sku": "SKU-NEW-9",
                "aptas_venda": 6,
            },
        ],
        updated_banner="Atualizado em 9 de dezembro de 2026 às 14h00 h.",
    )
    res_f1 = imp.confirm_xlsx_import(full_1, abrangencia=AbrangenciaLoteFull.COMPLETO)
    assert res_f1.novos_aplicados == 2
    assert res_f1.pendencias_abertas == 1
    # Shipment REM-P2-001 has MLC-PRETO-M with 0 a caminho -> shortcut suggestion emitted, shipment stays ABERTA!
    assert len(res_f1.sugestoes_recebimento_full) == 1
    assert res_f1.sugestoes_recebimento_full[0]["remessa_codigo"] == "REM-P2-001"
    assert inv.get_stock_balance(pids["preto_m"]).em_transito_full == 2

    snaps1 = {s.codigo_ml: s for s in inv.get_latest_full_positions()}
    assert snaps1["MLC-PRETO-M"].temporariamente_nao_aptas == 3
    assert snaps1["MLC-PRETO-M"].aptas_venda == 7
    assert snaps1["MLC-PRETO-M"].nao_aptas_venda == 1
    assert snaps1["MLC-PRETO-M"].devolvidas_comprador == 1
    assert snaps1["MLC-AZUL-G"].entrada_pendente == 3
    assert snaps1["MLC-UNLINKED-9"].produto_id is None

    # 2) Partial Full snapshot updating ONLY MLC-PRETO-M -> must preserve MLC-AZUL-G and MLC-UNLINKED-9!
    full_2 = _build_estoque_full_xlsx(
        tmp_path / "full_2_partial.xlsx",
        [
            {
                "codigo_ml": "MLC-PRETO-M",
                "sku": "SKU-PRETO-M",
                "aptas_venda": 9,
                "temporariamente_nao_aptas": 0,
            }
        ],
        updated_banner="Atualizado em 9 de dezembro de 2026 às 16h00 h.",
        include_temp_subcols=False,
    )
    imp.confirm_xlsx_import(full_2, abrangencia=AbrangenciaLoteFull.PARCIAL)
    snaps2 = {s.codigo_ml: s for s in inv.get_latest_full_positions()}
    assert snaps2["MLC-PRETO-M"].aptas_venda == 9
    assert snaps2["MLC-AZUL-G"].aptas_venda == 4
    assert snaps2["MLC-UNLINKED-9"].aptas_venda == 6

    # 3) Import a FULL-channel sale in Vendas BR + 2 unlinked CASA orders (one will be linked, one out-of-scope)
    vendas_unlinked = _build_vendas_br_xlsx(
        tmp_path / "vendas_unlinked.xlsx",
        [
            {
                "numero_venda": "ORD-FULL-SALE-1",
                "data_venda": "9 de dezembro de 2026 16:30 hs.",
                "deposito": "Full",
                "estado": "Entregue",
                "unidades": 3.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
                "envio_forma_entrega": "Mercado Envios Full",
            },
            {
                "numero_venda": "ORD-UNLINKED-1",
                "data_venda": "9 de dezembro de 2026 16:35 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2.0,
                "sku": "SKU-NOVO-PRETO-M",
                "anuncio_id": "MLB8888881",
                "variacao": "Preto | M",
                "envio_forma_entrega": "Correios e pontos de envio",
                "envio_data_a_caminho": "9 de dezembro de 2026 17:00 hs.",
            },
            {
                "numero_venda": "ORD-UNLINKED-OOS-2",
                "data_venda": "9 de dezembro de 2026 16:40 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 4.0,
                "sku": "SKU-SQUEEZE-NOVO",
                "anuncio_id": "MLB8888882",
                "variacao": "Azul",
                "envio_forma_entrega": "Correios e pontos de envio",
            },
        ],
    )
    imp.confirm_xlsx_import(vendas_unlinked)

    # Full sale MUST NOT reduce official Full snapshot (remains 9) or home fisico (remains 18)
    assert inv.get_stock_balance(pids["preto_m"]).fisico == 18
    assert {s.codigo_ml: s.aptas_venda for s in inv.get_latest_full_positions()}["MLC-PRETO-M"] == 9

    # DELETE original XLSX files! Pending queue must replay cleanly without files!
    full_1.unlink()
    full_2.unlink()
    vendas_unlinked.unlink()

    open_pends = inv.list_pendencias(StatusPendencia.ABERTA)
    assert len(open_pends) == 3

    p_full = next(p for p in open_pends if p["codigo_ml_bruto"] == "MLC-UNLINKED-9")
    p_link = next(p for p in open_pends if p["anuncio_id"] == "MLB8888881")
    p_oos = next(p for p in open_pends if p["anuncio_id"] == "MLB8888882")

    # Resolve Full codigo_ml link without file
    res_r1 = imp.resolve_pending_link(
        int(p_full["id"]),
        produto_id=pids["azul_g"],
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
    )
    assert res_r1.resolvidas == 1
    assert res_r1.lotes_full_vinculados == 1
    assert {s.codigo_ml: s.produto_id for s in inv.get_latest_full_positions()}["MLC-UNLINKED-9"] == pids["azul_g"]

    # Resolve Vendas BR listing link without file -> applies direct dispatch (-2 fisico)
    res_r2 = imp.resolve_pending_link(
        int(p_link["id"]),
        produto_id=pids["preto_m"],
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
    )
    assert res_r2.resolvidas == 1
    assert res_r2.itens_aplicados == 1
    assert inv.get_stock_balance(pids["preto_m"]).fisico == 16

    # Resolve out-of-scope exclusion without file -> zero stock impact
    res_r3 = imp.resolve_pending_link(
        int(p_oos["id"]),
        fora_de_escopo=True,
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
    )
    assert res_r3.resolvidas == 1
    assert res_r3.ainda_abertas == 0
    assert inv.get_stock_balance(pids["preto_m"]).fisico == 16
    assert inv.get_stock_balance(pids["azul_g"]).fisico == 10

    # Complete Full lot supersedes absent codes, and subsequent partial lot does not resurrect them!
    full_3 = _build_estoque_full_xlsx(
        tmp_path / "full_3_complete.xlsx",
        [{"codigo_ml": "MLC-PRETO-M", "sku": "SKU-PRETO-M", "aptas_venda": 5}],
        updated_banner="Atualizado em 10 de dezembro de 2026 às 09h00 h.",
    )
    imp.confirm_xlsx_import(full_3, abrangencia=AbrangenciaLoteFull.COMPLETO)
    full_4 = _build_estoque_full_xlsx(
        tmp_path / "full_4_partial.xlsx",
        [{"codigo_ml": "MLC-PRETO-M", "sku": "SKU-PRETO-M", "aptas_venda": 6}],
        updated_banner="Atualizado em 10 de dezembro de 2026 às 11h00 h.",
    )
    imp.confirm_xlsx_import(full_4, abrangencia=AbrangenciaLoteFull.PARCIAL)
    snaps_final = {s.codigo_ml: s.aptas_venda for s in inv.get_latest_full_positions()}
    assert snaps_final == {"MLC-PRETO-M": 6}


def test_atomic_rollback_on_mid_import_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, inv, imp, pids = _setup_catalog(tmp_path)

    vendas_path = _build_vendas_br_xlsx(
        tmp_path / "vendas_fail.xlsx",
        [
            {
                "numero_venda": "ORD-OK-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 2.0,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
            {
                "numero_venda": "ORD-FAIL-2",
                "data_venda": "9 de dezembro de 2026 10:05 hs.",
                "deposito": "Loja",
                "estado": "A caminho",
                "unidades": 1.0,
                "sku": "SKU-AZUL-G",
                "anuncio_id": "MLB9000002",
                "variacao": "Azul | G",
            },
        ],
    )

    orig_sync = inv._sync_order_item_in_conn
    call_count = 0

    def failing_on_second(
        conn: sqlite3.Connection, item_input: object, *, importacao_id: int | None = None
    ) -> object:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("Simulated mid-import crash")
        return orig_sync(conn, item_input, importacao_id=importacao_id)  # type: ignore[arg-type]

    monkeypatch.setattr(imp.inventory, "_sync_order_item_in_conn", failing_on_second)

    with pytest.raises(RuntimeError, match="Simulated mid-import crash"):
        imp.confirm_xlsx_import(vendas_path)

    # Everything must be completely rolled back!
    assert inv.get_stock_balance(pids["preto_m"]).fisico == 20
    assert inv.get_stock_balance(pids["azul_g"]).fisico == 10
    conn = connect_sqlite(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM importacoes;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pedidos;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM itens_pedido;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pendencias;").fetchone()[0] == 0
    finally:
        conn.close()


def test_cli_phase2_workflow_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path, inv, _, pids = _setup_catalog(tmp_path)
    vendas_path = _build_vendas_br_xlsx(
        tmp_path / "cli_vendas.xlsx",
        [
            {
                "numero_venda": "CLI-ORD-1",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1.0,
                "sku": "SKU-CLI-NEW",
                "anuncio_id": "MLB5550001",
                "variacao": "Preto | M",
            }
        ],
    )

    assert cli_main(["preview-xlsx", "--db", str(db_path), "--xlsx", str(vendas_path)]) == 0
    prev_out = json.loads(capsys.readouterr().out)
    assert prev_out["pendentes"] == 1

    assert cli_main(["import-xlsx", "--db", str(db_path), "--xlsx", str(vendas_path)]) == 0
    imp_out = json.loads(capsys.readouterr().out)
    assert imp_out["pendencias_abertas"] == 1

    assert cli_main(["list-pendencias", "--db", str(db_path), "--status", "ABERTA"]) == 0
    pends = json.loads(capsys.readouterr().out)
    assert len(pends) == 1
    pid_pend = pends[0]["id"]

    vendas_path.unlink()
    assert (
        cli_main(
            [
                "resolve-link",
                "--db",
                str(db_path),
                "--pendencia-id",
                str(pid_pend),
                "--produto-id",
                str(pids["preto_m"]),
            ]
        )
        == 0
    )
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["resolvidas"] == 1
    assert inv.get_stock_balance(pids["preto_m"]).reservado == 1


def test_optional_real_xlsx_structures_import_safely(tmp_path: Path) -> None:
    """Opt-in sanitized validation against real Vendas BR and Estoque Geral Full XLSX files."""
    real_vendas = os.environ.get("ML_INVENTORY_REAL_VENDAS_PATH")
    real_full = os.environ.get("ML_INVENTORY_REAL_FULL_PATH")
    if not (real_vendas or real_full):
        pytest.skip("Real XLSX env vars not set; synthetic Phase 2 suite used.")

    db_path = tmp_path / "real_phase2.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    prod = inv.register_product(codigo_interno="SYN-TEST-PROD", nome="Produto Verificação Sintética")
    inv.record_opening(
        abertura_em="2026-12-01T09:00:00-03:00",
        physical_counts=[(prod.id, 100)],
    )

    if real_vendas:
        assert detect_xlsx_report_kind(real_vendas)[0] == TipoImportacao.VENDAS_BR
        parsed_v = parse_vendas_br_xlsx(real_vendas)
        assert parsed_v.total_linhas_lidas >= 1
        assert parsed_v.pacotes_pai_ignorados >= 0
        for item in parsed_v.items:
            assert item.data_venda.endswith("-03:00") or item.data_venda.endswith("-02:00")

        prev_v = imp.preview_xlsx_import(real_vendas)
        assert prev_v.total_itens == len(parsed_v.items)
        unresolved = {item.chave_item_externa for item in parsed_v.items if item.canal is None or item.estado_alvo is None}
        assert unresolved <= {p["chave_item_externa"] for p in prev_v.detalhes_pendentes}
        res_v = imp.confirm_xlsx_import(real_vendas)
        assert res_v.pendencias_abertas + res_v.novos_aplicados == len(parsed_v.items)

    if real_full:
        assert detect_xlsx_report_kind(real_full)[0] == TipoImportacao.ESTOQUE_FULL
        parsed_f = parse_estoque_full_xlsx(real_full)
        assert len(parsed_f.entries) >= 1
        assert len({e.codigo_ml for e in parsed_f.entries}) == len(parsed_f.entries)
        assert parsed_f.referencia_em.endswith("-03:00") or parsed_f.referencia_em.endswith("-02:00")

        prev_f = imp.preview_xlsx_import(real_full)
        assert prev_f.total_itens == len(parsed_f.entries)
        res_f = imp.confirm_xlsx_import(real_full, abrangencia=AbrangenciaLoteFull.COMPLETO)
        assert res_f.lote_full_id is not None
        assert len(inv.get_latest_full_positions()) == len(parsed_f.entries)


def test_sales_charts_backfill_api_overlap_and_product_filter(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import date

    from fastapi.testclient import TestClient

    from ml_inventory.adapters.web.app import create_app
    from ml_inventory.application.sales_charts import SalesChartService

    db_path, inv, imp, ids = _setup_catalog(tmp_path)
    report_path = _build_vendas_br_xlsx(
        tmp_path / "vendas_graficos.xlsx",
        [
            {
                "numero_venda": "991001",
                "data_venda": "8 de dezembro de 2026 13:45 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 1,
                "sku": "SKU-PRETO-M",
                "anuncio_id": "MLB9000001",
                "variacao": "Cor: Preto | Tamanho: M",
            },
        ],
    )
    wb = openpyxl.load_workbook(report_path)
    ws = wb.active
    column = ws.max_column + 1
    ws.cell(5, column, "Receita por produtos (BRL)")
    ws.cell(6, column, "R$ 89,90")
    wb.save(report_path)
    wb.close()
    report = parse_vendas_br_xlsx(report_path)
    row = report.items[0]
    assert row.receita_produtos_centavos == 8990

    old_report = replace(report, items=(replace(row, receita_produtos_centavos=None, receita_fonte=None),))
    assert imp.confirm_parsed_report(old_report).novos_aplicados == 1
    before = inv.get_stock_balance(ids["preto_m"])
    charts = SalesChartService(db_path)
    start, end = date(2026, 12, 7), date(2026, 12, 9)
    assert charts.build(start, end)["points"][1]["gross_cents"] is None
    assert not imp.preview_parsed_report(report).ja_importado_identico
    assert imp.confirm_parsed_report(report).atualizados_aplicados == 1
    assert inv.get_stock_balance(ids["preto_m"]) == before

    api_row = replace(row, chave_item_externa="API-formats-the-variation-differently",
                      receita_produtos_centavos=8991, receita_fonte="API_ML")
    imp.confirm_parsed_report(replace(report, arquivo_hash="api-overlap", items=(api_row,)))
    result = charts.build(start, end, (ids["preto_m"],))
    assert result["points"][1] == {"label": "08/12/2026", "units": 1, "gross_cents": 8990, "missing": 0}
    assert result["points"][0]["units"] == 0
    assert not charts.build(start, end, (ids["azul_g"],))["points"]
    with TestClient(create_app(db_path), base_url="http://127.0.0.1:8765") as client:
        page = client.get("/graficos?start=2026-12-07&end=2026-12-09")
        assert page.status_code == 200
        assert "Unidades vendidas" in page.text and "Faturamento bruto" in page.text
        assert client.get("/static/sales-charts.js").status_code == 200
        assert client.get("/graficos?start=2026-12-09&end=2026-12-07").status_code == 400


@pytest.mark.parametrize(
    ("header", "has_unchanged_item"),
    [
        ("Venda com solicitação de alteração", False),
        ("Pacote de 2 produtos com 1 alteração", True),
    ],
)
def test_exchange_groups_and_incomplete_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], header: str, has_unchanged_item: bool
) -> None:
    from fastapi.testclient import TestClient

    from ml_inventory.adapters.web.app import create_app

    db_path, inv, imp, ids = _setup_catalog(tmp_path)
    parent_date = "8 de dezembro de 2026 16:00 hs."
    original_date = "5 de dezembro de 2026 14:00 hs."
    child = {"pacote_diversos": "Sim", "sku": "SKU-PRETO-M", "unidades": 1}
    rows = [
        {
            "numero_venda": "PARENT",
            "data_venda": parent_date,
            "estado": header,
            "envio_forma_entrega": "Mercado Envios Full",
            "envio_data_a_caminho": "8 de dezembro de 2026 17:00 hs.",
        },
        dict(child, numero_venda="REPLACEMENT", data_venda=parent_date, estado="Troca entregue."),
        dict(child, numero_venda="ORIGINAL", data_venda=original_date, estado="Venda entregue"),
    ]
    if has_unchanged_item:
        rows.append(dict(child, numero_venda="UNCHANGED", data_venda=original_date, estado="Entregue"))
    rows.append(dict(
        child, numero_venda="NEXT", data_venda=parent_date,
        estado="Entregue", deposito="Loja", envio_forma_entrega="Correios e pontos de envio",
    ))
    rows.append(dict(
        child, numero_venda="CONFLICT", data_venda=parent_date,
        estado="Entregue", deposito="Loja", envio_forma_entrega="Mercado Envios Full",
    ))
    path = _build_vendas_br_xlsx(tmp_path / "vendas-alteracoes.xlsx", rows)
    with path.open("rb") as stream:
        workbook = openpyxl.load_workbook(stream)
    sheet = workbook.active
    sheet["A2"] = "Não foi possível exibir alguns dados."
    revenue_column = sheet.max_column + 1
    sheet.cell(5, revenue_column, "Receita por produtos (BRL)")
    sheet.cell(6, revenue_column, "R$ 200,00")
    sheet.cell(6 + len(rows) - 2, revenue_column, "R$ 89,90")
    workbook.save(path)
    workbook.close()

    report = parse_vendas_br_xlsx(path)
    assert report.pacotes_pai_ignorados == 1
    assert len(report.items) == len(rows) - 1
    replacement, original, *remaining = report.items
    for exchanged in (replacement, original):
        assert exchanged.pacote_id == "PARENT"
        assert exchanged.canal == CanalLogistico.FULL
        assert exchanged.despachado_em is None
        assert exchanged.requer_revisao_troca
        assert exchanged.receita_produtos_centavos is None
    if has_unchanged_item:
        assert remaining[0].pacote_id == "PARENT"
        assert remaining[0].canal == CanalLogistico.FULL
        assert remaining[0].despachado_em is None
        assert remaining[0].receita_produtos_centavos is None
    next_sale, conflict = remaining[-2:]
    assert next_sale.pacote_id is None and next_sale.canal == CanalLogistico.CASA
    assert next_sale.receita_produtos_centavos == 8990
    assert conflict.pacote_id is None and conflict.canal is None

    assert cli_main(["preview-xlsx", "--db", str(db_path), "--xlsx", str(path)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["pendentes"] == 3
    assert "alguns dados não foram exibidos" in preview["avisos"][0]
    with TestClient(create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1:8765") as client:
        response = client.post("/importar/previa", files={"arquivo": (path.name, path.read_bytes())})
        assert response.status_code == 200
        assert "alguns dados não foram exibidos" in response.text

    before = inv.get_stock_balance(ids["preto_m"])
    result = imp.confirm_xlsx_import(path)
    assert result.avisos == report.avisos
    assert result.pendencias_abertas == 3
    assert result.novos_aplicados == 1 + has_unchanged_item
    assert imp.reapply_open_pendencias().itens_aplicados == 0
    assert inv.get_stock_balance(ids["preto_m"]) == before
    with connect_sqlite(db_path) as conn:
        stored = {
            row["numero_venda"]: (row["quantidade_pedida"], row["receita_produtos_centavos"])
            for row in conn.execute(
                "SELECT numero_venda, quantidade_pedida, receita_produtos_centavos "
                "FROM pedidos JOIN itens_pedido ON pedidos.id = itens_pedido.pedido_id;"
            )
        }
        assert stored == ({"NEXT": (1, 8990), "UNCHANGED": (1, None)} if has_unchanged_item else {"NEXT": (1, 8990)})
        assert conn.execute("SELECT COUNT(*) FROM pendencias WHERE tipo = 'OUTRO' AND status = 'ABERTA';").fetchone()[0] == 3
    with pytest.raises(DuplicateError):
        imp.confirm_xlsx_import(path)


def test_yearless_shipping_dates_follow_historical_sale_over_new_year(tmp_path: Path) -> None:
    db_path, inv, imp, ids = _setup_catalog(tmp_path)
    path = _build_vendas_br_xlsx(
        tmp_path / "vendas-ano-anterior.xlsx",
        [{
            "numero_venda": "PRE-ABERTURA",
            "data_venda": "28 de dezembro de 2025 10:00 hs.",
            "deposito": "Loja",
            "sku": "SKU-PRETO-M",
            "unidades": 2,
            "estado": "Entregue",
            "envio_data_a_caminho": "31 de dezembro | 02:37",
            "envio_data_entrega": "2 de janeiro | 11:05",
        }],
    )
    (item,) = parse_vendas_br_xlsx(path).items
    assert item.despachado_em == "2025-12-31T02:37:00-03:00"
    assert item.data_evento_efetivo == "2026-01-02T11:05:00-03:00"
    before = inv.get_stock_balance(ids["preto_m"])
    assert imp.confirm_xlsx_import(path).novos_aplicados == 1
    assert inv.get_stock_balance(ids["preto_m"]) == before
