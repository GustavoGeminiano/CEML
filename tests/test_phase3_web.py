"""Tests for Phase 3 FastAPI + Jinja2 + vendored HTMX web routes, exports, and error handling."""

from __future__ import annotations

import sqlite3
from io import BytesIO
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.backups import BackupService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    CanalLogistico,
    EstadoEstoqueItem,
    TipoIdentificadorExterno,
)
from ml_inventory.domain.models import KitComponentSpec, OrderItemInput


def _build_vendas_xlsx_bytes(rows: list[dict[str, object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["Relatório de vendas"])
    ws.append(["Status das suas vendas em 9 de dezembro de 2026, às 12:00 hs."])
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
                r.get("titulo_anuncio", "Calça"),
                r.get("variacao", ""),
                "SENTINEL_PII_COMPRADOR",
                "111.222.333-44",
                r.get("forma_entrega", "Mercado Envios"),
                r.get("data_a_caminho", ""),
                r.get("data_entrega", ""),
            ]
        )
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_full_xlsx_bytes(entries: list[dict[str, object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resumo"
    ws.append(["Relatório geral de estoque"])
    ws.append(["Atualizado em 9 de dezembro de 2026 às 16h00 h."])
    ws.append(
        [
            "Código ML",
            "SKU",
            "Anúncios com este produto",
            "Produto",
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
                e.get("produto", ""),
                int(e.get("entrada_pendente", 0)),
                int(e.get("em_transferencia", 0)),
                int(e.get("devolvidas_comprador", 0)),
                int(e.get("aptas_venda", 0)),
                int(e.get("nao_aptas_venda", 0)),
                int(e.get("temporariamente_nao_aptas", 0)),
            ]
        )
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _extract_preview_token(html: str) -> str:
    marker = 'name="token" value="'
    idx = html.find(marker)
    assert idx != -1
    start = idx + len(marker)
    end = html.find('"', start)
    return html[start:end]


@pytest.fixture()
def web_ctx(tmp_path: Path) -> tuple[Path, Path, InventoryService, TestClient, dict[str, int]]:
    db_path = tmp_path / "web_test.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)
    inv = InventoryService(db_path)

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
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        produto_id=preto_m.id,
        anuncio_id="MLB9001",
        variacao="Preto | M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=preto_m.id,
        valor="MLC-PM-9001",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        produto_id=azul_g.id,
        valor="SKU-AZUL-G",
    )
    inv.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(preto_m.id, 10), (azul_g.id, 8)],
    )

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    return db_path, backup_dir, inv, client, {
        "preto_m": preto_m.id,
        "azul_g": azul_g.id,
        "kit_2": kit_2.id,
    }


def test_static_vendored_htmx_and_zero_external_deps(
    web_ctx: tuple[Path, Path, InventoryService, TestClient, dict[str, int]],
) -> None:
    _, _, _, client, _ = web_ctx
    htmx = client.get("/static/htmx.min.js")
    assert htmx.status_code == 200
    assert "htmx" in htmx.text[:200]

    css = client.get("/static/styles.css")
    assert css.status_code == 200

    home = client.get("/")
    assert home.status_code == 200
    assert "/static/htmx.min.js" in home.text
    assert "https://" not in home.text and "http://" not in home.text
    assert "Importação" in home.text
    assert 'href="/remessas"' not in home.text
    assert "Registrar envio ao Full" not in home.text
    assert "Conferir estoque" in home.text


def test_htmx_search_reserving_orders_explanation_and_xlsx_export(
    web_ctx: tuple[Path, Path, InventoryService, TestClient, dict[str, int]],
) -> None:
    _, _, inv, client, ids = web_ctx
    pid_pm = ids["preto_m"]

    # Reserve 1 + dispatch 2 + ship 2 -> physical=8, reserved=1, available=7, transit=2
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-RES-1",
            chave_item_externa="ORD-RES-1::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.RESERVADO,
            produto_id=pid_pm,
        )
    )
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-DISP-2",
            chave_item_externa="ORD-DISP-2::1",
            data_venda="2026-12-09T10:05:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=2,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=pid_pm,
        )
    )
    inv.create_shipment(
        codigo="REM-WEB-1",
        itens=[],  # placeholder replaced below
        enviada_em="2026-12-09T11:00:00-03:00",
    ) if False else None

    from ml_inventory.domain.models import ShipmentItemInput

    inv.create_shipment(
        codigo="REM-WEB-1",
        itens=[ShipmentItemInput(produto_id=pid_pm, quantidade_enviada=2, codigo_ml="MLC-PM-9001")],
        enviada_em="2026-12-09T11:00:00-03:00",
    )

    # HTMX search by modelo/cor/tamanho
    search_res = client.get("/estoque/tabela", params={"q": "Jogger AZUL G"})
    assert search_res.status_code == 200
    assert "Calça Jogger Azul G" in search_res.text
    assert "Calça Legging Preta M" not in search_res.text

    # Clickable Reservado HTMX drawer
    res_modal = client.get(f"/estoque/{pid_pm}/reservas")
    assert res_modal.status_code == 200
    assert "ORD-RES-1" in res_modal.text

    # Product detail explanation
    det = client.get(f"/produtos/{pid_pm}")
    assert det.status_code == 200
    assert "Explicação desde a última contagem" in det.text
    assert "10 no início − 2 vendas − 2 envios ao Full = 6 em casa" in det.text

    # XLSX export verification
    exp = client.get("/estoque/exportar.xlsx")
    assert exp.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(exp.content))
    assert wb.sheetnames == ["Estoque Atual", "Pedidos Reservando", "Remessas em Aberto"]
    ws = wb["Estoque Atual"]
    rows_by_code = {r[0]: r for r in ws.iter_rows(min_row=5, values_only=True) if r[0]}
    assert rows_by_code["CALCA-PRETO-M"][5:10] == (6, 1, 0, 5, 2)
    res_ws = wb["Pedidos Reservando"]
    assert any(r[2] == "ORD-RES-1" for r in res_ws.iter_rows(min_row=2, values_only=True))
    rem_ws = wb["Remessas em Aberto"]
    assert any(r[0] == "REM-WEB-1" and r[10] == 2 for r in rem_ws.iter_rows(min_row=2, values_only=True))


def test_upload_preview_confirm_pending_link_reapply_dispatch_and_return_flows(
    web_ctx: tuple[Path, Path, InventoryService, TestClient, dict[str, int]],
) -> None:
    db_path, _, inv, client, ids = web_ctx
    pid_pm = ids["preto_m"]

    # 1. Invalid XLSX upload shows friendly Portuguese error
    bad_prev = client.post(
        "/importar/previa",
        files={"arquivo": ("invalido.xlsx", b"not-an-xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert bad_prev.status_code == 400
    assert "Falha ao abrir arquivo XLSX" in bad_prev.text

    # 2. Vendas BR upload with known item (MLB9001), unlinked ad (MLB_NEW), ambiguous dispatch, and ambiguous return
    vendas_bytes = _build_vendas_xlsx_bytes(
        [
            {
                "numero_venda": "2001",
                "data_venda": "9 de dezembro de 2026 10:00 hs.",
                "deposito": "Loja",
                "estado": "Etiqueta impressa",
                "unidades": 1,
                "anuncio_id": "MLB9001",
                "variacao": "Preto | M",
            },
            {
                "numero_venda": "2002",
                "data_venda": "9 de dezembro de 2026 10:15 hs.",
                "deposito": "Loja",
                "estado": "Entregue",
                "unidades": 2,
                "anuncio_id": "MLB_NEW",
                "variacao": "Preto | M",
                "data_a_caminho": "9 de dezembro de 2026 11:00 hs.",
                "data_entrega": "9 de dezembro de 2026 15:00 hs.",
            },
            {
                "numero_venda": "2003",
                "data_venda": "9 de dezembro de 2026 10:30 hs.",
                "deposito": "Loja",
                "estado": "Status desconhecido ML",
                "unidades": 1,
                "anuncio_id": "MLB9001",
                "variacao": "Preto | M",
            },
            {
                "numero_venda": "2004",
                "data_venda": "9 de dezembro de 2026 10:45 hs.",
                "deposito": "Loja",
                "estado": "Cancelado",
                "descricao_status": "Pacote devolvido pelo comprador",
                "unidades": 1,
                "anuncio_id": "MLB9001",
                "variacao": "Preto | M",
            },
        ]
    )

    prev_resp = client.post(
        "/importar/previa",
        files={"arquivo": ("vendas_dia.xlsx", vendas_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert prev_resp.status_code == 200
    assert "Vendas BR" in prev_resp.text
    assert "SENTINEL_PII_COMPRADOR" not in prev_resp.text
    token = _extract_preview_token(prev_resp.text)

    conf_resp = client.post("/importar/confirmar", data={"token": token})
    assert conf_resp.status_code == 200
    assert "Importação confirmada com sucesso" in conf_resp.text

    # Re-submitting same preview token is protected
    dup_conf = client.post("/importar/confirmar", data={"token": token})
    assert dup_conf.status_code == 400
    assert "Prévia expirada ou já confirmada" in dup_conf.text

    # Verify NO PII persisted in SQLite
    raw_bytes = db_path.read_bytes()
    assert b"SENTINEL_PII_COMPRADOR" not in raw_bytes
    assert b"111.222.333-44" not in raw_bytes

    # 3. Resolve VINCULO_PRODUTO pendencia via UI and reapply without re-uploading
    pend_page = client.get("/pendencias")
    assert pend_page.status_code == 200
    assert "MLB_NEW" in pend_page.text

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    p_link = conn.execute(
        "SELECT id FROM pendencias WHERE tipo='VINCULO_PRODUTO' AND status='ABERTA';"
    ).fetchone()["id"]
    p_disp = conn.execute(
        "SELECT id FROM pendencias WHERE tipo='CONFIRMACAO_DESPACHO' AND status='ABERTA';"
    ).fetchone()["id"]
    p_ret = conn.execute(
        "SELECT id FROM pendencias WHERE tipo='DEVOLUCAO_AMBIGUA' AND status='ABERTA';"
    ).fetchone()["id"]
    conn.close()

    r_link = client.post(
        f"/pendencias/{p_link}/vincular",
        data={"acao": "vincular", "produto_id": str(pid_pm), "fator_quantidade": "1"},
        follow_redirects=True,
    )
    assert r_link.status_code == 200
    assert inv.get_stock_balance(pid_pm).fisico == 8  # 10 - 2 from reapplied 2002

    # Confirm pending dispatch (2003) -> fisico 7
    r_disp = client.post(
        f"/pendencias/{p_disp}/despacho",
        data={"dispatched": "true", "ocorrido_em": "2026-12-09T12:00"},
        follow_redirects=True,
    )
    assert r_disp.status_code == 200
    assert inv.get_stock_balance(pid_pm).fisico == 7

    # Resolve pending return as damaged (2004): dispatches (-1 -> 6) and returns damaged (+1 fisico, +1 indisponivel -> 7, 1)
    r_ret = client.post(
        f"/pendencias/{p_ret}/devolucao",
        data={
            "resolucao": "avariada",
            "ocorrido_em": "2026-12-09T13:00",
            "motivo": "Zíper quebrado",
        },
        follow_redirects=True,
    )
    assert r_ret.status_code == 200
    bal_pm = inv.get_stock_balance(pid_pm)
    assert (bal_pm.fisico, bal_pm.reservado, bal_pm.indisponivel, bal_pm.disponivel) == (7, 1, 1, 5)

    # 4. Upload Estoque Geral Full and verify dated Full column (never summed with transit!)
    full_bytes = _build_full_xlsx_bytes(
        [{"codigo_ml": "MLC-PM-9001", "aptas_venda": 4, "entrada_pendente": 0, "em_transferencia": 0}]
    )
    prev_full = client.post(
        "/importar/previa",
        files={"arquivo": ("full.xlsx", full_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"abrangencia": "completo"},
    )
    assert prev_full.status_code == 200
    assert "Estoque Geral do Full" in prev_full.text
    full_token = _extract_preview_token(prev_full.text)
    conf_full = client.post(
        "/importar/confirmar",
        data={"token": full_token, "abrangencia": "parcial"},
    )
    assert conf_full.status_code == 200
    assert inv.get_last_report_dates()["estoque_full"]["abrangencia"] == "completo"

    home_after = client.get("/estoque")
    assert "09/12/2026 12:00" in home_after.text
    assert "09/12/2026 16:00" in home_after.text
    assert "4" in home_after.text


def test_web_shipments_movements_count_reversal_and_backup_restore_routes(
    web_ctx: tuple[Path, Path, InventoryService, TestClient, dict[str, int]],
    tmp_path: Path,
) -> None:
    db_path, backup_dir, inv, client, ids = web_ctx
    pid_pm = ids["preto_m"]

    # Create shipment of 10 -> 10 - 10 = 0, plus extra 2 triggers negative stock warning without blocking
    rem_resp = client.post(
        "/remessas",
        data={
            "codigo": "REM-UI-10",
            "enviada_em": "2026-12-09T10:00",
            "observacoes": "Caixa 1",
            "produto_id": [str(pid_pm), "", ""],
            "quantidade_enviada": ["10", "", ""],
            "codigo_ml": ["MLC-PM-9001", "", ""],
        },
        follow_redirects=True,
    )
    assert rem_resp.status_code == 200
    assert "REM-UI-10" in rem_resp.text
    assert inv.get_stock_balance(pid_pm).fisico == 0
    assert inv.get_stock_balance(pid_pm).em_transito_full == 10

    rem_id = inv.list_shipments()[0].id

    # Validation error: PERDA without motivo returns 400
    bad_loss = client.post(
        f"/remessas/{rem_id}/recebimentos",
        data={
            "produto_id": str(pid_pm),
            "tipo": "PERDA",
            "quantidade": "1",
            "recebido_em": "2026-12-10T10:00",
            "motivo": "   ",
        },
    )
    assert bad_loss.status_code == 400
    assert "motivo" in bad_loss.text.lower()

    # Receive 9 + 1 loss -> ENCERRADA
    client.post(
        f"/remessas/{rem_id}/recebimentos",
        data={
            "produto_id": str(pid_pm),
            "tipo": "RECEBIMENTO_FULL",
            "quantidade": "9",
            "recebido_em": "2026-12-10T10:00",
            "motivo": "",
        },
        follow_redirects=True,
    )
    close_resp = client.post(
        f"/remessas/{rem_id}/recebimentos",
        data={
            "produto_id": str(pid_pm),
            "tipo": "PERDA",
            "quantidade": "1",
            "recebido_em": "2026-12-10T11:00",
            "motivo": "Extravio no transporte",
        },
        follow_redirects=True,
    )
    assert close_resp.status_code == 200
    assert "ENCERRADA" in close_resp.text
    assert inv.get_stock_balance(pid_pm).em_transito_full == 0

    # Purchase + Full withdrawal via UI
    client.post(
        "/movimentacoes/compra",
        data={
            "produto_id": str(pid_pm),
            "quantidade": "5",
            "ocorrido_em": "2026-12-10T12:00",
            "motivo": "NF 123",
        },
        follow_redirects=True,
    )
    client.post(
        "/movimentacoes/retirada-full",
        data={
            "produto_id": str(pid_pm),
            "quantidade": "2",
            "avariada": "true",
            "ocorrido_em": "2026-12-10T13:00",
            "motivo": "Retorno com avaria",
        },
        follow_redirects=True,
    )
    bal = inv.get_stock_balance(pid_pm)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (7, 2, 5)

    # Physical count without reason -> 400
    bad_cnt = client.post(
        "/contagem",
        data={
            "produto_id": str(pid_pm),
            "quantidade_contada": "6",
            "motivo": "   ",
            "ocorrido_em": "2026-12-10T14:00",
        },
    )
    assert bad_cnt.status_code == 400

    # Valid physical count -> 6 (delta -1)
    ok_cnt = client.post(
        "/contagem",
        data={
            "produto_id": str(pid_pm),
            "quantidade_contada": "6",
            "motivo": "Contagem semanal",
            "ocorrido_em": "2026-12-10T14:00",
        },
        follow_redirects=True,
    )
    assert ok_cnt.status_code == 200
    assert inv.get_stock_balance(pid_pm).fisico == 6

    # Guided reversal of the count movement -> restores fisico to 7
    cnt_mov = [m for m in inv.list_movements(pid_pm) if m.quantidade_contada == 6][-1]
    rev_resp = client.post(
        f"/estorno/{cnt_mov.id}",
        data={"motivo": "Contei a pilha errada", "ocorrido_em": "2026-12-10T14:05"},
        follow_redirects=True,
    )
    assert rev_resp.status_code == 200
    assert inv.get_stock_balance(pid_pm).fisico == 7

    # Double reversal blocked cleanly with HTTP 400
    dup_rev = client.post(
        f"/estorno/{cnt_mov.id}",
        data={"motivo": "Segunda vez", "ocorrido_em": "2026-12-10T14:06"},
    )
    assert dup_rev.status_code == 400

    # Backup UI: configure secondary folder, run backup, mutate, restore safely
    cross_site = client.post("/backup/executar", headers={"Origin": "https://example.com"})
    assert cross_site.status_code == 403

    sec_dir = tmp_path / "cloud_drive"
    client.post(
        "/backup/configurar-secundaria",
        data={"pasta_backup": str(sec_dir)},
        follow_redirects=True,
    )
    bak_resp = client.post("/backup/executar", follow_redirects=True)
    assert bak_resp.status_code == 200
    backups = BackupService(db_path, primary_backup_dir=backup_dir).list_backups()
    assert len(backups["primary"]) >= 1
    assert len(backups["secondary"]) >= 1

    # Mutate live DB after backup
    inv.record_purchase(produto_id=pid_pm, quantidade=10, ocorrido_em="2026-12-10T15:00:00-03:00")
    assert inv.get_stock_balance(pid_pm).fisico == 17

    # Corrupt file upload restore rejected with 400 without changing DB
    bad_res = client.post(
        "/backup/restaurar-arquivo",
        files={"arquivo": ("lixo.db", b"corrupted", "application/octet-stream")},
    )
    assert bad_res.status_code == 400
    assert inv.get_stock_balance(pid_pm).fisico == 17

    # Restore valid backup via UI -> fisico back to 7
    res_resp = client.post(
        "/backup/restaurar",
        data={"caminho": str(backups["primary"][0].path)},
        follow_redirects=True,
    )
    assert res_resp.status_code == 200
    assert inv.get_stock_balance(pid_pm).fisico == 7

    # Download backup file works
    dl = client.get("/backup/baixar", params={"caminho": str(backups["primary"][0].path)})
    assert dl.status_code == 200
    assert len(dl.content) > 0


def test_web_cadastros_opening_setup_and_ui_return_confirmation(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh_ui.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)
    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Fresh DB warns about missing abertura_em
    home_fresh = client.get("/estoque")
    assert home_fresh.status_code == 200
    assert "Base sem data de abertura" in home_fresh.text

    # Register product, kit, and external link via /cadastros
    client.post(
        "/cadastros/produtos",
        data={
            "codigo_interno": "CALCA-VINHO-M",
            "nome": "Calça Vinho M",
            "modelo": "Bailarina",
            "cor": "VINHO",
            "tamanho": "M",
        },
        follow_redirects=True,
    )
    inv = InventoryService(db_path)
    vinho = inv.list_products()[0]

    client.post(
        "/cadastros/kits",
        data={
            "codigo_interno": "KIT-VINHO-FAIXA",
            "nome": "Kit Vinho + Faixa",
            "componente_produto_id": str(vinho.id),
            "quantidade": "1",
            "nome_acessorio": "Faixa",
        },
        follow_redirects=True,
    )
    client.post(
        "/cadastros/vinculos",
        data={
            "produto_id": str(vinho.id),
            "tipo_identificador": "sku_loja",
            "valor": "SKU-VINHO-M",
            "variacao": "",
            "fator_quantidade": "1",
        },
        follow_redirects=True,
    )

    # Opening via /configuracoes/abertura
    ab_resp = client.post(
        "/configuracoes/abertura",
        data={
            "abertura_em": "2026-12-09T09:00",
            "motivo": "Contagem inicial",
            "abertura_produto_id": [str(vinho.id)],
            "abertura_fisico": ["5"],
            "abertura_indisponivel": ["0"],
        },
        follow_redirects=True,
    )
    assert ab_resp.status_code == 200
    assert inv.get_stock_balance(vinho.id).fisico == 5

    # Dispatch 1 item and confirm damaged return via /movimentacoes/devolucao
    inv.sync_order_item(
        OrderItemInput(
            numero_venda="ORD-UI-RET",
            chave_item_externa="ORD-UI-RET::1",
            data_venda="2026-12-09T10:00:00-03:00",
            canal=CanalLogistico.CASA,
            quantidade_pedida=1,
            estado_alvo=EstadoEstoqueItem.DESPACHADO,
            produto_id=vinho.id,
        )
    )
    assert inv.get_stock_balance(vinho.id).fisico == 4

    ret_ui = client.post(
        "/movimentacoes/devolucao",
        data={
            "chave_item_externa": "ORD-UI-RET::1",
            "tipo_retorno": "AVARIADA",
            "ocorrido_em": "2026-12-09T14:00",
            "motivo": "Mancha na peça",
        },
        follow_redirects=True,
    )
    assert ret_ui.status_code == 200
    bal = inv.get_stock_balance(vinho.id)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (5, 1, 4)


def test_report_catalog_opening_history_and_count_replay(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    migrate_database(db)
    inv = InventoryService(db)
    client = TestClient(create_app(db, run_startup_tasks=False), base_url="http://127.0.0.1:8765")
    sample = {
        "data_venda": "7 de dezembro de 2026 08:00 hs.",
        "estado": "Entregue",
        "data_a_caminho": "7 de dezembro de 2026 09:00 hs.",
        "titulo_anuncio": "Calça Legging Preta M",
        "variacao": "Cor : Preto | Tamanho : M",
        "sku": "LEGGING-PRETA-M",
    }
    sales = _build_vendas_xlsx_bytes([
        dict(sample, numero_venda="200000001", anuncio_id="MLB101"),
        dict(sample, numero_venda="200000002", anuncio_id="MLB102"),
        dict(sample, numero_venda="200000003", anuncio_id="MLB103", sku="KIT",
             titulo_anuncio="Kit Calça Legging + Faixa"),
        dict(sample, numero_venda="200000004", anuncio_id="MLB104", sku="OUTRO-MODELO"),
        dict(sample, numero_venda="200000005", anuncio_id="MLB105", sku="CONFLITO"),
        dict(sample, numero_venda="200000006", anuncio_id="MLB106", sku="CONFLITO",
             variacao="Cor : Azul | Tamanho : G"),
    ])
    full = _build_full_xlsx_bytes([
        {"codigo_ml": "FULL01", "sku": sample["sku"], "anuncios": "101",
         "produto": "Calça Legging Preta M", "aptas_venda": 47},
        {"codigo_ml": "FULL02", "sku": "LEGGING-AZUL-G",
         "produto": "Calça Legging Azul G", "aptas_venda": 20},
    ])

    def preview(slot: str):
        return client.post(f"/importar/arquivos/{slot}/previa")

    def confirm(page):
        return client.post("/importar/confirmar", data={"token": _extract_preview_token(page.text)})

    client.post("/importar/arquivos/vendas/salvar", files={"arquivo": ("vendas.xlsx", sales)})
    page = preview("vendas")
    assert "Cadastrar peças" in page.text
    assert "Peças a cadastrar: 2" in page.text
    assert inv.list_products() == []
    assert "Cadastro concluído" in confirm(page).text
    products = inv.list_products()
    assert len(products) == 2
    groups = inv.list_product_groups()
    assert len(groups) == 1
    assert groups[0].nome == "Calça Legging Preto M"
    assert {
        sum(1 for lnk in inv.list_external_links_for_product(p.id) if lnk.produto_id == p.id)
        for p in products
    } == {1, 2}
    assert {len(inv.list_external_links_for_product(p.id)) for p in products} == {3}
    assert inv.list_movements() == []
    assert "0 peça(s) nova(s)" in confirm(preview("vendas")).text

    client.post("/importar/arquivos/estoque_full/salvar", files={"arquivo": ("full.xlsx", full)})
    assert "Importação confirmada" in confirm(preview("estoque_full")).text
    products = inv.list_products()
    assert len(products) == 3
    assert inv.list_movements() == []
    linked = next(
        p
        for p in products
        if sum(1 for lnk in inv.list_external_links_for_product(p.id) if lnk.produto_id == p.id) == 3
    )
    opening = client.post("/configuracoes/abertura", data={
        "abertura_em": "2026-12-09T08:00", "motivo": "Inventário inicial",
        "abertura_produto_id": [str(p.id) for p in products],
        "abertura_fisico": ["12" if p.id == linked.id else "" for p in products],
        "abertura_indisponivel": ["0"] * len(products),
    })
    assert "Contagem inicial de abertura registrada" in opening.text
    page = preview("vendas")
    assert "Confirmar importação" in page.text
    assert "Importação confirmada" in confirm(page).text
    assert inv.get_stock_balance(linked.id).fisico == 12
    assert len(inv.list_movements()) == 1
    assert "Arquivo idêntico" in preview("vendas").text
    assert "Arquivo idêntico" in preview("estoque_full").text

    uncounted = next(p for p in products if p.cor == "AZUL")
    endpoint = f"/contagem/linha/{uncounted.id}"
    payload = {"version": "0", "request_id": "123", "quantidade": "0"}
    saved = client.post(endpoint, data=payload)
    assert saved.status_code == 200
    assert saved.json()["quantity"] == 0
    assert client.post(endpoint, data=payload).status_code == 200
    stale = client.post(endpoint, data=dict(payload, request_id="124", quantidade="7"))
    assert stale.status_code == 409
    assert stale.json()["quantity"] == 0
    assert len(inv.list_movements(produto_id=uncounted.id)) == 1
    applied = client.post(endpoint, data=dict(
        payload, version=stale.json()["version"], request_id="124", quantidade="7",
    ))
    assert applied.status_code == 200
    assert inv.get_stock_balance(uncounted.id).fisico == 7
    assert client.post(endpoint, data=payload).json()["quantity"] == 7


def test_report_catalog_full_first_then_vendas_reuses_rel_product(tmp_path: Path) -> None:
    db = tmp_path / "full_first.db"
    migrate_database(db)
    inv = InventoryService(db)
    client = TestClient(create_app(db, run_startup_tasks=False), base_url="http://127.0.0.1:8765")

    full = _build_full_xlsx_bytes([
        {"codigo_ml": "LGYQ99415", "sku": "CLZTRAZG002", "anuncios": "",
         "produto": "Calça Legging Feminina Azul G", "aptas_venda": 5},
    ])
    sales = _build_vendas_xlsx_bytes([
        {
            "numero_venda": "200000099",
            "data_venda": "7 de dezembro de 2026 08:00 hs.",
            "estado": "Entregue",
            "data_a_caminho": "7 de dezembro de 2026 09:00 hs.",
            "anuncio_id": "MLB999",
            "titulo_anuncio": "Calça Legging Feminina Azul G",
            "variacao": "Cor : Azul | Tamanho : G",
            "sku": "CLZTRAZG002",
        },
    ])

    client.post("/importar/arquivos/estoque_full/salvar", files={"arquivo": ("full.xlsx", full)})
    full_prev = client.post("/importar/arquivos/estoque_full/previa")
    assert full_prev.status_code == 200
    client.post("/importar/confirmar", data={"token": _extract_preview_token(full_prev.text)})
    assert len(inv.list_products()) == 1

    p = inv.list_products()[0]
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(p.id, 10, 0)])

    client.post("/importar/arquivos/vendas/salvar", files={"arquivo": ("vendas.xlsx", sales)})
    sales_prev = client.post("/importar/arquivos/vendas/previa")
    assert sales_prev.status_code == 200
    assert "already exists" not in sales_prev.text
    assert "Confirmar importação" in sales_prev.text
    confirm_resp = client.post("/importar/confirmar", data={"token": _extract_preview_token(sales_prev.text)})
    assert "Importação confirmada" in confirm_resp.text
    assert len(inv.list_products()) == 1
    assert len(inv.list_external_links_for_product(p.id)) == 2
