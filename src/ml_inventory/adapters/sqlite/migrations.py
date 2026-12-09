"""Transactional `PRAGMA user_version` schema migrations with pre-upgrade backup."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from ml_inventory.adapters.sqlite.connection import (
    backup_database,
    connect_sqlite,
    transaction,
)
from ml_inventory.adapters.sqlite.schema import (
    SCHEMA_V1_STATEMENTS,
    SCHEMA_V2_STATEMENTS,
    SCHEMA_V3_STATEMENTS,
)
from ml_inventory.domain.errors import MigrationError


@dataclass(frozen=True)
class MigrationStep:
    """Single versioned SQLite migration."""

    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class MigrationResult:
    """Result summary returned by `migrate_database`."""

    previous_version: int
    current_version: int
    applied_versions: tuple[int, ...]
    backup_path: Path | None


def _apply_v1(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V1_STATEMENTS:
        conn.execute(stmt)


def _apply_v2(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V2_STATEMENTS:
        conn.execute(stmt)


def _apply_v3(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V3_STATEMENTS:
        conn.execute(stmt)


DEFAULT_MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(
        version=1,
        description="Initial Phase 1 schema with all core inventory tables",
        apply=_apply_v1,
    ),
    MigrationStep(
        version=2,
        description="Phase 2 pending queue reference keys and Full snapshot index",
        apply=_apply_v2,
    ),
    MigrationStep(
        version=3,
        description="Phase 4 database environment mode (REAL vs PILOTO_TESTE)",
        apply=_apply_v3,
    ),
)

LATEST_SCHEMA_VERSION = DEFAULT_MIGRATIONS[-1].version


def get_user_version(conn: sqlite3.Connection) -> int:
    """Read `PRAGMA user_version`."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    return int(row[0]) if row is not None else 0


def _has_existing_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1;"
    ).fetchone()
    return row is not None


def _resolve_backup_dir(conn: sqlite3.Connection, db_path: Path, backup_dir: str | Path | None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)

    has_cfg = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='configuracoes' LIMIT 1;"
    ).fetchone()
    if has_cfg is not None:
        row = conn.execute("SELECT pasta_backup FROM configuracoes WHERE id = 1;").fetchone()
        if row is not None and row["pasta_backup"]:
            return Path(row["pasta_backup"])

    return db_path.parent / "backups"


def migrate_database(
    db_path: str | Path,
    *,
    backup_dir: str | Path | None = None,
    migrations: Sequence[MigrationStep] = DEFAULT_MIGRATIONS,
    target_version: int | None = None,
) -> MigrationResult:
    """Upgrade `db_path` transactionally via `PRAGMA user_version`.

    If `db_path` already exists with prior schema/data (`user_version > 0` or existing
    tables) and needs an upgrade, a consistent native SQLite backup is created before
    running any migration step.
    """
    ordered = sorted(migrations, key=lambda m: m.version)
    if not ordered:
        raise MigrationError("No migrations registered.")

    goal = target_version if target_version is not None else ordered[-1].version
    path_str = str(db_path)
    is_memory = path_str == ":memory:"
    path_obj = Path(path_str)
    existed_nonempty = not is_memory and path_obj.exists() and path_obj.stat().st_size > 0

    conn = connect_sqlite(db_path)
    try:
        with transaction(conn):
            current_version = get_user_version(conn)
            if current_version > goal:
                raise MigrationError(
                    f"Database user_version ({current_version}) is newer than target ({goal})."
                )

            pending = [step for step in ordered if current_version < step.version <= goal]
            if not pending:
                return MigrationResult(
                    previous_version=current_version,
                    current_version=current_version,
                    applied_versions=(),
                    backup_path=None,
                )

            backup_path: Path | None = None
            if existed_nonempty and (current_version > 0 or _has_existing_tables(conn)):
                resolved_backup_dir = _resolve_backup_dir(conn, path_obj, backup_dir)
                # Take pre-migration backup via a separate reader connection while holding
                # the writer lock (BEGIN IMMEDIATE) so no other writer can race the upgrade.
                backup_path = backup_database(
                    path_obj,
                    resolved_backup_dir,
                    prefix=f"pre_v{current_version}_to_v{goal}",
                )

            applied: list[int] = []
            for step in pending:
                try:
                    step.apply(conn)
                    conn.execute(f"PRAGMA user_version = {int(step.version)};")
                    applied.append(step.version)
                except Exception as exc:
                    raise MigrationError(
                        f"Migration to v{step.version} ({step.description}) failed and was rolled back: {exc}"
                    ) from exc

            final_version = get_user_version(conn)
            return MigrationResult(
                previous_version=current_version,
                current_version=final_version,
                applied_versions=tuple(applied),
                backup_path=backup_path,
            )
    finally:
        conn.close()
