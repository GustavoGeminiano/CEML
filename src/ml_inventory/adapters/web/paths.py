"""Cross-platform data directory, DB path, and frozen resource resolution."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ml_inventory.domain.enums import ModoBase
from ml_inventory.domain.errors import ValidationError

APP_DIR_NAME = "ControleEstoqueML"
PILOT_DIR_NAME = "ControleEstoqueML-Piloto"
DEFAULT_DB_FILENAME = "inventory.db"


def normalize_modo_base(raw: str | ModoBase | None) -> ModoBase:
    """Normalize environment/CLI mode aliases to canonical `ModoBase`."""
    if raw is None:
        return ModoBase.REAL
    if isinstance(raw, ModoBase):
        return raw
    cleaned = str(raw).strip().upper()
    if not cleaned or cleaned == "REAL":
        return ModoBase.REAL
    if cleaned in {"PILOTO", "PILOTO_TESTE", "TESTE", "PILOT"}:
        return ModoBase.PILOTO_TESTE
    raise ValidationError(f"Modo de base inválido: {raw!r}. Use 'REAL' ou 'PILOTO_TESTE'.")


def resolve_data_dir(
    explicit_dir: str | Path | None = None,
    *,
    modo: str | ModoBase | None = None,
) -> Path:
    """Resolve writable application data directory across Windows, Linux, and env overrides.

    Priority:
    1. Explicit argument (`explicit_dir`)
    2. `CONTROLE_ESTOQUE_DATA_DIR` (or fallback `ML_INVENTORY_DATA_DIR`)
    3. Windows: `%LOCALAPPDATA%\\ControleEstoqueML` (or `ControleEstoqueML-Piloto` in pilot mode)
    4. Linux/POSIX: `$XDG_DATA_HOME/ControleEstoqueML` or `~/.local/share/ControleEstoqueML`
    """
    if explicit_dir is not None and str(explicit_dir).strip():
        return Path(explicit_dir).expanduser()

    resolved_modo = normalize_modo_base(
        modo if modo is not None else os.environ.get("CONTROLE_ESTOQUE_MODO")
    )
    for env_key in ("CONTROLE_ESTOQUE_DATA_DIR", "ML_INVENTORY_DATA_DIR"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            env_dir = Path(env_val).expanduser()
            return env_dir / PILOT_DIR_NAME if resolved_modo == ModoBase.PILOTO_TESTE else env_dir

    dir_name = PILOT_DIR_NAME if resolved_modo == ModoBase.PILOTO_TESTE else APP_DIR_NAME

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / dir_name

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else (Path.home() / ".local" / "share")
    return base / dir_name


def resolve_db_path(
    explicit_db: str | Path | None = None,
    *,
    explicit_data_dir: str | Path | None = None,
    modo: str | ModoBase | None = None,
) -> Path:
    """Resolve the active SQLite database path."""
    if explicit_db is not None and str(explicit_db).strip():
        return Path(explicit_db).expanduser()

    resolved_modo = normalize_modo_base(
        modo if modo is not None else os.environ.get("CONTROLE_ESTOQUE_MODO")
    )
    if resolved_modo == ModoBase.REAL:
        env_db = os.environ.get("CONTROLE_ESTOQUE_DB_PATH", "").strip()
        if env_db:
            return Path(env_db).expanduser()

    filename = "inventory-piloto.db" if resolved_modo == ModoBase.PILOTO_TESTE else DEFAULT_DB_FILENAME
    return resolve_data_dir(explicit_data_dir, modo=resolved_modo) / filename


def resolve_web_resource_dir() -> Path:
    """Resolve directory containing `templates/` and `static/`, supporting PyInstaller `_MEIPASS`."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(str(meipass)) / "ml_inventory" / "adapters" / "web"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent
