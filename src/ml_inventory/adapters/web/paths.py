"""Cross-platform data directory, DB path, and frozen resource resolution."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "ControleEstoqueML"
DEFAULT_DB_FILENAME = "inventory.db"


def resolve_data_dir(explicit_dir: str | Path | None = None) -> Path:
    """Resolve writable application data directory across Windows, Linux, and env overrides.

    Priority:
    1. Explicit argument (`explicit_dir`)
    2. `CONTROLE_ESTOQUE_DATA_DIR` (or fallback `ML_INVENTORY_DATA_DIR`)
    3. Windows: `%LOCALAPPDATA%\\ControleEstoqueML`
    4. Linux/POSIX: `$XDG_DATA_HOME/ControleEstoqueML` or `~/.local/share/ControleEstoqueML`
    """
    if explicit_dir is not None and str(explicit_dir).strip():
        return Path(explicit_dir).expanduser()

    for env_key in ("CONTROLE_ESTOQUE_DATA_DIR", "ML_INVENTORY_DATA_DIR"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return Path(env_val).expanduser()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / APP_DIR_NAME

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else (Path.home() / ".local" / "share")
    return base / APP_DIR_NAME


def resolve_db_path(
    explicit_db: str | Path | None = None,
    *,
    explicit_data_dir: str | Path | None = None,
) -> Path:
    """Resolve the active SQLite database path."""
    if explicit_db is not None and str(explicit_db).strip():
        return Path(explicit_db).expanduser()

    env_db = os.environ.get("CONTROLE_ESTOQUE_DB_PATH", "").strip()
    if env_db:
        return Path(env_db).expanduser()

    return resolve_data_dir(explicit_data_dir) / DEFAULT_DB_FILENAME


def resolve_web_resource_dir() -> Path:
    """Resolve directory containing `templates/` and `static/`, supporting PyInstaller `_MEIPASS`."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(str(meipass)) / "ml_inventory" / "adapters" / "web"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent
