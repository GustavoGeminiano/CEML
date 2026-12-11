"""Tests for /grupos product grouping, renaming, stock unification, and migration v9."""

from __future__ import annotations

from contextlib import closing
from datetime import date
from io import BytesIO
from pathlib import Path
import re

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import LATEST_SCHEMA_VERSION, connect_sqlite, get_user_version, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.replenishment import ReplenishmentService
from ml_inventory.application.sales_charts import SalesChartService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    TipoIdentificadorExterno,
)
from ml_inventory.domain.models import FullPositionEntry, KitComponentSpec, OrderItemInput


def _setup_app(tmp_path: Path, name: str = "grupos.db") -> tuple[Path, InventoryService, TestClient]:
    db = tmp_path / name
    migrate_database(db, backup_dir=tmp_path / "backups")
    inv = InventoryService(db)
    client = TestClient(create_app(db, primary_backup_dir=tmp_path / "backups", run_startup_tasks=False), base_url="http://127.0.0.1:8765")
    return db, inv, client


def test_migration_v8_to_v9_creates_groups_table_and_backup(tmp_path: Path) -> None:
    db = tmp_path / "upgrade_v8.db"
    backup_dir = tmp_path / "backups"
    res_v8 = migrate_database(db, backup_dir=backup_dir, target_version=8)
    assert res_v8.current_version == 8

    inv = InventoryService(db)
    p = inv.register_product(codigo_interno="LEG-TEST-P", nome="Calça Teste P")

    upgrade = migrate_database(db, backup_dir=backup_dir)
    assert upgrade.previous_version == 8
    assert upgrade.current_version == LATEST_SCHEMA_VERSION == 9
    assert upgrade.backup_path is not None and upgrade.backup_path.is_file()

    with closing(connect_sqlite(db)) as conn:
        assert get_user_version(conn) == 9
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
        assert "grupos_produtos" in tables
        prod_cols = {r["name"] for r in conn.execute("PRAGMA table_info(produtos);").fetchall()}
        assert "grupo_id" in prod_cols
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index';").fetchall()}
        assert "idx_produtos_grupo" in indexes

    assert inv.get_product(p.id).grupo_id is None


def test_grupos_unify_home_stock_counting_orders_returns_full_and_analytics(tmp_path: Path) -> None:
    db, inv, client = _setup_app(tmp_path)
    roxa_acad = inv.register_product(
        codigo_interno="LEG-ACA-ROXO-G",
        nome="Calça Academia Roxa G",
        modelo="Academia",
        cor="ROXO",
        tamanho="G",
    )
    roxa_zero = inv.register_product(
        codigo_interno="LEG-ZERO-ROXO-G",
        nome="Calça Zero Transparência Roxa G",
        modelo="Zero Transparência",
        cor="ROXO",
        tamanho="G",
    )
    preta_m = inv.register_product(
        codigo_interno="LEG-PRETA-M",
        nome="Calça Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )

    inv.add_external_link(
        produto_id=roxa_acad.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="FULL_ACA",
    )
    inv.add_external_link(
        produto_id=roxa_zero.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="FULL_ZERO",
    )
    inv.add_external_link(
        produto_id=preta_m.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="FULL_PRETA",
    )

    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(roxa_acad.id, 6, 0), (preta_m.id, 10, 0)],
    )
    inv.record_full_position_lot(
        referencia_em="2026-12-09T11:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[
            FullPositionEntry(codigo_ml="FULL_ACA", aptas_venda=8, produto_id=roxa_acad.id),
            FullPositionEntry(codigo_ml="FULL_ZERO", aptas_venda=5, produto_id=roxa_zero.id),
            FullPositionEntry(codigo_ml="FULL_PRETA", aptas_venda=12, produto_id=preta_m.id),
        ],
    )

    # Create group combining roxa_acad + roxa_zero as "Calça Roxa G" with count = 10
    create_resp = client.post(
        "/grupos/criar",
        data={
            "nome": "Calça Roxa G",
            "produto_ids": [str(roxa_acad.id), str(roxa_zero.id)],
            "estoque_inicial": "10",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303

    groups = inv.list_product_groups()
    assert len(groups) == 1
    group = groups[0]
    principal_id = group.produto_principal_id
    assert principal_id == min(roxa_acad.id, roxa_zero.id)
    assert group.nome == "Calça Roxa G"

    # /estoque displays "Calça Roxa G" once and "Calça Preta M" normally
    estoque_html = client.get("/estoque").text
    assert "Calça Roxa G" in estoque_html
    assert "Grupo · 2 anúncios" in estoque_html
    assert "Calça Preta M" in estoque_html
    assert "Calça Academia Roxa G" not in estoque_html
    assert "Calça Zero Transparência Roxa G" not in estoque_html

    # Searching by either member title or group name finds the group
    for term in ("Academia", "Zero", "Calça Roxa G"):
        q_html = client.get(f"/estoque?q={term}").text
        assert "Calça Roxa G" in q_html

    # Product detail page redirects secondary member -> principal and displays Full sum = 13 + members
    redir = client.get(f"/produtos/{roxa_zero.id}", follow_redirects=False)
    assert redir.status_code == 303
    assert redir.headers["location"] == f"/produtos/{principal_id}"

    detail_html = client.get(f"/produtos/{principal_id}").text
    assert "Calça Roxa G" in detail_html
    assert "Peças agrupadas neste estoque (2)" in detail_html
    assert "Calça Academia Roxa G" in detail_html
    assert "Calça Zero Transparência Roxa G" in detail_html
    assert "FULL_ACA" in detail_html and "FULL_ZERO" in detail_html

    overview = {e["product"].id: e for e in inv.list_stock_overview(include_count_state=True)}
    assert overview[principal_id]["full_aptas_venda"] == 13
    assert overview[principal_id]["balance"].disponivel == 10

    # Orders across both listings reserve and deduct from "Calça Roxa G"
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-G1",
            chave_item_externa="ORD-G1::1",
            data_venda="2026-12-09T12:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=roxa_acad.id,
        )
    )
    ret_item = inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-G2",
            chave_item_externa="ORD-G2::1",
            data_venda="2026-12-09T13:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=roxa_zero.id,
            receita_produtos_centavos=12000,
            receita_fonte="VENDAS_BR",
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-G2",
            chave_item_externa="ORD-G2::1",
            data_venda="2026-12-09T14:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            produto_id=roxa_zero.id,
        )
    )

    bal = inv.get_stock_balance(principal_id)
    assert (bal.fisico, bal.reservado, bal.disponivel, bal.devolucoes_em_transito) == (9, 2, 7, 1)

    res_html = client.get(f"/estoque/{principal_id}/reservas").text
    assert "Calça Roxa G" in res_html
    assert "ORD-G1" in res_html

    dev_html = client.get(f"/estoque/{principal_id}/devolucoes").text
    assert "Calça Roxa G" in dev_html
    assert "ORD-G2" in dev_html

    # Confirm return receipt against group principal updates group stock even though order used member 2
    rec_resp = client.post(
        f"/estoque/{principal_id}/devolucoes/{ret_item.id}/receber",
        data={"tipo_retorno": "VENDA_OK", "quantidade": "1", "ocorrido_em": "2026-12-09T15:00"},
        follow_redirects=False,
    )
    assert rec_resp.status_code == 303
    bal_after_ret = inv.get_stock_balance(principal_id)
    assert (bal_after_ret.fisico, bal_after_ret.disponivel, bal_after_ret.devolucoes_em_transito) == (10, 8, 0)

    # /contagem shows "Calça Roxa G" once + batch save + deactivate/reactivate work on whole group
    contagem_html = client.get("/contagem").text
    assert "Calça Roxa G" in contagem_html
    assert "Grupo · 2 peças" in contagem_html
    assert "Calça Academia Roxa G" not in contagem_html

    st = inv.get_count_row_state(principal_id)
    batch = client.post(
        "/contagem/linhas/salvar-todas",
        json={
            "itens": [
                {
                    "produto_id": principal_id,
                    "quantidade": "14",
                    "version": st["version"],
                    "request_id": "8801",
                }
            ]
        },
    )
    assert batch.status_code == 200
    assert inv.get_stock_balance(principal_id).fisico == 14

    deact = client.post(
        f"/contagem/linha/{principal_id}/status",
        headers={"Accept": "application/json"},
        data={"ativo": "0"},
    )
    assert deact.status_code == 200
    assert inv.get_product(roxa_acad.id).ativo is False
    assert inv.get_product(roxa_zero.id).ativo is False
    assert "Calça Roxa G" not in client.get("/estoque").text

    react = client.post(
        f"/contagem/linha/{principal_id}/status",
        headers={"Accept": "application/json"},
        data={"ativo": "1"},
    )
    assert react.status_code == 200
    assert inv.get_product(roxa_acad.id).ativo is True
    assert inv.get_product(roxa_zero.id).ativo is True

    # Shipments deduct from group & forbid duplicate canonical group in same shipment
    remessa_page = client.get("/remessas").text
    assert "Calça Roxa G" in remessa_page
    assert "Calça Zero Transparência Roxa G" not in remessa_page

    dup_ship = client.post(
        "/remessas",
        data={
            "codigo": "REM-DUP",
            "enviada_em": "2026-12-09T16:00",
            "produto_id": [str(roxa_acad.id), str(roxa_zero.id)],
            "quantidade_enviada": ["2", "1"],
            "codigo_ml": ["FULL_ACA", "FULL_ZERO"],
        },
    )
    assert dup_ship.status_code == 400

    ok_ship = client.post(
        "/remessas",
        data={
            "codigo": "REM-GRP-1",
            "enviada_em": "2026-12-09T16:00",
            "produto_id": [str(roxa_zero.id)],
            "quantidade_enviada": ["3"],
            "codigo_ml": ["FULL_ZERO"],
        },
        follow_redirects=False,
    )
    assert ok_ship.status_code == 303
    bal_ship = inv.get_stock_balance(principal_id)
    assert (bal_ship.fisico, bal_ship.em_transito_full) == (11, 3)

    # Replenishment, Charts, Financeiro, and XLSX export unify by group
    plan = ReplenishmentService(db).generate_plan(
        today=date(2026, 12, 9), horizonte_semanas=2
    )
    assert [it.nome for it in plan.itens] == ["Calça Preta M", "Calça Roxa G"]

    charts = SalesChartService(db).build(
        date(2026, 12, 1), date(2026, 12, 10), product_ids=(principal_id,)
    )
    assert [p["name"] for p in charts["products"]] == ["Calça Preta M", "Calça Roxa G"]
    assert charts["ranking"][0]["name"] == "Calça Roxa G"
    assert charts["ranking"][0]["units"] >= 1
    assert charts["ranking"][0]["gross_cents"] == 12000

    fin_post = client.post(
        "/financeiro/custos",
        data={
            "month": "2026-12",
            "start": "2026-12-01",
            "amount": "42,50",
            "product": [str(principal_id)],
        },
        follow_redirects=True,
    )
    assert fin_post.status_code == 200
    with closing(connect_sqlite(db)) as conn:
        saved_costs = {
            r["product_id"]: r["cents"]
            for r in conn.execute("SELECT product_id, cents FROM finance_cost").fetchall()
        }
    assert saved_costs == {roxa_acad.id: 4250, roxa_zero.id: 4250}

    xlsx_resp = client.get("/estoque/exportar.xlsx")
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(xlsx_resp.content))
    sheet_names = [row[1] for row in wb["Estoque Atual"].iter_rows(min_row=5, values_only=True) if row[1]]
    assert sheet_names == ["Calça Preta M", "Calça Roxa G"]


def test_rename_add_remove_reassign_anchor_and_dissolve_group(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="P1", nome="Legging A Roxa G", cor="ROXO", tamanho="G")
    p2 = inv.register_product(codigo_interno="P2", nome="Legging B Roxa G", cor="ROXO", tamanho="G")
    p3 = inv.register_product(codigo_interno="P3", nome="Legging C Roxa G", cor="ROXO", tamanho="G", ativo=False)
    solo = inv.register_product(codigo_interno="SOLO", nome="Calça Avulsa P", cor="PRETO", tamanho="P")
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(p1.id, 5, 0), (solo.id, 4, 0)])

    client.post("/grupos/criar", data={"nome": "Roxa Inicial", "produto_ids": [str(p1.id), str(p2.id)]})
    gid = inv.list_product_groups()[0].id

    # Rename group
    ren_grp = client.post(f"/grupos/{gid}/renomear", data={"nome": "Calça Roxa G"}, follow_redirects=False)
    assert ren_grp.status_code == 303
    assert "Calça Roxa G" in client.get("/estoque").text
    assert "Calça Roxa G" in client.get("/contagem").text

    # Rename ungrouped standalone product
    ren_solo = client.post(f"/grupos/produtos/{solo.id}/renomear", data={"nome": "Calça Slim Preta P"})
    assert ren_solo.status_code == 200
    assert inv.get_product(solo.id).nome == "Calça Slim Preta P"
    assert "Calça Slim Preta P" in client.get("/estoque").text

    # Adding previously inactive member reactivates and attaches cleanly
    add_resp = client.post(f"/grupos/{gid}/adicionar", data={"produto_id": str(p3.id)}, follow_redirects=False)
    assert add_resp.status_code == 303
    assert inv.get_product(p3.id).ativo is True
    assert inv.get_product(p3.id).grupo_id == gid

    # Removing the current principal reassigns principal without error
    principal_before = inv.list_product_groups()[0].produto_principal_id
    assert principal_before == p1.id
    rem_resp = client.post(f"/grupos/{gid}/remover/{p1.id}", follow_redirects=False)
    assert rem_resp.status_code == 303
    updated_group = inv.list_product_groups()[0]
    assert updated_group.produto_principal_id in (p2.id, p3.id)
    assert inv.get_product(p1.id).grupo_id is None
    assert "Legging A Roxa G" in client.get("/estoque").text

    # Dissolve group preserves history and returns p2, p3 to standalone
    del_resp = client.post(f"/grupos/{gid}/excluir", follow_redirects=False)
    assert del_resp.status_code == 303
    assert inv.list_product_groups() == []
    assert inv.get_product(p2.id).grupo_id is None
    assert inv.get_product(p3.id).grupo_id is None


def test_pre_opening_group_creation_and_opening_submission(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="PRE-1", nome="Calça Modelo 1 Roxa G")
    p2 = inv.register_product(codigo_interno="PRE-2", nome="Calça Modelo 2 Roxa G")
    p3 = inv.register_product(codigo_interno="PRE-3", nome="Calça Verde P")

    resp = client.post(
        "/grupos/criar",
        data={"nome": "Calça Roxa G", "produto_ids": [str(p1.id), str(p2.id)]},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    contagem_pre = client.get("/contagem").text
    assert "Calça Roxa G" in contagem_pre
    assert "Calça Modelo 1 Roxa G" not in contagem_pre
    assert "Calça Verde P" in contagem_pre

    opening = client.post(
        "/configuracoes/abertura",
        data={
            "abertura_em": "2026-12-09T09:00",
            "motivo": "Contagem inicial com grupo",
            "abertura_produto_id": [str(p1.id), str(p3.id)],
            "abertura_fisico": ["11", "7"],
            "abertura_indisponivel": ["0", "0"],
        },
        follow_redirects=False,
    )
    assert opening.status_code == 303
    assert inv.get_stock_balance(p1.id).fisico == 11
    assert inv.get_stock_balance(p3.id).fisico == 7


def test_group_validation_guards_and_zero_external_urls(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="G-OK-1", nome="Peça 1")
    p2 = inv.register_product(codigo_interno="G-OK-2", nome="Peça 2")
    kit = inv.register_kit(
        codigo_interno="G-KIT",
        nome="Kit Proibido",
        components=[KitComponentSpec(componente_produto_id=p1.id, quantidade=2, controla_estoque=True)],
    )
    oos = inv.register_product(codigo_interno="G-OOS", nome="Fora Escopo", fora_de_escopo=True)

    # Empty name / no members / kit / oos / duplicate name / already grouped / missing ID
    assert client.post("/grupos/criar", data={"nome": "   ", "produto_ids": [str(p1.id)]}).status_code == 400
    assert client.post("/grupos/criar", data={"nome": "Grupo Vazio"}).status_code == 400
    assert client.post("/grupos/criar", data={"nome": "Com Kit", "produto_ids": [str(kit.id)]}).status_code == 400
    assert client.post("/grupos/criar", data={"nome": "Com OOS", "produto_ids": [str(oos.id)]}).status_code == 400

    assert client.post("/grupos/criar", data={"nome": "Calça Roxa G", "produto_ids": [str(p1.id)]}).status_code == 200
    assert client.post("/grupos/criar", data={"nome": "calça roxa g", "produto_ids": [str(p2.id)]}).status_code == 400
    assert client.post("/grupos/criar", data={"nome": "Outro Grupo", "produto_ids": [str(p1.id)]}).status_code == 400
    assert client.post("/grupos/9999/renomear", data={"nome": "X"}).status_code == 404

    root = Path(__file__).resolve().parents[1] / "src" / "ml_inventory" / "adapters" / "web"
    for rel in ("templates/grupos.html", "static/groups.js", "templates/base.html", "static/styles.css"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text

    grupos_html = client.get("/grupos").text
    assert "http://" not in grupos_html and "https://" not in grupos_html
    assert re.search(r"/static/styles\.css\?v=[0-9a-f]{10}", grupos_html) is not None
    assert re.search(r"/static/groups\.js\?v=[0-9a-f]{10}", grupos_html) is not None

    groups_js_resp = client.get("/static/groups.js")
    assert groups_js_resp.status_code == 200
    assert groups_js_resp.headers.get("cache-control") == "no-cache"

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert css_resp.headers.get("cache-control") == "no-cache"
    picker_block = re.search(r"label\.group-picker-item,[\s\S]*?\{([\s\S]*?)\}", css_resp.text)
    assert picker_block is not None
    assert "grid-template-columns: 24px minmax(0, 1fr);" in picker_block.group(1)
