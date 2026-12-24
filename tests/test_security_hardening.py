"""Regression tests for defensive hardening in web routes and Mercado Livre OAuth."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from ml_inventory.adapters.mercadolivre import (
    MercadoLivreAPIError,
    MercadoLivreClient,
    MercadoLivreConfigStore,
    build_authorization_url,
    extract_code_from_input,
    validate_redirect_uri,
)
from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web import app as app_mod
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.backups import BackupService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.errors import ValidationError


class _RecordingMLRouter:
    """Minimal fake Mercado Livre HTTP transport that counts token exchanges."""

    def __init__(self) -> None:
        self.token_requests: list[dict[str, str]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, bytes]:
        parsed = urlparse(url)
        if method == "POST" and parsed.path == "/oauth/token":
            form = {k: v[0] for k, v in parse_qs((body or b"").decode("utf-8")).items()}
            self.token_requests.append(form)
            return (
                200,
                json.dumps(
                    {
                        "access_token": "ACCESS-TEST-1",
                        "refresh_token": "REFRESH-TEST-1",
                        "expires_in": 21600,
                        "user_id": 777888,
                    }
                ).encode("utf-8"),
            )
        if method == "GET" and parsed.path == "/users/me":
            return (
                200,
                json.dumps({"id": 777888, "nickname": "LOJA_SEGURA"}).encode("utf-8"),
            )
        return 404, json.dumps({"message": f"Unexpected {method} {url}"}).encode("utf-8")


def _make_app(tmp_path: Path, router: _RecordingMLRouter | None = None):
    db_path = tmp_path / "hardening.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)
    app = create_app(
        db_path,
        primary_backup_dir=backup_dir,
        run_startup_tasks=False,
        ml_http_transport=router or _RecordingMLRouter(),
    )
    return app, db_path, backup_dir


def _configure_ml(store: MercadoLivreConfigStore) -> None:
    store.update(
        client_id="APP-999",
        client_secret="SECRET-999",
        redirect_uri="https://loja.ngrok-free.app/integracoes/mercadolivre/callback",
    )


def _assert_security_headers(response) -> None:
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "same-origin"


def test_security_headers_applied_across_get_static_and_post_responses(tmp_path: Path) -> None:
    app, _, _ = _make_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for path in ("/", "/estoque", "/integracoes/mercadolivre", "/backup", "/importar"):
            resp = client.get(path)
            assert resp.status_code == 200
            _assert_security_headers(resp)

        static_resp = client.get("/static/styles.css")
        assert static_resp.status_code == 200
        assert static_resp.headers.get("cache-control") == "no-cache"
        _assert_security_headers(static_resp)

        csrf_resp = client.post(
            "/backup/executar",
            headers={"Origin": "https://evil.example"},
        )
        assert csrf_resp.status_code == 403
        _assert_security_headers(csrf_resp)

        bad_post = client.post(
            "/integracoes/mercadolivre/config",
            data={
                "client_id": "123",
                "client_secret": "SEC",
                "redirect_uri": "http://localhost:8765/callback",
            },
        )
        assert bad_post.status_code == 400
        _assert_security_headers(bad_post)

        ok_post = client.post(
            "/integracoes/mercadolivre/config",
            data={
                "client_id": "123",
                "client_secret": "SEC",
                "redirect_uri": "https://loja.ngrok-free.app/integracoes/mercadolivre/callback",
            },
            follow_redirects=False,
        )
        assert ok_post.status_code == 303
        _assert_security_headers(ok_post)


def test_local_writes_allows_same_origin_post_and_rejects_null_and_external_origin(
    tmp_path: Path,
) -> None:
    app, db_path, backup_dir = _make_app(tmp_path)
    backups_before = BackupService(db_path, primary_backup_dir=backup_dir).list_backups()["primary"]

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for headers in (
            {"Origin": "null"},
            {"Origin": "https://evil.example"},
            {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"},
        ):
            rejected = client.post(
                "/backup/executar",
                headers=headers,
                follow_redirects=False,
            )
            assert rejected.status_code == 403
            _assert_security_headers(rejected)

        assert (
            BackupService(db_path, primary_backup_dir=backup_dir).list_backups()["primary"]
            == backups_before
        )

        allowed = client.post(
            "/backup/executar",
            headers={
                "Origin": "http://127.0.0.1:8765",
                "Sec-Fetch-Site": "same-origin",
            },
            follow_redirects=False,
        )
        assert allowed.status_code == 303
        _assert_security_headers(allowed)

    backups_after = BackupService(db_path, primary_backup_dir=backup_dir).list_backups()["primary"]
    assert len(backups_after) == len(backups_before) + 1


@pytest.mark.parametrize(
    "valid_uri",
    [
        "https://loja.ngrok-free.app/integracoes/mercadolivre/callback",
        "https://app.example.com:8443/callback",
        "https://[::1]:8443/callback",
        "https://example.com/callback?src=ml",
    ],
)
def test_validate_redirect_uri_accepts_valid_https_urls(valid_uri: str) -> None:
    assert validate_redirect_uri(valid_uri) == valid_uri
    auth_url = build_authorization_url(
        client_id="12345",
        redirect_uri=valid_uri,
        code_challenge="challenge",
        state="state-123",
    )
    assert auth_url.startswith("https://auth.mercadolivre.com.br/authorization?")


@pytest.mark.parametrize(
    "invalid_uri",
    [
        "",
        "   ",
        "http://localhost:8765/callback",
        "ftp://example.com/callback",
        "javascript:alert(1)",
        "https://",
        "https:///callback",
        "https:example.com/callback",
        "https://user:pass@example.com/callback",
        "https://user@example.com/callback",
        "https://@example.com/callback",
        "https://example.com/callback#frag",
        "https://example.com/callback#",
        "https://example.com:0/callback",
        "https://example.com:65536/callback",
        "https://example.com:abc/callback",
        "https://example.com:/callback",
        "https://example.com:443:80/callback",
        "https://[::1/callback",
        "https://[::1]:/callback",
        "https://evil.com\\@good.com/callback",
        "https://exa mple.com/callback",
        "https://example.com/callback\nfoo",
        "https://.example.com/callback",
        "https://example..com/callback",
        "https://example.com./callback",
    ],
)
def test_validate_redirect_uri_rejects_malformed_or_unsafe_urls(invalid_uri: str, tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        validate_redirect_uri(invalid_uri)

    with pytest.raises(ValidationError):
        build_authorization_url(
            client_id="12345",
            redirect_uri=invalid_uri,
            code_challenge="challenge",
            state="state-123",
        )

    store = MercadoLivreConfigStore(tmp_path / "ml_integration.json")
    store.update(
        client_id="12345",
        client_secret="SEC",
        redirect_uri=invalid_uri,
    )
    client = MercadoLivreClient(store, http_request=_RecordingMLRouter())
    with pytest.raises(ValidationError):
        client.start_oauth()


def test_config_endpoint_rejects_invalid_redirect_uri_without_overwriting_saved_config(tmp_path: Path) -> None:
    app, _, _ = _make_app(tmp_path)
    store = MercadoLivreConfigStore(tmp_path / "ml_integration.json")
    _configure_ml(store)
    saved_before = store.load()

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for bad in (
            "https://user:pass@loja.example.com/cb",
            "https://loja.example.com/cb#frag",
            "https://loja.example.com:99999/cb",
            "https://loja.example.com:/cb",
            "http://loja.example.com/cb",
        ):
            resp = client.post(
                "/integracoes/mercadolivre/config",
                data={
                    "client_id": "NEW-ID",
                    "client_secret": "NEW-SEC",
                    "redirect_uri": bad,
                },
            )
            assert resp.status_code == 400
            assert "https://" in resp.text
            assert store.load() == saved_before


def test_extract_code_from_input_requires_unique_valid_state_and_controls_bare_code() -> None:
    assert (
        extract_code_from_input(
            "https://loja.ngrok-free.app/callback?code=TG-OK&state=STATE-1",
            expected_state="STATE-1",
            allow_bare_code=False,
        )
        == "TG-OK"
    )
    assert (
        extract_code_from_input(
            "code=TG-OK&state=STATE-1",
            expected_state="STATE-1",
            allow_bare_code=False,
        )
        == "TG-OK"
    )
    assert (
        extract_code_from_input(
            "TG-MANUAL",
            expected_state="STATE-1",
            allow_bare_code=True,
        )
        == "TG-MANUAL"
    )

    # Error response from Mercado Livre
    with pytest.raises(MercadoLivreAPIError, match="denied"):
        extract_code_from_input(
            "https://loja.ngrok-free.app/callback?error=access_denied&error_description=denied",
            expected_state="STATE-1",
        )

    # Missing, empty, wrong, or duplicate state / code in URLs
    bad_inputs = [
        "https://loja.ngrok-free.app/callback?code=TG-1",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=%20%20",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=WRONG",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=STATE-1&state=OTHER",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=STATE-1&state=STATE-1",
        "https://loja.ngrok-free.app/callback?code=TG-1&state=&state=STATE-1",
        "https://loja.ngrok-free.app/callback?code=TG-1&code=TG-2&state=STATE-1",
        "https://loja.ngrok-free.app/callback?code=&code=TG-1&state=STATE-1",
        "https://loja.ngrok-free.app/callback?code=&state=STATE-1",
        "https://loja.ngrok-free.app/callback#code=TG-1&state=STATE-1",
        "code=TG-1",
        "TG-1&state=WRONG",
        "TG-1/extra",
    ]
    for raw in bad_inputs:
        with pytest.raises(ValidationError):
            extract_code_from_input(raw, expected_state="STATE-1", allow_bare_code=True)

    # No pending expected_state -> reject both URL and bare code
    with pytest.raises(ValidationError):
        extract_code_from_input(
            "https://loja.ngrok-free.app/callback?code=TG-1&state=STATE-1",
            expected_state=None,
        )
    with pytest.raises(ValidationError):
        extract_code_from_input("TG-MANUAL", expected_state=None, allow_bare_code=True)
    with pytest.raises(ValidationError):
        extract_code_from_input("TG-MANUAL", expected_state="", allow_bare_code=True)

    # Bare code disallowed when allow_bare_code=False
    with pytest.raises(ValidationError):
        extract_code_from_input("TG-MANUAL", expected_state="STATE-1", allow_bare_code=False)


def test_exchange_code_enforces_pending_pkce_session_and_explicit_manual_bare_code(tmp_path: Path) -> None:
    store = MercadoLivreConfigStore(tmp_path / "ml_integration.json")
    _configure_ml(store)
    router = _RecordingMLRouter()
    client = MercadoLivreClient(store, http_request=router)

    # No pending session
    with pytest.raises(ValidationError):
        client.exchange_code("TG-1", allow_bare_code=True)

    # State present but PKCE verifier missing
    store.update(oauth_state="STATE-ONLY", pkce_verifier=None)
    with pytest.raises(ValidationError, match="PKCE"):
        client.exchange_code("TG-1", allow_bare_code=True)
    with pytest.raises(ValidationError, match="PKCE"):
        client.exchange_code("https://loja.ngrok-free.app/callback?code=TG-1&state=STATE-ONLY")

    # Start real OAuth session
    auth_url = client.start_oauth()
    state = parse_qs(urlparse(auth_url).query)["state"][0]

    # Bare code rejected when allow_bare_code=False and no state_param
    with pytest.raises(ValidationError):
        client.exchange_code("TG-BARE", allow_bare_code=False)

    # Empty or wrong state_param rejected
    with pytest.raises(ValidationError):
        client.exchange_code("TG-1", state_param="")
    with pytest.raises(ValidationError):
        client.exchange_code("TG-1", state_param="WRONG")

    assert router.token_requests == []

    # Manual bare code succeeds when allow_bare_code=True with pending PKCE session
    ml_state = client.exchange_code("TG-BARE-OK", allow_bare_code=True)
    assert ml_state.connected is True
    assert ml_state.oauth_state is None
    assert ml_state.pkce_verifier is None
    assert len(router.token_requests) == 1
    assert router.token_requests[0]["code"] == "TG-BARE-OK"
    assert router.token_requests[0]["code_verifier"]

    # Replay rejected after pending session is cleared
    with pytest.raises(ValidationError):
        client.exchange_code("TG-BARE-OK", allow_bare_code=True)
    with pytest.raises(ValidationError):
        client.exchange_code(
            f"https://loja.ngrok-free.app/callback?code=TG-REPLAY&state={state}"
        )
    assert len(router.token_requests) == 1


def test_oauth_callback_and_concluir_routes_reject_invalid_or_duplicate_state(tmp_path: Path) -> None:
    router = _RecordingMLRouter()
    app, _, _ = _make_app(tmp_path, router)
    store = MercadoLivreConfigStore(tmp_path / "ml_integration.json")
    _configure_ml(store)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # Callback without pending session rejected
        no_session = client.get("/integracoes/mercadolivre/callback?code=TG-1&state=ANY")
        assert no_session.status_code == 400
        assert router.token_requests == []

        # Concluir bare code without pending session rejected
        no_session_bare = client.post(
            "/integracoes/mercadolivre/concluir",
            data={"codigo_ou_url": "TG-BARE-NO-SESSION"},
        )
        assert no_session_bare.status_code == 400
        assert router.token_requests == []

        # Start pending OAuth session
        start_resp = client.post("/integracoes/mercadolivre/iniciar")
        assert start_resp.status_code == 200
        pending_state = store.load().oauth_state
        assert pending_state

        # Callback edge cases
        bad_callbacks = [
            "/integracoes/mercadolivre/callback?code=TG-1",
            "/integracoes/mercadolivre/callback?code=TG-1&state=",
            "/integracoes/mercadolivre/callback?code=TG-1&state=WRONG",
            f"/integracoes/mercadolivre/callback?code=TG-1&state={pending_state}&state=OTHER",
            f"/integracoes/mercadolivre/callback?code=TG-1&state={pending_state}&state={pending_state}",
            f"/integracoes/mercadolivre/callback?code=TG-1&state=&state={pending_state}",
            f"/integracoes/mercadolivre/callback?code=TG-1&code=TG-2&state={pending_state}",
            f"/integracoes/mercadolivre/callback?state={pending_state}",
            f"/integracoes/mercadolivre/callback?code=&state={pending_state}",
        ]
        for path in bad_callbacks:
            resp = client.get(path)
            assert resp.status_code == 400, f"Expected 400 for {path}, got {resp.status_code}"
            assert store.load().connected is False
        assert router.token_requests == []

        # Pasted URL edge cases via /concluir
        bad_pasted = [
            "https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1",
            "https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1&state=",
            "https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1&state=WRONG",
            f"https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1&state={pending_state}&state=OTHER",
            f"https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1&state=&state={pending_state}",
            f"https://loja.ngrok-free.app/integracoes/mercadolivre/callback?code=TG-1&code=TG-2&state={pending_state}",
        ]
        for raw in bad_pasted:
            resp = client.post(
                "/integracoes/mercadolivre/concluir",
                data={"codigo_ou_url": raw},
            )
            assert resp.status_code == 400, f"Expected 400 for pasted {raw}"
            assert store.load().connected is False
        assert router.token_requests == []

        # Explicit manual bare code succeeds with pending PKCE session
        ok_bare = client.post(
            "/integracoes/mercadolivre/concluir",
            data={"codigo_ou_url": "TG-MANUAL-OK"},
            follow_redirects=True,
        )
        assert ok_bare.status_code == 200
        assert "LOJA_SEGURA" in ok_bare.text
        assert store.load().connected is True
        assert len(router.token_requests) == 1

        # Replaying previous callback fails after session cleared
        replay = client.get(
            f"/integracoes/mercadolivre/callback?code=TG-REPLAY&state={pending_state}"
        )
        assert replay.status_code == 400
        assert len(router.token_requests) == 1


def test_upload_limits_distinct_and_reject_without_touching_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Distinct sensible defaults: 20 MB for spreadsheets, 100 MB for SQLite backups
    assert app_mod.MAX_FILE_BYTES == 20 * 1024 * 1024
    assert app_mod.MAX_BACKUP_UPLOAD_BYTES == 100 * 1024 * 1024
    assert app_mod.MAX_BACKUP_UPLOAD_BYTES > app_mod.MAX_FILE_BYTES

    app, db_path, backup_dir = _make_app(tmp_path)
    inv = InventoryService(db_path)
    prod = inv.register_product(
        codigo_interno="CALCA-PRETA-M",
        nome="Calça Preta M",
        modelo="Calça",
        cor="Preta",
        tamanho="M",
    )
    inv.record_opening(
        abertura_em="2026-12-01T09:00:00-03:00",
        physical_counts=[(prod.id, 10)],
    )
    backups_before = BackupService(db_path, primary_backup_dir=backup_dir).list_backups()["primary"]

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # Real 20 MB + 1 byte upload rejected at /importar/previa
        oversized_xlsx = client.post(
            "/importar/previa",
            files={
                "arquivo": (
                    "grande.xlsx",
                    b"x" * (app_mod.MAX_FILE_BYTES + 1),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert oversized_xlsx.status_code == 400
        assert "20 MB" in oversized_xlsx.text
        _assert_security_headers(oversized_xlsx)
        assert inv.get_stock_balance(prod.id).fisico == 10
        assert app.state.preview_store._entries == {}

        # Patched backup upload limit verifies bounded read & clear message without touching DB
        monkeypatch.setattr(app_mod, "MAX_BACKUP_UPLOAD_BYTES", 2 * 1024 * 1024)
        oversized_db = client.post(
            "/backup/restaurar-arquivo",
            files={
                "arquivo": (
                    "grande.db",
                    b"SQLite format 3\x00" + b"b" * (2 * 1024 * 1024),
                    "application/octet-stream",
                )
            },
        )
        assert oversized_db.status_code == 400
        assert "2 MB" in oversized_db.text
        assert "Nenhum dado foi alterado" in oversized_db.text
        _assert_security_headers(oversized_db)
        assert inv.get_stock_balance(prod.id).fisico == 10
        assert (
            BackupService(db_path, primary_backup_dir=backup_dir).list_backups()["primary"]
            == backups_before
        )

        # Empty backup upload also rejected cleanly without altering data
        empty_db = client.post(
            "/backup/restaurar-arquivo",
            files={"arquivo": ("vazio.db", b"", "application/octet-stream")},
        )
        assert empty_db.status_code == 400
        assert "vazio" in empty_db.text.lower()
        assert inv.get_stock_balance(prod.id).fisico == 10
