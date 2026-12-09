"""Tests for ODS ESTOQUE structural parsing, catalog bootstrap CLI, and XLSX header readiness."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import openpyxl
import pytest

from ml_inventory.adapters.cli.main import main as cli_main
from ml_inventory.adapters.spreadsheets.ods_estoque import (
    inspect_xlsx_headers,
    parse_ods_estoque,
)
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application.bootstrap import (
    apply_bootstrap_manifest,
    generate_bootstrap_manifest,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    CanalLogistico,
    EstadoEstoqueItem,
    TipoIdentificadorExterno,
)
from ml_inventory.domain.errors import BootstrapError
from ml_inventory.domain.models import OrderItemInput


def _write_synthetic_ods(path: Path, sheets: dict[str, list[list[str | int | float]]]) -> Path:
    """Create a valid OpenDocument Spreadsheet (.ods) file readable by python-calamine."""
    table_xml_parts: list[str] = []
    for sheet_name, rows in sheets.items():
        row_xml_parts: list[str] = []
        for row in rows:
            cell_xml: list[str] = []
            for cell in row:
                if cell == "" or cell is None:
                    cell_xml.append("<table:table-cell/>")
                elif isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    cell_xml.append(
                        f'<table:table-cell office:value-type="float" office:value="{cell}">'
                        f"<text:p>{cell}</text:p></table:table-cell>"
                    )
                else:
                    txt = escape(str(cell))
                    cell_xml.append(
                        f'<table:table-cell office:value-type="string"><text:p>{txt}</text:p></table:table-cell>'
                    )
            row_xml_parts.append(f'<table:table-row>{"".join(cell_xml)}</table:table-row>')
        table_xml_parts.append(
            f'<table:table table:name="{escape(sheet_name)}">{"".join(row_xml_parts)}</table:table>'
        )

    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'office:version="1.2">'
        "<office:body><office:spreadsheet>"
        f'{"".join(table_xml_parts)}'
        "</office:spreadsheet></office:body></office:document-content>"
    )
    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "mimetype",
            "application/vnd.oasis.opendocument.spreadsheet",
            compress_type=zipfile.ZIP_STORED,
        )
        zf.writestr("content.xml", content_xml.encode("utf-8"))
        zf.writestr("META-INF/manifest.xml", manifest_xml.encode("utf-8"))
    return path


def _build_fixture_ods(tmp_path: Path) -> Path:
    estoque_rows: list[list[str | int | float]] = [
        ["SKU", "Loja", "Full", "Trans Full", "Em trânsito", "Total", "Comprar"],
        ["PRETO P", 99, 5, 0, 0, 104, 0],
        ["PRETO M", 42, 12, 0, 0, 54, 0],
        [],
        ["", 141, 17, 0, 0, 158, 0],
        ["", "", "", "", "TOTAL ", 158, 0],
        ["", "", "", "", "", "", "TT ESTQ", 158],
        ["MEIA B", 10, "", "", "", "", ""],
        ["", 10, "VALOR", 100, "TOTAL ", 100],
        ["FX PRETO", 15, "", "", "", "", ""],
        ["", 15, "VALOR", 50, "TOTAL ", 50],
        # Repeated header + duplicate row labels
        ["SKU", "Loja", "Full", "Trans Full", "Em trânsito", "Total", "Comprar"],
        ["CAL DUP M", 4, "", "", "", "", ""],
        ["CAL DUP M", 6, "", "", "", "", ""],
    ]
    # Decoy Vendas sheet with cross-sheet IDs that must NEVER be auto-guessed
    vendas_rows: list[list[str | int | float]] = [
        ["SKU", "Anuncio"],
        ["PRETO M", "MLB-NEVER-GUESS-FROM-OTHER-SHEET"],
    ]
    return _write_synthetic_ods(
        tmp_path / "synthetic_controle.ods",
        {"ESTOQUE": estoque_rows, "Vendas": vendas_rows},
    )


def test_parse_ods_handles_blocks_repeated_headers_subtotals_and_duplicates(tmp_path: Path) -> None:
    ods_path = _build_fixture_ods(tmp_path)
    structure = parse_ods_estoque(ods_path)

    assert structure.sheet_name == "ESTOQUE"
    assert structure.skipped_header_rows == (1, 12)
    assert structure.skipped_subtotal_rows == (5, 6, 7, 9, 11)
    assert [r.label for r in structure.rows] == [
        "PRETO P",
        "PRETO M",
        "MEIA B",
        "FX PRETO",
        "CAL DUP M",
        "CAL DUP M",
    ]
    assert structure.duplicate_labels == ("CAL DUP M",)
    assert structure.rows[-2].is_duplicate_label is True
    assert structure.rows[-2].occurrence == 1
    assert structure.rows[-1].occurrence == 2


def test_bootstrap_requires_explicit_selection_and_verified_mappings(tmp_path: Path) -> None:
    ods_path = _build_fixture_ods(tmp_path)
    db_path = tmp_path / "inv.db"
    migrate_database(db_path)

    # CLI must refuse bootstrap without --manifest
    rc = cli_main(["bootstrap", "--db", str(db_path), "--ods", str(ods_path)])
    assert rc == 2

    # Unverified generated manifest must be rejected
    manifest = generate_bootstrap_manifest(ods_path)
    with pytest.raises(BootstrapError, match="UNVERIFIED"):
        apply_bootstrap_manifest(db_path, ods_path, manifest)

    # Active item without identity_verified or external mappings must be rejected
    manifest_missing_id = generate_bootstrap_manifest(ods_path)
    for item in manifest_missing_id["items"]:
        if item["ods_label"] == "PRETO M":
            item["decision"] = "ACTIVE"
            item["identity_verified"] = False
            item["product"] = {"codigo_interno": "CALCA-PRETO-M", "nome": "Calça Preta M"}
        else:
            item["decision"] = "IGNORE"
    with pytest.raises(BootstrapError, match="unverified identity"):
        apply_bootstrap_manifest(db_path, ods_path, manifest_missing_id)

    # Active item with identity_verified=True but empty external_mappings must be rejected
    manifest_missing_map = generate_bootstrap_manifest(ods_path)
    for item in manifest_missing_map["items"]:
        if item["ods_label"] == "PRETO M":
            item["decision"] = "ACTIVE"
            item["identity_verified"] = True
            item["product"] = {"codigo_interno": "CALCA-PRETO-M", "nome": "Calça Preta M"}
            item["external_mappings"] = []
        else:
            item["decision"] = "IGNORE"
    with pytest.raises(BootstrapError, match="confirmed external mapping"):
        apply_bootstrap_manifest(db_path, ods_path, manifest_missing_map)


def test_bootstrap_enrolls_active_out_of_scope_both_kits_and_converging_ids(
    tmp_path: Path,
) -> None:
    ods_path = _build_fixture_ods(tmp_path)
    db_path = tmp_path / "inv.db"
    manifest_path = tmp_path / "manifest.json"
    migrate_database(db_path)

    assert cli_main(["generate-manifest", "--ods", str(ods_path), "--output", str(manifest_path)]) == 0
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    for item in manifest["items"]:
        lbl = item["ods_label"]
        if lbl == "PRETO M":
            item["decision"] = "ACTIVE"
            item["identity_verified"] = True
            item["product"] = {
                "codigo_interno": "CALCA-PRETO-M",
                "nome": "Calça Legging Preta M",
                "modelo": "Legging Zero Transparência",
                "cor": "PRETO",
                "tamanho": "M",
            }
            item["external_mappings"] = [
                {
                    "tipo_identificador": "anuncio_variacao",
                    "anuncio_id": "MLB9000000001",
                    "variacao": "Preto | M",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "anuncio_variacao",
                    "anuncio_id": "MLB9000000002",
                    "variacao": "Cor: Preto | Tamanho: M",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "sku_loja",
                    "valor": "SKU-SYN-PRETO-M",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "codigo_ml",
                    "valor": "MLC-SYN-PRETO-M",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "variation_id",
                    "valor": "VAR-SYN-FUTURE-1",
                    "confirmado": False,
                },
            ]
        elif lbl in ("MEIA B", "FX PRETO"):
            item["decision"] = "OUT_OF_SCOPE"
            item["product"] = {
                "codigo_interno": f"OOS-{lbl.replace(' ', '-')}",
                "nome": lbl,
            }
        else:
            item["decision"] = "IGNORE"

    manifest["kits"] = [
        {
            "codigo_interno": "KIT-2-CALCAS-PRETO-M",
            "nome": "Kit 2 Calças Pretas M",
            "cor": "PRETO",
            "tamanho": "M",
            "identity_verified": True,
            "components": [
                {
                    "componente_codigo_interno": "CALCA-PRETO-M",
                    "quantidade": 2,
                    "controla_estoque": True,
                }
            ],
            "external_mappings": [
                {
                    "tipo_identificador": "anuncio_variacao",
                    "anuncio_id": "MLB9000000010",
                    "variacao": "Kit 2 Preto M",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "sku_loja",
                    "valor": "SKU-SYN-KIT-2-PRETO-M",
                    "confirmado": True,
                },
            ],
        },
        {
            "codigo_interno": "KIT-CALCA-FAIXA-PRETO-M",
            "nome": "Kit 1 Calça Preta M + 1 Faixa Fitness",
            "cor": "PRETO",
            "tamanho": "M",
            "identity_verified": True,
            "components": [
                {
                    "componente_codigo_interno": "CALCA-PRETO-M",
                    "quantidade": 1,
                    "controla_estoque": True,
                },
                {
                    "nome_acessorio": "Faixa Fitness",
                    "quantidade": 1,
                    "controla_estoque": False,
                },
            ],
            "external_mappings": [
                {
                    "tipo_identificador": "anuncio_variacao",
                    "anuncio_id": "MLB9000000011",
                    "variacao": "Kit Calça + Faixa",
                    "confirmado": True,
                },
                {
                    "tipo_identificador": "codigo_ml",
                    "valor": "MLC-SYN-KIT-FAIXA",
                    "confirmado": True,
                },
            ],
        },
    ]

    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    assert (
        cli_main(
            [
                "bootstrap",
                "--db",
                str(db_path),
                "--ods",
                str(ods_path),
                "--manifest",
                str(manifest_path),
            ]
        )
        == 0
    )

    svc = InventoryService(db_path)
    conn = connect_sqlite(db_path)
    try:
        # Must NOT import ODS numeric balances or guess Vendas sheet IDs
        assert conn.execute("SELECT COUNT(*) FROM movimentacoes;").fetchone()[0] == 0
        assert svc.get_config()["abertura_em"] is None
        guessed = svc.resolve_external_link(
            tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
            anuncio_id="MLB-NEVER-GUESS-FROM-OTHER-SHEET",
            variacao="",
        )
        assert guessed is None

        preto_row = conn.execute(
            "SELECT * FROM produtos WHERE codigo_interno = 'CALCA-PRETO-M';"
        ).fetchone()
        assert preto_row is not None and preto_row["ativo"] == 1 and preto_row["fora_de_escopo"] == 0

        # Out-of-scope designation preserved
        oos_rows = conn.execute("SELECT * FROM produtos WHERE fora_de_escopo = 1 ORDER BY id;").fetchall()
        assert len(oos_rows) == 2
        assert all(r["controla_estoque"] == 0 and r["ativo"] == 0 for r in oos_rows)

        # Converging external links for PRETO M
        links = svc.list_external_links_for_product(int(preto_row["id"]))
        assert len(links) == 5

        # Both kits enrolled properly
        kit1 = conn.execute(
            "SELECT id FROM produtos WHERE codigo_interno = 'KIT-2-CALCAS-PRETO-M';"
        ).fetchone()
        kit2 = conn.execute(
            "SELECT id FROM produtos WHERE codigo_interno = 'KIT-CALCA-FAIXA-PRETO-M';"
        ).fetchone()
        assert kit1 is not None and kit2 is not None
        comps1 = svc.get_kit_components(int(kit1["id"]))
        comps2 = svc.get_kit_components(int(kit2["id"]))
        assert len(comps1) == 1 and comps1[0].quantidade == 2 and comps1[0].controla_estoque is True
        assert len(comps2) == 2
        assert any(c.controla_estoque is True and c.quantidade == 1 for c in comps2)
        assert any(c.controla_estoque is False and c.nome_acessorio == "Faixa Fitness" for c in comps2)
    finally:
        conn.close()

    # Re-running bootstrap is idempotent
    res_again = apply_bootstrap_manifest(db_path, ods_path, manifest)
    assert res_again.active_products == 1
    assert res_again.kits_enrolled == 2


def test_xlsx_header_inspection_on_synthetic_reports(tmp_path: Path) -> None:
    vendas_path = tmp_path / "synthetic_vendas.xlsx"
    wb_v = openpyxl.Workbook()
    ws_v = wb_v.active
    ws_v.title = "Vendas BR"
    ws_v.append(["Resumo"])
    ws_v.append([])
    ws_v.append([])
    ws_v.append(["Vendas", "Anúncios"])
    ws_v.append(
        [
            "N.º de venda",
            "Data de venda",
            "Depósito",
            "Estado",
            "Pacote de diversos produtos",
            "Pertence a um kit",
            "Unidades",
            "SKU",
            "# de anúncio",
            "Variação",
        ]
    )
    wb_v.save(vendas_path)

    full_path = tmp_path / "synthetic_full.xlsx"
    wb_f = openpyxl.Workbook()
    ws_f = wb_f.active
    ws_f.title = "Resumo"
    for _ in range(8):
        ws_f.append(["Relatório geral de estoque"])
    ws_f.append(["Código ML", "SKU", "Anúncios com este produto", "Agrupador de variações"])
    ws_f.append(
        [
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
        ]
    )
    wb_f.save(full_path)

    v_info = inspect_xlsx_headers(vendas_path)
    f_info = inspect_xlsx_headers(full_path)
    assert v_info.report_kind == "VENDAS_BR" and v_info.is_valid is True
    assert f_info.report_kind == "ESTOQUE_FULL" and f_info.is_valid is True


def test_optional_real_structure_only_validation(tmp_path: Path) -> None:
    """Optionally validate real attachment structures and ODS manifest import when env vars are set."""
    real_ods = os.environ.get("ML_INVENTORY_REAL_ODS_PATH")
    real_vendas = os.environ.get("ML_INVENTORY_REAL_VENDAS_PATH")
    real_full = os.environ.get("ML_INVENTORY_REAL_FULL_PATH")
    if not (real_ods or real_vendas or real_full):
        pytest.skip("Real spreadsheet env vars not set; synthetic suite used.")

    if real_ods:
        ods_struct = parse_ods_estoque(real_ods)
        assert len(ods_struct.blocks) >= 1
        assert len(ods_struct.rows) >= 1

        # Verify real ODS imports cleanly via an explicit verified manifest using synthetic IDs in tmp_path
        real_db = tmp_path / "real_ods_check.db"
        migrate_database(real_db)
        manifest = generate_bootstrap_manifest(real_ods)
        manifest["items"][0]["decision"] = "ACTIVE"
        manifest["items"][0]["identity_verified"] = True
        manifest["items"][0]["product"] = {
            "codigo_interno": "SYN-REAL-CATALOG-1",
            "nome": "Synthetic Catalog Verification Item 1",
        }
        manifest["items"][0]["external_mappings"] = [
            {
                "tipo_identificador": "sku_loja",
                "valor": "SYN-REAL-SKU-1",
                "confirmado": True,
            }
        ]
        for entry in manifest["items"][1:]:
            entry["decision"] = "IGNORE"

        res = apply_bootstrap_manifest(real_db, real_ods, manifest)
        assert res.active_products == 1
        assert res.external_links_enrolled == 1
    if real_vendas:
        v_info = inspect_xlsx_headers(real_vendas)
        assert v_info.report_kind == "VENDAS_BR" and v_info.is_valid is True
    if real_full:
        f_info = inspect_xlsx_headers(real_full)
        assert f_info.report_kind == "ESTOQUE_FULL" and f_info.is_valid is True


def _base_valid_manifest(ods_path: Path) -> dict:
    manifest = generate_bootstrap_manifest(ods_path)
    for item in manifest["items"]:
        lbl = item["ods_label"]
        if lbl == "PRETO M":
            item["decision"] = "ACTIVE"
            item["identity_verified"] = True
            item["product"] = {"codigo_interno": "CALCA-PRETO-M", "nome": "Calça Preta M"}
            item["external_mappings"] = [
                {"tipo_identificador": "sku_loja", "valor": "SKU-PRETO-M", "confirmado": True}
            ]
        elif lbl == "PRETO P":
            item["decision"] = "ACTIVE"
            item["identity_verified"] = True
            item["product"] = {"codigo_interno": "CALCA-PRETO-P", "nome": "Calça Preta P"}
            item["external_mappings"] = [
                {"tipo_identificador": "sku_loja", "valor": "SKU-PRETO-P", "confirmado": True}
            ]
        elif lbl == "MEIA B":
            item["decision"] = "OUT_OF_SCOPE"
            item["product"] = {"codigo_interno": "OOS-MEIA-B", "nome": "MEIA B"}
        else:
            item["decision"] = "IGNORE"
    return manifest


def test_bootstrap_rejects_duplicate_external_ids_role_conflicts_and_nonliteral_booleans(
    tmp_path: Path,
) -> None:
    ods_path = _build_fixture_ods(tmp_path)

    # 1) Duplicate external identifier mapped to another product in the same manifest
    db1 = tmp_path / "dup_ext.db"
    migrate_database(db1)
    m_dup_ext = _base_valid_manifest(ods_path)
    m_dup_ext["items"][0]["external_mappings"] = [
        {"tipo_identificador": "sku_loja", "valor": "SKU-SHARED", "confirmado": True}
    ]
    m_dup_ext["items"][1]["external_mappings"] = [
        {"tipo_identificador": "sku_loja", "valor": "SKU-SHARED", "confirmado": True}
    ]
    with pytest.raises(BootstrapError, match="Duplicate external identifier"):
        apply_bootstrap_manifest(db1, ods_path, m_dup_ext)

    # 2) External identifier already mapped in DB to a different product cannot be overwritten
    db2 = tmp_path / "db_ext_conflict.db"
    migrate_database(db2)
    svc2 = InventoryService(db2)
    other = svc2.register_product(codigo_interno="OUTRA-CALCA", nome="Outra Calça")
    svc2.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=other.id,
        valor="SKU-PRETO-M",
    )
    m_ext_db = _base_valid_manifest(ods_path)
    with pytest.raises(BootstrapError, match="Conflicting external identifier"):
        apply_bootstrap_manifest(db2, ods_path, m_ext_db)

    # 3) Repeated internal code changing role (physical -> kit) or existing stock history
    db3 = tmp_path / "role_conflict.db"
    migrate_database(db3)
    m_role = _base_valid_manifest(ods_path)
    m_role["kits"] = [
        {
            "codigo_interno": "CALCA-PRETO-M",
            "nome": "Kit colidindo com físico",
            "identity_verified": True,
            "components": [
                {"componente_codigo_interno": "CALCA-PRETO-P", "quantidade": 2, "controla_estoque": True}
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-COL", "confirmado": True}
            ],
        }
    ]
    with pytest.raises(BootstrapError, match="conflicts with an existing product/kit code"):
        apply_bootstrap_manifest(db3, ods_path, m_role)

    db3b = tmp_path / "history_conflict.db"
    migrate_database(db3b)
    svc3b = InventoryService(db3b)
    existing_prod = svc3b.register_product(codigo_interno="CALCA-PRETO-M", nome="Calça Preta M")
    svc3b.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(existing_prod.id, 5)],
    )
    with pytest.raises(BootstrapError, match="history"):
        apply_bootstrap_manifest(db3b, ods_path, _base_valid_manifest(ods_path))

    # 4) Explicit confirmations must require literal booleans (no defaults, no truthy strings)
    db4 = tmp_path / "bools.db"
    migrate_database(db4)
    m_missing_confirm = _base_valid_manifest(ods_path)
    del m_missing_confirm["items"][1]["external_mappings"][0]["confirmado"]
    with pytest.raises(BootstrapError, match="confirmado"):
        apply_bootstrap_manifest(db4, ods_path, m_missing_confirm)

    m_str_false = _base_valid_manifest(ods_path)
    m_str_false["items"][1]["external_mappings"][0]["confirmado"] = "false"
    with pytest.raises(BootstrapError, match="literal JSON boolean"):
        apply_bootstrap_manifest(db4, ods_path, m_str_false)

    m_str_id_ver = _base_valid_manifest(ods_path)
    m_str_id_ver["items"][1]["identity_verified"] = "true"
    with pytest.raises(BootstrapError, match="unverified identity"):
        apply_bootstrap_manifest(db4, ods_path, m_str_id_ver)

    m_str_comp_ctrl = _base_valid_manifest(ods_path)
    m_str_comp_ctrl["kits"] = [
        {
            "codigo_interno": "KIT-STR-CTRL",
            "nome": "Kit String Controla",
            "identity_verified": True,
            "components": [
                {
                    "componente_codigo_interno": "CALCA-PRETO-M",
                    "quantidade": 2,
                    "controla_estoque": "false",
                }
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-STR", "confirmado": True}
            ],
        }
    ]
    with pytest.raises(BootstrapError, match="literal JSON boolean"):
        apply_bootstrap_manifest(db4, ods_path, m_str_comp_ctrl)


def test_bootstrap_checks_block_active_kit_comps_and_blocks_reapplication_mutations(
    tmp_path: Path,
) -> None:
    ods_path = _build_fixture_ods(tmp_path)
    db_path = tmp_path / "kit_prot.db"
    migrate_database(db_path)

    # 1) Wrong block_id on item or manifest blocks rejected
    m_bad_item_block = _base_valid_manifest(ods_path)
    m_bad_item_block["items"][1]["block_id"] = "block_99"
    with pytest.raises(BootstrapError, match="block_id"):
        apply_bootstrap_manifest(db_path, ods_path, m_bad_item_block)

    m_bad_top_blocks = _base_valid_manifest(ods_path)
    m_bad_top_blocks["blocks"] = ["block_1"]
    with pytest.raises(BootstrapError, match="blocks"):
        apply_bootstrap_manifest(db_path, ods_path, m_bad_top_blocks)

    # 2) Tracked kit component referencing OUT_OF_SCOPE or inactive physical product rejected
    m_oos_comp = _base_valid_manifest(ods_path)
    m_oos_comp["kits"] = [
        {
            "codigo_interno": "KIT-BAD-OOS",
            "nome": "Kit com OOS",
            "identity_verified": True,
            "components": [
                {"componente_codigo_interno": "OOS-MEIA-B", "quantidade": 1, "controla_estoque": True}
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-OOS", "confirmado": True}
            ],
        }
    ]
    with pytest.raises(BootstrapError, match="unknown, inactive, out-of-scope"):
        apply_bootstrap_manifest(db_path, ods_path, m_oos_comp)

    svc = InventoryService(db_path)
    svc.register_product(
        codigo_interno="CALCA-INATIVA",
        nome="Calça Inativa",
        ativo=False,
    )
    m_inactive_comp = _base_valid_manifest(ods_path)
    m_inactive_comp["kits"] = [
        {
            "codigo_interno": "KIT-BAD-INACTIVE",
            "nome": "Kit com Inativa",
            "identity_verified": True,
            "components": [
                {"componente_codigo_interno": "CALCA-INATIVA", "quantidade": 1, "controla_estoque": True}
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-INACT", "confirmado": True}
            ],
        }
    ]
    with pytest.raises(BootstrapError, match="unknown, inactive, out-of-scope"):
        apply_bootstrap_manifest(db_path, ods_path, m_inactive_comp)

    # 3) Valid one-time bootstrap with kit, then reserve kit, then block modified reapplication
    m_valid = _base_valid_manifest(ods_path)
    m_valid["kits"] = [
        {
            "codigo_interno": "KIT-2-PRETO-M",
            "nome": "Kit 2 Calças Pretas M",
            "identity_verified": True,
            "components": [
                {"componente_codigo_interno": "CALCA-PRETO-M", "quantidade": 2, "controla_estoque": True}
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-2-PM", "confirmado": True}
            ],
        }
    ]
    apply_bootstrap_manifest(db_path, ods_path, m_valid)

    conn = connect_sqlite(db_path)
    try:
        pm_id = int(
            conn.execute("SELECT id FROM produtos WHERE codigo_interno = 'CALCA-PRETO-M';").fetchone()["id"]
        )
        kit_id = int(
            conn.execute("SELECT id FROM produtos WHERE codigo_interno = 'KIT-2-PRETO-M';").fetchone()["id"]
        )
    finally:
        conn.close()

    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(pm_id, 10)])
    svc.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-KIT-PROT-1",
            chave_item_externa="ORD-KIT-PROT-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=kit_id,
            pertence_a_kit=True,
        )
    )
    assert svc.get_stock_balance(pm_id).reservado == 2

    # Mutated manifest attempting to change kit composition must be rejected, preserving reservation
    m_mutated = _base_valid_manifest(ods_path)
    m_mutated["kits"] = [
        {
            "codigo_interno": "KIT-2-PRETO-M",
            "nome": "Kit 2 Calças Pretas M",
            "identity_verified": True,
            "components": [
                {"componente_codigo_interno": "CALCA-PRETO-M", "quantidade": 3, "controla_estoque": True}
            ],
            "external_mappings": [
                {"tipo_identificador": "sku_loja", "valor": "SKU-KIT-2-PM", "confirmado": True}
            ],
        }
    ]
    with pytest.raises(BootstrapError, match="reapplication"):
        apply_bootstrap_manifest(db_path, ods_path, m_mutated)

    assert svc.get_stock_balance(pm_id).reservado == 2
    assert svc.get_kit_components(kit_id)[0].quantidade == 2


def test_generate_manifest_default_output_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ods_path = _build_fixture_ods(tmp_path)
    monkeypatch.chdir(tmp_path)
    rc = cli_main(["generate-manifest", "--ods", str(ods_path)])
    assert rc == 0
    assert (tmp_path / "data" / "manifest.json").exists()
