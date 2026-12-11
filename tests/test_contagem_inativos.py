"""Tests for deactivating/reactivating rows and batch saving on /contagem."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.finance import page as finance_page
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import CanalLogistico, EstadoEstoqueItem
from ml_inventory.domain.models import KitComponentSpec, OrderItemInput


def _setup_app(tmp_path: Path, name: str = "contagem.db") -> tuple[Path, InventoryService, TestClient]:
    db = tmp_path / name
    migrate_database(db)
    inv = InventoryService(db)
    client = TestClient(create_app(db, run_startup_tasks=False), base_url="http://127.0.0.1:8765")
    return db, inv, client


def test_contagem_initial_renders_active_rows_batch_bar_and_hidden_inactive_group(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="LEG-PRETO-M", nome="Legging Preta M", modelo="Legging", cor="PRETO", tamanho="M")
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(p1.id, 6, 0)])

    resp = client.get("/contagem")
    assert resp.status_code == 200
    html = resp.text

    assert "http://" not in html and "https://" not in html
    assert re.search(r"/static/styles\.css\?v=[0-9a-f]{10}", html) is not None
    assert re.search(r"/static/count\.js\?v=[0-9a-f]{10}", html) is not None
    assert "Retirar da contagem" in html
    assert 'id="contagem-lote-barra"' in html
    assert 'id="salvar-todas-contagens"' in html
    assert "Salvar todas as alterações" in html

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert css_resp.headers.get("cache-control") == "no-cache"
    batch_block = re.search(r"\.count-batch-bar\s*\{([^}]*)\}", css_resp.text)
    assert batch_block is not None
    assert "top: 72px;" in batch_block.group(1)
    assert "bottom:" not in batch_block.group(1)
    assert "flex-wrap: nowrap;" in css_resp.text

    js_resp = client.get("/static/count.js")
    assert js_resp.status_code == 200
    assert js_resp.headers.get("cache-control") == "no-cache"
    assert "salvar-todas-contagens" in js_resp.text
    assert "pageshow" in js_resp.text

    group_match = re.search(r'<details[^>]*id="produtos-inativos-grupo"[^>]*>', html)
    assert group_match is not None
    tag = group_match.group(0)
    assert " hidden" in tag
    assert " open" not in tag


def test_deactivate_and_reactivate_product_via_json_and_html_and_preserve_history(tmp_path: Path) -> None:
    db, inv, client = _setup_app(tmp_path)
    preto_m = inv.register_product(
        codigo_interno="LEG-PRETO-M",
        nome="Legging Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    azul_g = inv.register_product(
        codigo_interno="LEG-AZUL-G",
        nome="Legging Azul G",
        modelo="Legging",
        cor="AZUL",
        tamanho="G",
    )
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(preto_m.id, 5, 0)])

    # Record historical sale and cost for preto_m before deactivating
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-HIST-1",
            chave_item_externa="ORD-HIST-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=preto_m.id,
        )
    )
    cost_resp = client.post(
        "/financeiro/custos",
        data={
            "month": "2026-12",
            "start": "2026-12-01",
            "amount": "35,00",
            "product": [str(preto_m.id)],
        },
        follow_redirects=True,
    )
    assert cost_resp.status_code == 200
    movs_before = len(inv.list_movements(produto_id=preto_m.id))
    assert movs_before == 2

    # 1. Deactivate preto_m via JSON endpoint
    deact = client.post(
        f"/contagem/linha/{preto_m.id}/status",
        headers={"Accept": "application/json"},
        data={"ativo": "0"},
    )
    assert deact.status_code == 200
    payload = deact.json()
    assert payload["produto_id"] == preto_m.id
    assert payload["ativo"] is False
    assert payload["quantity"] == 4
    assert isinstance(payload["version"], int)
    assert int(payload["request_id"]) > 0
    assert payload["message"] == "Peça retirada da contagem."

    # DB state and history preserved
    assert inv.get_product(preto_m.id).ativo is False
    assert len(inv.list_movements(produto_id=preto_m.id)) == movs_before
    with closing(connect_sqlite(db)) as conn:
        cost_rows = conn.execute(
            "SELECT product_id, cents FROM finance_cost WHERE product_id = ?",
            (preto_m.id,),
        ).fetchall()
        assert [(r["product_id"], r["cents"]) for r in cost_rows] == [(preto_m.id, 3500)]
        fin = finance_page(conn, "2026-12")
        assert fin["b"]["cogs"] == 3500
        order_count = conn.execute(
            "SELECT COUNT(*) FROM itens_pedido WHERE produto_id = ?",
            (preto_m.id,),
        ).fetchone()[0]
        assert order_count == 1
    assert "Legging Preta M" in client.get("/financeiro?month=2026-12").text

    # 2. /contagem renders preto_m inside closed, visible #produtos-inativos-grupo
    page = client.get("/contagem").text
    group_match = re.search(
        r'(<details[^>]*id="produtos-inativos-grupo"[^>]*>)(.*?)</details>',
        page,
        re.DOTALL,
    )
    assert group_match is not None
    group_tag, group_body = group_match.group(1), group_match.group(2)
    assert " hidden" not in group_tag
    assert " open" not in group_tag
    assert "Legging Preta M" in group_body
    assert "Voltar para contagem" in group_body
    assert "count-row-inactive" in group_body

    active_section = page.split('id="produtos-inativos-grupo"')[0]
    assert "Legging Azul G" in active_section
    assert "Legging Preta M" not in active_section

    # 3. Excluded from /estoque and /reposicao, marked Inativo in /cadastros
    estoque_html = client.get("/estoque").text
    assert "Legging Preta M" not in estoque_html
    assert "Legging Azul G" in estoque_html

    reposicao_html = client.get("/reposicao").text
    assert "Legging Preta M" not in reposicao_html

    cadastros_html = client.get("/cadastros").text
    assert "Inativo" in cadastros_html

    # 4. Direct count submission on inactive product fails with 400
    state = inv.get_count_row_state(preto_m.id)
    blocked = client.post(
        f"/contagem/linha/{preto_m.id}",
        data={"quantidade": "10", "version": str(state["version"]), "request_id": "9001"},
    )
    assert blocked.status_code == 400
    assert "inativa" in blocked.json()["message"].lower()

    # 5. Reactivate via HTML form fallback (303 redirect to /contagem)
    react = client.post(
        f"/contagem/linha/{preto_m.id}/status",
        data={"ativo": "1"},
        follow_redirects=False,
    )
    assert react.status_code == 303
    assert react.headers["location"].startswith("/contagem?ok=")
    assert inv.get_product(preto_m.id).ativo is True

    restored_page = client.get("/contagem").text
    group_match2 = re.search(r'<details[^>]*id="produtos-inativos-grupo"[^>]*>', restored_page)
    assert group_match2 is not None
    assert " hidden" in group_match2.group(0)
    assert "Legging Preta M" in restored_page.split('id="produtos-inativos-grupo"')[0]
    assert "Legging Preta M" in client.get("/estoque").text


def test_pre_opening_deactivate_and_reactivate(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="LEG-1", nome="Calça Ativa P", modelo="Legging", cor="PRETO", tamanho="P")
    p2 = inv.register_product(codigo_interno="LEG-2", nome="Calça Retirada M", modelo="Legging", cor="PRETO", tamanho="M")

    # Deactivate p2 before initial opening
    resp = client.post(
        f"/contagem/linha/{p2.id}/status",
        data={"ativo": "0"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    html = resp.text

    abertura_form_match = re.search(r'<form[^>]*id="abertura"[^>]*>(.*?)</form>', html, re.DOTALL)
    assert abertura_form_match is not None
    abertura_body = abertura_form_match.group(1)
    assert f'value="{p1.id}"' in abertura_body
    assert f'value="{p2.id}"' not in abertura_body

    group_match = re.search(r'<details[^>]*id="produtos-inativos-grupo"[^>]*>(.*?)</details>', html, re.DOTALL)
    assert group_match is not None
    assert " hidden" not in group_match.group(0)
    assert "Calça Retirada M" in group_match.group(1)
    assert "Voltar para contagem" in group_match.group(1)

    # Save opening with only p1
    abertura = client.post(
        "/configuracoes/abertura",
        data={
            "abertura_em": "2026-12-09T09:00",
            "motivo": "Abertura inicial",
            "abertura_produto_id": [str(p1.id)],
            "abertura_fisico": ["8"],
            "abertura_indisponivel": ["0"],
        },
        follow_redirects=True,
    )
    assert abertura.status_code == 200
    assert inv.get_stock_balance(p1.id).fisico == 8
    assert inv.get_product(p2.id).ativo is False

    # Post-opening page keeps p2 in inactive group
    post_html = client.get("/contagem").text
    assert 'id="abertura"' not in post_html
    assert "Calça Retirada M" in post_html.split('id="produtos-inativos-grupo"')[1]

    # Reactivating p2 restores it cleanly to active counting with N/A
    re_resp = client.post(f"/contagem/linha/{p2.id}/status", data={"ativo": "1"}, follow_redirects=True)
    assert re_resp.status_code == 200
    assert inv.get_product(p2.id).ativo is True
    assert inv.get_count_row_state(p2.id)["quantity"] is None


def test_pre_opening_all_inactive_disables_opening_until_reactivated(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="LEG-SOLO", nome="Calça Solo P", modelo="Legging", cor="PRETO", tamanho="P")

    client.post(f"/contagem/linha/{p1.id}/status", data={"ativo": "0"})
    html = client.get("/contagem").text
    assert 'id="contagem-ativos-vazio"' in html
    assert re.search(r'<button[^>]*disabled[^>]*>\s*Salvar abertura inicial', html) is not None

    client.post(f"/contagem/linha/{p1.id}/status", data={"ativo": "1"})
    html2 = client.get("/contagem").text
    assert 'id="contagem-ativos-vazio"' not in html2
    assert f'value="{p1.id}"' in html2


def test_contagem_status_validation_guards(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    phys = inv.register_product(codigo_interno="LEG-OK", nome="Legging M", modelo="Legging", cor="PRETO", tamanho="M")
    kit = inv.register_kit(
        codigo_interno="KIT-2",
        nome="Kit 2 Calças",
        components=[KitComponentSpec(componente_produto_id=phys.id, quantidade=2, controla_estoque=True)],
    )
    oos = inv.register_product(codigo_interno="FORA-1", nome="Item Fora de Escopo", fora_de_escopo=True)

    for target_id in (kit.id, oos.id):
        json_err = client.post(
            f"/contagem/linha/{target_id}/status",
            headers={"Accept": "application/json"},
            data={"ativo": "0"},
        )
        assert json_err.status_code == 400
        html_err = client.post(f"/contagem/linha/{target_id}/status", data={"ativo": "0"})
        assert html_err.status_code == 400

    bad_flag = client.post(
        f"/contagem/linha/{phys.id}/status",
        headers={"Accept": "application/json"},
        data={"ativo": "abc"},
    )
    assert bad_flag.status_code == 400

    missing = client.post(
        "/contagem/linha/999999/status",
        headers={"Accept": "application/json"},
        data={"ativo": "0"},
    )
    assert missing.status_code == 404


def test_batch_save_counts_idempotency_conflicts_and_guards(tmp_path: Path) -> None:
    _, inv, client = _setup_app(tmp_path)
    p1 = inv.register_product(codigo_interno="P1", nome="Calça 1", modelo="Legging", cor="PRETO", tamanho="P")
    p2 = inv.register_product(codigo_interno="P2", nome="Calça 2", modelo="Legging", cor="PRETO", tamanho="M")
    p3 = inv.register_product(codigo_interno="P3", nome="Calça 3", modelo="Legging", cor="PRETO", tamanho="G")
    p4 = inv.register_product(codigo_interno="P4", nome="Calça 4", modelo="Legging", cor="AZUL", tamanho="P")

    # Pre-opening guard
    pre_resp = client.post(
        "/contagem/linhas/salvar-todas",
        json={"itens": [{"produto_id": p1.id, "quantidade": "3", "version": "0", "request_id": "101"}]},
    )
    assert pre_resp.status_code == 400

    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(p1.id, 5, 0), (p3.id, 2, 0), (p4.id, 1, 0)],
    )
    inv.set_product_active(produto_id=p4.id, ativo=False)

    s1 = inv.get_count_row_state(p1.id)
    s2 = inv.get_count_row_state(p2.id)
    assert s2["quantity"] is None

    batch_payload = {
        "itens": [
            {"produto_id": p1.id, "quantidade": "9", "version": s1["version"], "request_id": "5001"},
            {"produto_id": p2.id, "quantidade": "0", "version": s2["version"], "request_id": "5002"},
        ]
    }
    first = client.post("/contagem/linhas/salvar-todas", json=batch_payload)
    assert first.status_code == 200
    body = first.json()
    assert body["saved_count"] == 2
    assert body["conflict_count"] == 0
    assert body["error_count"] == 0
    assert [r["status"] for r in body["results"]] == ["ok", "ok"]
    assert all(int(r["request_id"]) > 0 for r in body["results"])
    assert inv.get_stock_balance(p1.id).fisico == 9
    assert inv.get_count_row_state(p2.id)["quantity"] == 0

    # Idempotent replay with exact same request_ids creates no extra movements
    movs_p1 = len(inv.list_movements(produto_id=p1.id))
    movs_p2 = len(inv.list_movements(produto_id=p2.id))
    replay = client.post("/contagem/linhas/salvar-todas", json=batch_payload)
    assert replay.status_code == 200
    assert replay.json()["saved_count"] == 2
    assert len(inv.list_movements(produto_id=p1.id)) == movs_p1
    assert len(inv.list_movements(produto_id=p2.id)) == movs_p2

    # Advance p2 version behind the scenes to induce conflict on p2 in a mixed batch
    s2_latest = inv.get_count_row_state(p2.id)
    inv.save_count_row(produto_id=p2.id, quantidade=4, version=s2_latest["version"], request_id=5099)

    s1_latest = inv.get_count_row_state(p1.id)
    s3_latest = inv.get_count_row_state(p3.id)
    s4_latest = inv.get_count_row_state(p4.id)

    mixed = client.post(
        "/contagem/linhas/salvar-todas",
        json={
            "itens": [
                {"produto_id": p1.id, "quantidade": "12", "version": s1_latest["version"], "request_id": "6001"},
                {"produto_id": p2.id, "quantidade": "1", "version": s2_latest["version"], "request_id": "6002"},
                {"produto_id": p4.id, "quantidade": "7", "version": s4_latest["version"], "request_id": "6003"},
                {"produto_id": p3.id, "quantidade": "-1", "version": s3_latest["version"], "request_id": "6004"},
            ]
        },
    )
    assert mixed.status_code == 200
    mix = mixed.json()
    assert mix["saved_count"] == 1
    assert mix["conflict_count"] == 1
    assert mix["error_count"] == 2
    by_pid = {item["produto_id"]: item for item in mix["results"]}
    assert by_pid[p1.id]["status"] == "ok"
    assert by_pid[p1.id]["quantity"] == 12
    assert by_pid[p2.id]["status"] == "conflict"
    assert by_pid[p2.id]["quantity"] == 4
    assert by_pid[p4.id]["status"] == "error"
    assert by_pid[p3.id]["status"] == "error"
    assert inv.get_stock_balance(p1.id).fisico == 12
    assert inv.get_stock_balance(p2.id).fisico == 4

    # Empty, duplicate product_id, malformed payload return 400
    assert client.post("/contagem/linhas/salvar-todas", json={"itens": []}).status_code == 400
    assert client.post(
        "/contagem/linhas/salvar-todas",
        json={
            "itens": [
                {"produto_id": p1.id, "quantidade": "1", "version": 0, "request_id": "7001"},
                {"produto_id": p1.id, "quantidade": "2", "version": 0, "request_id": "7002"},
            ]
        },
    ).status_code == 400
    assert client.post(
        "/contagem/linhas/salvar-todas",
        content=b"{broken",
        headers={"Content-Type": "application/json"},
    ).status_code == 400


def test_count_js_and_templates_contain_no_external_urls() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "ml_inventory" / "adapters" / "web"
    for rel in ("static/count.js", "templates/contagem.html", "templates/cadastros.html", "static/styles.css"):
        content = (root / rel).read_text(encoding="utf-8")
        assert "http://" not in content and "https://" not in content
