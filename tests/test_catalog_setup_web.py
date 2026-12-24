"""API catalog setup with an offline Mercado Livre HTTP transport."""

import json
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.mercadolivre import MercadoLivreClient, MercadoLivreConfigStore
from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import StatusPendencia, TipoIdentificadorExterno, TipoMovimentacao
from ml_inventory.domain.models import KitComponentSpec
from ml_inventory.domain.normalization import SAO_PAULO_TZ


class _CatalogTransport:
    def __init__(self):
        self.items = {}
        self.paused = []
        self.fail_ids = set()
        self.fail_chunks = set()
        self.pages = []
        self.stocks = {}
        self.orders = []
        self.shipments = {}
        self.user_products = {}

    def __call__(self, method, url, headers, body):
        assert method == "GET"
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        code = 200
        if parsed.path == "/users/me":
            payload = {"id": 11, "nickname": "Loja de teste"}
        elif parsed.path == "/users/11/items/search":
            status = query["status"][0]
            ids = self.paused if status == "paused" else [item for item in self.items if item not in self.paused]
            limit = int(query["limit"][0])
            offset = int(query.get("offset", query.get("scroll_id", ["0"]))[0])
            page = ids[offset:offset + limit]
            payload = {"results": page, "paging": {"total": len(ids)}}
            self.pages.append((status, offset, query.get("search_type")))
            if query.get("search_type") == ["scan"]:
                payload["scroll_id"] = str(offset + len(page))
        elif parsed.path == "/items/bulk":
            ids = query["ids"][0].split(",")
            if ids[0] in self.fail_chunks:
                code, payload = 503, {"message": "temporary failure"}
            else:
                payload = [
                    {"id": item, "status_code": 403}
                    if item in self.fail_ids else {"id": item, "status_code": 200, "body": self.items[item]}
                    for item in ids
                ]
        elif parsed.path == "/orders/search":
            payload = {"results": self.orders, "paging": {"total": len(self.orders)}}
        elif parsed.path.startswith("/inventories/"):
            payload = {"available_quantity": self.stocks[parsed.path.split("/")[2]]}
        elif parsed.path.startswith("/shipments/"):
            payload = self.shipments[parsed.path.split("/")[2]]
        elif parsed.path.startswith("/user-products/"):
            payload = self.user_products[parsed.path.split("/")[2]]
        elif parsed.path.startswith("/billing/integration/"):
            payload = {"results": []}
        else:
            pytest.fail(f"Unexpected API path {parsed.path}")
        return code, json.dumps(payload).encode()


@pytest.fixture
def context(tmp_path):
    db = tmp_path / "inventory.db"
    migrate_database(db, backup_dir=tmp_path / "backups")
    transport = _CatalogTransport()
    app = create_app(db, run_startup_tasks=False, ml_http_transport=transport)
    store = MercadoLivreConfigStore(app.state.ml_config_path)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    return InventoryService(db), transport, store, client


def _connect(store):
    store.update(
        client_id="fake-client", client_secret="fake-secret",
        redirect_uri="https://example.invalid/oauth",
        seller_id="11", access_token="fake-access", refresh_token="fake-refresh",
        token_expires_at=(datetime.now(SAO_PAULO_TZ) + timedelta(hours=1)).isoformat(),
    )


def _preview(client):
    response = client.post("/cadastros/api/buscar")
    assert response.status_code == 200, response.text
    return response, re.search(r'name="token" value="([^"]+)"', response.text)[1]


def _opening_at():
    return (datetime.now(SAO_PAULO_TZ) - timedelta(days=1)).isoformat(timespec="minutes")


def _new_group(code, quantity):
    return {"code": code, "name": f"Peça {code}", "home_quantity": quantity}


def _save(client, token, groups, assignments, opening_at=None):
    return client.post(
        "/cadastros/api/salvar",
        data={
            "token": token,
            "selecao": json.dumps({
                "groups": groups, "assignments": assignments,
                "opening_at": opening_at or "",
            }),
        },
        follow_redirects=False,
    )


def _item(title="Calça", **kwargs):
    return {"title": title, "status": "active", "available_quantity": 999, **kwargs}


def test_catalog_menu_get_and_partial_paginated_search(context):
    inv, transport, store, client = context
    home = client.get("/estoque")
    assert 'href="/cadastros/api"' in home.text
    manual = client.get("/cadastros")
    assert "Abrir Cadastros API" in manual.text and 'action="/cadastros/automatico"' in manual.text
    disconnected = client.get("/cadastros/api")
    assert "Conectar Mercado Livre" in disconnected.text
    assert client.post("/cadastros/api/buscar").status_code == 400

    _connect(store)
    transport.items = {f"MLB{i}": _item(f"Peça {i}") for i in range(52)}
    transport.paused = ["MLB51"]
    transport.fail_ids.add("MLB15")
    transport.fail_chunks.add("MLB20")
    transport.items["MLB50"] = _item("Última página", seller_custom_field="SKU-50", inventory_id="FULL-50")
    response, token = _preview(client)
    assert transport.pages == [("active", 0, None), ("active", 50, None), ("paused", 0, None)]
    assert "Última página" in response.text and "SKU-50" in response.text
    assert "Detalhes indisponíveis para 21" in response.text
    assert "999" not in response.text
    assert _save(client, token, [_new_group("P50", 3)], {29: 0}, _opening_at()).status_code == 303
    assert inv.resolve_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, valor="SKU-50") is None
    assert inv.resolve_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, anuncio_id="MLB50"
    ) is not None
    transport.fail_ids.clear()
    transport.fail_chunks.clear()
    response, fresh_token = _preview(client)
    assert "Atualizar identificadores dos vínculos existentes" in response.text
    refreshed = client.post(
        "/cadastros/api/salvar",
        data={"token": fresh_token, "selecao": '{"groups": [], "assignments": {}, "refresh_aliases": true}'},
        follow_redirects=False,
    )
    assert refreshed.status_code == 303
    product, = inv.list_products()
    assert inv.get_stock_balance(product.id).fisico == 3
    assert inv.resolve_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML, valor="FULL-50"
    ).produto_id == product.id


def test_catalog_listing_scan_beyond_offset_limit(context):
    _, transport, store, _ = context
    _connect(store)
    transport.items = {f"MLB{i}": _item() for i in range(1001)}
    client = MercadoLivreClient(store, http_request=transport)
    assert client.list_seller_item_ids("11") == list(transport.items)
    assert ("active", 1000, ["scan"]) in transport.pages
    assert ("active", 1000, None) not in transport.pages


def test_group_repeated_post_exclusion_and_later_sync_keep_home_counts(context):
    inv, transport, store, client = context
    _connect(store)
    transport.items = {
        "MLB1": _item(inventory_id="A", seller_sku="ONE"),
        "MLB2": _item(
            seller_sku="SKU-PAI",
            variations=[
                {"id": 41, "inventory_id": "B", "seller_custom_field": "SHARED",
                 "attribute_combinations": [{"name": "Cor", "value_name": "Preto"}]},
                {"id": 42, "inventory_id": "C", "seller_custom_field": "SHARED",
                 "attribute_combinations": [{"name": "Cor", "value_name": "Azul"}]},
            ],
        ),
        "MLB3": _item("Para revisar"),
    }
    transport.stocks.update(A=2, B=3, C=99)
    timestamp = _opening_at()
    # Full may have synchronized before setup, leaving unidentified codes.
    client.post("/integracoes/mercadolivre/sincronizar")
    assert len(inv.list_pendencias(StatusPendencia.ABERTA)) == 3
    response, token = _preview(client)
    assert "Variação 41" in response.text and "Variação 42" in response.text
    assert "SKU-PAI" not in response.text

    for _ in range(2):
        saved = _save(client, token, [_new_group("PRETO-M", 7)], {0: 0, 1: 0, 2: None}, timestamp)
        assert saved.status_code == 303, saved.text
        assert "identificador" in saved.headers["location"]
    product, = inv.list_products()
    movements = inv.list_movements(produto_id=product.id)
    assert [(m.tipo, m.delta_fisico) for m in movements] == [(TipoMovimentacao.ABERTURA, 7)]
    assert inv.get_stock_balance(product.id).fisico == 7
    assert inv.resolve_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, valor="SHARED") is None
    for kind, arguments in [
        (TipoIdentificadorExterno.SKU_LOJA, {"valor": "ONE"}),
        (TipoIdentificadorExterno.VARIATION_ID, {"valor": "41"}),
        (TipoIdentificadorExterno.ANUNCIO_VARIACAO, {"anuncio_id": "MLB2", "variacao": "Preto"}),
        (TipoIdentificadorExterno.CODIGO_ML, {"valor": "B"}),
    ]:
        assert inv.resolve_external_link(tipo_identificador=kind, **arguments).produto_id == product.id
    assert inv.resolve_external_link(
        tipo_identificador=TipoIdentificadorExterno.VARIATION_ID, valor="42"
    ).fora_de_escopo
    assert all(p["codigo_ml_bruto"] != "C" for p in inv.list_pendencias(StatusPendencia.ABERTA))
    assert {p.codigo_ml for p in inv.get_latest_full_positions()} == {"A", "B"}

    transport.orders = [{
        "id": 151, "date_created": datetime.now(SAO_PAULO_TZ).isoformat(), "status": "paid",
        "shipping": {"logistic_type": "drop_off"}, "currency_id": "BRL",
        "order_items": [{"quantity": 2, "item": {"id": "MLB2", "variation_id": 42, "seller_sku": "SHARED"}}],
    }]
    client.post("/integracoes/mercadolivre/sincronizar")
    assert inv.get_stock_balance(product.id).reservado == 0
    assert all(p["anuncio_id"] != "MLB2" for p in inv.list_pendencias(StatusPendencia.ABERTA))
    assert sum(p.aptas_venda for p in inv.get_product_full_positions(product.id)) == 5

    response, second_token = _preview(client)
    assert "Para lançar ou ajustar quantidades" in response.text
    assert 'id="catalog-opening"' not in response.text
    assert _save(
        client, second_token, [{"product_id": product.id, "home_quantity": 2000}], {3: 0}, timestamp,
    ).status_code == 303
    assert inv.get_stock_balance(product.id).fisico == 7
    assert inv.list_movements(produto_id=product.id) == movements
    assert inv.resolve_external_link(
        tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, anuncio_id="MLB3"
    ).produto_id == product.id


def test_invalid_opening_rolls_back_products_and_links(context):
    inv, transport, store, client = context
    _connect(store)
    transport.items = {"MLB1": _item(seller_sku="ONE")}
    _, token = _preview(client)
    bad = _save(client, token, [_new_group("P1", 20)], {0: 0})
    assert bad.status_code == 400 and "data e hora" in bad.text
    assert inv.list_products() == []
    assert inv.resolve_external_link(tipo_identificador=TipoIdentificadorExterno.SKU_LOJA, valor="ONE") is None
    assert inv.get_config()["abertura_em"] is None


def test_out_of_scope_user_product_does_not_generate_full_pending(context):
    inv, transport, store, client = context
    _connect(store)
    transport.items = {
        "MLB1": _item(shipping={"logistic_type": "fulfillment"}, user_product_id="MLBU7"),
    }
    transport.user_products["MLBU7"] = {"locations": [{"type": "meli_facility", "quantity": 4}]}
    _, token = _preview(client)
    assert _save(client, token, [], {0: None}).status_code == 303
    client.post("/integracoes/mercadolivre/sincronizar")
    assert inv.get_latest_full_positions() == []
    assert inv.list_pendencias(StatusPendencia.ABERTA) == []
    assert inv.get_config()["abertura_em"] is None


def test_kit_needs_existing_composition_and_reserves_components(context):
    inv, transport, store, client = context
    _connect(store)
    physical = inv.register_product(codigo_interno="PC", nome="Peça")
    kit = inv.register_kit(
        codigo_interno="KIT-PC", nome="Kit de 2", components=[
            KitComponentSpec(componente_produto_id=physical.id, quantidade=2, controla_estoque=True),
        ],
    )
    inv.record_opening(abertura_em=_opening_at(), physical_counts=[(physical.id, 10)])
    transport.items = {"MLB1": _item("Kit de 2")}
    _, token = _preview(client)
    assert _save(client, token, [{"product_id": physical.id}], {0: 0}).status_code == 400
    assert _save(client, token, [{"product_id": kit.id}], {0: 0}).status_code == 303
    transport.orders = [{
        "id": 152, "date_created": datetime.now(SAO_PAULO_TZ).isoformat(), "status": "paid",
        "shipping": {"logistic_type": "drop_off"}, "currency_id": "BRL",
        "order_items": [{"quantity": 2, "item": {"id": "MLB1"}}],
    }]
    client.post("/integracoes/mercadolivre/sincronizar")
    balance = inv.get_stock_balance(physical.id)
    assert (balance.fisico, balance.reservado) == (10, 4)
    transport.orders[0]["shipping"]["id"] = 123
    transport.shipments["123"] = {
        "status": "shipped", "logistic_type": "drop_off",
        "date_shipped": datetime.now(SAO_PAULO_TZ).isoformat(),
    }
    client.post("/integracoes/mercadolivre/sincronizar")
    balance = inv.get_stock_balance(physical.id)
    assert (balance.fisico, balance.reservado) == (6, 0)
