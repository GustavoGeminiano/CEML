"""Local atomic credential and sync-status store for Mercado Livre OAuth2 integration.

Credentials and OAuth tokens are intentionally kept in `ml_integration.json` outside SQLite so
cloud backups of `inventory.db` (e.g., OneDrive / Google Drive) never carry secrets.

On Windows (`os.name == "nt"`), the persisted JSON payload is wrapped in a versioned envelope
encrypted per user with native Windows DPAPI. Legacy plaintext JSON files remain readable and
are migrated atomically to the DPAPI envelope on the next write. On POSIX systems, plaintext
JSON is saved with restricted `0600` permissions.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from ml_inventory.adapters.mercadolivre import dpapi

ENVELOPE_SCHEMA_VERSION = 2
PROTECTION_WINDOWS_DPAPI_USER = "windows-dpapi-user"
_ENVELOPE_KEYS = frozenset({"schema_version", "protection", "ciphertext"})


def _mask_client_id(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    if len(cleaned) <= 6:
        return "*" * len(cleaned)
    return f"{cleaned[:4]}...{cleaned[-3:]}"


@dataclass(frozen=True)
class MercadoLivreState:
    """Persisted Mercado Livre app config, OAuth tokens, and sync state."""

    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    token_expires_at: str | None = None
    seller_id: str | None = None
    seller_nickname: str | None = None
    pkce_verifier: str | None = None
    oauth_state: str | None = None
    auto_sync_enabled: bool = True
    sync_interval_minutes: int = 30
    sync_lookback_days: int = 14
    last_sync_at: str | None = None
    last_sync_status: str | None = None
    last_sync_summary: str | None = None
    last_sync_error: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    @property
    def connected(self) -> bool:
        return bool(self.configured and self.access_token and self.refresh_token and self.seller_id)


def _is_protected_envelope(payload: dict[str, Any]) -> bool:
    return any(key in payload for key in _ENVELOPE_KEYS)


def _decode_protected_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and decrypt a versioned Windows DPAPI credential envelope."""
    if set(payload.keys()) != _ENVELOPE_KEYS:
        raise dpapi.CredentialProtectionError(
            "Envelope de credenciais do Mercado Livre inválido ou modificado."
        )
    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version != ENVELOPE_SCHEMA_VERSION:
        raise dpapi.CredentialProtectionError(
            "Versão de proteção de credenciais do Mercado Livre não suportada."
        )
    protection = payload.get("protection")
    if protection != PROTECTION_WINDOWS_DPAPI_USER:
        raise dpapi.CredentialProtectionError(
            "Esquema de proteção de credenciais do Mercado Livre não suportado."
        )
    ciphertext_b64 = payload.get("ciphertext")
    if not isinstance(ciphertext_b64, str) or not ciphertext_b64:
        raise dpapi.CredentialProtectionError(
            "Envelope de credenciais do Mercado Livre sem dados protegidos válidos."
        )
    try:
        ciphertext = base64.b64decode(ciphertext_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error):
        raise dpapi.CredentialProtectionError(
            "Envelope de credenciais do Mercado Livre corrompido."
        ) from None

    plaintext_bytes = dpapi.unprotect_bytes(ciphertext)
    try:
        plaintext_text = plaintext_bytes.decode("utf-8")
        decoded = json.loads(plaintext_text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise dpapi.CredentialProtectionError(
            "Conteúdo descriptografado das credenciais do Mercado Livre é inválido."
        ) from None
    if not isinstance(decoded, dict):
        raise dpapi.CredentialProtectionError(
            "Conteúdo descriptografado das credenciais do Mercado Livre em formato inválido."
        )
    return decoded


class MercadoLivreConfigStore:
    """Atomic JSON file store for `MercadoLivreState`.

    Uses per-user Windows DPAPI envelopes on Windows (`os.name == "nt"`) and
    restricted `0600` file permissions on POSIX systems.
    """

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)

    def load(self) -> MercadoLivreState:
        """Load state from disk, returning empty defaults if file does not exist yet.

        Reads both versioned Windows DPAPI envelopes and legacy plaintext JSON files.
        Corrupt, unsupported, or undecryptable files fail closed with
        `CredentialProtectionError` without exposing secrets.
        """
        if not self.config_path.exists():
            return MercadoLivreState()
        try:
            raw_text = self.config_path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise dpapi.CredentialProtectionError(
                "Arquivo de credenciais do Mercado Livre inválido ou corrompido."
            ) from None
        if not raw_text.strip():
            return MercadoLivreState()
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            raise dpapi.CredentialProtectionError(
                "Arquivo de credenciais do Mercado Livre inválido ou corrompido."
            ) from None
        if not isinstance(payload, dict):
            raise dpapi.CredentialProtectionError(
                "Arquivo de credenciais do Mercado Livre em formato inválido."
            )

        if _is_protected_envelope(payload):
            payload = _decode_protected_envelope(payload)

        valid_fields = set(MercadoLivreState.__dataclass_fields__.keys())
        filtered = {k: v for k, v in payload.items() if k in valid_fields}
        return MercadoLivreState(**filtered)

    def save(self, state: MercadoLivreState) -> MercadoLivreState:
        """Persist `state` atomically.

        On Windows, encrypts the payload with per-user DPAPI before creating any
        temporary file and never writes secrets in plaintext. On POSIX, preserves
        plaintext JSON with `0600` permissions.
        """
        serialized_state = json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n"
        use_dpapi = dpapi.is_dpapi_available()
        apply_posix_mode = (not use_dpapi) and os.name == "posix"
        if use_dpapi:
            protected_blob = dpapi.protect_bytes(serialized_state.encode("utf-8"))
            envelope = {
                "schema_version": ENVELOPE_SCHEMA_VERSION,
                "protection": PROTECTION_WINDOWS_DPAPI_USER,
                "ciphertext": base64.b64encode(protected_blob).decode("ascii"),
            }
            serialized = json.dumps(envelope, ensure_ascii=True, indent=2) + "\n"
        else:
            serialized = serialized_state

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.config_path.parent),
                prefix=".tmp_ml_cfg_",
                suffix=".json",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                if apply_posix_mode:
                    os.chmod(tmp_path, 0o600)
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.config_path)
            tmp_path = None
            if apply_posix_mode:
                os.chmod(self.config_path, 0o600)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return state

    def update(self, **changes: Any) -> MercadoLivreState:
        """Load current state, apply non-secret/secret field updates, and save atomically."""
        current = asdict(self.load())
        valid_fields = set(MercadoLivreState.__dataclass_fields__.keys())
        for key, value in changes.items():
            if key not in valid_fields:
                raise KeyError(f"Unknown MercadoLivreState field: {key}")
            current[key] = value
        return self.save(MercadoLivreState(**current))

    def disconnect(self, *, clear_app_credentials: bool = False) -> MercadoLivreState:
        """Clear OAuth tokens and seller session; optionally clear app credentials too."""
        cur = self.load()
        updated = MercadoLivreState(
            client_id=None if clear_app_credentials else cur.client_id,
            client_secret=None if clear_app_credentials else cur.client_secret,
            redirect_uri=None if clear_app_credentials else cur.redirect_uri,
            access_token=None,
            refresh_token=None,
            token_expires_at=None,
            seller_id=None,
            seller_nickname=None,
            pkce_verifier=None,
            oauth_state=None,
            auto_sync_enabled=cur.auto_sync_enabled,
            sync_interval_minutes=cur.sync_interval_minutes,
            sync_lookback_days=cur.sync_lookback_days,
            last_sync_at=cur.last_sync_at,
            last_sync_status=None if clear_app_credentials else cur.last_sync_status,
            last_sync_summary=None if clear_app_credentials else cur.last_sync_summary,
            last_sync_error=None,
        )
        return self.save(updated)

    def get_public_status(self) -> dict[str, Any]:
        """Return safe UI status fields without exposing secrets or OAuth tokens."""
        state = self.load()
        return {
            "configured": state.configured,
            "connected": state.connected,
            "has_client_secret": bool(state.client_secret),
            "client_id_masked": _mask_client_id(state.client_id),
            "client_id": state.client_id or "",
            "redirect_uri": state.redirect_uri or "",
            "seller_id": state.seller_id,
            "seller_nickname": state.seller_nickname,
            "auto_sync_enabled": state.auto_sync_enabled,
            "sync_interval_minutes": state.sync_interval_minutes,
            "sync_lookback_days": state.sync_lookback_days,
            "last_sync_at": state.last_sync_at,
            "last_sync_status": state.last_sync_status,
            "last_sync_summary": state.last_sync_summary,
            "last_sync_error": state.last_sync_error,
        }
