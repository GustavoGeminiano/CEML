"""Transactional Phase 2 spreadsheet import engine, read-only preview, and pending queue."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ml_inventory.adapters.spreadsheets.xlsx_reports import (
    parse_xlsx_report,
)
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.application.report_catalog import (
    REPORT_CATALOG_SOURCE,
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
    format_iso_sao_paulo,
    normalize_code,
    normalize_variation,
    normalize_whitespace,
)
from ml_inventory.domain.rules import (
    classify_initial_order_item,
    evaluate_state_transition,
)


def _now_iso() -> str:
    return datetime.now(SAO_PAULO_TZ).isoformat()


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
            created = register_report_products(conn, self.inventory, report)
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
                items.append(d)
            return items
        finally:
            conn.close()

    def suggest_full_shipment_receipts(self) -> list[dict[str, object]]:
        """Suggest open Full shipments where latest Full snapshot shows zero pending inbound."""
        conn = self._connect()
        try:
            return self._suggest_full_shipment_receipts_in_conn(conn)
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
              AND (receita_produtos_centavos IS NULL OR (? = 'VENDAS_BR' AND receita_fonte = 'API_ML'));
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
        for row in rows:
            if ja_identico:
                if self._existing_revenue_item(conn, row) is not None:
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

    def _confirm_vendas_br(
        self, conn: sqlite3.Connection, report: ParsedVendasBrReport
    ) -> ImportExecutionResult:
        rows = self._match_sales_items(conn, report)
        existing_import = conn.execute(
            "SELECT id FROM importacoes WHERE tipo = 'VENDAS_BR' AND arquivo_hash = ? AND status = 'CONFIRMADA';",
            (report.arquivo_hash,),
        ).fetchone()
        if existing_import is not None:
            updated = 0
            for row in rows:
                item_id = self._existing_revenue_item(conn, row)
                if item_id is not None:
                    updated += self.inventory._record_sale_revenue(
                        conn, item_id, row.receita_produtos_centavos, row.receita_fonte
                    )
            if not updated:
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
        importacao_id: int,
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
                if link is None or (exclusions_only and not is_oos):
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
