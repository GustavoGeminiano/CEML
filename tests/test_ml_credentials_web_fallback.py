"""Web fallback tests for unavailable/corrupt Mercado Livre credentials and DPAPI errors."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.mercadolivre import MercadoLivreConfigStore, dpapi
from ml_inventory.adapters.mercadolivre.credentials import (
    ENVELOPE_SCHEMA_VERSION,
    PROTECTION_WINDOWS_DPAPI_USER,
)
from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.normalization import SAO_PAULO_TZ

SENTINEL_SECRET = "SECRET-DPAPI-WEB-SENTINEL-7c8d9e"
SENTINEL_TOKEN = "ACCESS-DPAPI-WEB-SENTINEL-1a2b3c"
SENTINEL_PATH_MARKER = "ml_integration.json"
EXPECTED_UNAVAILABLE_SNIPPET = "Não foi possível acessar as credenciais do Mercado Livre"


class _RecordingCatalogTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, bytes]:
        self.calls.append((method, url))
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path == "/users/me":
            return 200, json.dumps({"id": 42, "nickname": "Loja Offline Test"}).encode()
        if parsed.path == "/users/42/items/search":
            status = query["status"][0]
            results = ["MLB100"] if status == "active" else []
            return 200, json.dumps({"results": results, "paging": {"total": len(results)}}).encode()
        if parsed.path == "/items/bulk":
            return (
                200,
                json.dumps(
                    [
                        {
                            "id": "MLB100",
                            "status_code": 200,
                            "body": {
                                "id": "MLB100",
                                "title": "Calça DPAPI Teste",
                                "status": "active",
                                "available_quantity": 5,
                            },
                        }
                    ]
                ).encode(),
            )
        return 404, json.dumps({"message": f"Unexpected {method} {parsed.path}"}).encode()


def _make_app_with_stock(tmp_path: Path):
    db_path = tmp_path / "inventory.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)
    inv = InventoryService(db_path)
    inv.register_product(
        codigo_interno="OFFLINE-001",
        nome="Calça Offline Garantida",
        cor="Azul",
        tamanho="40",
    )
    transport = _RecordingCatalogTransport()
    app = create_app(
        db_path,
        primary_backup_dir=backup_dir,
        run_startup_tasks=False,
        ml_http_transport=transport,
    )
    return app, db_path, inv, transport


def _dpapi_envelope_bytes() -> bytes:
    payload = {
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "protection": PROTECTION_WINDOWS_DPAPI_USER,
        "ciphertext": base64.b64encode(f"CIPHER-{SENTINEL_SECRET}-{SENTINEL_TOKEN}".encode("utf-8")).decode("ascii"),
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def _assert_no_sensitive_details(html: str, cfg_path: Path, *, allow_parent_dir: bool = False) -> None:
    assert SENTINEL_SECRET not in html
    assert SENTINEL_TOKEN not in html
    assert str(cfg_path) not in html
    assert SENTINEL_PATH_MARKER not in html
    if not allow_parent_dir:
        assert str(cfg_path.parent) not in html
    assert "Traceback" not in html
    assert "CredentialProtectionError" not in html
    assert "PermissionError" not in html


def _fail_unprotect(*_args: Any, **_kwargs: Any) -> bytes:
    raise dpapi.CredentialProtectionError(
        f"Falha ao descriptografar {SENTINEL_SECRET} (código 13)."
    )


def _fail_protect(*_args: Any, **_kwargs: Any) -> bytes:
    raise dpapi.CredentialProtectionError(
        f"Falha ao proteger {SENTINEL_SECRET} (código 5)."
    )


@pytest.mark.parametrize("failure_mode", ["dpapi_unprotect", "corrupt_json", "permission_error"])
def test_local_pages_stay_usable_offline_when_credentials_fail(
    tmp_path: Path, failure_mode: str
) -> None:
    app, _, _, transport = _make_app_with_stock(tmp_path)
    cfg_path: Path = app.state.ml_config_path

    if failure_mode == "corrupt_json":
        original = f'{{"client_secret": "{SENTINEL_SECRET}", broken'.encode("utf-8")
    else:
        original = _dpapi_envelope_bytes()
    cfg_path.write_bytes(original)

    patches = []
    if failure_mode == "dpapi_unprotect":
        patches.append(patch.object(dpapi, "is_dpapi_available", return_value=True))
        patches.append(patch.object(dpapi, "unprotect_bytes", side_effect=_fail_unprotect))
    elif failure_mode == "permission_error":
        patches.append(
            patch.object(
                MercadoLivreConfigStore,
                "load",
                side_effect=PermissionError(13, "Permission denied", str(cfg_path)),
            )
        )

    from contextlib import ExitStack

    with ExitStack() as stack:
        for ctx in patches:
            stack.enter_context(ctx)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            for path in (
                "/",
                "/resumo",
                "/estoque",
                "/contagem",
                "/financeiro",
                "/importacao",
                "/backup",
                "/integracoes/mercadolivre",
                "/cadastros/api",
            ):
                resp = client.get(path)
                assert resp.status_code == 200, f"{path} failed with {resp.status_code}"
                assert EXPECTED_UNAVAILABLE_SNIPPET in resp.text
                assert "Sincronizar ML" not in resp.text
                assert '<span class="badge badge-ok">Conectada</span>' not in resp.text
                _assert_no_sensitive_details(resp.text, cfg_path, allow_parent_dir=(path == "/backup"))

            estoque = client.get("/estoque")
            assert "OFFLINE-001" in estoque.text
            assert "Calça Offline Garantida" in estoque.text
            assert "Importar relatórios do Mercado Livre" in estoque.text

            estoque_search = client.get("/estoque", params={"q": "OFFLINE-001"})
            assert estoque_search.status_code == 200
            assert "Calça Offline Garantida" in estoque_search.text

            integracao = client.get("/integracoes/mercadolivre")
            assert "Credenciais indisponíveis" in integracao.text

            catalogo = client.get("/cadastros/api")
            assert "Buscar catálogo" not in catalogo.text
            assert "Conectar Mercado Livre" in catalogo.text

    assert transport.calls == []
    assert cfg_path.read_bytes() == original
    assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


def test_integration_actions_fail_closed_without_overwriting_or_leaking(tmp_path: Path) -> None:
    app, _, _, transport = _make_app_with_stock(tmp_path)
    cfg_path: Path = app.state.ml_config_path
    original = _dpapi_envelope_bytes()
    cfg_path.write_bytes(original)

    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "unprotect_bytes", side_effect=_fail_unprotect),
        patch.object(dpapi, "protect_bytes", side_effect=_fail_protect) as mock_protect,
    ):
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            cfg_resp = client.post(
                "/integracoes/mercadolivre/config",
                data={
                    "client_id": "1234567890",
                    "client_secret": SENTINEL_SECRET,
                    "redirect_uri": "https://loja.example.com/integracoes/mercadolivre/callback",
                    "sync_interval_minutes": "30",
                    "sync_lookback_days": "14",
                    "auto_sync_enabled": "1",
                },
            )
            assert cfg_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in cfg_resp.text
            assert cfg_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(cfg_resp.text, cfg_path)

            iniciar_resp = client.post("/integracoes/mercadolivre/iniciar")
            assert iniciar_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in iniciar_resp.text
            assert iniciar_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(iniciar_resp.text, cfg_path)

            callback_resp = client.get(
                "/integracoes/mercadolivre/callback",
                params={"code": "TG-12345", "state": "state-xyz"},
            )
            assert callback_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in callback_resp.text
            assert callback_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(callback_resp.text, cfg_path)

            concluir_resp = client.post(
                "/integracoes/mercadolivre/concluir",
                data={"codigo_ou_url": "https://loja.example.com/callback?code=TG-12345&state=state-xyz"},
            )
            assert concluir_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in concluir_resp.text
            assert concluir_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(concluir_resp.text, cfg_path)

            sync_resp = client.post(
                "/integracoes/mercadolivre/sincronizar",
                data={"redirect_to": "/integracoes/mercadolivre"},
                follow_redirects=False,
            )
            assert sync_resp.status_code == 303
            loc = sync_resp.headers["location"]
            assert "err=" in loc
            assert SENTINEL_SECRET not in loc
            assert SENTINEL_PATH_MARKER not in loc
            sync_page = client.get(loc)
            assert sync_page.status_code == 200
            assert EXPECTED_UNAVAILABLE_SNIPPET in sync_page.text
            assert sync_page.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(sync_page.text, cfg_path)

            disconnect_resp = client.post("/integracoes/mercadolivre/desconectar")
            assert disconnect_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in disconnect_resp.text
            assert disconnect_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(disconnect_resp.text, cfg_path)

            buscar_resp = client.post("/cadastros/api/buscar")
            assert buscar_resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in buscar_resp.text
            assert buscar_resp.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(buscar_resp.text, cfg_path)

    mock_protect.assert_not_called()
    assert transport.calls == []
    assert cfg_path.read_bytes() == original
    assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


def test_config_save_dpapi_protect_error_preserves_existing_file(tmp_path: Path) -> None:
    app, _, _, _ = _make_app_with_stock(tmp_path)
    cfg_path: Path = app.state.ml_config_path
    existing = json.dumps(
        {
            "client_id": "OLD-APP",
            "client_secret": "OLD-SECRET",
            "redirect_uri": "https://old.example.com/callback",
        }
    ).encode("utf-8")
    cfg_path.write_bytes(existing)

    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fail_protect),
    ):
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            resp = client.post(
                "/integracoes/mercadolivre/config",
                data={
                    "client_id": "NEW-APP",
                    "client_secret": SENTINEL_SECRET,
                    "redirect_uri": "https://new.example.com/callback",
                    "sync_interval_minutes": "15",
                    "sync_lookback_days": "7",
                },
            )
            assert resp.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in resp.text
            _assert_no_sensitive_details(resp.text, cfg_path)

    assert cfg_path.read_bytes() == existing
    assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


def test_catalogo_api_salvar_refuses_save_when_credentials_become_invalid(tmp_path: Path) -> None:
    app, _, inv, transport = _make_app_with_stock(tmp_path)
    cfg_path: Path = app.state.ml_config_path
    store = MercadoLivreConfigStore(cfg_path)
    store.update(
        client_id="APP-42",
        client_secret=SENTINEL_SECRET,
        redirect_uri="https://loja.example.com/callback",
        seller_id="42",
        seller_nickname="Loja Offline Test",
        access_token=SENTINEL_TOKEN,
        refresh_token="REFRESH-42",
        token_expires_at=(datetime.now(SAO_PAULO_TZ) + timedelta(hours=1)).isoformat(),
    )
    initial_products = [p.codigo_interno for p in inv.list_products(include_kits=True)]

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        buscar = client.post("/cadastros/api/buscar")
        assert buscar.status_code == 200
        match = re.search(r'name="token" value="([^"]+)"', buscar.text)
        assert match is not None
        token = match.group(1)

        corrupt_bytes = _dpapi_envelope_bytes()
        cfg_path.write_bytes(corrupt_bytes)

        with (
            patch.object(dpapi, "is_dpapi_available", return_value=True),
            patch.object(dpapi, "unprotect_bytes", side_effect=_fail_unprotect),
        ):
            salvar = client.post(
                "/cadastros/api/salvar",
                data={
                    "token": token,
                    "selecao": json.dumps(
                        {
                            "groups": [{"code": "SHOULD-NOT-SAVE", "name": "Não salvar", "home_quantity": 3}],
                            "assignments": {"0": 0},
                            "opening_at": (datetime.now(SAO_PAULO_TZ) - timedelta(days=1)).isoformat(
                                timespec="minutes"
                            ),
                        }
                    ),
                },
                follow_redirects=False,
            )
            assert salvar.status_code == 400
            assert EXPECTED_UNAVAILABLE_SNIPPET in salvar.text
            assert salvar.text.count(EXPECTED_UNAVAILABLE_SNIPPET) == 1
            _assert_no_sensitive_details(salvar.text, cfg_path)

    assert [p.codigo_interno for p in inv.list_products(include_kits=True)] == initial_products
    assert cfg_path.read_bytes() == corrupt_bytes
    assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []
    assert len(transport.calls) == 4
