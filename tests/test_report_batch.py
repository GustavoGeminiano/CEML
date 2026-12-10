from contextlib import closing
import json
from pathlib import Path
import sqlite3

import openpyxl
import pytest

from ml_inventory import launcher
from ml_inventory.application import report_batch
from ml_inventory.domain.errors import ValidationError
from test_xlsx_imports import _build_estoque_full_xlsx, _build_vendas_br_xlsx, _setup_catalog


@pytest.fixture
def batch_files(tmp_path):
    db, _, _, _ = _setup_catalog(tmp_path)
    sales = _build_vendas_br_xlsx(
        tmp_path / "Vendas BR.xlsx",
        [{
            "numero_venda": "12345678",
            "data_venda": "9 de dezembro de 2026 10:00 hs.",
            "deposito": "Loja",
            "estado": "A caminho",
            "unidades": 2,
            "sku": "SKU-PRETO-M",
        }],
    )
    full = _build_estoque_full_xlsx(
        tmp_path / "Estoque Geral Full.xlsx",
        [{"codigo_ml": "MLC-PRETO-M", "sku": "SKU-PRETO-M", "aptas_venda": 5}],
    )
    triage = tmp_path / "Triagem Full.xlsx"
    with closing(openpyxl.Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "Triages"
        sheet.append(["Order", "SKU", "Review result"])
        sheet.append(["98765432", "SKU-PRETO-M", "Product is once again available for sale"])
        workbook.save(triage)
    return db, sales, full, triage


def _dump(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return list(conn.iterdump())


def _events(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_mixed_batch_backup_and_replay(batch_files):
    db, sales, full, _ = batch_files
    before = _dump(db)

    result = report_batch.run_report_batch(db, [full, sales])
    assert result.exit_code == 0
    assert [row.arquivo for row in result.arquivos] == [sales.name, full.name]
    assert all(row.novos == 1 for row in result.arquivos)
    assert [event["status"] for event in _events(result.log_path)] == [
        "iniciada", "preparada", "sucesso",
    ]
    backup = db.parent / "backups" / _events(result.log_path)[-1]["backup"]
    assert _dump(backup) == before
    imported = _dump(db)
    assert before != imported

    replay = report_batch.run_report_batch(db, [sales, full])
    assert replay.exit_code == 0
    assert all(row.identico and row.ignorados == 1 for row in replay.arquivos)
    assert [row.importacao_id for row in replay.arquivos] == [
        row.importacao_id for row in result.arquivos
    ]
    assert _dump(db) == imported


def test_triage_failure_rolls_back_reports_and_triage(batch_files, monkeypatch):
    db, sales, full, triage = batch_files
    before = _dump(db)

    def fail_after_writing(conn, parsed):
        assert parsed.nome_arquivo == triage.name
        assert conn.execute("SELECT COUNT(*) FROM importacoes").fetchone()[0] == 2
        conn.execute("UPDATE produtos SET nome = 'alteração temporária'")
        raise ValidationError("Falha simulada na triagem.")

    monkeypatch.setattr(report_batch, "apply_triage", fail_after_writing)
    result = report_batch.run_report_batch(db, [sales, full], triagem_path=triage)

    assert result.exit_code == 1
    assert _dump(db) == before
    assert [event["status"] for event in _events(result.log_path)] == ["iniciada", "falha"]
    assert _events(result.log_path)[-1]["arquivo"] == triage.name


def test_precommit_audit_failure_rolls_back_batch(batch_files, monkeypatch):
    db, sales, full, _ = batch_files
    before = _dump(db)
    original = report_batch._write_event

    def fail_before_commit(log, batch_id, status, **details):
        if status == "preparada":
            raise OSError("Falha simulada de gravação.")
        original(log, batch_id, status, **details)

    monkeypatch.setattr(report_batch, "_write_event", fail_before_commit)
    result = report_batch.run_report_batch(db, [sales, full])

    assert result.exit_code == 1
    assert _dump(db) == before
    assert _events(result.log_path)[-1]["status"] == "falha"


def test_final_audit_failure_exposes_committed_batch(batch_files, monkeypatch, capsys):
    db, sales, full, _ = batch_files
    original = report_batch._write_event

    def fail_after_commit(log, batch_id, status, **details):
        if status == "sucesso":
            raise OSError("Falha simulada no log final.")
        original(log, batch_id, status, **details)

    monkeypatch.setattr(report_batch, "_write_event", fail_after_commit)
    assert launcher.main(["--db", str(db), "--importar-lote", str(sales), str(full)]) == 1
    assert "gravado no banco" in capsys.readouterr().err
    log = db.parent / "logs" / f"{db.name}.importacao-lote.jsonl"
    assert [event["status"] for event in _events(log)] == ["iniciada", "preparada"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM importacoes").fetchone()[0] == 2


def test_empty_full_rolls_back_sales(batch_files):
    db, sales, full, _ = batch_files
    before = _dump(db)
    _build_estoque_full_xlsx(full, [])

    result = report_batch.run_report_batch(db, [full, sales])

    assert result.exit_code == 1
    assert _dump(db) == before
    assert _events(result.log_path)[-1]["arquivo"] == full.name


def test_replayed_report_keeps_unresolved_pending_status(batch_files):
    db, _, full, _ = batch_files
    _build_estoque_full_xlsx(full, [{"codigo_ml": "MLC-DESCONHECIDO", "aptas_venda": 5}])

    first = report_batch.run_report_batch(db, [full])
    replay = report_batch.run_report_batch(db, [full])

    assert first.exit_code == replay.exit_code == 2
    assert replay.arquivos[0].identico
    assert replay.arquivos[0].pendencias == first.arquivos[0].pendencias == 1


def test_cli_exit_codes_and_database_specific_logs(batch_files, monkeypatch, capsys):
    db, sales, full, triage = batch_files

    def unexpected_launch(**kwargs):
        pytest.fail("O lote não deve iniciar a interface web.")

    monkeypatch.setattr(launcher, "launch_app", unexpected_launch)
    args = ["--data-dir", str(db.parent / "ignored"), "--db", str(db)]
    assert launcher.main([*args, "--importar-lote"]) == 1
    assert launcher.main([*args, "--importar-lote", str(sales), "--triagem-full", str(full)]) == 1
    assert launcher.main([*args, "--importar-lote", str(sales), str(full)]) == 0
    assert launcher.main([
        *args, "--importar-lote", str(sales), str(full), "--triagem-full", str(triage),
    ]) == 2

    log = db.parent / "logs" / f"{db.name}.importacao-lote.jsonl"
    last = _events(log)[-1]
    assert last["status"] == "pendencias"
    assert last["triagem_revisao"] == 1
    assert all(row["identico"] for row in last["arquivos"])
    assert str(log) in capsys.readouterr().out

    other_db = db.with_name("other.db")
    assert launcher.main(["--db", str(other_db), "--importar-lote", str(full)]) == 1
    assert (log.parent / f"{other_db.name}.importacao-lote.jsonl").is_file()
    assert not other_db.exists()
    assert _events(log)[-1] == last


def test_incomplete_export_keeps_review_status_on_replay(batch_files):
    db, sales, _, _ = batch_files
    with closing(openpyxl.load_workbook(sales)) as workbook:
        sheet = workbook["Vendas BR"]
        sheet.cell(1, 1).value = "Não foi possível exibir alguns dados"
        workbook.save(sales)
    for expected_replay in (False, True):
        result = report_batch.run_report_batch(db, [sales])
        assert result.exit_code == 2
        assert result.arquivos[0].identico == expected_replay
        assert result.arquivos[0].avisos


def test_daily_sales_snapshot_and_full_return_replay(batch_files):
    from ml_inventory.application.services import InventoryService

    db, sales, full, triage = batch_files
    common = {"sku": "SKU-PRETO-M", "data_venda": "9 de dezembro de 2026 10:00 hs."}
    _build_vendas_br_xlsx(sales, [
        dict(common, numero_venda="12345678", deposito="Loja", estado="A caminho", unidades=2),
        dict(common, numero_venda="98765432", deposito="Full", estado="Devolução em andamento",
             envio_forma_entrega="Mercado Envios Full", unidades=1),
    ])
    inv = InventoryService(db)
    product = next(p for p in inv.list_products() if p.codigo_interno == "CALCA-PRETO-M")
    before = inv.get_stock_balance(product.id).fisico
    for expected in (1, 0):
        result = report_batch.run_report_batch(db, [sales, full], triagem_path=triage)
        assert result.exit_code == 0
        assert result.triagem_conciliados == expected
        row = next(r for r in inv.list_stock_overview() if r["product"].id == product.id)
        assert row["balance"].fisico == before - 2
        assert row["balance"].devolucoes_em_transito == 0
        assert row["full_aptas_venda"] == 5
