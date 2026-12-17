"""Tests for reverting out-of-scope (`Fora de escopo`) links back to open pendencias."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_xlsx_bytes
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import CanalLogistico, TipoIdentificadorExterno


def _build_vendas_xlsx(rows_data: list[dict]) -> bytes:
    headers = [
        "N.º de venda",
        "Data de venda",
        "Depósito",
        "Estado",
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
        "Total (BRL)",
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["", "", "", "", "Relatório Vendas BR em 16 de dezembro de 2026 12:00 hs."])
    ws.append([])
    ws.append([])
    ws.append([])
    ws.append([])
    ws.append(headers)
    for r in rows_data:
        ws.append([r.get(h, "") for h in headers])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_revert_single_and_post_exclusion_out_of_scope_via_web(tmp_path: Path) -> None:
    db_path = tmp_path / "oos_revert.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    calca = inv.register_product(codigo_interno="CALCA-M", nome="Calça Legging Preta M", cor="PRETO", tamanho="M")
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[(calca.id, 10)])

    xlsx_1 = _build_vendas_xlsx([
        {
            "N.º de venda": "ORD-1",
            "Data de venda": "10 de dezembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 2,
            "SKU": "ERR-1",
            "# de anúncio": "MLB777",
            "Título do anúncio": "Calça marcada fora por engano",
            "Variação": "Preto M",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "10 de dezembro de 2026 11:00 hs.",
            "Data de entrega": "11 de dezembro de 2026 12:00 hs.",
            "Receita por produtos (BRL)": 120.00,
            "Total (BRL)": 100.00,
        },
    ])
    res1 = imp.confirm_parsed_report(parse_xlsx_bytes(xlsx_1, filename="v1.xlsx"))
    assert res1.pendencias_abertas == 1

    with TestClient(create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1:8765") as client:
        pend_id = imp.list_pendencias_grouped()["link_groups"][0]["representative_id"]
        # Mark out of scope by mistake
        mark_resp = client.post(
            f"/pendencias/{pend_id}/vincular",
            data={"acao": "fora_de_escopo"},
            follow_redirects=False,
        )
        assert mark_resp.status_code == 303
        assert inv.get_stock_balance(calca.id).fisico == 10

        # Appears in FORA_ESCOPO tab and has undo button in RESOLVIDA
        oos_tab = client.get("/pendencias?status=FORA_ESCOPO")
        assert oos_tab.status_code == 200
        assert "MLB777" in oos_tab.text
        assert "Voltar para pendências" in oos_tab.text

        resolved_tab = client.get("/pendencias?status=RESOLVIDA")
        assert resolved_tab.status_code == 200
        assert "Voltar ao escopo" in resolved_tab.text

        # Now import a SECOND sale while still marked Fora de escopo (creates OOS item without prior RESOLVIDA pendencia!)
        xlsx_2 = _build_vendas_xlsx([
            {
                "N.º de venda": "ORD-2",
                "Data de venda": "12 de dezembro de 2026 10:00 hs.",
                "Depósito": "Loja",
                "Estado": "Entregue",
                "Pacote de diversos produtos": "Não",
                "Pertence a um kit": "Não",
                "Unidades": 1,
                "SKU": "ERR-1",
                "# de anúncio": "MLB777",
                "Título do anúncio": "Calça marcada fora por engano",
                "Variação": "Preto M",
                "Forma de entrega": "Correios e pontos de envio",
                "Data a caminho": "12 de dezembro de 2026 11:00 hs.",
                "Data de entrega": "13 de dezembro de 2026 12:00 hs.",
                "Receita por produtos (BRL)": 60.00,
                "Total (BRL)": 50.00,
            },
        ])
        assert imp.confirm_parsed_report(parse_xlsx_bytes(xlsx_2, filename="v2.xlsx")).fora_escopo_registrados == 1

        link_id = imp.list_out_of_scope_links()[0]["id"]
        undo_resp = client.post(
            f"/pendencias/fora-de-escopo/{link_id}/voltar",
            data={"return_to": "/pendencias?status=ABERTA"},
            follow_redirects=False,
        )
        assert undo_resp.status_code == 303

        # Both ORD-1 and ORD-2 must now be back in ABERTA!
        open_groups = imp.list_pendencias_grouped()["link_groups"]
        assert len(open_groups) == 1
        assert open_groups[0]["count"] == 2
        assert imp.list_out_of_scope_links() == []

        with closing(connect_sqlite(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM itens_pedido WHERE fora_de_escopo = 1").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM vinculos_externos").fetchone()[0] == 0

        # Now link the reopened group to Calça M -> must deduct all 3 units (2 + 1)!
        new_pend_id = open_groups[0]["representative_id"]
        link_resp = client.post(
            f"/pendencias/{new_pend_id}/vincular",
            data={"acao": "vincular", "produto_id": str(calca.id), "fator_quantidade": "1"},
            follow_redirects=False,
        )
        assert link_resp.status_code == 303
        assert inv.get_stock_balance(calca.id).fisico == 7


def test_revert_listing_batch_and_full_codigo_ml_oos(tmp_path: Path) -> None:
    db_path = tmp_path / "oos_batch.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    inv.register_product(codigo_interno="C-BASE", nome="Calça Base", cor="PRETO", tamanho="G")
    inv.record_opening(abertura_em="2026-12-01T08:00:00-03:00", physical_counts=[])

    # Listing MLB555 with 2 variations + CODIGO_ML Full item
    xlsx = _build_vendas_xlsx([
        {
            "N.º de venda": "ORD-P",
            "Data de venda": "10 de dezembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "S-P",
            "# de anúncio": "MLB555",
            "Título do anúncio": "Calça Lote",
            "Variação": "Preto P",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "10 de dezembro de 2026 11:00 hs.",
        },
        {
            "N.º de venda": "ORD-M",
            "Data de venda": "10 de dezembro de 2026 10:05 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "S-M",
            "# de anúncio": "MLB555",
            "Título do anúncio": "Calça Lote",
            "Variação": "Preto M",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "10 de dezembro de 2026 11:05 hs.",
        },
    ])
    imp.confirm_parsed_report(parse_xlsx_bytes(xlsx, filename="lote.xlsx"))
    imp.mark_listing_out_of_scope("MLB555")
    assert len(imp.list_out_of_scope_links()) == 2
    assert imp.list_pendencias_grouped()["summary"]["actionable_badge_count"] == 0

    with TestClient(create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1:8765") as client:
        resp = client.post(
            "/pendencias/fora-de-escopo/anuncio/voltar",
            data={"anuncio_id": "MLB555"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
    assert imp.list_out_of_scope_links() == []
    assert imp.list_pendencias_grouped()["summary"]["unique_link_groups"] == 2

    # Full CODIGO_ML imported after OOS link -> revert reconstructs open Full pendencia (nullable importacao_id safe!)
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="MLC-BACK-1",
        fora_de_escopo=True,
    )
    with closing(connect_sqlite(db_path)) as conn:
        lote_cur = conn.execute(
            """
            INSERT INTO lotes_posicoes_full(referencia_em, abrangencia, observacoes, importacao_id, created_at)
            VALUES ('2026-12-15T10:00:00-03:00', 'completo', 'Manual Full snapshot', NULL, '2026-12-15T10:00:00-03:00')
            """
        )
        conn.execute(
            """
            INSERT INTO posicoes_full(lote_id, codigo_ml, produto_id, aptas_venda, created_at)
            VALUES (?, 'MLC-BACK-1', NULL, 4, '2026-12-15T10:00:00-03:00')
            """,
            (lote_cur.lastrowid,),
        )
        conn.commit()
    full_link_id = imp.list_out_of_scope_links()[0]["id"]
    rev = imp.revert_out_of_scope_link(full_link_id)
    assert rev["pendencias_reabertas"] == 1
    groups = imp.list_pendencias_grouped()["link_groups"]
    assert len(groups) == 3
    assert any(g.get("codigo_ml_bruto") == "MLC-BACK-1" for g in groups)
