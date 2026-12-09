"""SQLite connection configuration, atomic transactions, and native online backup/restore."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from ml_inventory.domain.errors import MigrationError
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def connect_sqlite(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL, foreign keys, and 5000ms busy timeout."""
    path_str = str(db_path)
    if path_str != ":memory:":
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path_str, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    if path_str != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute a block inside an explicit `BEGIN IMMEDIATE` transaction."""
    if conn.in_transaction:
        yield conn
        return

    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT;")


def verify_sqlite_integrity(db_path: str | Path) -> None:
    """Run `PRAGMA integrity_check` on a SQLite database file."""
    path = Path(db_path)
    if not path.exists() or path.stat().st_size == 0:
        raise MigrationError(f"SQLite database file is missing or empty: {path}")

    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        if row is None or str(row[0]).lower() != "ok":
            raise MigrationError(f"Integrity check failed for {path}: {row[0] if row else None}")
    except sqlite3.Error as exc:
        raise MigrationError(f"Invalid or corrupted SQLite database file ({path.name}): {exc}") from exc
    finally:
        conn.close()


def backup_database(
    source_db_path: str | Path,
    backup_dir: str | Path,
    *,
    prefix: str = "backup",
) -> Path:
    """Create a consistent native SQLite backup using `sqlite3.Connection.backup()`."""
    src_path = Path(source_db_path)
    if not src_path.exists() or src_path.stat().st_size == 0:
        raise MigrationError(f"Cannot backup missing or empty database: {src_path}")

    dest_dir = Path(backup_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(SAO_PAULO_TZ).strftime("%Y%m%d_%H%M%S_%f")
    dest_path = dest_dir / f"{src_path.stem}_{prefix}_{stamp}.db"

    src_conn = sqlite3.connect(str(src_path), isolation_level=None)
    dst_conn = sqlite3.connect(str(dest_path), isolation_level=None)
    try:
        src_conn.execute("PRAGMA busy_timeout = 5000;")
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    verify_sqlite_integrity(dest_path)
    return dest_path


def restore_database(
    backup_path: str | Path,
    target_db_path: str | Path,
) -> Path:
    """Restore a SQLite backup file consistently into `target_db_path`."""
    src_path = Path(backup_path)
    verify_sqlite_integrity(src_path)

    dst_path = Path(target_db_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if src_path.resolve() == dst_path.resolve() or (
        dst_path.exists() and os.path.samefile(src_path, dst_path)
    ):
        raise MigrationError(
            "Backup source and target database paths must refer to different files."
        )

    src_conn = sqlite3.connect(str(src_path), isolation_level=None)
    dst_conn = sqlite3.connect(str(dst_path), isolation_level=None)
    try:
        src_conn.execute("PRAGMA busy_timeout = 5000;")
        dst_conn.execute("PRAGMA busy_timeout = 5000;")
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        dst_conn.close()
        src_conn.close()

    verify_sqlite_integrity(dst_path)
    return dst_path
