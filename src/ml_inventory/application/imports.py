"""Transactional Phase 2 spreadsheet import engine, read-only preview, and pending queue."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ml_inventory.adapters.spreadsheets.xlsx_reports import (
    parse_xlsx_report,
)
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.application import finance
from ml_inventory.application.report_catalog import (
    REPORT_CATALOG_SOURCE,
    extract_single_calca_variant,
    is_composite_title,
    register_report_products,
)
from ml_inventory.application.services import CATALOG_API_LINK_SOURCE, InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    StatusImportacao,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoImportacao,
    TipoPendencia,
    TipoRetorno,
)
from ml_inventory.domain.errors import (
    DuplicateError,
    NotFoundError,
    StateTransitionError,
    ValidationError,
)
from ml_inventory.domain.models import (
    ExternalLink,
    FullPositionEntry,
    ImportExecutionResult,
    ImportPreviewResult,
    OrderItemInput,
    OrderItemRecord,
    ParsedEstoqueFullReport,
    ParsedVendasBrReport,
    ParsedVendasBrRow,
    ReapplyResult,
)
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    build_external_identifier_value,
    ensure_aware_sao_paulo,
    format_color_label,
    format_iso_sao_paulo,
    normalize_code,
    normalize_variation,
    normalize_whitespace,
    strip_accents,
)
from ml_inventory.domain.rules import (
    classify_initial_order_item,
    evaluate_state_transition,
)


def _now_iso() -> str:
    return datetime.now(SAO_PAULO_TZ).isoformat()


def _fold_text(value: str | None) -> str:
    return strip_accents(normalize_whitespace(value)).casefold()


def _is_zero_full_entry(entry: FullPositionEntry) -> bool:
    return (
        entry.aptas_venda == 0
        and entry.nao_aptas_venda == 0
        and entry.temporariamente_nao_aptas == 0
        and entry.entrada_pendente == 0
        and entry.em_transferencia == 0
        and entry.devolvidas_comprador == 0
    )


def classify_pendencia_category(
    p: dict[str, Any], *, abertura_em: str | None = None
) -> str:
    """Classify an open pendencia into user-facing operational or link categories."""
    if p.get("tipo") != TipoPendencia.VINCULO_PRODUTO.value:
        if p.get("tipo") == TipoPendencia.OUTRO.value and abertura_em and p.get("data_venda"):
            try:
                if ensure_aware_sao_paulo(str(p["data_venda"])) < ensure_aware_sao_paulo(abertura_em):
                    return "historico"
            except ValidationError:
                pass
        return "operacional"

    if p.get("origem_relatorio") == TipoImportacao.ESTOQUE_FULL.value:
        return "full"

    payload = p.get("payload") if isinstance(p.get("payload"), dict) else {}
    titulo = p.get("titulo_anuncio_bruto") or (
        payload.get("titulo_anuncio_bruto") if isinstance(payload, dict) else None
    )
    pertence_a_kit = bool(payload.get("pertence_a_kit")) if isinstance(payload, dict) else False
    if pertence_a_kit or is_composite_title(str(titulo or "")):
        return "kit_conjunto"
    if re.match(r"^(?:calca\b|legging\b)", _fold_text(str(titulo or ""))):
        return "calca"
    return "fora_calcas"


@dataclass(frozen=True)
class _VendasClassification:
    bucket: str  # 'novos' | 'atualizados' | 'ja_importados' | 'fora_escopo' | 'pendentes'
    link: ExternalLink | None = None
    is_oos: bool = False
    pendencia_tipo: TipoPendencia | None = None
    pendencia_reason: str | None = None
    existing_item_id: int | None = None


@dataclass(frozen=True)
class _FullClassification:
    bucket: str  # 'novos' | 'atualizados' | 'ja_importados' | 'fora_escopo' | 'pendentes'
    link: ExternalLink | None = None
    is_oos: bool = False


class IdenticalReportError(DuplicateError):
    """The report was already applied and has no new data to backfill."""


class ImportService:
    """Read-only preview, transactional import, and sanitized pending-queue replay engine."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.inventory = InventoryService(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path)

    # ------------------------------------------------------------------
    # Read-only Preview & Transactional Confirm
    # ------------------------------------------------------------------

    def preview_parsed_report(
        self,
        report: ParsedVendasBrReport | ParsedEstoqueFullReport,
        *,
        abrangencia: AbrangenciaLoteFull = AbrangenciaLoteFull.COMPLETO,
    ) -> ImportPreviewResult:
        """Analyze an already-parsed sanitized report without mutating SQLite."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            kind = (
                TipoImportacao.VENDAS_BR if isinstance(report, ParsedVendasBrReport)
                else TipoImportacao.ESTOQUE_FULL
            )
            if self._has_confirmed_hash(conn, kind, report.arquivo_hash):
                return self._report_preview_in_conn(conn, report, abrangencia)
            created = register_report_products(conn, self.inventory, report, auto_group=False)
            return replace(
                self._report_preview_in_conn(conn, report, abrangencia),
                produtos_cadastrados=created,
            )
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            conn.close()

    def _report_preview_in_conn(
        self, conn: sqlite3.Connection,
        report: ParsedVendasBrReport | ParsedEstoqueFullReport, abrangencia: AbrangenciaLoteFull,
    ) -> ImportPreviewResult:
        if isinstance(report, ParsedVendasBrReport):
            return self._preview_vendas_br(conn, report)
        return self._preview_estoque_full(conn, report, abrangencia=abrangencia)

    def confirm_report_catalog(
        self, report: ParsedVendasBrReport | ParsedEstoqueFullReport
    ) -> int:
        """Register catalog identities while leaving all report movements untouched."""
        conn = self._connect()
        try:
            with transaction(conn):
                return register_report_products(conn, self.inventory, report)
        finally:
            conn.close()

    def confirm_parsed_report(
        self,
        report: ParsedVendasBrReport | ParsedEstoqueFullReport,
        *,
        abrangencia: AbrangenciaLoteFull = AbrangenciaLoteFull.COMPLETO,
    ) -> ImportExecutionResult:
        """Atomically import an already-parsed sanitized report."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._confirm_parsed_report_in_conn(conn, report, abrangencia=abrangencia)
        finally:
            conn.close()

    def _confirm_parsed_report_in_conn(
        self,
        conn: sqlite3.Connection,
        report: ParsedVendasBrReport | ParsedEstoqueFullReport,
        *,
        abrangencia: AbrangenciaLoteFull,
    ) -> ImportExecutionResult:
        kind = (
            TipoImportacao.VENDAS_BR if isinstance(report, ParsedVendasBrReport)
            else TipoImportacao.ESTOQUE_FULL
        )
        created = 0
        if not self._has_confirmed_hash(conn, kind, report.arquivo_hash):
            created = register_report_products(conn, self.inventory, report)
        if kind == TipoImportacao.VENDAS_BR:
            result = self._confirm_vendas_br(conn, report)
        else:
            result = self._confirm_estoque_full(conn, report, abrangencia=abrangencia)
        return replace(result, produtos_cadastrados=created)

    def preview_xlsx_import(
        self,
        xlsx_path: str | Path,
        *,
        abrangencia: AbrangenciaLoteFull = AbrangenciaLoteFull.COMPLETO,
        referencia_em: datetime | str | None = None,
        reference_now: datetime | None = None,
    ) -> ImportPreviewResult:
        """Auto-detect and analyze an XLSX report without mutating SQLite."""
        report = parse_xlsx_report(
            xlsx_path,
            referencia_em=referencia_em,
            reference_now=reference_now,
        )
        return self.preview_parsed_report(report, abrangencia=abrangencia)

    def confirm_xlsx_import(
        self,
        xlsx_path: str | Path,
        *,
        abrangencia: AbrangenciaLoteFull = AbrangenciaLoteFull.COMPLETO,
        referencia_em: datetime | str | None = None,
        reference_now: datetime | None = None,
    ) -> ImportExecutionResult:
        """Atomically import a `Vendas BR` or `Estoque Geral Full` XLSX report."""
        report = parse_xlsx_report(
            xlsx_path,
            referencia_em=referencia_em,
            reference_now=reference_now,
        )
        return self.confirm_parsed_report(report, abrangencia=abrangencia)

    def list_imports(self, *, tipo: TipoImportacao | None = None) -> list[dict[str, object]]:
        """List recorded import jobs without PII."""
        conn = self._connect()
        try:
            if tipo is None:
                rows = conn.execute("SELECT * FROM importacoes ORDER BY id DESC;").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM importacoes WHERE tipo = ? ORDER BY id DESC;",
                    (tipo.value,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Sanitized Pending Queue Resolution & Reapplication (No File Needed)
    # ------------------------------------------------------------------

    def resolve_pending_link(
        self,
        pendencia_id: int,
        *,
        produto_id: int | None = None,
        fora_de_escopo: bool = False,
        tipo_identificador: TipoIdentificadorExterno | None = None,
        fator_quantidade: int = 1,
        observacoes: str | None = None,
        reapply: bool = True,
    ) -> ReapplyResult:
        """Link or exclude an unmapped external identifier from a pendencia and replay queue."""
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Pendência {pendencia_id} não encontrada.")
                if row["status"] != StatusPendencia.ABERTA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} já está com status {row['status']}."
                    )
                if row["tipo"] != TipoPendencia.VINCULO_PRODUTO.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} é do tipo {row['tipo']}, esperado VINCULO_PRODUTO."
                    )

                chosen_type = tipo_identificador
                if chosen_type is None:
                    if row["origem_relatorio"] == TipoImportacao.ESTOQUE_FULL.value or (
                        row["codigo_ml_bruto"] and not row["anuncio_id"] and not row["sku_bruto"]
                    ):
                        chosen_type = TipoIdentificadorExterno.CODIGO_ML
                    elif row["anuncio_id"]:
                        chosen_type = TipoIdentificadorExterno.ANUNCIO_VARIACAO
                    elif row["sku_bruto"]:
                        chosen_type = TipoIdentificadorExterno.SKU_LOJA
                    elif row["codigo_ml_bruto"]:
                        chosen_type = TipoIdentificadorExterno.CODIGO_ML
                    else:
                        raise ValidationError(
                            f"Pendência {pendencia_id} não possui identificador externo utilizável."
                        )

                anuncio_val = row["anuncio_id"] if chosen_type == TipoIdentificadorExterno.ANUNCIO_VARIACAO else None
                variacao_val = (
                    (row["variacao_bruta"] if row["variacao_bruta"] is not None else row["variacao_normalizada"])
                    if chosen_type == TipoIdentificadorExterno.ANUNCIO_VARIACAO
                    else None
                )
                valor_val: str | None = None
                if chosen_type == TipoIdentificadorExterno.SKU_LOJA:
                    valor_val = row["sku_bruto"]
                elif chosen_type == TipoIdentificadorExterno.CODIGO_ML:
                    valor_val = row["codigo_ml_bruto"]
                elif chosen_type == TipoIdentificadorExterno.VARIATION_ID:
                    valor_val = row["variation_id_bruto"]

                self.inventory._add_external_link_in_conn(
                    conn,
                    tipo_identificador=chosen_type,
                    produto_id=produto_id,
                    anuncio_id=anuncio_val,
                    variacao=variacao_val,
                    valor=valor_val,
                    fator_quantidade=fator_quantidade,
                    fora_de_escopo=fora_de_escopo,
                    confirmado=True,
                    observacoes=observacoes,
                    allow_identical_reuse=True,
                )

                if reapply:
                    return self._reapply_open_pendencias_in_conn(conn)

                remaining = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM pendencias WHERE tipo = ? AND status = ?;",
                        (TipoPendencia.VINCULO_PRODUTO.value, StatusPendencia.ABERTA.value),
                    ).fetchone()[0]
                )
                return ReapplyResult(
                    resolvidas=0,
                    ainda_abertas=remaining,
                    itens_aplicados=0,
                    lotes_full_vinculados=0,
                )
        finally:
            conn.close()

    def reapply_open_pendencias(self) -> ReapplyResult:
        """Reapply all open `VINCULO_PRODUTO` pendencias from sanitized payloads without files."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._reapply_open_pendencias_in_conn(conn)
        finally:
            conn.close()

    def resolve_pending_dispatch(
        self,
        pendencia_id: int,
        *,
        dispatched: bool,
        ocorrido_em: datetime | str,
    ) -> OrderItemRecord | None:
        """Resolve a `CONFIRMACAO_DESPACHO` pendencia, applying dispatch once if confirmed."""
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Pendência {pendencia_id} não encontrada.")
                if row["status"] != StatusPendencia.ABERTA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} já está com status {row['status']}."
                    )
                if row["tipo"] != TipoPendencia.CONFIRMACAO_DESPACHO.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} é do tipo {row['tipo']}, esperado CONFIRMACAO_DESPACHO."
                    )

                item_record: OrderItemRecord | None = None
                if row["item_pedido_id"] is not None:
                    item_row = conn.execute(
                        "SELECT chave_item_externa FROM itens_pedido WHERE id = ?;",
                        (row["item_pedido_id"],),
                    ).fetchone()
                    if item_row is not None:
                        if dispatched:
                            item_record = self.inventory._confirm_manual_dispatch_in_conn(
                                conn,
                                chave_item_externa=item_row["chave_item_externa"],
                                ocorrido_em=occurred_iso,
                            )
                        else:
                            item_record = self.inventory._fetch_order_item(
                                conn, int(row["item_pedido_id"])
                            )
                elif row["payload_json"]:
                    payload = json.loads(row["payload_json"])
                    parsed_row = self._vendas_row_from_payload(payload)
                    link, is_oos = self._resolve_link_for_vendas_row(conn, parsed_row)
                    if link is None:
                        raise ValidationError(
                            "Item pendente ainda não possui vínculo de produto confirmado."
                        )
                    if parsed_row.canal is None:
                        raise ValidationError("Item pendente não possui canal logístico definido.")
                    target_state = (
                        EstadoEstoqueItem.DESPACHADO
                        if dispatched
                        else (parsed_row.estado_alvo or EstadoEstoqueItem.RESERVADO)
                    )
                    item_record = self.inventory._sync_order_item_in_conn(
                        conn,
                        self._to_order_item_input(
                            parsed_row,
                            link=link,
                            is_oos=is_oos,
                            estado_alvo=target_state,
                            data_evento_efetivo=occurred_iso if dispatched else parsed_row.data_evento_efetivo,
                            confirmacao_manual=dispatched,
                        ),
                        importacao_id=row["importacao_id"],
                    )

                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        item_pedido_id = COALESCE(item_pedido_id, ?),
                        produto_id = COALESCE(produto_id, ?),
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        StatusPendencia.RESOLVIDA.value,
                        item_record.id if item_record is not None else None,
                        item_record.produto_id if item_record is not None else None,
                        now,
                        now,
                        pendencia_id,
                    ),
                )
                return item_record
        finally:
            conn.close()

    def resolve_pending_return(
        self,
        pendencia_id: int,
        *,
        had_dispatch: bool,
        ocorrido_em: datetime | str,
        tipo_retorno: TipoRetorno | None = None,
        motivo: str | None = None,
    ) -> OrderItemRecord:
        """Resolve a `DEVOLUCAO_AMBIGUA` pendencia distinguishing pre-dispatch vs post-dispatch."""
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Pendência {pendencia_id} não encontrada.")
                if row["status"] != StatusPendencia.ABERTA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} já está com status {row['status']}."
                    )
                if row["tipo"] != TipoPendencia.DEVOLUCAO_AMBIGUA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} é do tipo {row['tipo']}, esperado DEVOLUCAO_AMBIGUA."
                    )

                item_record: OrderItemRecord
                if row["item_pedido_id"] is not None:
                    item_row = conn.execute(
                        "SELECT * FROM itens_pedido WHERE id = ?;",
                        (row["item_pedido_id"],),
                    ).fetchone()
                    if item_row is None:
                        raise NotFoundError("Item de pedido vinculado à pendência não encontrado.")
                    chave = item_row["chave_item_externa"]
                    if not had_dispatch:
                        item_record = self.inventory._cancel_order_item_in_conn(
                            conn, chave_item_externa=chave, ocorrido_em=occurred_iso
                        )
                    else:
                        if (
                            item_row["estado_estoque"] == EstadoEstoqueItem.RESERVADO.value
                            and not bool(item_row["baixa_despacho_aplicada"])
                            and not bool(item_row["historico_pre_corte"])
                        ):
                            payload = json.loads(row["payload_json"] or "{}")
                            self.inventory._confirm_manual_dispatch_in_conn(
                                conn,
                                chave_item_externa=chave,
                                ocorrido_em=payload.get("despachado_em") or occurred_iso,
                            )
                        if tipo_retorno is not None:
                            item_record = self.inventory._confirm_return_in_conn(
                                conn,
                                chave_item_externa=chave,
                                tipo_retorno=tipo_retorno,
                                ocorrido_em=occurred_iso,
                                motivo=motivo,
                            )
                        else:
                            item_record = self.inventory._sync_order_item_in_conn(
                                conn,
                                OrderItemInput(
                                    numero_venda=self._get_order_number(conn, int(item_row["pedido_id"])),
                                    chave_item_externa=chave,
                                    data_venda=self._get_order_date(conn, int(item_row["pedido_id"])),
                                    canal=CanalLogistico(item_row["canal"]),
                                    quantidade_pedida=int(item_row["quantidade_pedida"]),
                                    estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                                    produto_id=item_row["produto_id"],
                                    vinculo_id=item_row["vinculo_id"],
                                    fator_quantidade=int(item_row["fator_quantidade"]),
                                    fora_de_escopo=bool(item_row["fora_de_escopo"]),
                                    data_evento_efetivo=occurred_iso,
                                    confirmacao_manual=True,
                                ),
                            )
                else:
                    if not row["payload_json"]:
                        raise ValidationError("Pendência sem payload para reaplicação.")
                    parsed_row = self._vendas_row_from_payload(json.loads(row["payload_json"]))
                    link, is_oos = self._resolve_link_for_vendas_row(conn, parsed_row)
                    if link is None:
                        raise ValidationError(
                            "Item pendente ainda não possui vínculo de produto confirmado."
                        )
                    if parsed_row.canal is None:
                        raise ValidationError("Item pendente não possui canal logístico definido.")

                    if not had_dispatch:
                        item_record = self.inventory._sync_order_item_in_conn(
                            conn,
                            self._to_order_item_input(
                                parsed_row,
                                link=link,
                                is_oos=is_oos,
                                estado_alvo=EstadoEstoqueItem.CANCELADO,
                                data_evento_efetivo=occurred_iso,
                                confirmacao_manual=False,
                            ),
                            importacao_id=row["importacao_id"],
                        )
                    else:
                        # Ensure item exists with dispatch recorded once (respecting pre-cutoff)
                        item_record = self.inventory._sync_order_item_in_conn(
                            conn,
                            self._to_order_item_input(
                                parsed_row,
                                link=link,
                                is_oos=is_oos,
                                estado_alvo=EstadoEstoqueItem.DESPACHADO,
                                data_evento_efetivo=parsed_row.despachado_em or occurred_iso,
                                confirmacao_manual=True,
                            ),
                            importacao_id=row["importacao_id"],
                        )
                        if tipo_retorno is not None:
                            item_record = self.inventory._confirm_return_in_conn(
                                conn,
                                chave_item_externa=item_record.chave_item_externa,
                                tipo_retorno=tipo_retorno,
                                ocorrido_em=occurred_iso,
                                motivo=motivo,
                            )
                        else:
                            item_record = self.inventory._sync_order_item_in_conn(
                                conn,
                                self._to_order_item_input(
                                    parsed_row,
                                    link=link,
                                    is_oos=is_oos,
                                    estado_alvo=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                                    data_evento_efetivo=occurred_iso,
                                    confirmacao_manual=True,
                                ),
                                importacao_id=row["importacao_id"],
                            )

                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        item_pedido_id = COALESCE(item_pedido_id, ?),
                        produto_id = COALESCE(produto_id, ?),
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        StatusPendencia.RESOLVIDA.value,
                        item_record.id,
                        item_record.produto_id,
                        now,
                        now,
                        pendencia_id,
                    ),
                )
                return item_record
        finally:
            conn.close()

    def ignore_pendencia(self, pendencia_id: int, *, motivo: str | None = None) -> dict[str, object]:
        """Mark an open pendencia as `IGNORADA`."""
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Pendência {pendencia_id} não encontrada.")
                if row["status"] != StatusPendencia.ABERTA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} já está com status {row['status']}."
                    )
                desc = row["descricao"]
                if motivo and motivo.strip():
                    desc = f"{desc} | Ignorada: {normalize_whitespace(motivo)}"
                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        descricao = ?,
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (StatusPendencia.IGNORADA.value, desc, now, now, pendencia_id),
                )
                updated = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                return dict(updated)
        finally:
            conn.close()

    def resolve_negative_stock_pendencia(
        self,
        pendencia_id: int,
        *,
        observacoes: str | None = None,
    ) -> dict[str, object]:
        """Acknowledge an `ESTOQUE_NEGATIVO` pendencia as `RESOLVIDA`."""
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Pendência {pendencia_id} não encontrada.")
                if row["status"] != StatusPendencia.ABERTA.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} já está com status {row['status']}."
                    )
                if row["tipo"] != TipoPendencia.ESTOQUE_NEGATIVO.value:
                    raise ValidationError(
                        f"Pendência {pendencia_id} é do tipo {row['tipo']}, esperado ESTOQUE_NEGATIVO."
                    )
                desc = row["descricao"]
                if observacoes and observacoes.strip():
                    desc = f"{desc} | Conferido: {normalize_whitespace(observacoes)}"
                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        descricao = ?,
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (StatusPendencia.RESOLVIDA.value, desc, now, now, pendencia_id),
                )
                updated = conn.execute(
                    "SELECT * FROM pendencias WHERE id = ?;", (pendencia_id,)
                ).fetchone()
                return dict(updated)
        finally:
            conn.close()

    def list_pendencias_enriched(
        self, status: StatusPendencia | None = StatusPendencia.ABERTA
    ) -> list[dict[str, object]]:
        """List pendencias with product names and sanitized payload fields for UI rendering."""
        conn = self._connect()
        try:
            sql = """
                SELECT pen.*,
                       p.codigo_interno AS produto_codigo,
                       p.nome AS produto_nome,
                       ip.estado_estoque AS item_estado_estoque,
                       ip.quantidade_pedida AS item_quantidade_pedida,
                       ped.numero_venda AS item_numero_venda
                FROM pendencias pen
                LEFT JOIN produtos p ON p.id = pen.produto_id
                LEFT JOIN itens_pedido ip ON ip.id = pen.item_pedido_id
                LEFT JOIN pedidos ped ON ped.id = ip.pedido_id
            """
            if status is None:
                rows = conn.execute(sql + " ORDER BY pen.id DESC;").fetchall()
            else:
                rows = conn.execute(
                    sql + " WHERE pen.status = ? ORDER BY pen.id ASC;",
                    (status.value,),
                ).fetchall()

            oos_links_by_key: dict[tuple[str, str], int] = {}
            if status in (None, StatusPendencia.RESOLVIDA):
                for lr in conn.execute(
                    "SELECT id, tipo_identificador, valor_identificador FROM vinculos_externos WHERE fora_de_escopo = 1;"
                ).fetchall():
                    oos_links_by_key[(str(lr["tipo_identificador"]), str(lr["valor_identificador"]))] = int(lr["id"])

            items: list[dict[str, object]] = []
            for r in rows:
                d = dict(r)
                payload: dict[str, Any] = {}
                if d.get("payload_json"):
                    try:
                        payload = json.loads(str(d["payload_json"]))
                    except ValueError:
                        payload = {}
                d["payload"] = payload
                d["numero_venda"] = d.get("item_numero_venda") or payload.get("numero_venda")
                d["quantidade_pedida"] = d.get("item_quantidade_pedida") or payload.get("quantidade_pedida")
                d["data_venda"] = payload.get("data_venda")
                d["status_ml_bruto"] = payload.get("status_ml_bruto")
                d["descricao_status_bruto"] = payload.get("descricao_status_bruto")
                d["canal"] = payload.get("canal")
                oos_link_id: int | None = None
                if (
                    oos_links_by_key
                    and d.get("status") == StatusPendencia.RESOLVIDA.value
                    and d.get("tipo") == TipoPendencia.VINCULO_PRODUTO.value
                    and d.get("produto_id") is None
                ):
                    for candidate in self._candidate_link_keys_for_pendencia(r):
                        if candidate in oos_links_by_key:
                            oos_link_id = oos_links_by_key[candidate]
                            break
                d["oos_link_id"] = oos_link_id
                items.append(d)
            return items
        finally:
            conn.close()

    @staticmethod
    def _candidate_link_keys_for_pendencia(row: sqlite3.Row) -> list[tuple[str, str]]:
        keys: list[tuple[str, str]] = []
        try:
            if row["variation_id_bruto"]:
                val, _, _ = build_external_identifier_value(
                    TipoIdentificadorExterno.VARIATION_ID,
                    valor=row["variation_id_bruto"],
                )
                keys.append((TipoIdentificadorExterno.VARIATION_ID.value, val))
            if row["anuncio_id"]:
                var = row["variacao_bruta"] if row["variacao_bruta"] is not None else row["variacao_normalizada"]
                val, _, _ = build_external_identifier_value(
                    TipoIdentificadorExterno.ANUNCIO_VARIACAO,
                    anuncio_id=row["anuncio_id"],
                    variacao=var,
                )
                keys.append((TipoIdentificadorExterno.ANUNCIO_VARIACAO.value, val))
            if row["sku_bruto"]:
                val, _, _ = build_external_identifier_value(
                    TipoIdentificadorExterno.SKU_LOJA,
                    valor=row["sku_bruto"],
                )
                keys.append((TipoIdentificadorExterno.SKU_LOJA.value, val))
            if row["codigo_ml_bruto"]:
                val, _, _ = build_external_identifier_value(
                    TipoIdentificadorExterno.CODIGO_ML,
                    valor=row["codigo_ml_bruto"],
                )
                keys.append((TipoIdentificadorExterno.CODIGO_ML.value, val))
        except ValidationError:
            pass
        return keys

    def list_out_of_scope_links(self) -> list[dict[str, Any]]:
        """List all external links marked `fora_de_escopo = 1` with order/pending counts."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM vinculos_externos
                WHERE fora_de_escopo = 1
                ORDER BY updated_at DESC, id DESC;
                """
            ).fetchall()
            listing_counts: Counter[str] = Counter()
            for r in rows:
                aid = normalize_code(r["anuncio_id"])
                if aid:
                    listing_counts[aid] += 1

            resolved_rows = conn.execute(
                """
                SELECT id, tipo, anuncio_id, variacao_normalizada, variacao_bruta,
                       sku_bruto, codigo_ml_bruto, variation_id_bruto,
                       titulo_anuncio_bruto, item_pedido_id
                FROM pendencias
                WHERE status = ? AND tipo = ? AND produto_id IS NULL;
                """,
                (StatusPendencia.RESOLVIDA.value, TipoPendencia.VINCULO_PRODUTO.value),
            ).fetchall()
            pend_by_key: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
            for pr in resolved_rows:
                for ck in self._candidate_link_keys_for_pendencia(pr):
                    pend_by_key[ck].append(pr)

            result: list[dict[str, Any]] = []
            for r in rows:
                key = (str(r["tipo_identificador"]), str(r["valor_identificador"]))
                matched_pends = pend_by_key.get(key, [])
                item_meta = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt,
                           MAX(titulo_anuncio_bruto) AS titulo,
                           MAX(sku_bruto) AS sku,
                           MAX(codigo_ml_bruto) AS codigo_ml,
                           MAX(variacao_bruta) AS variacao
                    FROM itens_pedido
                    WHERE vinculo_id = ? AND fora_de_escopo = 1;
                    """,
                    (r["id"],),
                ).fetchone()
                vendas_count = int(item_meta["cnt"]) if item_meta is not None else 0
                titulo = (
                    (item_meta["titulo"] if item_meta and item_meta["titulo"] else None)
                    or next((pr["titulo_anuncio_bruto"] for pr in matched_pends if pr["titulo_anuncio_bruto"]), None)
                    or r["observacoes"]
                    or r["valor_identificador"]
                )
                aid = normalize_code(r["anuncio_id"]) or None
                result.append(
                    {
                        "id": int(r["id"]),
                        "tipo_identificador": r["tipo_identificador"],
                        "valor_identificador": r["valor_identificador"],
                        "anuncio_id": aid,
                        "variacao": r["variacao_original"] or (item_meta["variacao"] if item_meta else None) or r["variacao_normalizada"],
                        "sku": (item_meta["sku"] if item_meta else None) or next((pr["sku_bruto"] for pr in matched_pends if pr["sku_bruto"]), None),
                        "codigo_ml": (item_meta["codigo_ml"] if item_meta else None) or (r["valor_identificador"] if r["tipo_identificador"] == TipoIdentificadorExterno.CODIGO_ML.value else None),
                        "titulo": titulo,
                        "observacoes": r["observacoes"],
                        "vendas_count": vendas_count,
                        "pendencias_count": len(matched_pends),
                        "listing_oos_count": listing_counts[aid] if aid else 1,
                        "updated_at": r["updated_at"],
                    }
                )
            return result
        finally:
            conn.close()

    def _revert_out_of_scope_link_in_conn(
        self, conn: sqlite3.Connection, link_id: int, *, now: str
    ) -> dict[str, int]:
        link_row = conn.execute(
            "SELECT * FROM vinculos_externos WHERE id = ?;", (link_id,)
        ).fetchone()
        if link_row is None:
            raise NotFoundError(f"Vínculo {link_id} não encontrado.")
        if not bool(link_row["fora_de_escopo"]):
            raise ValidationError(f"O vínculo {link_id} não está marcado como fora de escopo.")

        link = self.inventory._row_to_external_link(link_row)
        target_key = (link.tipo_identificador.value, link.valor_identificador)

        oos_items_by_id: dict[int, sqlite3.Row] = {}
        for ir in conn.execute(
            "SELECT * FROM itens_pedido WHERE vinculo_id = ? AND fora_de_escopo = 1 ORDER BY id;",
            (link.id,),
        ).fetchall():
            if ir["produto_id"] is not None:
                raise ValidationError(
                    f"Item #{ir['id']} está vinculado a um produto; remova ou ajuste o produto antes de reverter."
                )
            oos_items_by_id[int(ir["id"])] = ir

        resolved_pends = conn.execute(
            """
            SELECT * FROM pendencias
            WHERE status = ? AND tipo = ? AND produto_id IS NULL
            ORDER BY id DESC;
            """,
            (StatusPendencia.RESOLVIDA.value, TipoPendencia.VINCULO_PRODUTO.value),
        ).fetchall()

        matching_pends: list[sqlite3.Row] = []
        for pr in resolved_pends:
            ref_item_id = int(pr["item_pedido_id"]) if pr["item_pedido_id"] is not None else None
            if (ref_item_id is not None and ref_item_id in oos_items_by_id) or (
                target_key in self._candidate_link_keys_for_pendencia(pr)
            ):
                matching_pends.append(pr)
                if ref_item_id is not None and ref_item_id not in oos_items_by_id:
                    extra_ir = conn.execute(
                        "SELECT * FROM itens_pedido WHERE id = ? AND fora_de_escopo = 1 AND produto_id IS NULL;",
                        (ref_item_id,),
                    ).fetchone()
                    if extra_ir is not None:
                        oos_items_by_id[ref_item_id] = extra_ir

        reopened_chaves: set[str] = {
            str(r["chave_referencia"])
            for r in conn.execute(
                "SELECT chave_referencia FROM pendencias WHERE status = ? AND tipo = ? AND chave_referencia IS NOT NULL;",
                (StatusPendencia.ABERTA.value, TipoPendencia.VINCULO_PRODUTO.value),
            ).fetchall()
        }
        reopened_count = 0
        for pr in matching_pends:
            chave = str(pr["chave_referencia"]) if pr["chave_referencia"] else None
            if chave is not None and chave in reopened_chaves:
                conn.execute(
                    "UPDATE pendencias SET item_pedido_id = NULL, updated_at = ? WHERE id = ?;",
                    (now, pr["id"]),
                )
                continue
            if chave is not None:
                reopened_chaves.add(chave)
            conn.execute(
                """
                UPDATE pendencias
                SET status = ?,
                    item_pedido_id = NULL,
                    produto_id = NULL,
                    resolvida_em = NULL,
                    updated_at = ?
                WHERE id = ?;
                """,
                (StatusPendencia.ABERTA.value, now, pr["id"]),
            )
            reopened_count += 1

        itens_removidos = 0
        for item_id, ir in oos_items_by_id.items():
            if int(ir["baixa_despacho_aplicada"] or 0) != 0:
                raise ValidationError(
                    f"Item #{item_id} possui baixa de estoque registrada e não pode ser revertido."
                )
            has_mov = conn.execute(
                """
                SELECT 1 FROM movimentacoes
                WHERE LOWER(referencia_tipo) = 'item_pedido' AND referencia_id = ?
                LIMIT 1;
                """,
                (item_id,),
            ).fetchone()
            if has_mov is not None:
                raise ValidationError(
                    f"Item #{item_id} possui movimentação de estoque e não pode ser revertido."
                )

            chave_ref = f"VENDAS_BR::{ir['chave_item_externa']}"
            ped = conn.execute("SELECT * FROM pedidos WHERE id = ?;", (ir["pedido_id"],)).fetchone()
            if chave_ref not in reopened_chaves and ped is not None:
                estado_ev = EstadoEstoqueItem(ir["estado_estoque"])
                dispatch_ev = bool(ir["despachado_em"]) or estado_ev in (
                    EstadoEstoqueItem.DESPACHADO,
                    EstadoEstoqueItem.ENTREGUE,
                    EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                    EstadoEstoqueItem.DEVOLVIDO_FINAL,
                )
                return_ev = estado_ev in (
                    EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                    EstadoEstoqueItem.DEVOLVIDO_FINAL,
                )
                reconstructed = ParsedVendasBrRow(
                    row_number=0,
                    numero_venda=str(ped["numero_venda"]),
                    chave_item_externa=str(ir["chave_item_externa"]),
                    data_venda=str(ped["data_venda"]),
                    canal=CanalLogistico(ir["canal"]),
                    quantidade_pedida=int(ir["quantidade_pedida"]),
                    estado_alvo=estado_ev,
                    dispatch_evidence=dispatch_ev,
                    return_evidence=return_ev,
                    pacote_id=ped["pacote_id"],
                    eh_pacote=bool(ped["eh_pacote"]),
                    pertence_a_kit=bool(ir["pertence_a_kit"]),
                    anuncio_id_bruto=ir["anuncio_id_bruto"],
                    titulo_anuncio_bruto=ir["titulo_anuncio_bruto"],
                    variacao_bruta=ir["variacao_bruta"],
                    sku_bruto=ir["sku_bruto"],
                    variation_id_bruto=ir["variation_id_bruto"],
                    status_ml_bruto=ir["status_ml_bruto"],
                    descricao_status_bruto=ir["descricao_status_bruto"],
                    data_evento_efetivo=ir["data_evento_efetivo"],
                    despachado_em=ir["despachado_em"],
                    observado_em=ir["created_at"],
                    receita_produtos_centavos=ir["receita_produtos_centavos"],
                    receita_fonte=ir["receita_fonte"],
                )
                self._upsert_open_vendas_pendencia(
                    conn,
                    row=reconstructed,
                    tipo=TipoPendencia.VINCULO_PRODUTO,
                    descricao="Vínculo reaberto após sair de Fora de escopo.",
                    importacao_id=ir["importacao_id"],
                    item_pedido_id=None,
                    produto_id=None,
                    now=now,
                )
                reopened_chaves.add(chave_ref)
                reopened_count += 1

            # Detach any non-matching pendencia reference before DELETE CASCADE fires
            conn.execute(
                "UPDATE pendencias SET item_pedido_id = NULL WHERE item_pedido_id = ?;",
                (item_id,),
            )
            conn.execute(
                """
                DELETE FROM finance_entry
                WHERE category = 'Vendas BR' AND origin LIKE ?;
                """,
                (f"ML:{item_id}:%",),
            )
            conn.execute("DELETE FROM itens_pedido WHERE id = ?;", (item_id,))
            remaining = conn.execute(
                "SELECT 1 FROM itens_pedido WHERE pedido_id = ? LIMIT 1;", (ir["pedido_id"],)
            ).fetchone()
            if remaining is None:
                conn.execute("DELETE FROM pedidos WHERE id = ?;", (ir["pedido_id"],))
            itens_removidos += 1

        if link.tipo_identificador == TipoIdentificadorExterno.CODIGO_ML:
            chave_full = f"ESTOQUE_FULL::{link.valor_identificador}"
            if chave_full not in reopened_chaves:
                latest_full = conn.execute(
                    """
                    SELECT pf.*, l.referencia_em, l.importacao_id
                    FROM posicoes_full pf
                    JOIN lotes_posicoes_full l ON l.id = pf.lote_id
                    WHERE pf.codigo_ml = ? AND pf.produto_id IS NULL
                    ORDER BY l.referencia_em DESC, l.id DESC, pf.id DESC
                    LIMIT 1;
                    """,
                    (link.valor_identificador,),
                ).fetchone()
                if latest_full is not None and (
                    int(latest_full["aptas_venda"])
                    + int(latest_full["nao_aptas_venda"])
                    + int(latest_full["temporariamente_nao_aptas"])
                    + int(latest_full["entrada_pendente"])
                    + int(latest_full["em_transferencia"])
                    + int(latest_full["devolvidas_comprador"])
                ) > 0:
                    entry = FullPositionEntry(
                        codigo_ml=str(latest_full["codigo_ml"]),
                        aptas_venda=int(latest_full["aptas_venda"]),
                        nao_aptas_venda=int(latest_full["nao_aptas_venda"]),
                        temporariamente_nao_aptas=int(latest_full["temporariamente_nao_aptas"]),
                        entrada_pendente=int(latest_full["entrada_pendente"]),
                        em_transferencia=int(latest_full["em_transferencia"]),
                        devolvidas_comprador=int(latest_full["devolvidas_comprador"]),
                        sku_bruto=latest_full["sku_bruto"],
                    )
                    self._upsert_open_full_pendencia(
                        conn,
                        entry=entry,
                        lote_id=int(latest_full["lote_id"]),
                        referencia_em=str(latest_full["referencia_em"]),
                        importacao_id=(
                            int(latest_full["importacao_id"])
                            if latest_full["importacao_id"] is not None
                            else None
                        ),
                        now=now,
                    )
                    reopened_count += 1

        conn.execute("DELETE FROM vinculos_externos WHERE id = ?;", (link.id,))
        return {
            "links_reverted": 1,
            "pendencias_reabertas": reopened_count,
            "itens_removidos": itens_removidos,
        }

    def revert_out_of_scope_link(self, link_id: int) -> dict[str, int]:
        """Undo an out-of-scope external link so its pendencias return to `ABERTA`."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._revert_out_of_scope_link_in_conn(conn, link_id, now=_now_iso())
        finally:
            conn.close()

    def revert_out_of_scope_listing(self, anuncio_id: str) -> dict[str, int]:
        """Undo all out-of-scope external links sharing `anuncio_id`."""
        clean_anuncio = normalize_code(anuncio_id)
        if not clean_anuncio:
            raise ValidationError("Informe o código do anúncio.")
        conn = self._connect()
        try:
            with transaction(conn):
                rows = conn.execute(
                    """
                    SELECT id FROM vinculos_externos
                    WHERE fora_de_escopo = 1 AND UPPER(anuncio_id) = ?
                    ORDER BY id;
                    """,
                    (clean_anuncio,),
                ).fetchall()
                if not rows:
                    raise NotFoundError(
                        f"Nenhum vínculo fora de escopo encontrado para {clean_anuncio}."
                    )
                now = _now_iso()
                totals = {"links_reverted": 0, "pendencias_reabertas": 0, "itens_removidos": 0}
                for r in rows:
                    res = self._revert_out_of_scope_link_in_conn(conn, int(r["id"]), now=now)
                    for k in totals:
                        totals[k] += res[k]
                return totals
        finally:
            conn.close()

    def suggest_full_shipment_receipts(self) -> list[dict[str, object]]:
        """Suggest open Full shipments where latest Full snapshot shows zero pending inbound."""
        conn = self._connect()
        try:
            return self._suggest_full_shipment_receipts_in_conn(conn)
        finally:
            conn.close()

    def _build_pendencia_group_key(self, item: dict[str, Any]) -> tuple[str, ...]:
        if item.get("origem_relatorio") == TipoImportacao.ESTOQUE_FULL.value or (
            item.get("codigo_ml_bruto")
            and not item.get("anuncio_id")
            and not item.get("sku_bruto")
        ):
            return ("CODIGO_ML", normalize_code(item.get("codigo_ml_bruto")))
        if item.get("anuncio_id"):
            var_norm = item.get("variacao_normalizada") or normalize_variation(
                item.get("variacao_bruta")
            )
            return ("ANUNCIO_VARIACAO", normalize_code(item.get("anuncio_id")), var_norm)
        if item.get("sku_bruto"):
            return ("SKU_LOJA", normalize_code(item.get("sku_bruto")))
        return ("ID", str(item["id"]))

    def list_pendencias_grouped(
        self,
        status: StatusPendencia | None = StatusPendencia.ABERTA,
        *,
        include_suggestions: bool = True,
        history_limit: int = 200,
    ) -> dict[str, Any]:
        """Return grouped open pendencias (actionable links, other operational, historical notices)."""
        items = self.list_pendencias_enriched(status=status)
        cfg = self.inventory.get_config()
        abertura_em = str(cfg.get("abertura_em") or "") or None

        if status != StatusPendencia.ABERTA:
            truncated = len(items) > history_limit
            return {
                "items": items[:history_limit],
                "total_items": len(items),
                "truncated": truncated,
                "link_groups": [],
                "actionable_other": [],
                "historical_notices": [],
                "summary": {
                    "total_rows": len(items),
                    "total_vinculo_rows": 0,
                    "unique_link_groups": 0,
                    "calca_groups": 0,
                    "calca_rows": 0,
                    "fora_calcas_groups": 0,
                    "fora_calcas_rows": 0,
                    "kit_groups": 0,
                    "kit_rows": 0,
                    "full_groups": 0,
                    "full_rows": 0,
                    "actionable_other_count": 0,
                    "historical_notices_count": 0,
                    "actionable_badge_count": 0,
                },
            }

        variant_to_product: dict[tuple[str, str], int] = {}
        if include_suggestions:
            units = self.inventory.list_stock_units(include_inactive=False, include_kits=False)
            for u in units:
                ck = _fold_text(u.cor)
                sk = normalize_code(u.tamanho)
                if not ck or not sk:
                    continue
                if (ck, sk) not in variant_to_product or u.grupo_id is not None:
                    variant_to_product[(ck, sk)] = u.id

        grouped_buckets: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        actionable_other: list[dict[str, Any]] = []
        historical_notices: list[dict[str, Any]] = []

        for item in items:
            cat = classify_pendencia_category(item, abertura_em=abertura_em)
            item["category"] = cat
            if item.get("tipo") == TipoPendencia.VINCULO_PRODUTO.value:
                grouped_buckets[self._build_pendencia_group_key(item)].append(item)
            elif cat == "historico":
                historical_notices.append(item)
            else:
                actionable_other.append(item)

        listing_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"groups": 0, "rows": 0})
        raw_groups: list[dict[str, Any]] = []
        for gkey, rows in grouped_buckets.items():
            rep = rows[0]
            anuncio_id = normalize_code(rep.get("anuncio_id")) or None
            if anuncio_id:
                listing_stats[anuncio_id]["groups"] += 1
                listing_stats[anuncio_id]["rows"] += len(rows)

            cats = Counter(str(r["category"]) for r in rows)
            cat = cats.most_common(1)[0][0]
            skus = sorted(
                {
                    normalize_code(r.get("sku_bruto"))
                    for r in rows
                    if normalize_code(r.get("sku_bruto"))
                }
            )
            canais = sorted(
                {
                    str(r.get("canal"))
                    for r in rows
                    if r.get("canal")
                }
            )
            total_units = sum(int(r.get("quantidade_pedida") or 0) for r in rows)
            dates = [str(r.get("data_venda") or r.get("created_at") or "") for r in rows]
            latest_date = max((d for d in dates if d), default="")

            suggested_product_id: int | None = None
            if include_suggestions and cat == "calca":
                variants = set()
                valid_all = True
                for r in rows:
                    v = extract_single_calca_variant(
                        r.get("titulo_anuncio_bruto"), r.get("variacao_bruta")
                    )
                    if v is None:
                        valid_all = False
                        break
                    variants.add((_fold_text(v[0]), v[1]))
                if valid_all and len(variants) == 1:
                    suggested_product_id = variant_to_product.get(next(iter(variants)))

            raw_groups.append(
                {
                    "key": gkey,
                    "representative_id": int(rep["id"]),
                    "count": len(rows),
                    "total_units": total_units,
                    "category": cat,
                    "origem_relatorio": rep.get("origem_relatorio"),
                    "anuncio_id": anuncio_id,
                    "variacao_bruta": rep.get("variacao_bruta"),
                    "variacao_normalizada": rep.get("variacao_normalizada"),
                    "sku_bruto": skus[0] if len(skus) == 1 else (", ".join(skus) if skus else None),
                    "skus": skus,
                    "codigo_ml_bruto": rep.get("codigo_ml_bruto"),
                    "titulo_anuncio_bruto": rep.get("titulo_anuncio_bruto"),
                    "descricao": rep.get("descricao"),
                    "numero_venda": rep.get("numero_venda") if len(rows) == 1 else None,
                    "canais": canais,
                    "latest_date": latest_date,
                    "created_at": rep.get("created_at"),
                    "suggested_product_id": suggested_product_id,
                }
            )

        category_priority = {
            "calca": 0,
            "full": 1,
            "kit_conjunto": 2,
            "fora_calcas": 3,
        }
        for grp in raw_groups:
            aid = grp["anuncio_id"]
            if aid:
                grp["listing_group_count"] = listing_stats[aid]["groups"]
                grp["listing_total_rows"] = listing_stats[aid]["rows"]
            else:
                grp["listing_group_count"] = 1
                grp["listing_total_rows"] = grp["count"]

        raw_groups.sort(
            key=lambda g: (
                -int(g["count"]),
                category_priority.get(str(g["category"]), 9),
                _fold_text(str(g.get("titulo_anuncio_bruto") or g.get("codigo_ml_bruto") or "")),
                int(g["representative_id"]),
            )
        )

        calca_groups = sum(1 for g in raw_groups if g["category"] == "calca")
        calca_rows = sum(int(g["count"]) for g in raw_groups if g["category"] == "calca")
        fora_calcas_groups = sum(1 for g in raw_groups if g["category"] == "fora_calcas")
        fora_calcas_rows = sum(int(g["count"]) for g in raw_groups if g["category"] == "fora_calcas")
        kit_groups = sum(1 for g in raw_groups if g["category"] == "kit_conjunto")
        kit_rows = sum(int(g["count"]) for g in raw_groups if g["category"] == "kit_conjunto")
        full_groups = sum(1 for g in raw_groups if g["category"] == "full")
        full_rows = sum(int(g["count"]) for g in raw_groups if g["category"] == "full")
        total_vinculo_rows = sum(int(g["count"]) for g in raw_groups)

        summary = {
            "total_rows": len(items),
            "total_vinculo_rows": total_vinculo_rows,
            "unique_link_groups": len(raw_groups),
            "calca_groups": calca_groups,
            "calca_rows": calca_rows,
            "fora_calcas_groups": fora_calcas_groups,
            "fora_calcas_rows": fora_calcas_rows,
            "kit_groups": kit_groups,
            "kit_rows": kit_rows,
            "full_groups": full_groups,
            "full_rows": full_rows,
            "actionable_other_count": len(actionable_other),
            "historical_notices_count": len(historical_notices),
            "actionable_badge_count": len(raw_groups) + len(actionable_other),
        }
        return {
            "items": items,
            "total_items": len(items),
            "truncated": False,
            "link_groups": raw_groups,
            "actionable_other": actionable_other,
            "historical_notices": historical_notices,
            "summary": summary,
        }

    def get_open_pendencias_summary(self) -> dict[str, int]:
        """Return lightweight counts of grouped actionable vs historical open pendencias."""
        return dict(
            self.list_pendencias_grouped(StatusPendencia.ABERTA, include_suggestions=False)[
                "summary"
            ]
        )

    def auto_resolve_pending_calca_links(self) -> dict[str, int]:
        """Auto-link unambiguous single Calça/Legging `(anuncio_id, variacao)` pendencias and replay."""
        conn = self._connect()
        try:
            with transaction(conn):
                rows = conn.execute(
                    """
                    SELECT * FROM pendencias
                    WHERE status = ? AND tipo = ? AND origem_relatorio = ?
                    ORDER BY id;
                    """,
                    (
                        StatusPendencia.ABERTA.value,
                        TipoPendencia.VINCULO_PRODUTO.value,
                        TipoImportacao.VENDAS_BR.value,
                    ),
                ).fetchall()

                grouped: dict[tuple[str, str], list[tuple[sqlite3.Row, dict[str, Any]]]] = defaultdict(list)
                for row in rows:
                    anuncio = normalize_code(row["anuncio_id"])
                    if not anuncio:
                        continue
                    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
                    if payload.get("pertence_a_kit"):
                        continue
                    var_norm = row["variacao_normalizada"] or normalize_variation(row["variacao_bruta"])
                    grouped[(anuncio, var_norm)].append((row, payload))

                active_prods = conn.execute(
                    """
                    SELECT p.id, p.codigo_interno, p.nome, p.cor, p.tamanho, p.observacoes, p.grupo_id,
                           g.produto_principal_id,
                           (SELECT COUNT(*) FROM itens_pedido ip WHERE ip.produto_id = p.id) AS order_hits
                    FROM produtos p
                    LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                    WHERE p.eh_kit = 0 AND p.controla_estoque = 1 AND p.fora_de_escopo = 0 AND p.ativo = 1
                    ORDER BY p.id;
                    """
                ).fetchall()

                sku_link_rows = conn.execute(
                    """
                    SELECT valor_identificador, produto_id FROM vinculos_externos
                    WHERE tipo_identificador = ? AND confirmado = 1 AND fora_de_escopo = 0 AND produto_id IS NOT NULL;
                    """,
                    (TipoIdentificadorExterno.SKU_LOJA.value,),
                ).fetchall()
                sku_to_pids: dict[str, set[int]] = defaultdict(set)
                for lr in sku_link_rows:
                    sku_to_pids[normalize_code(lr["valor_identificador"])].add(int(lr["produto_id"]))

                prods_by_variant: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
                prod_by_id: dict[int, sqlite3.Row] = {}
                for pr in active_prods:
                    pid = int(pr["id"])
                    prod_by_id[pid] = pr
                    ck = _fold_text(pr["cor"])
                    sk = normalize_code(pr["tamanho"])
                    if ck and sk:
                        prods_by_variant[(ck, sk)].append(pr)
                    obs = str(pr["observacoes"] or "")
                    m_sku = re.search(r"SKU\s+(\S+)", obs)
                    if m_sku:
                        sku_to_pids[normalize_code(m_sku.group(1))].add(pid)

                created_products = 0
                created_product_ids: set[int] = set()
                created_links = 0

                for (anuncio, _var_norm), items in grouped.items():
                    extracted_variants: set[tuple[str, str]] = set()
                    sample_color = ""
                    sample_size = ""
                    valid_group = True
                    skus_in_group: set[str] = set()
                    var_original: str | None = None

                    for row, payload in items:
                        if var_original is None and row["variacao_bruta"] is not None:
                            var_original = str(row["variacao_bruta"])
                        sku_val = normalize_code(payload.get("sku_bruto") or row["sku_bruto"])
                        if sku_val:
                            skus_in_group.add(sku_val)
                        variant = extract_single_calca_variant(
                            payload.get("titulo_anuncio_bruto") or row["titulo_anuncio_bruto"],
                            payload.get("variacao_bruta") or row["variacao_bruta"],
                        )
                        if variant is None:
                            valid_group = False
                            break
                        sample_color, sample_size = variant
                        extracted_variants.add((_fold_text(sample_color), sample_size))

                    if not valid_group or len(extracted_variants) != 1:
                        continue

                    variant_key = next(iter(extracted_variants))
                    candidates = prods_by_variant.get(variant_key, [])

                    # 1. Exact SKU hint matching the same physical variant
                    sku_matched_units: set[int] = set()
                    for sku_val in skus_in_group:
                        for pid in sku_to_pids.get(sku_val, ()):
                            pr = prod_by_id.get(pid)
                            if pr is None:
                                continue
                            if (_fold_text(pr["cor"]), normalize_code(pr["tamanho"])) == variant_key:
                                anchor = int(pr["produto_principal_id"]) if pr["produto_principal_id"] else pid
                                sku_matched_units.add(anchor)

                    target_pid: int | None = None
                    if len(sku_matched_units) == 1:
                        target_pid = next(iter(sku_matched_units))
                    elif candidates:
                        grouped_anchors = [
                            int(pr["produto_principal_id"])
                            for pr in candidates
                            if pr["produto_principal_id"] is not None
                        ]
                        if grouped_anchors:
                            target_pid = Counter(grouped_anchors).most_common(1)[0][0]
                        else:
                            best = max(candidates, key=lambda pr: (int(pr["order_hits"]), -int(pr["id"])))
                            target_pid = int(best["id"])
                    else:
                        var_code = normalize_code(
                            "REL-VAR-"
                            + hashlib.sha256(f"{variant_key[0]}|{variant_key[1]}".encode()).hexdigest()[:20]
                        )
                        existing_var_prod = conn.execute(
                            "SELECT id FROM produtos WHERE codigo_interno = ?;", (var_code,)
                        ).fetchone()
                        if existing_var_prod is not None:
                            target_pid = int(existing_var_prod["id"])
                        else:
                            color_label = format_color_label(sample_color)
                            new_prod = self.inventory._register_product_in_conn(
                                conn,
                                codigo_interno=var_code,
                                nome=f"Calça Legging {color_label} {sample_size}",
                                modelo="Legging",
                                cor=normalize_code(sample_color),
                                tamanho=sample_size,
                                observacoes=REPORT_CATALOG_SOURCE,
                            )
                            target_pid = new_prod.id
                            created_products += 1
                            created_product_ids.add(target_pid)
                            new_row = conn.execute(
                                """
                                SELECT p.id, p.codigo_interno, p.nome, p.cor, p.tamanho, p.observacoes, p.grupo_id,
                                       NULL AS produto_principal_id, 0 AS order_hits
                                FROM produtos p WHERE p.id = ?;
                                """,
                                (target_pid,),
                            ).fetchone()
                            if new_row is not None:
                                prod_by_id[target_pid] = new_row
                                prods_by_variant[variant_key].append(new_row)

                    try:
                        self.inventory._add_external_link_in_conn(
                            conn,
                            tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO,
                            produto_id=target_pid,
                            anuncio_id=anuncio,
                            variacao=var_original if var_original is not None else "",
                            fator_quantidade=1,
                            fora_de_escopo=False,
                            confirmado=True,
                            observacoes=REPORT_CATALOG_SOURCE,
                            allow_identical_reuse=True,
                        )
                        created_links += 1
                    except DuplicateError:
                        continue

                if created_product_ids:
                    self.inventory._auto_group_report_products_in_conn(
                        conn, target_produto_ids=created_product_ids
                    )
                reapply_res = self._reapply_open_pendencias_in_conn(conn)
                return {
                    "vinculos_criados": created_links,
                    "produtos_criados": created_products,
                    "pendencias_resolvidas": reapply_res.resolvidas,
                    "pedidos_aplicados": reapply_res.itens_aplicados,
                    "lotes_full_vinculados": reapply_res.lotes_full_vinculados,
                    "ainda_abertas": reapply_res.ainda_abertas,
                }
        finally:
            conn.close()

    def _register_oos_for_pending_row(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, observacoes: str
    ) -> None:
        if row["origem_relatorio"] == TipoImportacao.ESTOQUE_FULL.value or (
            row["codigo_ml_bruto"] and not row["anuncio_id"] and not row["sku_bruto"]
        ):
            chosen_type = TipoIdentificadorExterno.CODIGO_ML
            anuncio_val = None
            variacao_val = None
            valor_val = row["codigo_ml_bruto"]
        elif row["anuncio_id"]:
            chosen_type = TipoIdentificadorExterno.ANUNCIO_VARIACAO
            anuncio_val = row["anuncio_id"]
            variacao_val = (
                row["variacao_bruta"]
                if row["variacao_bruta"] is not None
                else row["variacao_normalizada"]
            )
            valor_val = None
        elif row["sku_bruto"]:
            chosen_type = TipoIdentificadorExterno.SKU_LOJA
            anuncio_val = None
            variacao_val = None
            valor_val = row["sku_bruto"]
        elif row["codigo_ml_bruto"]:
            chosen_type = TipoIdentificadorExterno.CODIGO_ML
            anuncio_val = None
            variacao_val = None
            valor_val = row["codigo_ml_bruto"]
        elif row["variation_id_bruto"]:
            chosen_type = TipoIdentificadorExterno.VARIATION_ID
            anuncio_val = None
            variacao_val = None
            valor_val = row["variation_id_bruto"]
        else:
            return

        try:
            self.inventory._add_external_link_in_conn(
                conn,
                tipo_identificador=chosen_type,
                produto_id=None,
                anuncio_id=anuncio_val,
                variacao=variacao_val,
                valor=valor_val,
                fator_quantidade=1,
                fora_de_escopo=True,
                confirmado=True,
                observacoes=observacoes,
                allow_identical_reuse=True,
            )
        except DuplicateError:
            pass

    def mark_listing_out_of_scope(self, anuncio_id: str) -> ReapplyResult:
        """Mark all open variations of an external listing ID as out-of-scope and replay."""
        clean_anuncio = normalize_code(anuncio_id)
        if not clean_anuncio:
            raise ValidationError("Informe o código do anúncio.")
        conn = self._connect()
        try:
            with transaction(conn):
                rows = conn.execute(
                    """
                    SELECT * FROM pendencias
                    WHERE status = ? AND tipo = ? AND UPPER(anuncio_id) = ?
                    ORDER BY id;
                    """,
                    (
                        StatusPendencia.ABERTA.value,
                        TipoPendencia.VINCULO_PRODUTO.value,
                        clean_anuncio,
                    ),
                ).fetchall()
                if not rows:
                    raise NotFoundError(f"Nenhuma pendência em aberto encontrada para {clean_anuncio}.")
                for row in rows:
                    self._register_oos_for_pending_row(
                        conn, row, observacoes=f"Fora de escopo em lote ({clean_anuncio})"
                    )
                return self._reapply_open_pendencias_in_conn(conn)
        finally:
            conn.close()

    def mark_category_out_of_scope(self, category: str) -> ReapplyResult:
        """Mark all open `VINCULO_PRODUTO` items in `fora_calcas` or `kit_conjunto` as out-of-scope."""
        if category not in {"fora_calcas", "kit_conjunto"}:
            raise ValidationError("Categoria inválida para marcação em lote.")
        conn = self._connect()
        try:
            with transaction(conn):
                rows = conn.execute(
                    """
                    SELECT * FROM pendencias
                    WHERE status = ? AND tipo = ?
                    ORDER BY id;
                    """,
                    (StatusPendencia.ABERTA.value, TipoPendencia.VINCULO_PRODUTO.value),
                ).fetchall()
                matched = 0
                for row in rows:
                    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
                    cat = classify_pendencia_category(
                        {**dict(row), "payload": payload},
                        abertura_em=None,
                    )
                    if cat != category:
                        continue
                    matched += 1
                    self._register_oos_for_pending_row(
                        conn, row, observacoes=f"Fora de escopo em lote ({category})"
                    )
                if matched == 0:
                    return ReapplyResult(
                        resolvidas=0,
                        ainda_abertas=int(
                            conn.execute(
                                "SELECT COUNT(*) FROM pendencias WHERE tipo = ? AND status = ?;",
                                (TipoPendencia.VINCULO_PRODUTO.value, StatusPendencia.ABERTA.value),
                            ).fetchone()[0]
                        ),
                        itens_aplicados=0,
                        lotes_full_vinculados=0,
                    )
                return self._reapply_open_pendencias_in_conn(conn)
        finally:
            conn.close()

    def ignore_historical_notices(self) -> int:
        """Archive pre-opening historical exchange/info `OUTRO` pendencias as IGNORADA."""
        conn = self._connect()
        try:
            with transaction(conn):
                cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
                abertura_em = str(cfg["abertura_em"]) if cfg is not None and cfg["abertura_em"] else None
                if not abertura_em:
                    return 0
                rows = conn.execute(
                    """
                    SELECT * FROM pendencias
                    WHERE status = ? AND tipo = ?
                    ORDER BY id;
                    """,
                    (StatusPendencia.ABERTA.value, TipoPendencia.OUTRO.value),
                ).fetchall()
                now = _now_iso()
                archived = 0
                for row in rows:
                    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
                    cat = classify_pendencia_category(
                        {**dict(row), "payload": payload, "data_venda": payload.get("data_venda")},
                        abertura_em=abertura_em,
                    )
                    if cat != "historico":
                        continue
                    desc = str(row["descricao"] or "")
                    if "Ignorada:" not in desc:
                        desc = f"{desc} | Ignorada: Aviso histórico anterior à data de abertura arquivado em lote."
                    conn.execute(
                        """
                        UPDATE pendencias
                        SET status = ?,
                            descricao = ?,
                            resolvida_em = ?,
                            updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            StatusPendencia.IGNORADA.value,
                            desc,
                            now,
                            now,
                            row["id"],
                        ),
                    )
                    archived += 1
                return archived
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Internal Classification, Preview & Confirm Implementations
    # ------------------------------------------------------------------

    def _match_sales_items(
        self, conn: sqlite3.Connection, report: ParsedVendasBrReport
    ) -> tuple[ParsedVendasBrRow, ...]:
        """Reconcile a uniquely matched order line when a source formats its variation differently."""
        counts = Counter((row.numero_venda, row.anuncio_id_bruto) for row in report.items)
        matched = []
        for row in report.items:
            key = (row.numero_venda, row.anuncio_id_bruto)
            if row.receita_fonte and row.anuncio_id_bruto and counts[key] == 1:
                items = conn.execute(
                    """
                    SELECT ip.chave_item_externa, ip.sku_bruto, ip.quantidade_pedida, ip.variation_id_bruto
                    FROM itens_pedido ip
                    JOIN pedidos p ON p.id = ip.pedido_id
                    WHERE p.numero_venda = ? AND ip.anuncio_id_bruto = ? LIMIT 2;
                    """,
                    key,
                ).fetchall()
                if len(items) == 1:
                    item = items[0]
                    same_sku = not row.sku_bruto or not item["sku_bruto"] or row.sku_bruto == item["sku_bruto"]
                    same_variation = (
                        not row.variation_id_bruto or not item["variation_id_bruto"]
                        or row.variation_id_bruto == item["variation_id_bruto"]
                    )
                    if same_sku and same_variation and item["quantidade_pedida"] == row.quantidade_pedida:
                        row = replace(row, chave_item_externa=item["chave_item_externa"])
            matched.append(row)
        return tuple(matched)

    @staticmethod
    def _existing_revenue_item(
        conn: sqlite3.Connection, row: ParsedVendasBrRow
    ) -> int | None:
        if row.requer_revisao_troca or row.receita_produtos_centavos is None or row.receita_fonte is None:
            return None
        item = conn.execute(
            """
            SELECT id FROM itens_pedido
            WHERE chave_item_externa = ? AND quantidade_pedida = ?
              AND (receita_produtos_centavos IS NULL OR (? IN ('VENDAS_BR', 'VENDAS_BR_PACOTE') AND receita_fonte = 'API_ML'));
            """,
            (row.chave_item_externa, row.quantidade_pedida, row.receita_fonte),
        ).fetchone()
        return int(item["id"]) if item is not None else None

    def _preview_vendas_br(
        self, conn: sqlite3.Connection, report: ParsedVendasBrReport
    ) -> ImportPreviewResult:
        rows = self._match_sales_items(conn, report)
        ja_identico = self._has_confirmed_hash(conn, TipoImportacao.VENDAS_BR, report.arquivo_hash)
        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_em = cfg["abertura_em"] if cfg is not None else None

        counts = {
            "novos": 0,
            "atualizados": 0,
            "ja_importados": 0,
            "fora_escopo": 0,
            "pendentes": 0,
        }
        detalhes_pendentes: list[dict[str, object]] = []

        backfill = 0
        closed_months = finance._closed_months(conn) if ja_identico else set()
        for row in rows:
            if ja_identico:
                if row.data_venda[:7] not in closed_months and self._existing_revenue_item(conn, row) is not None:
                    counts["atualizados"] += 1
                    backfill += 1
                else:
                    counts["ja_importados"] += 1
                continue
            cls = self._classify_vendas_row(conn, row, abertura_em)
            counts[cls.bucket] += 1
            if cls.bucket == "pendentes":
                detalhes_pendentes.append(
                    {
                        "chave_item_externa": row.chave_item_externa,
                        "tipo": cls.pendencia_tipo.value if cls.pendencia_tipo else TipoPendencia.OUTRO.value,
                        "motivo": cls.pendencia_reason or "",
                        "anuncio_id": row.anuncio_id_bruto,
                        "variacao": row.variacao_bruta,
                        "sku": row.sku_bruto,
                    }
                )

        if ja_identico and not backfill:
            # Use the same synchronization as confirmation to recognize package-only
            # reports, overlapping files and already closed periods.
            conn.execute("SAVEPOINT vendas_br_finance_preview")
            try:
                result = self._sync_confirmed_vendas_finance(conn, replace(report, items=rows))
                backfill = result["rows_changed"]
            finally:
                conn.execute("ROLLBACK TO vendas_br_finance_preview")
                conn.execute("RELEASE vendas_br_finance_preview")

        return ImportPreviewResult(
            tipo=TipoImportacao.VENDAS_BR,
            nome_arquivo=report.nome_arquivo,
            arquivo_hash=report.arquivo_hash,
            ja_importado_identico=ja_identico and not backfill,
            data_referencia=report.data_referencia,
            periodo_inicio=report.periodo_inicio,
            periodo_fim=report.periodo_fim,
            abrangencia=None,
            total_itens=len(report.items),
            novos=counts["novos"],
            atualizados=counts["atualizados"],
            ja_importados=counts["ja_importados"],
            fora_escopo=counts["fora_escopo"],
            pendentes=counts["pendentes"],
            pacotes_pai_ignorados=report.pacotes_pai_ignorados,
            detalhes_pendentes=tuple(detalhes_pendentes),
            avisos=report.avisos,
        )

    @staticmethod
    def _confirmed_vendas_import(conn: sqlite3.Connection, report: ParsedVendasBrReport) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id FROM importacoes WHERE tipo = 'VENDAS_BR' AND arquivo_hash = ? AND status = 'CONFIRMADA';",
            (report.arquivo_hash,),
        ).fetchone()

    def _sync_confirmed_vendas_finance(
        self, conn: sqlite3.Connection, report: ParsedVendasBrReport
    ) -> dict[str, int]:
        existing_import = self._confirmed_vendas_import(conn, report)
        if existing_import is None:
            return {"rows_changed": 0}
        return finance.sync_vendas_br_finance(conn, report, importacao_id=int(existing_import["id"]))

    def recover_confirmed_vendas_finance(self, report: ParsedVendasBrReport) -> None:
        """Restore finance from the local inbox after checking the confirmed file hash."""
        with closing(self._connect()) as conn, transaction(conn):
            rows = self._match_sales_items(conn, report)
            self._sync_confirmed_vendas_finance(conn, replace(report, items=rows))

    def _confirm_vendas_br(
        self, conn: sqlite3.Connection, report: ParsedVendasBrReport
    ) -> ImportExecutionResult:
        rows = self._match_sales_items(conn, report)
        matched_report = replace(report, items=rows)
        existing_import = self._confirmed_vendas_import(conn, report)
        if existing_import is not None:
            updated = 0
            closed_months = finance._closed_months(conn)
            for row in rows:
                if row.data_venda[:7] in closed_months:
                    continue
                item_id = self._existing_revenue_item(conn, row)
                if item_id is not None:
                    updated += self.inventory._record_sale_revenue(
                        conn, item_id, row.receita_produtos_centavos, row.receita_fonte
                    )
            fin_res = finance.sync_vendas_br_finance(
                conn, matched_report, importacao_id=int(existing_import["id"])
            )
            total_updated = updated + int(fin_res["rows_changed"])
            if not total_updated:
                raise IdenticalReportError(
                    f"Arquivo Vendas BR idêntico já importado (hash={report.arquivo_hash[:12]})."
                )
            return ImportExecutionResult(
                importacao_id=int(existing_import["id"]),
                tipo=TipoImportacao.VENDAS_BR,
                nome_arquivo=report.nome_arquivo,
                arquivo_hash=report.arquivo_hash,
                data_referencia=report.data_referencia,
                periodo_inicio=report.periodo_inicio,
                periodo_fim=report.periodo_fim,
                abrangencia=None,
                lote_full_id=None,
                novos_aplicados=0,
                atualizados_aplicados=updated,
                ja_importados_ignorados=len(rows) - updated,
                fora_escopo_registrados=0,
                pendencias_abertas=0,
                pacotes_pai_ignorados=report.pacotes_pai_ignorados,
                avisos=report.avisos,
            )

        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_em = cfg["abertura_em"] if cfg is not None else None
        if not abertura_em:
            raise ValidationError(
                "Opening cutoff (abertura_em) must be configured before importing Vendas BR."
            )

        now = _now_iso()
        imp_cur = conn.execute(
            """
            INSERT INTO importacoes (
                tipo, nome_arquivo, arquivo_hash, status, abrangencia,
                data_referencia, periodo_inicio, periodo_fim, resumo_json,
                created_at, confirmed_at
            ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?);
            """,
            (
                TipoImportacao.VENDAS_BR.value,
                report.nome_arquivo,
                report.arquivo_hash,
                StatusImportacao.CONFIRMADA.value,
                report.data_referencia,
                report.periodo_inicio,
                report.periodo_fim,
                now,
                now,
            ),
        )
        importacao_id = int(imp_cur.lastrowid)

        counts = {
            "novos": 0,
            "atualizados": 0,
            "ja_importados": 0,
            "fora_escopo": 0,
            "pendentes": 0,
        }

        for row in rows:
            cls = self._classify_vendas_row(conn, row, abertura_em)
            counts[cls.bucket] += 1

            if cls.bucket in ("ja_importados", "pendentes"):
                item_id = self._existing_revenue_item(conn, row)
                if item_id is not None:
                    self.inventory._record_sale_revenue(
                        conn, item_id, row.receita_produtos_centavos, row.receita_fonte
                    )
                    if cls.bucket == "ja_importados":
                        counts["ja_importados"] -= 1
                        counts["atualizados"] += 1
            if cls.bucket == "ja_importados":
                continue

            if cls.bucket == "pendentes":
                assert cls.pendencia_tipo is not None
                self._upsert_open_vendas_pendencia(
                    conn,
                    row=row,
                    tipo=cls.pendencia_tipo,
                    descricao=cls.pendencia_reason or "Pendência de importação Vendas BR",
                    importacao_id=importacao_id,
                    item_pedido_id=cls.existing_item_id,
                    produto_id=cls.link.produto_id if cls.link is not None else None,
                    now=now,
                )
                continue

            assert cls.link is not None
            if cls.is_oos and not self._can_record_excluded_vendas_row(row):
                continue
            assert row.canal is not None
            assert row.estado_alvo is not None
            item = self.inventory._sync_order_item_in_conn(
                conn,
                self._to_order_item_input(
                    row,
                    link=cls.link,
                    is_oos=cls.is_oos,
                    estado_alvo=row.estado_alvo,
                    data_evento_efetivo=row.data_evento_efetivo,
                    confirmacao_manual=False,
                ),
                importacao_id=importacao_id,
            )
            if item.estado_estoque in (EstadoEstoqueItem.DESPACHADO, EstadoEstoqueItem.ENTREGUE):
                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = 'RESOLVIDA', item_pedido_id = ?, produto_id = ?,
                        resolvida_em = ?, updated_at = ?
                    WHERE chave_referencia = ? AND tipo = 'CONFIRMACAO_DESPACHO' AND status = 'ABERTA';
                    """,
                    (item.id, item.produto_id, now, now, f"VENDAS_BR::{row.chave_item_externa}"),
                )

        resumo = {
            "total_itens": len(report.items),
            "novos_aplicados": counts["novos"],
            "atualizados_aplicados": counts["atualizados"],
            "ja_importados_ignorados": counts["ja_importados"],
            "fora_escopo_registrados": counts["fora_escopo"],
            "pendencias_abertas": counts["pendentes"],
            "pacotes_pai_ignorados": report.pacotes_pai_ignorados,
            "avisos": report.avisos,
        }
        conn.execute(
            "UPDATE importacoes SET resumo_json = ? WHERE id = ?;",
            (json.dumps(resumo, ensure_ascii=False), importacao_id),
        )
        self.inventory._record_daily_snapshots_in_conn(
            conn,
            snapshot_date=ensure_aware_sao_paulo(now).date(),
            produto_ids=None,
            fonte="IMPORTACAO_VENDAS_BR",
        )
        finance.sync_vendas_br_finance(conn, matched_report, importacao_id=importacao_id)

        return ImportExecutionResult(
            importacao_id=importacao_id,
            tipo=TipoImportacao.VENDAS_BR,
            nome_arquivo=report.nome_arquivo,
            arquivo_hash=report.arquivo_hash,
            data_referencia=report.data_referencia,
            periodo_inicio=report.periodo_inicio,
            periodo_fim=report.periodo_fim,
            abrangencia=None,
            lote_full_id=None,
            novos_aplicados=counts["novos"],
            atualizados_aplicados=counts["atualizados"],
            ja_importados_ignorados=counts["ja_importados"],
            fora_escopo_registrados=counts["fora_escopo"],
            pendencias_abertas=counts["pendentes"],
            pacotes_pai_ignorados=report.pacotes_pai_ignorados,
            avisos=report.avisos,
        )

    def _preview_estoque_full(
        self,
        conn: sqlite3.Connection,
        report: ParsedEstoqueFullReport,
        *,
        abrangencia: AbrangenciaLoteFull,
    ) -> ImportPreviewResult:
        ja_identico = self._has_confirmed_hash(conn, TipoImportacao.ESTOQUE_FULL, report.arquivo_hash)
        latest_by_code = {
            snap.codigo_ml: snap
            for snap in self.inventory._get_latest_full_positions_in_conn(conn)
        }

        counts = {
            "novos": 0,
            "atualizados": 0,
            "ja_importados": 0,
            "fora_escopo": 0,
            "pendentes": 0,
        }
        detalhes_pendentes: list[dict[str, object]] = []

        for entry in report.entries:
            if ja_identico:
                counts["ja_importados"] += 1
                continue
            cls = self._classify_full_entry(conn, entry, report.referencia_em, latest_by_code)
            counts[cls.bucket] += 1
            if cls.bucket == "pendentes":
                detalhes_pendentes.append(
                    {
                        "codigo_ml": entry.codigo_ml,
                        "tipo": TipoPendencia.VINCULO_PRODUTO.value,
                        "motivo": "Código ML sem vínculo de produto confirmado",
                        "sku": entry.sku_bruto,
                    }
                )

        return ImportPreviewResult(
            tipo=TipoImportacao.ESTOQUE_FULL,
            nome_arquivo=report.nome_arquivo,
            arquivo_hash=report.arquivo_hash,
            ja_importado_identico=ja_identico,
            data_referencia=report.referencia_em,
            periodo_inicio=report.referencia_em,
            periodo_fim=report.referencia_em,
            abrangencia=abrangencia,
            total_itens=len(report.entries),
            novos=counts["novos"],
            atualizados=counts["atualizados"],
            ja_importados=counts["ja_importados"],
            fora_escopo=counts["fora_escopo"],
            pendentes=counts["pendentes"],
            pacotes_pai_ignorados=0,
            detalhes_pendentes=tuple(detalhes_pendentes),
        )

    def _confirm_estoque_full(
        self,
        conn: sqlite3.Connection,
        report: ParsedEstoqueFullReport,
        *,
        abrangencia: AbrangenciaLoteFull,
    ) -> ImportExecutionResult:
        if self._has_confirmed_hash(conn, TipoImportacao.ESTOQUE_FULL, report.arquivo_hash):
            raise IdenticalReportError(
                f"Arquivo Estoque Geral Full idêntico já importado (hash={report.arquivo_hash[:12]})."
            )

        now = _now_iso()
        latest_by_code = {
            snap.codigo_ml: snap
            for snap in self.inventory._get_latest_full_positions_in_conn(conn)
        }

        imp_cur = conn.execute(
            """
            INSERT INTO importacoes (
                tipo, nome_arquivo, arquivo_hash, status, abrangencia,
                data_referencia, periodo_inicio, periodo_fim, resumo_json,
                created_at, confirmed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?);
            """,
            (
                TipoImportacao.ESTOQUE_FULL.value,
                report.nome_arquivo,
                report.arquivo_hash,
                StatusImportacao.CONFIRMADA.value,
                abrangencia.value,
                report.referencia_em,
                report.referencia_em,
                report.referencia_em,
                now,
                now,
            ),
        )
        importacao_id = int(imp_cur.lastrowid)

        counts = {
            "novos": 0,
            "atualizados": 0,
            "ja_importados": 0,
            "fora_escopo": 0,
            "pendentes": 0,
        }
        resolved_entries: list[FullPositionEntry] = []
        pending_entries: list[FullPositionEntry] = []

        for entry in report.entries:
            cls = self._classify_full_entry(conn, entry, report.referencia_em, latest_by_code)
            counts[cls.bucket] += 1
            produto_id = cls.link.produto_id if cls.link is not None else None
            resolved_entries.append(
                FullPositionEntry(
                    codigo_ml=entry.codigo_ml,
                    aptas_venda=entry.aptas_venda,
                    nao_aptas_venda=entry.nao_aptas_venda,
                    temporariamente_nao_aptas=entry.temporariamente_nao_aptas,
                    entrada_pendente=entry.entrada_pendente,
                    em_transferencia=entry.em_transferencia,
                    devolvidas_comprador=entry.devolvidas_comprador,
                    produto_id=produto_id,
                    sku_bruto=entry.sku_bruto,
                )
            )
            if cls.bucket == "pendentes":
                pending_entries.append(entry)

        lot_id = self.inventory._record_full_position_lot_in_conn(
            conn,
            referencia_em=report.referencia_em,
            abrangencia=abrangencia,
            entries=resolved_entries,
            observacoes=f"Importação {report.nome_arquivo}",
            importacao_id=importacao_id,
        )

        for entry in pending_entries:
            self._upsert_open_full_pendencia(
                conn,
                entry=entry,
                lote_id=lot_id,
                referencia_em=report.referencia_em,
                importacao_id=importacao_id,
                now=now,
            )

        sugestoes = self._suggest_full_shipment_receipts_in_conn(conn)
        resumo = {
            "total_itens": len(report.entries),
            "lote_full_id": lot_id,
            "abrangencia": abrangencia.value,
            "novos_aplicados": counts["novos"],
            "atualizados_aplicados": counts["atualizados"],
            "ja_importados_ignorados": counts["ja_importados"],
            "fora_escopo_registrados": counts["fora_escopo"],
            "pendencias_abertas": counts["pendentes"],
        }
        conn.execute(
            "UPDATE importacoes SET resumo_json = ? WHERE id = ?;",
            (json.dumps(resumo, ensure_ascii=False), importacao_id),
        )
        for snapshot_date in {
            ensure_aware_sao_paulo(report.referencia_em).date(),
            ensure_aware_sao_paulo(now).date(),
        }:
            self.inventory._record_daily_snapshots_in_conn(
                conn,
                snapshot_date=snapshot_date,
                produto_ids=None,
                fonte="IMPORTACAO_ESTOQUE_FULL",
            )

        return ImportExecutionResult(
            importacao_id=importacao_id,
            tipo=TipoImportacao.ESTOQUE_FULL,
            nome_arquivo=report.nome_arquivo,
            arquivo_hash=report.arquivo_hash,
            data_referencia=report.referencia_em,
            periodo_inicio=report.referencia_em,
            periodo_fim=report.referencia_em,
            abrangencia=abrangencia,
            lote_full_id=lot_id,
            novos_aplicados=counts["novos"],
            atualizados_aplicados=counts["atualizados"],
            ja_importados_ignorados=counts["ja_importados"],
            fora_escopo_registrados=counts["fora_escopo"],
            pendencias_abertas=counts["pendentes"],
            pacotes_pai_ignorados=0,
            sugestoes_recebimento_full=tuple(sugestoes),
        )

    def _classify_vendas_row(
        self,
        conn: sqlite3.Connection,
        row: ParsedVendasBrRow,
        abertura_em: str | None,
    ) -> _VendasClassification:
        link, is_oos = self._resolve_link_for_vendas_row(conn, row)
        existing = conn.execute(
            """
            SELECT item.*, imp.data_referencia AS observado_em
            FROM itens_pedido item
            LEFT JOIN importacoes imp ON imp.id = item.importacao_id
            WHERE item.chave_item_externa = ?;
            """,
            (row.chave_item_externa,),
        ).fetchone()
        existing_id = int(existing["id"]) if existing is not None else None

        if link is None and existing is not None and existing["vinculo_id"] is not None:
            link = self.inventory._fetch_external_link(conn, int(existing["vinculo_id"]))
            is_oos = bool(existing["fora_de_escopo"])

        if is_oos:
            return _VendasClassification(
                bucket="fora_escopo",
                link=link,
                is_oos=True,
                existing_item_id=existing_id,
            )

        if row.requer_revisao_troca:
            return _VendasClassification(
                bucket="pendentes",
                link=link,
                pendencia_tipo=TipoPendencia.OUTRO,
                pendencia_reason=row.ambiguity_reason or "Troca requer conferência no Mercado Livre.",
                existing_item_id=existing_id,
            )

        if link is None:
            return _VendasClassification(
                bucket="pendentes",
                pendencia_tipo=TipoPendencia.VINCULO_PRODUTO,
                pendencia_reason="Anúncio/variação/SKU sem vínculo confirmado no catálogo",
                existing_item_id=existing_id,
            )

        if row.canal is None:
            return _VendasClassification(
                bucket="pendentes",
                link=link,
                pendencia_tipo=TipoPendencia.OUTRO,
                pendencia_reason="Canal logístico (Casa vs Full) não identificado no relatório",
                existing_item_id=existing_id,
            )

        if existing is None:
            if row.estado_alvo is None or (row.is_ambiguous_status and row.canal == CanalLogistico.CASA):
                p_tipo = (
                    TipoPendencia.DEVOLUCAO_AMBIGUA
                    if row.estado_alvo == EstadoEstoqueItem.DEVOLUCAO_ABERTA
                    else TipoPendencia.CONFIRMACAO_DESPACHO
                )
                return _VendasClassification(
                    bucket="pendentes",
                    link=link,
                    pendencia_tipo=p_tipo,
                    pendencia_reason=row.ambiguity_reason or "Status ambíguo requer confirmação manual",
                )
            if abertura_em is not None:
                try:
                    classify_initial_order_item(
                        canal=row.canal,
                        data_venda=row.data_venda,
                        abertura_em=abertura_em,
                        target_state=row.estado_alvo,
                        data_evento_efetivo=row.despachado_em or row.data_evento_efetivo,
                    )
                except StateTransitionError as exc:
                    return _VendasClassification(
                        bucket="pendentes",
                        link=link,
                        pendencia_tipo=TipoPendencia.DEVOLUCAO_AMBIGUA,
                        pendencia_reason=str(exc),
                    )
            return _VendasClassification(bucket="novos", link=link)

        current_state = EstadoEstoqueItem(existing["estado_estoque"])
        if current_state == EstadoEstoqueItem.DEVOLVIDO_FINAL or (
            current_state == EstadoEstoqueItem.DEVOLUCAO_ABERTA
            and row.estado_alvo == EstadoEstoqueItem.DEVOLUCAO_ABERTA
            and (
                existing["canal"] != CanalLogistico.CASA.value
                or bool(existing["fora_de_escopo"])
                or bool(existing["baixa_despacho_aplicada"])
                or bool(existing["historico_pre_corte"])
                or existing["despachado_em"] is not None
            )
        ) or (
            row.observado_em
            and any(
                timestamp and ensure_aware_sao_paulo(row.observado_em) < ensure_aware_sao_paulo(timestamp)
                for timestamp in (existing["observado_em"], existing["data_evento_efetivo"])
            )
        ):
            return _VendasClassification(
                bucket="ja_importados",
                link=link,
                existing_item_id=existing_id,
            )

        if row.estado_alvo is None or (row.is_ambiguous_status and row.canal == CanalLogistico.CASA):
            return _VendasClassification(
                bucket="pendentes",
                link=link,
                pendencia_tipo=(
                    TipoPendencia.CONFIRMACAO_DESPACHO
                    if row.estado_alvo is None
                    else TipoPendencia.DEVOLUCAO_AMBIGUA
                ),
                pendencia_reason=row.ambiguity_reason or "Status ambíguo requer confirmação manual",
                existing_item_id=existing_id,
            )

        is_casa_tracked = (
            existing["canal"] == CanalLogistico.CASA.value
            and not bool(existing["fora_de_escopo"])
        )
        has_dispatch_evidence = (
            not is_casa_tracked
            or bool(existing["baixa_despacho_aplicada"])
            or bool(existing["historico_pre_corte"])
            or existing["despachado_em"] is not None
        )
        try:
            decision = evaluate_state_transition(
                current_state,
                row.estado_alvo,
                current_event_at=existing["data_evento_efetivo"],
                target_event_at=row.data_evento_efetivo,
                has_dispatch_evidence=has_dispatch_evidence,
            )
        except StateTransitionError as exc:
            if row.estado_alvo == EstadoEstoqueItem.CANCELADO:
                p_tipo = TipoPendencia.DEVOLUCAO_AMBIGUA
            elif (
                current_state == EstadoEstoqueItem.RESERVADO
                and row.estado_alvo in (EstadoEstoqueItem.DEVOLUCAO_ABERTA, EstadoEstoqueItem.DEVOLVIDO_FINAL)
            ):
                p_tipo = TipoPendencia.CONFIRMACAO_DESPACHO
            else:
                p_tipo = TipoPendencia.OUTRO
            return _VendasClassification(
                bucket="pendentes",
                link=link,
                pendencia_tipo=p_tipo,
                pendencia_reason=str(exc),
                existing_item_id=existing_id,
            )

        if decision in ("noop", "ignore_older"):
            return _VendasClassification(
                bucket="ja_importados",
                link=link,
                existing_item_id=existing_id,
            )
        return _VendasClassification(
            bucket="atualizados",
            link=link,
            existing_item_id=existing_id,
        )

    def _classify_full_entry(
        self,
        conn: sqlite3.Connection,
        entry: FullPositionEntry,
        referencia_em: str,
        latest_by_code: dict[str, Any],
    ) -> _FullClassification:
        link, is_oos = self._resolve_link_for_full_code(conn, entry.codigo_ml)
        if is_oos:
            return _FullClassification(bucket="fora_escopo", link=link, is_oos=True)
        if link is None:
            if _is_zero_full_entry(entry):
                return _FullClassification(bucket="ja_importados")
            return _FullClassification(bucket="pendentes")

        prev = latest_by_code.get(entry.codigo_ml)
        if prev is None:
            return _FullClassification(bucket="novos", link=link)

        same_balances = (
            prev.aptas_venda == entry.aptas_venda
            and prev.nao_aptas_venda == entry.nao_aptas_venda
            and prev.temporariamente_nao_aptas == entry.temporariamente_nao_aptas
            and prev.entrada_pendente == entry.entrada_pendente
            and prev.em_transferencia == entry.em_transferencia
            and prev.devolvidas_comprador == entry.devolvidas_comprador
        )
        if same_balances and referencia_em <= prev.referencia_em:
            return _FullClassification(bucket="ja_importados", link=link)
        return _FullClassification(bucket="atualizados", link=link)

    def _resolve_link_for_vendas_row(
        self, conn: sqlite3.Connection, row: ParsedVendasBrRow
    ) -> tuple[ExternalLink | None, bool]:
        candidates: list[tuple[TipoIdentificadorExterno, str]] = []
        if row.variation_id_bruto:
            val, _, _ = build_external_identifier_value(
                TipoIdentificadorExterno.VARIATION_ID,
                valor=row.variation_id_bruto,
            )
            candidates.append((TipoIdentificadorExterno.VARIATION_ID, val))
        if row.anuncio_id_bruto and (row.variacao_bruta or not row.variation_id_bruto):
            val, _, _ = build_external_identifier_value(
                TipoIdentificadorExterno.ANUNCIO_VARIACAO,
                anuncio_id=row.anuncio_id_bruto,
                variacao=row.variacao_bruta,
            )
            candidates.append((TipoIdentificadorExterno.ANUNCIO_VARIACAO, val))
        if row.sku_bruto:
            val, _, _ = build_external_identifier_value(
                TipoIdentificadorExterno.SKU_LOJA,
                valor=row.sku_bruto,
            )
            candidates.append((TipoIdentificadorExterno.SKU_LOJA, val))
        for tipo, val in candidates:
            link_row = conn.execute(
                """
                SELECT * FROM vinculos_externos
                WHERE tipo_identificador = ?
                  AND valor_identificador = ?
                  AND confirmado = 1;
                """,
                (tipo.value, val),
            ).fetchone()
            if link_row is not None:
                if link_row["observacoes"] == REPORT_CATALOG_SOURCE and (
                    row.pertence_a_kit or is_composite_title(row.titulo_anuncio_bruto)
                ):
                    continue
                if link_row["observacoes"] == CATALOG_API_LINK_SOURCE and (
                    (tipo == TipoIdentificadorExterno.SKU_LOJA and (row.anuncio_id_bruto or row.variation_id_bruto))
                    or (tipo == TipoIdentificadorExterno.ANUNCIO_VARIACAO and row.variation_id_bruto)
                ):
                    # The order identified an exact listing/variant we did not confirm.
                    continue
                link = self.inventory._row_to_external_link(link_row)
                is_oos = link.fora_de_escopo
                if link.produto_id is not None:
                    prod = self.inventory._fetch_product(conn, link.produto_id)
                    if prod.fora_de_escopo:
                        is_oos = True
                return link, is_oos
        return None, False

    def _resolve_link_for_full_code(
        self, conn: sqlite3.Connection, codigo_ml: str
    ) -> tuple[ExternalLink | None, bool]:
        val, _, _ = build_external_identifier_value(
            TipoIdentificadorExterno.CODIGO_ML,
            valor=codigo_ml,
        )
        link_row = conn.execute(
            """
            SELECT * FROM vinculos_externos
            WHERE tipo_identificador = ?
              AND valor_identificador = ?
              AND confirmado = 1;
            """,
            (TipoIdentificadorExterno.CODIGO_ML.value, val),
        ).fetchone()
        if link_row is None:
            return None, False
        link = self.inventory._row_to_external_link(link_row)
        is_oos = link.fora_de_escopo
        if link.produto_id is not None:
            prod = self.inventory._fetch_product(conn, link.produto_id)
            if prod.fora_de_escopo:
                is_oos = True
        return link, is_oos

    def _has_confirmed_hash(
        self, conn: sqlite3.Connection, tipo: TipoImportacao, arquivo_hash: str
    ) -> bool:
        row = conn.execute(
            """
            SELECT 1 FROM importacoes
            WHERE tipo = ? AND arquivo_hash = ? AND status = ?
            LIMIT 1;
            """,
            (tipo.value, arquivo_hash, StatusImportacao.CONFIRMADA.value),
        ).fetchone()
        return row is not None

    def _upsert_open_vendas_pendencia(
        self,
        conn: sqlite3.Connection,
        *,
        row: ParsedVendasBrRow,
        tipo: TipoPendencia,
        descricao: str,
        importacao_id: int | None,
        item_pedido_id: int | None,
        produto_id: int | None,
        now: str,
    ) -> int:
        chave_ref = f"VENDAS_BR::{row.chave_item_externa}"
        payload = self._vendas_row_to_payload(row)
        var_norm = normalize_variation(row.variacao_bruta) or None

        existing = conn.execute(
            """
            SELECT * FROM pendencias
            WHERE tipo = ? AND chave_referencia = ? AND status = ?
            LIMIT 1;
            """,
            (tipo.value, chave_ref, StatusPendencia.ABERTA.value),
        ).fetchone()

        if existing is not None:
            merged_payload = payload
            if existing["payload_json"]:
                old_row = self._vendas_row_from_payload(json.loads(existing["payload_json"]))
                merged_payload = self._merge_vendas_payload_monotonically(old_row, row)
            conn.execute(
                """
                UPDATE pendencias
                SET importacao_id = ?,
                    item_pedido_id = COALESCE(item_pedido_id, ?),
                    produto_id = COALESCE(produto_id, ?),
                    descricao = ?,
                    payload_json = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    importacao_id,
                    item_pedido_id,
                    produto_id,
                    descricao,
                    json.dumps(merged_payload, ensure_ascii=False),
                    now,
                    existing["id"],
                ),
            )
            return int(existing["id"])

        cur = conn.execute(
            """
            INSERT INTO pendencias (
                tipo, status, importacao_id, item_pedido_id, produto_id,
                anuncio_id, variacao_normalizada, variacao_bruta,
                sku_bruto, codigo_ml_bruto, variation_id_bruto, titulo_anuncio_bruto,
                descricao, payload_json, chave_referencia, origem_relatorio,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                tipo.value,
                StatusPendencia.ABERTA.value,
                importacao_id,
                item_pedido_id,
                produto_id,
                row.anuncio_id_bruto,
                var_norm,
                row.variacao_bruta,
                row.sku_bruto,
                row.variation_id_bruto,
                row.titulo_anuncio_bruto,
                descricao,
                json.dumps(payload, ensure_ascii=False),
                chave_ref,
                TipoImportacao.VENDAS_BR.value,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    def _upsert_open_full_pendencia(
        self,
        conn: sqlite3.Connection,
        *,
        entry: FullPositionEntry,
        lote_id: int,
        referencia_em: str,
        importacao_id: int | None,
        now: str,
    ) -> int:
        chave_ref = f"ESTOQUE_FULL::{entry.codigo_ml}"
        payload = {
            "origin": TipoImportacao.ESTOQUE_FULL.value,
            "codigo_ml": entry.codigo_ml,
            "sku_bruto": entry.sku_bruto,
            "lote_id": lote_id,
            "referencia_em": referencia_em,
        }
        existing = conn.execute(
            """
            SELECT id FROM pendencias
            WHERE tipo = ? AND chave_referencia = ? AND status = ?
            LIMIT 1;
            """,
            (TipoPendencia.VINCULO_PRODUTO.value, chave_ref, StatusPendencia.ABERTA.value),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE pendencias
                SET importacao_id = ?,
                    sku_bruto = COALESCE(?, sku_bruto),
                    payload_json = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    importacao_id,
                    entry.sku_bruto,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                    existing["id"],
                ),
            )
            return int(existing["id"])

        cur = conn.execute(
            """
            INSERT INTO pendencias (
                tipo, status, importacao_id, item_pedido_id, produto_id,
                anuncio_id, variacao_normalizada, variacao_bruta,
                sku_bruto, codigo_ml_bruto, variation_id_bruto, titulo_anuncio_bruto,
                descricao, payload_json, chave_referencia, origem_relatorio,
                created_at, updated_at
            ) VALUES (?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?);
            """,
            (
                TipoPendencia.VINCULO_PRODUTO.value,
                StatusPendencia.ABERTA.value,
                importacao_id,
                entry.sku_bruto,
                entry.codigo_ml,
                f"Código ML {entry.codigo_ml} sem vínculo de produto confirmado",
                json.dumps(payload, ensure_ascii=False),
                chave_ref,
                TipoImportacao.ESTOQUE_FULL.value,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    def _reapply_open_pendencias_in_conn(
        self, conn: sqlite3.Connection, *, exclusions_only: bool = False,
    ) -> ReapplyResult:
        now = _now_iso()
        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_em = cfg["abertura_em"] if cfg is not None else None

        open_rows = conn.execute(
            """
            SELECT * FROM pendencias
            WHERE tipo = ? AND status = ?
            ORDER BY id;
            """,
            (TipoPendencia.VINCULO_PRODUTO.value, StatusPendencia.ABERTA.value),
        ).fetchall()

        resolvidas = 0
        ainda_abertas = 0
        itens_aplicados = 0
        lotes_full_vinculados = 0

        for p_row in open_rows:
            if not p_row["payload_json"]:
                ainda_abertas += 1
                continue
            payload = json.loads(p_row["payload_json"])
            origin = payload.get("origin")

            if origin == TipoImportacao.ESTOQUE_FULL.value:
                code_ml = normalize_code(payload.get("codigo_ml") or p_row["codigo_ml_bruto"])
                link, is_oos = self._resolve_link_for_full_code(conn, code_ml)
                if link is None:
                    if not exclusions_only:
                        latest_pos = conn.execute(
                            """
                            SELECT pf.* FROM posicoes_full pf
                            JOIN lotes_posicoes_full l ON l.id = pf.lote_id
                            WHERE pf.codigo_ml = ?
                            ORDER BY l.referencia_em DESC, l.id DESC, pf.id DESC
                            LIMIT 1;
                            """,
                            (code_ml,),
                        ).fetchone()
                        if latest_pos is not None and (
                            int(latest_pos["aptas_venda"])
                            + int(latest_pos["nao_aptas_venda"])
                            + int(latest_pos["temporariamente_nao_aptas"])
                            + int(latest_pos["entrada_pendente"])
                            + int(latest_pos["em_transferencia"])
                            + int(latest_pos["devolvidas_comprador"])
                        ) == 0:
                            desc = str(p_row["descricao"] or "")
                            if "Ignorada:" not in desc:
                                desc = f"{desc} | Ignorada: Código Full sem vínculo e com saldo zerado."
                            conn.execute(
                                """
                                UPDATE pendencias
                                SET status = ?,
                                    descricao = ?,
                                    resolvida_em = ?,
                                    updated_at = ?
                                WHERE id = ?;
                                """,
                                (
                                    StatusPendencia.IGNORADA.value,
                                    desc,
                                    now,
                                    now,
                                    p_row["id"],
                                ),
                            )
                            resolvidas += 1
                            continue
                    ainda_abertas += 1
                    continue
                if exclusions_only and not is_oos:
                    ainda_abertas += 1
                    continue
                if not is_oos and link.produto_id is not None:
                    upd = conn.execute(
                        """
                        UPDATE posicoes_full
                        SET produto_id = ?
                        WHERE codigo_ml = ? AND produto_id IS NULL;
                        """,
                        (link.produto_id, code_ml),
                    )
                    lotes_full_vinculados += upd.rowcount
                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        produto_id = ?,
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        StatusPendencia.RESOLVIDA.value,
                        link.produto_id,
                        now,
                        now,
                        p_row["id"],
                    ),
                )
                resolvidas += 1
                continue

            if origin == TipoImportacao.VENDAS_BR.value:
                parsed_row = self._vendas_row_from_payload(payload)
                cls = self._classify_vendas_row(conn, parsed_row, abertura_em)
                if exclusions_only and not cls.is_oos:
                    ainda_abertas += 1
                    continue
                if cls.bucket == "pendentes":
                    if cls.pendencia_tipo == TipoPendencia.VINCULO_PRODUTO:
                        ainda_abertas += 1
                        continue
                    # Link resolved, but status/channel ambiguity remains: promote to specific pendencia
                    assert cls.pendencia_tipo is not None
                    self._upsert_open_vendas_pendencia(
                        conn,
                        row=parsed_row,
                        tipo=cls.pendencia_tipo,
                        descricao=cls.pendencia_reason or "Ambiguidade após vínculo",
                        importacao_id=p_row["importacao_id"],
                        item_pedido_id=cls.existing_item_id,
                        produto_id=cls.link.produto_id if cls.link is not None else None,
                        now=now,
                    )
                    conn.execute(
                        """
                        UPDATE pendencias
                        SET status = ?,
                            produto_id = ?,
                            resolvida_em = ?,
                            updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            StatusPendencia.RESOLVIDA.value,
                            cls.link.produto_id if cls.link is not None else None,
                            now,
                            now,
                            p_row["id"],
                        ),
                    )
                    resolvidas += 1
                    ainda_abertas += 1
                    continue

                assert cls.link is not None
                item_id = cls.existing_item_id
                if not exclusions_only and cls.bucket != "ja_importados" and (
                    not cls.is_oos or self._can_record_excluded_vendas_row(parsed_row)
                ):
                    assert parsed_row.canal is not None
                    assert parsed_row.estado_alvo is not None
                    item_rec = self.inventory._sync_order_item_in_conn(
                        conn,
                        self._to_order_item_input(
                            parsed_row,
                            link=cls.link,
                            is_oos=cls.is_oos,
                            estado_alvo=parsed_row.estado_alvo,
                            data_evento_efetivo=parsed_row.data_evento_efetivo,
                            confirmacao_manual=False,
                        ),
                        importacao_id=p_row["importacao_id"],
                    )
                    item_id = item_rec.id
                    itens_aplicados += 1
                conn.execute(
                    """
                    UPDATE pendencias
                    SET status = ?,
                        produto_id = ?,
                        item_pedido_id = ?,
                        resolvida_em = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        StatusPendencia.RESOLVIDA.value,
                        cls.link.produto_id,
                        item_id,
                        now,
                        now,
                        p_row["id"],
                    ),
                )
                resolvidas += 1
                continue

            ainda_abertas += 1

        if itens_aplicados > 0 or lotes_full_vinculados > 0:
            snap_dates: set = {ensure_aware_sao_paulo(now).date()}
            if lotes_full_vinculados > 0:
                lot_rows = conn.execute(
                    "SELECT DISTINCT referencia_em FROM lotes_posicoes_full;"
                ).fetchall()
                for lr in lot_rows:
                    snap_dates.add(ensure_aware_sao_paulo(lr["referencia_em"]).date())
            for d in sorted(snap_dates):
                self.inventory._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=d,
                    produto_ids=None,
                    fonte="REAPLICACAO_PENDENCIAS",
                )

        return ReapplyResult(
            resolvidas=resolvidas,
            ainda_abertas=ainda_abertas,
            itens_aplicados=itens_aplicados,
            lotes_full_vinculados=lotes_full_vinculados,
        )

    def _suggest_full_shipment_receipts_in_conn(
        self, conn: sqlite3.Connection
    ) -> list[dict[str, object]]:
        snapshots = {
            snap.codigo_ml: snap
            for snap in self.inventory._get_latest_full_positions_in_conn(conn)
        }
        if not snapshots:
            return []

        open_items = conn.execute(
            """
            SELECT r.id AS remessa_id, r.codigo AS remessa_codigo, r.enviada_em,
                   ir.produto_id, ir.codigo_ml,
                   p.codigo_interno, p.nome AS produto_nome,
                   (ir.quantidade_enviada - ir.quantidade_recebida - ir.quantidade_retornada - ir.quantidade_perdida) AS pendente
            FROM itens_remessa ir
            JOIN remessas r ON r.id = ir.remessa_id
            JOIN produtos p ON p.id = ir.produto_id
            WHERE r.status IN ('ABERTA', 'PARCIAL')
              AND (ir.quantidade_enviada - ir.quantidade_recebida - ir.quantidade_retornada - ir.quantidade_perdida) > 0
            ORDER BY r.id, ir.id;
            """
        ).fetchall()

        suggestions: list[dict[str, object]] = []
        for item in open_items:
            code_ml = normalize_code(item["codigo_ml"])
            if not code_ml:
                link_rows = conn.execute(
                    """
                    SELECT valor_identificador FROM vinculos_externos
                    WHERE produto_id = ? AND tipo_identificador = 'codigo_ml' AND confirmado = 1
                      AND fora_de_escopo = 0 LIMIT 2;
                    """,
                    (item["produto_id"],),
                ).fetchall()
                if len(link_rows) == 1:
                    code_ml = normalize_code(link_rows[0]["valor_identificador"])
            if not code_ml or code_ml not in snapshots:
                continue
            snap = snapshots[code_ml]
            a_caminho_full = snap.entrada_pendente + snap.em_transferencia
            if a_caminho_full == 0 and snap.referencia_em >= item["enviada_em"]:
                suggestions.append(
                    {
                        "remessa_id": int(item["remessa_id"]),
                        "remessa_codigo": item["remessa_codigo"],
                        "produto_id": int(item["produto_id"]),
                        "codigo_interno": item["codigo_interno"],
                        "produto_nome": item["produto_nome"],
                        "codigo_ml": code_ml,
                        "pendente_remessa": int(item["pendente"]),
                        "full_aptas_venda": snap.aptas_venda,
                        "full_a_caminho": 0,
                        "referencia_em": snap.referencia_em,
                    }
                )
        return suggestions

    @staticmethod
    def _vendas_row_to_payload(row: ParsedVendasBrRow) -> dict[str, Any]:
        return {
            "origin": TipoImportacao.VENDAS_BR.value,
            "row_number": row.row_number,
            "numero_venda": row.numero_venda,
            "chave_item_externa": row.chave_item_externa,
            "data_venda": row.data_venda,
            "canal": row.canal.value if row.canal is not None else None,
            "quantidade_pedida": row.quantidade_pedida,
            "estado_alvo": row.estado_alvo.value if row.estado_alvo is not None else None,
            "is_ambiguous_status": row.is_ambiguous_status,
            "ambiguity_reason": row.ambiguity_reason,
            "dispatch_evidence": row.dispatch_evidence,
            "return_evidence": row.return_evidence,
            "pacote_id": row.pacote_id,
            "eh_pacote": row.eh_pacote,
            "pertence_a_kit": row.pertence_a_kit,
            "anuncio_id_bruto": row.anuncio_id_bruto,
            "titulo_anuncio_bruto": row.titulo_anuncio_bruto,
            "variacao_bruta": row.variacao_bruta,
            "sku_bruto": row.sku_bruto,
            "variation_id_bruto": row.variation_id_bruto,
            "status_ml_bruto": row.status_ml_bruto,
            "descricao_status_bruto": row.descricao_status_bruto,
            "data_evento_efetivo": row.data_evento_efetivo,
            "despachado_em": row.despachado_em,
            "observado_em": row.observado_em,
            "receita_produtos_centavos": row.receita_produtos_centavos,
            "receita_fonte": row.receita_fonte,
            "acrescimo_liquido_centavos": row.acrescimo_liquido_centavos,
            "tarifa_venda_centavos": row.tarifa_venda_centavos,
            "receita_envio_centavos": row.receita_envio_centavos,
            "tarifa_envio_centavos": row.tarifa_envio_centavos,
            "descontos_bonus_centavos": row.descontos_bonus_centavos,
            "reembolso_centavos": row.reembolso_centavos,
            "total_centavos": row.total_centavos,
            "preco_unitario_centavos": row.preco_unitario_centavos,
            "mes_tarifas": row.mes_tarifas,
            "bonificacao_envio_centavos": row.bonificacao_envio_centavos,
            "requer_revisao_troca": row.requer_revisao_troca,
        }

    @staticmethod
    def _vendas_row_from_payload(payload: dict[str, Any]) -> ParsedVendasBrRow:
        return ParsedVendasBrRow(
            row_number=int(payload.get("row_number", 0)),
            numero_venda=str(payload["numero_venda"]),
            chave_item_externa=str(payload["chave_item_externa"]),
            data_venda=str(payload["data_venda"]),
            canal=CanalLogistico(payload["canal"]) if payload.get("canal") else None,
            quantidade_pedida=int(payload["quantidade_pedida"]),
            estado_alvo=EstadoEstoqueItem(payload["estado_alvo"]) if payload.get("estado_alvo") else None,
            is_ambiguous_status=bool(payload.get("is_ambiguous_status", False)),
            ambiguity_reason=payload.get("ambiguity_reason"),
            dispatch_evidence=bool(payload.get("dispatch_evidence", False)),
            return_evidence=bool(payload.get("return_evidence", False)),
            pacote_id=payload.get("pacote_id"),
            eh_pacote=bool(payload.get("eh_pacote", False)),
            pertence_a_kit=bool(payload.get("pertence_a_kit", False)),
            anuncio_id_bruto=payload.get("anuncio_id_bruto"),
            titulo_anuncio_bruto=payload.get("titulo_anuncio_bruto"),
            variacao_bruta=payload.get("variacao_bruta"),
            sku_bruto=payload.get("sku_bruto"),
            variation_id_bruto=payload.get("variation_id_bruto"),
            status_ml_bruto=payload.get("status_ml_bruto"),
            descricao_status_bruto=payload.get("descricao_status_bruto"),
            data_evento_efetivo=payload.get("data_evento_efetivo"),
            despachado_em=payload.get("despachado_em"),
            observado_em=payload.get("observado_em"),
            receita_produtos_centavos=payload.get("receita_produtos_centavos"),
            receita_fonte=payload.get("receita_fonte"),
            acrescimo_liquido_centavos=payload.get("acrescimo_liquido_centavos"),
            tarifa_venda_centavos=payload.get("tarifa_venda_centavos"),
            tarifa_envio_centavos=payload.get("tarifa_envio_centavos"),
            mes_tarifas=payload.get("mes_tarifas"),
            bonificacao_envio_centavos=payload.get("bonificacao_envio_centavos"),
            receita_envio_centavos=payload.get("receita_envio_centavos"),
            descontos_bonus_centavos=payload.get("descontos_bonus_centavos"),
            reembolso_centavos=payload.get("reembolso_centavos"),
            total_centavos=payload.get("total_centavos"),
            preco_unitario_centavos=payload.get("preco_unitario_centavos"),
            requer_revisao_troca=bool(payload.get("requer_revisao_troca")),
        )

    def _merge_vendas_payload_monotonically(
        self, old_row: ParsedVendasBrRow, new_row: ParsedVendasBrRow
    ) -> dict[str, Any]:
        chosen = new_row
        if (
            old_row.observado_em and new_row.observado_em
            and ensure_aware_sao_paulo(new_row.observado_em) < ensure_aware_sao_paulo(old_row.observado_em)
        ):
            return self._vendas_row_to_payload(old_row)
        if old_row.estado_alvo is not None and new_row.estado_alvo is not None:
            try:
                decision = evaluate_state_transition(
                    old_row.estado_alvo,
                    new_row.estado_alvo,
                    current_event_at=old_row.data_evento_efetivo,
                    target_event_at=new_row.data_evento_efetivo,
                    has_dispatch_evidence=(old_row.dispatch_evidence or new_row.dispatch_evidence),
                )
                if decision in ("noop", "ignore_older"):
                    chosen = old_row
            except StateTransitionError:
                chosen = new_row
        merged = self._vendas_row_to_payload(chosen)
        money_row = new_row if new_row.receita_produtos_centavos is not None else old_row
        if old_row.receita_fonte == "VENDAS_BR" and old_row.receita_produtos_centavos is not None:
            money_row = old_row
        merged["receita_produtos_centavos"] = money_row.receita_produtos_centavos
        merged["receita_fonte"] = money_row.receita_fonte
        merged["dispatch_evidence"] = bool(old_row.dispatch_evidence or new_row.dispatch_evidence)
        merged["return_evidence"] = bool(old_row.return_evidence or new_row.return_evidence)
        if not merged.get("data_evento_efetivo"):
            merged["data_evento_efetivo"] = old_row.data_evento_efetivo or new_row.data_evento_efetivo
        return merged

    @staticmethod
    def _to_order_item_input(
        row: ParsedVendasBrRow,
        *,
        link: ExternalLink,
        is_oos: bool,
        estado_alvo: EstadoEstoqueItem,
        data_evento_efetivo: str | None,
        confirmacao_manual: bool,
    ) -> OrderItemInput:
        assert row.canal is not None
        return OrderItemInput(
            numero_venda=row.numero_venda,
            chave_item_externa=row.chave_item_externa,
            data_venda=row.data_venda,
            canal=row.canal,
            quantidade_pedida=row.quantidade_pedida,
            estado_alvo=estado_alvo,
            produto_id=link.produto_id,
            vinculo_id=link.id,
            fator_quantidade=link.fator_quantidade,
            fora_de_escopo=is_oos,
            pacote_id=row.pacote_id,
            eh_pacote=row.eh_pacote,
            pertence_a_kit=row.pertence_a_kit,
            anuncio_id_bruto=row.anuncio_id_bruto,
            titulo_anuncio_bruto=row.titulo_anuncio_bruto,
            variacao_bruta=row.variacao_bruta,
            sku_bruto=row.sku_bruto,
            codigo_ml_bruto=None,
            variation_id_bruto=row.variation_id_bruto,
            status_ml_bruto=row.status_ml_bruto,
            descricao_status_bruto=row.descricao_status_bruto,
            data_evento_efetivo=data_evento_efetivo,
            confirmacao_manual=confirmacao_manual,
            despachado_em=row.despachado_em,
            observado_em=row.observado_em,
            receita_produtos_centavos=row.receita_produtos_centavos,
            receita_fonte=row.receita_fonte,
        )

    @staticmethod
    def _can_record_excluded_vendas_row(row: ParsedVendasBrRow) -> bool:
        return row.canal is not None and row.estado_alvo in (
            EstadoEstoqueItem.RESERVADO,
            EstadoEstoqueItem.DESPACHADO,
            EstadoEstoqueItem.ENTREGUE,
            EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            EstadoEstoqueItem.DEVOLVIDO_FINAL,
            EstadoEstoqueItem.CANCELADO,
        )

    @staticmethod
    def _get_order_number(conn: sqlite3.Connection, pedido_id: int) -> str:
        row = conn.execute("SELECT numero_venda FROM pedidos WHERE id = ?;", (pedido_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Pedido {pedido_id} não encontrado.")
        return str(row["numero_venda"])

    @staticmethod
    def _get_order_date(conn: sqlite3.Connection, pedido_id: int) -> str:
        row = conn.execute("SELECT data_venda FROM pedidos WHERE id = ?;", (pedido_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Pedido {pedido_id} não encontrado.")
        return str(row["data_venda"])
