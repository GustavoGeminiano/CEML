"""Tests for Phase 3 shipments (10->6, 10->9+closure), Full withdrawals, reversals, and rotated/secondary backups."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.sqlite.connection import restore_database
from ml_inventory.adapters.sqlite.migrations import LATEST_SCHEMA_VERSION
from ml_inventory.application.backups import BackupService
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    StatusRemessa,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoRecebimento,
    TipoRetorno,
)
from ml_inventory.domain.errors import MigrationError, ReversalError, ValidationError
from ml_inventory.domain.models import FullPositionEntry, OrderItemInput, ShipmentItemInput


@pytest.fixture()
def env_setup(tmp_path: Path) -> tuple[Path, InventoryService, ImportService, int]:
    db_path = tmp_path / "phase3_svc.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)
    prod = inv.register_product(
        codigo_interno="CALCA-PRETO-M",
        nome="Calça Legging Preta M",
        modelo="Legging",
        cor="PRETO",
        tamanho="M",
    )
    inv.add_external_link(
        tipo_identificador=TipoIdentificadorExterno.CODIGO_ML,
        produto_id=prod.id,
        valor="MLC-PM-001",
    )
    inv.record_opening(
        abertura_em="2026-12-09T09:00:00-03:00",
        physical_counts=[(prod.id, 10)],
    )
    return db_path, inv, imp, prod.id


def test_scenario_10_to_6_explanation_and_full_receipt(
    env_setup: tuple[Path, InventoryService, ImportService, int],
) -> None:
    _, inv, _, pid = env_setup
    # 2 home sales dispatched + 2 sent to Full = 6 at home, 2 in transit
    for idx in (1, 2):
        inv.sync_order_item(
            OrderItemInput(
                numero_venda=f"ORD-{idx}",
                chave_item_externa=f"ORD-{idx}::1",
                data_venda="2026-12-09T10:00:00-03:00",
                canal=CanalLogistico.CASA,
                quantidade_pedida=1,
                estado_alvo=EstadoEstoqueItem.DESPACHADO,
                produto_id=pid,
            )
        )
    rem = inv.create_shipment(
        codigo="REM-10-6",
        itens=[ShipmentItemInput(produto_id=pid, quantidade_enviada=2, codigo_ml="MLC-PM-001")],
        enviada_em="2026-12-09T11:00:00-03:00",
    )
    bal = inv.get_stock_balance(pid)
    assert (bal.fisico, bal.reservado, bal.disponivel, bal.em_transito_full) == (6, 0, 6, 2)

    exp = inv.explain_stock(pid)
    txt = inv.format_stock_explanation_text(exp)
    assert "10 no início" in txt
    assert "− 2 vendas" in txt
    assert "− 2 envios ao Full" in txt
    assert "= 6 em casa" in txt

    inv.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=pid,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=2,
        recebido_em="2026-12-10T10:00:00-03:00",
    )
    bal_after = inv.get_stock_balance(pid)
    assert (bal_after.fisico, bal_after.em_transito_full) == (6, 0)


def test_shipment_10_to_9_partial_then_loss_or_return_and_manual_suggestion_only(
    env_setup: tuple[Path, InventoryService, ImportService, int],
) -> None:
    _, inv, imp, pid = env_setup
    inv.record_purchase(
        produto_id=pid,
        quantidade=10,
        ocorrido_em="2026-12-09T09:30:00-03:00",
        motivo="Compra para remessa de 10",
    )

    rem = inv.create_shipment(
        codigo="REM-10-9",
        itens=[ShipmentItemInput(produto_id=pid, quantidade_enviada=10, codigo_ml="MLC-PM-001")],
        enviada_em="2026-12-09T10:00:00-03:00",
    )
    assert inv.get_stock_balance(pid).fisico == 10
    assert inv.get_stock_balance(pid).em_transito_full == 10

    # Official Full snapshot with a_caminho > 0 produces NO suggestion
    inv.record_full_position_lot(
        referencia_em="2026-12-09T12:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[FullPositionEntry(codigo_ml="MLC-PM-001", aptas_venda=0, entrada_pendente=10, produto_id=pid)],
    )
    assert imp.suggest_full_shipment_receipts() == []

    # Official Full snapshot with a_caminho == 0 produces manual suggestion ONLY, without auto-receiving!
    inv.record_full_position_lot(
        referencia_em="2026-12-10T09:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[FullPositionEntry(codigo_ml="MLC-PM-001", aptas_venda=9, entrada_pendente=0, em_transferencia=0, produto_id=pid)],
    )
    suggestions = imp.suggest_full_shipment_receipts()
    assert len(suggestions) == 1
    assert suggestions[0]["remessa_codigo"] == "REM-10-9"
    assert suggestions[0]["full_a_caminho"] == 0
    assert inv.get_stock_balance(pid).em_transito_full == 10  # never auto-deducted

    # Partial receipt of 9
    s1 = inv.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=pid,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=9,
        recebido_em="2026-12-10T10:00:00-03:00",
    )
    assert s1.status == StatusRemessa.PARCIAL
    assert s1.total_pendente == 1
    assert inv.get_stock_balance(pid).em_transito_full == 1

    # Cannot exceed remaining pending balance (1)
    with pytest.raises(ValidationError, match="supera o total em trânsito"):
        inv.record_shipment_receipt(
            remessa_id=rem.id,
            produto_id=pid,
            tipo=TipoRecebimento.RECEBIMENTO_FULL,
            quantidade=2,
            recebido_em="2026-12-10T10:05:00-03:00",
        )

    # Loss without motivo rejected
    with pytest.raises(ValidationError, match="motivo"):
        inv.record_shipment_receipt(
            remessa_id=rem.id,
            produto_id=pid,
            tipo=TipoRecebimento.PERDA,
            quantidade=1,
            recebido_em="2026-12-10T10:06:00-03:00",
            motivo="   ",
        )

    # Settle remaining 1 as motivated PERDA -> ENCERRADA
    s2 = inv.record_shipment_receipt(
        remessa_id=rem.id,
        produto_id=pid,
        tipo=TipoRecebimento.PERDA,
        quantidade=1,
        recebido_em="2026-12-10T10:10:00-03:00",
        motivo="1 peça faltante na conferência do CD Full",
    )
    assert s2.status == StatusRemessa.ENCERRADA
    assert s2.total_pendente == 0
    assert s2.total_perdida == 1
    assert inv.get_stock_balance(pid).em_transito_full == 0
    assert imp.suggest_full_shipment_receipts() == []


def test_shipment_return_to_store_and_multi_item_reversal(
    env_setup: tuple[Path, InventoryService, ImportService, int],
) -> None:
    _, inv, _, pid1 = env_setup
    pid2 = inv.register_product(codigo_interno="CALCA-AZUL-G", nome="Calça Azul G").id
    inv.record_purchase(
        produto_id=pid2,
        quantidade=5,
        ocorrido_em="2026-12-09T09:15:00-03:00",
    )

    # Multi-item shipment reversal consistency
    rem_multi = inv.create_shipment(
        codigo="REM-MULTI",
        itens=[
            ShipmentItemInput(produto_id=pid1, quantidade_enviada=3),
            ShipmentItemInput(produto_id=pid2, quantidade_enviada=2),
        ],
        enviada_em="2026-12-09T10:00:00-03:00",
    )
    assert inv.get_stock_balance(pid1).fisico == 7
    assert inv.get_stock_balance(pid2).fisico == 3

    mov_p1 = next(
        m for m in inv.list_movements(pid1) if m.tipo == TipoMovimentacao.REMESSA_FULL_SAIDA
    )
    # Single-item reversal on multi-item shipment must be blocked to prevent inconsistent transit
    with pytest.raises(ReversalError, match="estorno da remessa completa"):
        inv.reverse_movement(
            movimentacao_id=mov_p1.id,
            motivo="Tentativa parcial",
            ocorrido_em="2026-12-09T10:15:00-03:00",
        )

    # Full shipment reversal restores both items and marks shipment CANCELADA
    revs = inv.reverse_shipment(
        remessa_id=rem_multi.id,
        motivo="Caixa não coletada",
        ocorrido_em="2026-12-09T10:20:00-03:00",
    )
    assert len(revs) == 2
    assert inv.get_stock_balance(pid1).fisico == 10
    assert inv.get_stock_balance(pid1).em_transito_full == 0
    assert inv.get_stock_balance(pid2).fisico == 5
    assert inv.get_stock_balance(pid2).em_transito_full == 0
    assert inv.get_shipment_detail(rem_multi.id)["summary"].status == StatusRemessa.CANCELADA

    # Test RETORNO_LOJA + reversal of that return
    rem2 = inv.create_shipment(
        codigo="REM-RET",
        itens=[ShipmentItemInput(produto_id=pid1, quantidade_enviada=4)],
        enviada_em="2026-12-09T11:00:00-03:00",
    )
    inv.record_shipment_receipt(
        remessa_id=rem2.id,
        produto_id=pid1,
        tipo=TipoRecebimento.RECEBIMENTO_FULL,
        quantidade=3,
        recebido_em="2026-12-10T09:00:00-03:00",
    )
    s_ret = inv.record_shipment_receipt(
        remessa_id=rem2.id,
        produto_id=pid1,
        tipo=TipoRecebimento.RETORNO_LOJA,
        quantidade=1,
        recebido_em="2026-12-10T10:00:00-03:00",
        motivo="Caixa voltou 1 peça avulsa",
    )
    assert s_ret.status == StatusRemessa.ENCERRADA
    assert inv.get_stock_balance(pid1).fisico == 7  # 10 - 4 + 1
    assert inv.get_stock_balance(pid1).em_transito_full == 0


def test_full_withdrawal_sellable_and_damaged(
    env_setup: tuple[Path, InventoryService, ImportService, int],
) -> None:
    _, inv, _, pid = env_setup
    inv.record_full_withdrawal(
        produto_id=pid,
        quantidade=2,
        ocorrido_em="2026-12-09T14:00:00-03:00",
        avariada=False,
        motivo="Retirada para venda em casa",
    )
    bal = inv.get_stock_balance(pid)
    assert (bal.fisico, bal.indisponivel, bal.disponivel) == (12, 0, 12)

    inv.record_full_withdrawal(
        produto_id=pid,
        quantidade=1,
        ocorrido_em="2026-12-09T15:00:00-03:00",
        avariada=True,
        motivo="Peça retornou do Full com defeito",
    )
    bal2 = inv.get_stock_balance(pid)
    assert (bal2.fisico, bal2.indisponivel, bal2.disponivel) == (13, 1, 12)


def test_backup_rotation_automatic_secondary_and_safe_restore(
    env_setup: tuple[Path, InventoryService, ImportService, int],
    tmp_path: Path,
) -> None:
    db_path, inv, _, pid = env_setup
    primary_dir = tmp_path / "primary_backups"
    secondary_dir = tmp_path / "onedrive_sync"
    inv.configure_backup_folder(str(secondary_dir))

    bak_svc = BackupService(
        db_path,
        primary_backup_dir=primary_dir,
        max_backups=3,
        max_safety_backups=2,
    )

    # Automatic backup runs when none exists, skips immediately afterward
    auto_res = bak_svc.run_automatic_backup_if_due(min_interval_hours=12.0)
    assert auto_res is not None
    assert auto_res.primary_path.exists()
    assert auto_res.secondary_path is not None and auto_res.secondary_path.exists()
    assert bak_svc.run_automatic_backup_if_due(min_interval_hours=12.0) is None

    # Create 4 more manual backups -> rotation keeps 3 newest in both primary and secondary
    for i in range(4):
        time.sleep(0.01)
        res = bak_svc.run_backup(kind="manual", rotate=True)
        assert res.secondary_error is None

    listed = bak_svc.list_backups()
    assert len([b for b in listed["primary"] if b.kind in ("auto", "manual")]) == 3
    assert len([b for b in listed["secondary"] if b.kind in ("auto", "manual")]) == 3

    target_backup = listed["primary"][0].path
    assert InventoryService(target_backup).get_stock_balance(pid).fisico == 10

    # Mutate live DB after backup
    inv.record_purchase(produto_id=pid, quantidade=5, ocorrido_em="2026-12-09T16:00:00-03:00")
    assert inv.get_stock_balance(pid).fisico == 15

    newer_db = restore_database(target_backup, tmp_path / "newer.db")
    with sqlite3.connect(newer_db, isolation_level=None) as conn:
        conn.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION + 1};")
    with pytest.raises(MigrationError, match="versão desse backup"):
        bak_svc.restore_from_backup(newer_db)
    assert inv.get_stock_balance(pid).fisico == 15

    # Invalid/non-inventory DB must be rejected without touching live DB
    bad_db = tmp_path / "not_inventory.db"
    c = sqlite3.connect(str(bad_db))
    c.execute("CREATE TABLE other (id INTEGER);")
    c.close()
    with pytest.raises(MigrationError):
        bak_svc.restore_from_backup(bad_db)
    assert inv.get_stock_balance(pid).fisico == 15

    # Safe restore creates pre_restore safety snapshot and restores fisico == 10
    restore_res = bak_svc.restore_from_backup(target_backup)
    assert restore_res.pre_restore_backup is not None and restore_res.pre_restore_backup.exists()
    assert InventoryService(restore_res.pre_restore_backup).get_stock_balance(pid).fisico == 15
    assert inv.get_stock_balance(pid).fisico == 10


def test_official_stock_uses_zeros_only_after_a_complete_report(env_setup) -> None:
    _, inv, _, pid = env_setup
    inv.record_full_position_lot(
        referencia_em="2026-12-09T12:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.PARCIAL,
        entries=[FullPositionEntry(codigo_ml="OUTRO", aptas_venda=7)],
    )
    assert inv.get_product_full_positions(pid) == []

    inv.record_full_position_lot(
        referencia_em="2026-12-09T13:00:00-03:00",
        abrangencia=AbrangenciaLoteFull.COMPLETO,
        entries=[FullPositionEntry(codigo_ml="OUTRO", aptas_venda=8)],
    )
    (position,) = inv.get_product_full_positions(pid)
    assert position.aptas_venda == 0
    assert position.referencia_em == "2026-12-09T13:00:00-03:00"
