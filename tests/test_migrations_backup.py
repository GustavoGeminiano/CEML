"""Tests for SQLite PRAGMAs, transactional PRAGMA user_version migrations, and native backup/restore."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from ml_inventory.adapters.sqlite import (
    DEFAULT_MIGRATIONS,
    LATEST_SCHEMA_VERSION,
    MigrationStep,
    backup_database,
    connect_sqlite,
    get_user_version,
    migrate_database,
    restore_database,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.errors import MigrationError


EXPECTED_TABLES = {
    "configuracoes",
    "produtos",
    "kits_componentes",
    "vinculos_externos",
    "importacoes",
    "pedidos",
    "itens_pedido",
    "remessas",
    "itens_remessa",
    "recebimentos",
    "movimentacoes",
    "lotes_posicoes_full",
    "posicoes_full",
    "pendencias",
    "itens_pedido_componentes",
    "recebimentos_devolucao",
    "config_reposicao",
    "compras_fornecedor",
    "historico_saldos_diarios",
}


def test_sqlite_pragmas_and_schema_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "inventory.db"
    result = migrate_database(db_path)

    assert result.previous_version == 0
    assert result.current_version == LATEST_SCHEMA_VERSION
    assert result.applied_versions == tuple(m.version for m in DEFAULT_MIGRATIONS)
    assert result.backup_path is None  # fresh DB needs no pre-upgrade backup

    conn = connect_sqlite(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        assert get_user_version(conn) == LATEST_SCHEMA_VERSION

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
        assert EXPECTED_TABLES.issubset(tables)

        pend_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(pendencias);").fetchall()
        }
        assert {"chave_referencia", "origem_relatorio"}.issubset(pend_cols)

        snapshot_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(historico_saldos_diarios);")
        }
        assert {
            "data_referencia", "produto_id", "casa_disponivel", "casa_fisico",
            "casa_reservado", "full_aptas", "full_a_caminho", "casa_status", "full_status",
        }.issubset(snapshot_columns)

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index';"
            ).fetchall()
        }
        assert {
            "idx_pendencias_aberta_chave",
            "idx_lotes_posicoes_full_ref",
            "idx_itens_pedido_comp_prod",
            "idx_rec_dev_item",
            "idx_compras_fornecedor_status_prod",
            "idx_hist_saldos_prod_data",
        }.issubset(indexes)

        cfg_rep = conn.execute("SELECT * FROM config_reposicao WHERE id = 1;").fetchone()
        assert cfg_rep is not None
        assert cfg_rep["lead_time_full_dias"] == 12
        assert cfg_rep["ciclo_reposicao_full_dias"] == 7
        assert cfg_rep["lead_time_fornecedor_dias"] == 5
        assert cfg_rep["ciclo_compra_dias"] == 7
        assert cfg_rep["reserva_minima_casa"] == 0
        assert cfg_rep["horizonte_padrao_semanas"] == 2
        assert cfg_rep["nivel_seguranca_padrao"] == "NORMAL"
    finally:
        conn.close()


def test_incremental_v1_to_v2_migration_preserves_data_and_creates_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_v1_v2.db"
    backup_dir = tmp_path / "backups"
    res_v1 = migrate_database(db_path, backup_dir=backup_dir, target_version=1)
    assert res_v1.current_version == 1

    svc = InventoryService(db_path)
    svc.configure_backup_folder(str(backup_dir))
    prod = svc.register_product(codigo_interno="SYN-V1-M", nome="Calça V1 M", cor="PRETO", tamanho="M")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 10)])

    res_v2 = migrate_database(db_path, target_version=2)
    assert res_v2.previous_version == 1
    assert res_v2.current_version == 2
    assert res_v2.applied_versions == (2,)
    assert res_v2.backup_path is not None and res_v2.backup_path.exists()
    assert svc.get_stock_balance(prod.id).fisico == 10

    res_v3 = migrate_database(db_path, target_version=3)
    assert res_v3.previous_version == 2
    assert res_v3.current_version == 3
    assert res_v3.applied_versions == (3,)
    assert res_v3.backup_path is not None and res_v3.backup_path.exists()
    assert svc.get_stock_balance(prod.id).fisico == 10
    assert svc.get_config()["modo_base"] == "REAL"

    res_v4 = migrate_database(db_path, target_version=4)
    assert res_v4.previous_version == 3
    assert res_v4.current_version == 4
    assert res_v4.applied_versions == (4,)
    assert res_v4.backup_path is not None and res_v4.backup_path.exists()
    assert svc.get_stock_balance(prod.id).fisico == 10
    assert svc.get_config()["modo_base"] == "REAL"

    res_v5 = migrate_database(db_path)
    assert res_v5.previous_version == 4
    assert res_v5.current_version == LATEST_SCHEMA_VERSION == 5
    assert res_v5.applied_versions == (5,)
    assert res_v5.backup_path is not None and res_v5.backup_path.exists()
    assert svc.get_stock_balance(prod.id).fisico == 10
    assert svc.get_config()["modo_base"] == "REAL"
    rep_cfg = svc.get_replenishment_config()
    assert rep_cfg.lead_time_full_dias == 12
    assert rep_cfg.ciclo_reposicao_full_dias == 7
    assert rep_cfg.lead_time_fornecedor_dias == 5
    assert rep_cfg.ciclo_compra_dias == 7
    assert rep_cfg.reserva_minima_casa == 0
    assert rep_cfg.horizonte_padrao_semanas == 2
    assert rep_cfg.nivel_seguranca_padrao.value == "NORMAL"


def test_upgrade_creates_consistent_pre_migration_backup_and_rolls_back_on_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "inventory.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    svc = InventoryService(db_path)
    svc.configure_backup_folder(str(backup_dir))
    prod = svc.register_product(codigo_interno="SYN-PRETO-M", nome="Calça Preta M", cor="PRETO", tamanho="M")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 10)])

    next_ver = LATEST_SCHEMA_VERSION + 1

    def failing_next(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE temp_next_test (id INTEGER PRIMARY KEY);")
        raise RuntimeError("Simulated mid-migration failure")

    migrations_next = (
        *DEFAULT_MIGRATIONS,
        MigrationStep(version=next_ver, description="Failing next test", apply=failing_next),
    )

    with pytest.raises(MigrationError, match="rolled back"):
        migrate_database(db_path, migrations=migrations_next)

    # Pre-upgrade backup must exist inside configured backup_dir
    backups = list(backup_dir.glob(f"inventory_pre_v{LATEST_SCHEMA_VERSION}_to_v{next_ver}_*.db"))
    assert len(backups) == 1

    # Database must remain cleanly at LATEST_SCHEMA_VERSION with no partial table and data intact
    conn = connect_sqlite(db_path)
    try:
        assert get_user_version(conn) == LATEST_SCHEMA_VERSION
        partial = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_next_test';"
        ).fetchone()
        assert partial is None
    finally:
        conn.close()

    assert svc.get_stock_balance(prod.id).fisico == 10


def test_native_backup_and_restore_preserves_wal_data(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path)

    svc = InventoryService(db_path)
    prod = svc.register_product(codigo_interno="SYN-AZUL-G", nome="Calça Azul G", cor="AZUL", tamanho="G")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 7)])
    svc.record_purchase(
        produto_id=prod.id,
        quantidade=3,
        ocorrido_em="2026-12-09T10:00:00-03:00",
        motivo="Reposição",
    )

    backup_file = backup_database(db_path, backup_dir)
    assert backup_file.exists()

    # Mutate live DB after backup
    svc.record_physical_count(
        produto_id=prod.id,
        quantidade_contada=1,
        motivo="Divergência pós-backup",
        ocorrido_em="2026-12-09T11:00:00-03:00",
    )
    assert svc.get_stock_balance(prod.id).fisico == 1

    # Restore into separate DB and over live DB
    restored_copy = tmp_path / "restored.db"
    restore_database(backup_file, restored_copy)
    assert InventoryService(restored_copy).get_stock_balance(prod.id).fisico == 10

    restore_database(backup_file, db_path)
    assert svc.get_stock_balance(prod.id).fisico == 10


def test_restore_rejects_same_file_and_aliases_without_hanging(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    migrate_database(db_path)

    with pytest.raises(MigrationError, match="different files"):
        restore_database(db_path, db_path)

    alias_path = tmp_path / "alias.db"
    alias_path.hardlink_to(db_path)
    with pytest.raises(MigrationError, match="different files"):
        restore_database(db_path, alias_path)


def test_concurrent_migrations_serialize_version_check_and_premigration_backup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    svc = InventoryService(db_path)
    prod = svc.register_product(codigo_interno="SYN-CONC-1", nome="Calça Concorrência")
    svc.record_opening(abertura_em="2026-12-09T09:00:00-03:00", physical_counts=[(prod.id, 4)])

    next_ver = LATEST_SCHEMA_VERSION + 1
    entered_next = threading.Event()
    next_calls: list[int] = []

    def step_next(conn: sqlite3.Connection) -> None:
        next_calls.append(1)
        entered_next.set()
        time.sleep(0.15)
        conn.execute("CREATE TABLE next_audit (id INTEGER PRIMARY KEY);")

    migrations_next = (
        *DEFAULT_MIGRATIONS,
        MigrationStep(version=next_ver, description="Concurrent next step", apply=step_next),
    )

    results: list[object] = []
    errors: list[BaseException] = []

    def run_upgrade() -> None:
        try:
            res = migrate_database(db_path, backup_dir=backup_dir, migrations=migrations_next)
            results.append(res)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    t1 = threading.Thread(target=run_upgrade)
    t1.start()
    assert entered_next.wait(timeout=2.0)

    # Start second concurrent upgrade AND concurrent writer while t1 holds the writer lock
    t2 = threading.Thread(target=run_upgrade)
    t2.start()

    writer_done = threading.Event()

    def concurrent_write() -> None:
        svc.record_purchase(
            produto_id=prod.id,
            quantidade=6,
            ocorrido_em="2026-12-09T10:00:00-03:00",
            motivo="Compra concorrente",
        )
        writer_done.set()

    tw = threading.Thread(target=concurrent_write)
    tw.start()

    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    tw.join(timeout=5.0)

    assert not errors
    assert writer_done.is_set()
    assert len(next_calls) == 1
    assert len(results) == 2

    applied_sets = sorted(r.applied_versions for r in results)  # type: ignore[attr-defined]
    assert applied_sets == [(), (next_ver,)]

    backups = list(backup_dir.glob(f"concurrent_pre_v{LATEST_SCHEMA_VERSION}_to_v{next_ver}_*.db"))
    assert len(backups) == 1
    # Pre-migration backup must reflect pre-upgrade state (fisico == 4, before concurrent purchase)
    assert InventoryService(backups[0]).get_stock_balance(prod.id).fisico == 4
    assert svc.get_stock_balance(prod.id).fisico == 10
