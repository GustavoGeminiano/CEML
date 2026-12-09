"""Local atomic credential and sync-status store for Mercado Livre OAuth2 integration.

Credentials and OAuth tokens are intentionally kept in `ml_integration.json` outside SQLite so
cloud backups of `inventory.db` (e.g., OneDrive / Google Drive) never carry secrets.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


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


class MercadoLivreConfigStore:
    """Atomic JSON file store for `MercadoLivreState` with restricted POSIX file permissions."""

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)

    def load(self) -> MercadoLivreState:
        """Load state from disk, returning empty defaults if file does not exist yet."""
        if not self.config_path.exists():
            return MercadoLivreState()
        raw_text = self.config_path.read_text(encoding="utf-8")
        if not raw_text.strip():
            return MercadoLivreState()
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            return MercadoLivreState()

        valid_fields = set(MercadoLivreState.__dataclass_fields__.keys())
        filtered = {k: v for k, v in payload.items() if k in valid_fields}
        return MercadoLivreState(**filtered)

    def save(self, state: MercadoLivreState) -> MercadoLivreState:
        """Persist `state` atomically via temp-file replace and `0600` POSIX permissions."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n"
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
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path = Path(tmp.name)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.config_path)
            if os.name == "posix":
                os.chmod(self.config_path, 0o600)
        finally:
            if tmp_path is not None and tmp_path.exists():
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
