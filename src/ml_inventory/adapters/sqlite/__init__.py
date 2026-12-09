"""SQLite persistence and migration adapter."""

from ml_inventory.adapters.sqlite.connection import (
    backup_database,
    connect_sqlite,
    restore_database,
    transaction,
    verify_sqlite_integrity,
)
from ml_inventory.adapters.sqlite.migrations import (
    DEFAULT_MIGRATIONS,
    LATEST_SCHEMA_VERSION,
    MigrationResult,
    MigrationStep,
    get_user_version,
    migrate_database,
)

__all__ = [
    "DEFAULT_MIGRATIONS",
    "LATEST_SCHEMA_VERSION",
    "MigrationResult",
    "MigrationStep",
    "backup_database",
    "connect_sqlite",
    "get_user_version",
    "migrate_database",
    "restore_database",
    "transaction",
    "verify_sqlite_integrity",
]
