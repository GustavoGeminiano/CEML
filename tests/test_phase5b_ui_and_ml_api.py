"""Phase 5B tests: clean responsive drawer UI, morning bulk count, and Mercado Livre OAuth2/API sync."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.mercadolivre import (
    MercadoLivreClient,
    MercadoLivreConfigStore,
    MercadoLivreSyncService,
    build_authorization_url,
    extract_code_from_input,
    generate_pkce_pair,
)
from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.backups import BackupService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    TipoIdentificadorExterno,
    TipoMovimentacao,
)
from ml_inventory.domain.errors import ValidationError
from ml_inventory.domain.models import KitComponentSpec
from ml_inventory.domain.normalization import SAO_PAULO_TZ


class _FakeMLHttpRouter:
    """Offline HTTP transport simulating Mercado Livre OAuth2, Items, Full Stock, Orders, and Shipments."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.token_exchange_count = 0
        self.refresh_count = 0
        self.force_401_once = False
        self.fail_inventory_ids: set[str] = set()
        self.items_search_active: list[str] = ["MLB1001", "MLB1002"]
        self.items_search_paused: list[str] = []
        self.items_payloads: dict[str, dict[str, Any]] = {}
        self.fulfillment_stocks: dict[str, dict[str, Any]] = {}
        self.user_product_stocks: dict[str, dict[str, Any]] = {}
        self.orders: list[dict[str, Any]] = []
        self.shipments: dict[str, dict[str, Any]] = {}

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, bytes]:
        self.calls.append((method, url))
        parsed = urlparse(url)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/oauth/token" and method == "POST":
            form = parse_qs((body or b"").decode("utf-8"))
            grant = form.get("grant_type", [""])[0]
            if grant == "authorization_code":
                self.token_exchange_count += 1
                return 200, json.dumps(
                    {
                        "access_token": "ACCESS-TOK-1",
                        "refresh_token": "REFRESH-TOK-1",
                        "expires_in": 21600,
                        "user_id": 999888,
                    }
                ).encode("utf-8")
            if grant == "refresh_token":
                self.refresh_count += 1
                return 200, json.dumps(
                    {
                        "access_token": f"ACCESS-TOK-REF-{self.refresh_count}",
                        "refresh_token": f"REFRESH-TOK-ROTATED-{self.refresh_count}",
                        "expires_in": 21600,
                        "user_id": 999888,
                    }
                ).encode("utf-8")
            return 400, json.dumps({"error": "unsupported_grant_type"}).encode("utf-8")

        if self.force_401_once:
            self.force_401_once = False
            return 401, json.dumps({"message": "invalid_token"}).encode("utf-8")

        if path == "/users/me":
            return 200, json.dumps({"id": 999888, "nickname": "LOJA_MODA_FIT"}).encode("utf-8")

        if path.endswith("/items/search"):
            status = qs.get("status", ["active"])[0]
            res = self.items_search_active if status == "active" else self.items_search_paused
            return 200, json.dumps({"results": res, "paging": {"total": len(res)}}).encode("utf-8")

        if path == "/items":
            ids = qs.get("ids", [""])[0].split(",")
            out = []
            for iid in ids:
                if iid in self.items_payloads:
                    out.append({"code": 200, "body": self.items_payloads[iid]})
            return 200, json.dumps(out).encode("utf-8")

        if path.startswith("/inventories/") and path.endswith("/stock/fulfillment"):
            inv_id = path.split("/")[2]
            if inv_id in self.fail_inventory_ids:
                return 503, json.dumps({"message": "Service temporarily unavailable"}).encode("utf-8")
            if inv_id in self.fulfillment_stocks:
                return 200, json.dumps(self.fulfillment_stocks[inv_id]).encode("utf-8")
            return 404, json.dumps({"message": "not_found"}).encode("utf-8")

        if path.startswith("/user-products/") and path.endswith("/stock"):
            up_id = path.split("/")[2]
            if up_id in self.user_product_stocks:
                return 200, json.dumps(self.user_product_stocks[up_id]).encode("utf-8")
            return 404, json.dumps({"message": "not_found"}).encode("utf-8")

        if path == "/orders/search":
            return 200, json.dumps(
                {"results": self.orders, "paging": {"total": len(self.orders)}}
            ).encode("utf-8")

        if path.startswith("/shipments/"):
            sid = path.split("/")[2]
            if sid in self.shipments:
                return 200, json.dumps(self.shipments[sid]).encode("utf-8")
            return 404, json.dumps({"message": "shipment_not_found"}).encode("utf-8")

        return 404, json.dumps({"message": f"Unhandled mock route: {path}"}).encode("utf-8")


def test_clean_responsive_drawer_ui_and_zero_external_links(tmp_path: Path) -> None:
    db_path = tmp_path / "ui_clean.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    inv = InventoryService(db_path)
    p = inv.register_product(codigo_interno="CALCA-PM", nome="Calça Preto M", cor="PRETO", tamanho="M")
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(p.id, 10)])

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    home = client.get("/estoque")
    assert home.status_code == 200
    assert 'id="menu-toggle"' in home.text
    assert 'id="nav-drawer"' in home.text
    assert "☰" in home.text
    assert 'data-label="Em Casa (Disponível)"' in home.text
    assert 'data-label="Devoluções em Trânsito"' in home.text
    assert "Conferir estoque" in home.text
    assert 'href="/remessas"' not in home.text
    assert "Registrar envio ao Full" not in home.text
    assert "/integracoes/mercadolivre" in home.text
    assert "Conta Mercado Livre" in home.text
    assert "https://" not in home.text and "http://" not in home.text


def test_morning_bulk_home_count_updates_only_changed_items(tmp_path: Path) -> None:
    db_path = tmp_path / "morning_count.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    inv = InventoryService(db_path)
    p1 = inv.register_product(codigo_interno="P1", nome="Calça Preta M", cor="PRETO", tamanho="M")
    p2 = inv.register_product(codigo_interno="P2", nome="Calça Azul G", cor="AZUL", tamanho="G")
    p3 = inv.register_product(codigo_interno="P3", nome="Calça Vinho P", cor="VINHO", tamanho="P")
    inv.record_opening(
        abertura_em="2026-12-09T08:00:00-03:00",
        physical_counts=[(p1.id, 10), (p2.id, 8), (p3.id, 5)],
    )

    app = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    page = client.get("/contagem")
    assert page.status_code == 200
    assert f"/contagem/linha/{p1.id}" in page.text
    assert "N/A indica uma peça ainda sem contagem" in page.text

    resp = client.post(
        "/contagem/lote",
        data={
            "ocorrido_em": "2026-12-09T08:30",
            "motivo": "Conferência da manhã",
            "lote_produto_id": [str(p1.id), str(p2.id), str(p3.id)],
            f"lote_qtd_{p1.id}": "7",
            f"lote_qtd_{p2.id}": "8",  # unchanged
            f"lote_qtd_{p3.id}": "",  # left blank
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "1 peça(s) atualizada(s), 2 sem alteração." in resp.text

    assert inv.get_stock_balance(p1.id).fisico == 7
    assert inv.get_stock_balance(p2.id).fisico == 8
    assert inv.get_stock_balance(p3.id).fisico == 5

    p1_movs = inv.list_movements_enriched(produto_id=p1.id)
    p2_movs = inv.list_movements_enriched(produto_id=p2.id)
    p3_movs = inv.list_movements_enriched(produto_id=p3.id)
    assert [m["tipo"] for m in p1_movs] == [
        TipoMovimentacao.AJUSTE_CONTAGEM.value,
        TipoMovimentacao.ABERTURA.value,
    ]
    assert p1_movs[0]["motivo"] == "Conferência da manhã"
    assert [m["tipo"] for m in p2_movs] == [TipoMovimentacao.ABERTURA.value]
    assert [m["tipo"] for m in p3_movs] == [TipoMovimentacao.ABERTURA.value]


def test_ml_oauth_pkce_token_refresh_and_secret_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "oauth_isolation.db"
    backup_dir = tmp_path / "backups"
    cfg_path = tmp_path / "ml_integration.json"
    migrate_database(db_path, backup_dir=backup_dir)

    verifier, challenge = generate_pkce_pair()
    assert len(verifier) > 20 and "=" not in challenge
    auth_url = build_authorization_url(
        client_id="123456",
        redirect_uri="https://minha-loja.ngrok-free.app/integracoes/mercadolivre/callback",
        code_challenge=challenge,
        state="STATE-ABC",
    )
    assert "https://auth.mercadolivre.com.br/authorization?" in auth_url
    assert "code_challenge_method=S256" in auth_url

    assert (
        extract_code_from_input(
            "https://minha-loja.ngrok-free.app/callback?code=TG-999&state=STATE-ABC",
            expected_state="STATE-ABC",
        )
        == "TG-999"
    )
    assert extract_code_from_input("TG-BARE-123", expected_state="STATE-ABC") == "TG-BARE-123"
    with pytest.raises(ValidationError, match="state"):
        extract_code_from_input(
            "https://minha-loja.ngrok-free.app/callback?code=TG-999&state=WRONG",
            expected_state="STATE-ABC",
        )

    store = MercadoLivreConfigStore(cfg_path)
    store.update(
        client_id="APP-123456",
        client_secret="SUPER-SECRET-VALUE",
        redirect_uri="https://minha-loja.ngrok-free.app/integracoes/mercadolivre/callback",
    )
    router = _FakeMLHttpRouter()
    client = MercadoLivreClient(store, http_request=router)

    generated_url = client.start_oauth()
    state_param = parse_qs(urlparse(generated_url).query)["state"][0]
    ml_state = client.exchange_code(
        f"https://minha-loja.ngrok-free.app/callback?code=TG-FIRST&state={state_param}"
    )
    assert ml_state.connected is True
    assert ml_state.seller_id == "999888"
    assert ml_state.seller_nickname == "LOJA_MODA_FIT"
    assert ml_state.access_token == "ACCESS-TOK-1"
    assert ml_state.refresh_token == "REFRESH-TOK-1"

    # POSIX file mode 0600 & public status never exposes secret/tokens
    if os.name == "posix":
        mode = stat.S_IMODE(cfg_path.stat().st_mode)
        assert mode == 0o600
    pub = store.get_public_status()
    assert "SUPER-SECRET-VALUE" not in json.dumps(pub)
    assert "ACCESS-TOK-1" not in json.dumps(pub)
    assert "REFRESH-TOK-1" not in json.dumps(pub)

    # Proactive refresh when token expires in < 5 min
    soon = (datetime.now(SAO_PAULO_TZ) + timedelta(minutes=2)).isoformat()
    store.update(token_expires_at=soon)
    token_now = client.ensure_valid_access_token()
    assert token_now == "ACCESS-TOK-REF-1"
    assert store.load().refresh_token == "REFRESH-TOK-ROTATED-1"

    # Reactive refresh on HTTP 401
    router.force_401_once = True
    me = client.get_me()
    assert me["nickname"] == "LOJA_MODA_FIT"
    assert router.refresh_count == 2
    assert store.load().access_token == "ACCESS-TOK-REF-2"

    # Verify secrets/tokens NEVER leak into SQLite DB or SQLite backups
    bkp = BackupService(db_path, primary_backup_dir=backup_dir)
    run_res = bkp.run_backup(kind="manual")
    db_bytes = db_path.read_bytes() + run_res.primary_path.read_bytes()
    for secret in (b"SUPER-SECRET-VALUE", b"ACCESS-TOK-REF-2", b"REFRESH-TOK-ROTATED-2"):
        assert secret not in db_bytes


def test_ml_sync_engine_full_orders_pii_kits_and_no_abertura_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_engine.db"
    cfg_path = tmp_path / "ml_integration.json"
    migrate_database(db_path)

    inv = InventoryService(db_path)
    preto_m = inv.register_product(codigo_interno="CALCA-PM", nome="Calça Preta M", cor="PRETO", tamanho="M")
    kit_2 = inv.register_kit(
        codigo_interno="KIT-2-PM",
        nome="Kit 2 Calças Preto M",
        components=[KitComponentSpec(componente_produto_id=preto_m.id, quantidade=2, controla_estoque=True)],
    )
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        anuncio_id="MLB1001",
        variacao="Preto | M",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="INV-FULL-PM",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=kit_2.id,
        tipo_identificador=TipoIdentificadorExterno.SKU_LOJA,
        valor="SKU-KIT2",
        confirmado=True,
    )

    store = MercadoLivreConfigStore(cfg_path)
    store.update(
        client_id="APP-1",
        client_secret="SEC-1",
        redirect_uri="https://app.example.com/callback",
        access_token="TOK-OK",
        refresh_token="REF-OK",
        token_expires_at=(datetime.now(SAO_PAULO_TZ) + timedelta(hours=4)).isoformat(),
        seller_id="999888",
        seller_nickname="LOJA_MODA_FIT",
    )
    router = _FakeMLHttpRouter()
    router.items_search_active = ["MLB1001", "MLB1002"]
    router.items_payloads = {
        "MLB1001": {
            "id": "MLB1001",
            "title": "Calça Preta M",
            "shipping": {"logistic_type": "fulfillment"},
            "variations": [
                {
                    "id": 55501,
                    "inventory_id": "INV-FULL-PM",
                    "seller_custom_field": "SKU-PM",
                }
            ],
        },
        "MLB1002": {
            "id": "MLB1002",
            "title": "Calça Fallback UserProduct",
            "shipping": {"logistic_type": "fulfillment"},
            "user_product_id": "MLBU777",
            "seller_custom_field": "SKU-UP",
        },
    }
    router.fulfillment_stocks = {
        "INV-FULL-PM": {
            "available_quantity": 7,
            "not_available_quantity": 3,
            "not_available_detail": [
                {"status": "transfer", "quantity": 1},
                {"status": "damaged", "quantity": 1},
                {"status": "waiting_for_confirmation", "quantity": 1},
            ],
        }
    }
    router.user_product_stocks = {
        "MLBU777": {
            "id": "MLBU777",
            "inventory_id": "INV-FULL-PM",  # duplicates INV-FULL-PM -> must deduplicate cleanly!
            "locations": [{"type": "meli_facility", "quantity": 99}],
        }
    }

    client = MercadoLivreClient(store, http_request=router)
    sync_svc = MercadoLivreSyncService(db_path, client, store)

    # 1. Sync BEFORE abertura_em: Full updates, sales skipped cleanly without error
    res_pre = sync_svc.sync_all()
    assert res_pre.success is True
    assert res_pre.full_synced is True
    assert res_pre.skipped_sales_no_abertura is True
    snaps = inv.get_product_full_positions(preto_m.id)
    assert len(snaps) == 1
    assert snaps[0].aptas_venda == 7
    assert snaps[0].em_transferencia == 1
    assert snaps[0].nao_aptas_venda == 1
    assert snaps[0].entrada_pendente == 1

    # 2. Record opening count = 10, then sync CASA + FULL + KIT + RETURN orders (with buyer PII present in API)
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(preto_m.id, 10)])
    router.orders = [
        # CASA reserved (paid + ready_to_ship) -> reservado +1
        {
            "id": 20001,
            "status": "paid",
            "date_created": "2026-12-09T09:00:00.000-03:00",
            "buyer": {"id": 111, "nickname": "SENTINEL_BUYER_API", "billing_info": {"doc_number": "12345678900"}},
            "shipping": {"id": 9001},
            "order_items": [
                {
                    "quantity": 1,
                    "item": {
                        "id": "MLB1001",
                        "title": "Calça Preta M",
                        "variation_id": 55501,
                        "variation_attributes": [{"name": "Cor", "value_name": "Preto"}, {"name": "Tamanho", "value_name": "M"}],
                    },
                }
            ],
        },
        # CASA shipped kit of 2 -> fisico -2
        {
            "id": 20002,
            "status": "paid",
            "date_created": "2026-12-09T09:10:00.000-03:00",
            "buyer": {"nickname": "SENTINEL_BUYER_2"},
            "shipping": {"id": 9002},
            "order_items": [
                {
                    "quantity": 1,
                    "seller_sku": "SKU-KIT2",
                    "item": {"id": "MLB-KIT2", "title": "Kit 2 Calças"},
                }
            ],
        },
        # CASA return in transit (not_delivered) -> fisico -1 (dispatched) + devolucoes_em_transito +1
        {
            "id": 20003,
            "status": "paid",
            "date_created": "2026-12-09T09:20:00.000-03:00",
            "shipping": {"id": 9003},
            "order_items": [
                {
                    "quantity": 1,
                    "item": {
                        "id": "MLB1001",
                        "title": "Calça Preta M",
                        "variation_attributes": [{"value_name": "Preto"}, {"value_name": "M"}],
                    },
                }
            ],
        },
        # FULL delivered -> does NOT touch home stock
        {
            "id": 20004,
            "status": "paid",
            "date_created": "2026-12-09T09:30:00.000-03:00",
            "shipping": {"id": 9004},
            "order_items": [
                {
                    "quantity": 3,
                    "item": {
                        "id": "MLB1001",
                        "title": "Calça Preta M",
                        "variation_attributes": [{"value_name": "Preto"}, {"value_name": "M"}],
                    },
                }
            ],
        },
    ]
    router.shipments = {
        "9001": {"id": 9001, "logistic_type": "drop_off", "status": "ready_to_ship"},
        "9002": {
            "id": 9002,
            "logistic_type": "xd_drop_off",
            "status": "shipped",
            "status_history": {"date_shipped": "2026-12-09T10:00:00.000-03:00"},
        },
        "9003": {
            "id": 9003,
            "logistic_type": "drop_off",
            "status": "shipped",
            "status_history": {
                "date_shipped": "2026-12-09T09:40:00.000-03:00",
            },
        },
        "9004": {
            "id": 9004,
            "logistic_type": "fulfillment",
            "status": "delivered",
            "status_history": {
                "date_shipped": "2026-12-09T09:50:00.000-03:00",
                "date_delivered": "2026-12-09T11:00:00.000-03:00",
            },
        },
    }

    res = sync_svc.sync_all()
    assert res.success is True
    assert res.orders_seen == 4
    assert res.vendas_applied == 4

    # 10 start - 2 (kit shipped) - 1 (9003 shipped) = 7 physical; 1 reserved => 6 available
    bal = inv.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel, bal.devolucoes_em_transito) == (7, 1, 6, 0)

    # Transition 9003 to return in transit (not_delivered / returning) in next sync
    router.shipments["9003"] = {
        "id": 9003,
        "logistic_type": "drop_off",
        "status": "not_delivered",
        "substatus": "returning",
        "status_history": {
            "date_shipped": "2026-12-09T09:40:00.000-03:00",
            "date_returned": "2026-12-09T10:30:00.000-03:00",
        },
    }
    res_ret = sync_svc.sync_all()
    assert res_ret.success is True
    assert res_ret.vendas_applied == 1
    bal_ret = inv.get_stock_balance(preto_m.id)
    assert (bal_ret.fisico, bal_ret.reservado, bal_ret.disponivel, bal_ret.devolucoes_em_transito) == (7, 1, 6, 1)

    # PII never stored in SQLite DB
    db_raw = db_path.read_bytes()
    assert b"SENTINEL_BUYER_API" not in db_raw
    assert b"12345678900" not in db_raw

    # Re-sync with no changes -> idempotent, zero duplicate movements
    res_dup = sync_svc.sync_all()
    assert res_dup.success is True
    bal_dup = inv.get_stock_balance(preto_m.id)
    assert (bal_dup.fisico, bal_dup.reservado, bal_dup.disponivel, bal_dup.devolucoes_em_transito) == (7, 1, 6, 1)

    # Partial failure during Full sync marks lote as PARCIAL without zeroing missing codes
    router.items_search_active = ["MLB1001", "MLB_FAIL"]
    router.items_payloads["MLB_FAIL"] = {
        "id": "MLB_FAIL",
        "title": "Calça Falha",
        "shipping": {"logistic_type": "fulfillment"},
        "inventory_id": "INV-FAIL-503",
    }
    router.fail_inventory_ids.add("INV-FAIL-503")
    res_part = sync_svc.sync_all()
    assert res_part.status == "parcial"
    assert res_part.full_abrangencia == "parcial"
    assert inv.get_product_full_positions(preto_m.id)[0].aptas_venda == 7


def test_web_ml_integration_end_to_end_routes(tmp_path: Path) -> None:
    db_path = tmp_path / "web_ml.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    inv = InventoryService(db_path)
    preto_m = inv.register_product(codigo_interno="CALCA-PM", nome="Calça Preta M", cor="PRETO", tamanho="M")
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        valor="INV-WEB-1",
        confirmado=True,
    )
    inv.add_external_link(
        produto_id=preto_m.id,
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
        anuncio_id="MLB1001",
        variacao="Preto | M",
        confirmado=True,
    )
    inv.record_opening(abertura_em="2026-12-09T08:00:00-03:00", physical_counts=[(preto_m.id, 10)])

    router = _FakeMLHttpRouter()
    router.items_search_active = ["MLB1001"]
    router.items_payloads = {
        "MLB1001": {
            "id": "MLB1001",
            "title": "Calça Preta M",
            "shipping": {"logistic_type": "fulfillment"},
            "inventory_id": "INV-WEB-1",
        }
    }
    router.fulfillment_stocks = {"INV-WEB-1": {"available_quantity": 12, "not_available_quantity": 0}}
    router.orders = [
        {
            "id": 30001,
            "status": "paid",
            "date_created": "2026-12-09T10:00:00.000-03:00",
            "shipping": {"id": 9101},
            "order_items": [
                {
                    "quantity": 1,
                    "item": {
                        "id": "MLB1001",
                        "title": "Calça Preta M",
                        "variation_attributes": [{"value_name": "Preto"}, {"value_name": "M"}],
                    },
                }
            ],
        }
    ]
    router.shipments = {"9101": {"id": 9101, "logistic_type": "drop_off", "status": "ready_to_ship"}}

    app = create_app(
        db_path,
        primary_backup_dir=backup_dir,
        run_startup_tasks=False,
        ml_http_transport=router,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # 1. Reject non-HTTPS redirect URI
    bad_cfg = client.post(
        "/integracoes/mercadolivre/config",
        data={
            "client_id": "12345",
            "client_secret": "SEC-123",
            "redirect_uri": "http://localhost:8765/callback",
            "sync_interval_minutes": "30",
            "sync_lookback_days": "14",
        },
    )
    assert bad_cfg.status_code == 400
    assert "https://" in bad_cfg.text

    # 2. Save valid app config & keep secret when updating interval
    ok_cfg = client.post(
        "/integracoes/mercadolivre/config",
        data={
            "client_id": "12345",
            "client_secret": "SEC-123",
            "redirect_uri": "https://loja.ngrok-free.app/integracoes/mercadolivre/callback",
            "sync_interval_minutes": "15",
            "sync_lookback_days": "14",
            "auto_sync_enabled": "1",
        },
        follow_redirects=True,
    )
    assert ok_cfg.status_code == 200
    assert "salvas com segurança" in ok_cfg.text

    # 3. Start OAuth & extract state -> complete via pasted redirect URL
    start_resp = client.post("/integracoes/mercadolivre/iniciar")
    assert start_resp.status_code == 200
    assert "https://auth.mercadolivre.com.br/authorization?" in start_resp.text
    ml_store = MercadoLivreConfigStore(tmp_path / "ml_integration.json")
    oauth_state = ml_store.load().oauth_state
    assert oauth_state

    finish_resp = client.post(
        "/integracoes/mercadolivre/concluir",
        data={
            "codigo_ou_url": f"https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-WEB-1&state={oauth_state}"
        },
        follow_redirects=True,
    )
    assert finish_resp.status_code == 200
    assert "LOJA_MODA_FIT" in finish_resp.text
    assert "Conectada" in finish_resp.text

    # 4. Sync now -> updates home reserved and official Full on /estoque
    sync_resp = client.post(
        "/integracoes/mercadolivre/sincronizar",
        data={"redirect_to": "/estoque"},
        follow_redirects=True,
    )
    assert sync_resp.status_code == 200
    assert "Sincronizar ML" in sync_resp.text
    assert "12" in sync_resp.text
    bal = inv.get_stock_balance(preto_m.id)
    assert (bal.fisico, bal.reservado, bal.disponivel) == (10, 1, 9)
    assert inv.get_product_full_positions(preto_m.id)[0].aptas_venda == 12

    # 5. Also verify direct GET /integracoes/mercadolivre/callback flow after reconnect
    client.post("/integracoes/mercadolivre/desconectar", follow_redirects=True)
    assert ml_store.load().connected is False
    client.post("/integracoes/mercadolivre/iniciar")
    new_state = ml_store.load().oauth_state
    cb_resp = client.get(
        f"/integracoes/mercadolivre/callback?code=TG-CB-2&state={new_state}",
        follow_redirects=True,
    )
    assert cb_resp.status_code == 200
    assert "LOJA_MODA_FIT" in cb_resp.text
