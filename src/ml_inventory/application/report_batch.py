"""Atomic, headless import of supported Mercado Livre XLSX reports."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_xlsx_report
from ml_inventory.adapters.sqlite.connection import backup_database, connect_sqlite, transaction
from ml_inventory.adapters.sqlite.migrations import LATEST_SCHEMA_VERSION
from ml_inventory.application.full_triage import apply_triage, read_triage
from ml_inventory.application.imports import IdenticalReportError, ImportService
from ml_inventory.domain.enums import AbrangenciaLoteFull, TipoImportacao
from ml_inventory.domain.errors import InventoryError, ValidationError
from ml_inventory.domain.models import ParsedEstoqueFullReport, ParsedVendasBrReport
from ml_inventory.domain.normalization import SAO_PAULO_TZ

Report = ParsedEstoqueFullReport | ParsedVendasBrReport


@dataclass(frozen=True)
class ReportOutcome:
    arquivo: str
    tipo: TipoImportacao
    sha256: str
    importacao_id: int
    identico: bool
    novos: int
    atualizados: int
    ignorados: int
    fora_escopo: int
    pendencias: int
    avisos: tuple[str, ...]


@dataclass(frozen=True)
class ReportBatchResult:
    execucao: str
    status: str
    log_path: Path
    arquivos: tuple[ReportOutcome, ...] = ()
    erro: str | None = None
    triagem_conciliados: int = 0
    triagem_revisao: int = 0

    @property
    def exit_code(self) -> int:
        return {"sucesso": 0, "falha": 1, "pendencias": 2}[self.status]


def _write_event(log: BinaryIO, batch_id: str, status: str, **details: object) -> None:
    record = dict(
        data=datetime.now(SAO_PAULO_TZ).isoformat(),
        execucao=batch_id,
        status=status,
        **details,
    )
    entry = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    if log.write(entry) != len(entry):
        raise OSError("Não foi possível gravar o evento completo no log do lote.")
    os.fsync(log.fileno())


def _sort_key(report: Report) -> tuple[bool, str]:
    if isinstance(report, ParsedVendasBrReport):
        return False, report.data_referencia or report.periodo_fim or ""
    return True, report.referencia_em


def run_report_batch(
    db_path: str | Path,
    files: Sequence[str | Path],
    *,
    abrangencia: AbrangenciaLoteFull = AbrangenciaLoteFull.COMPLETO,
    referencia_em: datetime | str | None = None,
    triagem_path: str | Path | None = None,
    log_path: str | Path | None = None,
) -> ReportBatchResult:
    """Apply an XLSX batch to an existing initialized DB and append a durable JSONL audit."""
    db = Path(db_path).expanduser().resolve()
    paths = tuple(Path(file).expanduser() for file in files)
    triagem_source = Path(triagem_path).expanduser() if triagem_path is not None else None
    audit = (
        Path(log_path).expanduser().resolve() if log_path is not None
        else db.parent / "logs" / f"{db.name}.importacao-lote.jsonl"
    )
    sources = [db, Path(f"{db}-wal"), Path(f"{db}-shm"), Path(f"{db}-journal"), *paths]
    if triagem_source is not None:
        sources.append(triagem_source)
    if any(
        audit.resolve() == source.resolve()
        or (audit.exists() and source.exists() and audit.samefile(source))
        for source in sources
    ):
        raise ValidationError("O log precisa de um caminho separado do banco e dos relatórios.")

    batch_id = uuid4().hex
    audit.parent.mkdir(parents=True, exist_ok=True)
    with audit.open("ab", buffering=0) as log:
        _write_event(log, batch_id, "iniciada", banco=db.name, total_arquivos=len(paths))
        current_file = None
        backup = None
        conciliados, revisao = 0, 0
        triagem = None
        triage_details = None
        try:
            if not paths:
                raise ValidationError("Informe pelo menos um relatório XLSX.")
            abrangencia = AbrangenciaLoteFull(abrangencia)
            if not db.is_file() or db.stat().st_size == 0:
                raise ValidationError("Banco SQLite inexistente ou vazio. Inicialize a base pelo aplicativo.")

            reports = []
            reference_now = datetime.now(SAO_PAULO_TZ)
            for path in paths:
                current_file = path.name
                if path.suffix.lower() != ".xlsx" or not path.is_file():
                    raise ValidationError("Informe um arquivo .xlsx existente.")
                reports.append(
                    parse_xlsx_report(path, referencia_em=referencia_em, reference_now=reference_now)
                )
            current_file = None
            if referencia_em is not None and sum(
                isinstance(report, ParsedEstoqueFullReport) for report in reports
            ) != 1:
                raise ValidationError("A data de referência explícita exige exatamente um relatório Full.")

            if triagem_source is not None:
                current_file = triagem_source.name
                if triagem_source.suffix.lower() != ".xlsx" or not triagem_source.is_file():
                    raise ValidationError("Informe um arquivo .xlsx existente para a triagem Full.")
                triagem = read_triage(triagem_source)
                if triagem is None:
                    raise ValidationError("O arquivo indicado para triagem Full precisa conter a aba Triages.")
                triage_details = dict(arquivo=triagem.nome_arquivo, sha256=triagem.arquivo_hash)
                current_file = None

            service = ImportService(db)
            with closing(connect_sqlite(db)) as conn:
                outcomes = []
                with transaction(conn):
                    version = conn.execute("PRAGMA user_version;").fetchone()[0]
                    if version != LATEST_SCHEMA_VERSION:
                        raise ValidationError("Versão da base incompatível. Abra o aplicativo para atualizá-la.")
                    # A separate reader sees the committed state while the WAL writer lock
                    # keeps other imports from changing it before this batch starts.
                    backup = backup_database(db, db.parent / "backups", prefix="pre_lote")
                    for report in sorted(reports, key=_sort_key):
                        current_file = report.nome_arquivo
                        if isinstance(report, ParsedEstoqueFullReport) and not report.entries:
                            raise ValidationError("O relatório Full precisa conter pelo menos um código ML.")
                        outcomes.append(_apply_report(conn, service, report, abrangencia))
                    if triagem is not None:
                        current_file = triagem.nome_arquivo
                        conciliados, revisao = apply_triage(conn, triagem)
                    current_file = None
                    outcomes = [
                        replace(outcome, pendencias=_count_open(conn, outcome.importacao_id))
                        for outcome in outcomes
                    ]
                    status = "pendencias" if revisao or any(r.pendencias or r.avisos for r in outcomes) else "sucesso"
                    audit_details = dict(
                        backup=backup.name, arquivos=[asdict(r) for r in outcomes],
                        triagem=triage_details,
                        triagem_conciliados=conciliados, triagem_revisao=revisao,
                    )
                    _write_event(log, batch_id, "preparada", **audit_details)
        except Exception as exc:
            error = str(exc) if isinstance(exc, (InventoryError, ValueError)) else type(exc).__name__
            _write_event(
                log, batch_id, "falha", arquivo=current_file, erro=error,
                backup=backup.name if backup is not None else None,
            )
            return ReportBatchResult(batch_id, "falha", audit, erro=error)

        try:
            _write_event(log, batch_id, status, **audit_details)
        except OSError as exc:
            raise OSError(
                f"Lote {batch_id} gravado no banco, mas a conclusão do log {audit} falhou: {exc}"
            ) from exc
        return ReportBatchResult(
            batch_id, status, audit, tuple(outcomes),
            triagem_conciliados=conciliados, triagem_revisao=revisao,
        )


def _count_open(conn: sqlite3.Connection, importacao_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM pendencias WHERE importacao_id = ? AND status = 'ABERTA';",
        (importacao_id,),
    ).fetchone()[0]


def _apply_report(
    conn: sqlite3.Connection, service: ImportService, report: Report, abrangencia: AbrangenciaLoteFull
) -> ReportOutcome:
    try:
        result = service._confirm_parsed_report_in_conn(conn, report, abrangencia=abrangencia)
    except IdenticalReportError:
        tipo = (
            TipoImportacao.VENDAS_BR if isinstance(report, ParsedVendasBrReport)
            else TipoImportacao.ESTOQUE_FULL
        )
        importacao_id = conn.execute(
            "SELECT id FROM importacoes WHERE tipo = ? AND arquivo_hash = ? AND status = 'CONFIRMADA';",
            (tipo.value, report.arquivo_hash),
        ).fetchone()["id"]
        total = len(report.items) if isinstance(report, ParsedVendasBrReport) else len(report.entries)
        return ReportOutcome(
            report.nome_arquivo, tipo, report.arquivo_hash, importacao_id, True,
            novos=0, atualizados=0, ignorados=total, fora_escopo=0, pendencias=0,
            avisos=getattr(report, "avisos", ()),
        )

    return ReportOutcome(
        result.nome_arquivo, result.tipo, result.arquivo_hash, result.importacao_id, False,
        novos=result.novos_aplicados, atualizados=result.atualizados_aplicados,
        ignorados=result.ja_importados_ignorados, fora_escopo=result.fora_escopo_registrados,
        pendencias=result.pendencias_abertas, avisos=result.avisos,
    )
