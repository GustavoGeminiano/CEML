"""Transactional application services connecting domain rules to SQLite."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Sequence

from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    ModoBase,
    NivelSeguranca,
    StatusCompraFornecedor,
    StatusDisponibilidade,
    StatusPendencia,
    StatusRemessa,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoPendencia,
    TipoRecebimento,
    TipoRetorno,
)
from ml_inventory.domain.errors import (
    DuplicateError,
    InventoryError,
    NotFoundError,
    ReversalError,
    StateTransitionError,
    ValidationError,
)
from ml_inventory.domain.models import (
    DailyBalanceSnapshot,
    ExternalLink,
    FullPositionEntry,
    FullPositionSnapshot,
    KitComponentSpec,
    MovementRecord,
    OrderItemInput,
    OrderItemRecord,
    Product,
    ProductGroup,
    ReplenishmentConfig,
    ShipmentItemInput,
    ShipmentSummary,
    StockBalance,
    StockExplanation,
    SupplierPurchase,
)
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    build_external_identifier_value,
    ensure_aware_sao_paulo,
    format_color_label,
    format_iso_sao_paulo,
    normalize_code,
    normalize_whitespace,
    parse_portuguese_datetime_sao_paulo,
    size_sort_key,
    strip_accents,
)
from ml_inventory.domain.rules import (
    classify_initial_order_item,
    compute_available,
    compute_count_delta,
    compute_reversal_deltas,
    evaluate_state_transition,
    expand_kit_components,
)


def _now_iso() -> str:
    return datetime.now(SAO_PAULO_TZ).isoformat()


CATALOG_API_LINK_SOURCE = "Catálogo API Mercado Livre"
MANUAL_UNGROUP_MARKER = "Sem agrupamento automático"


def _mark_manual_ungroup_obs(obs: str | None) -> str:
    """Append manual-ungroup opt-out marker while preserving any SKU/source metadata."""
    clean = normalize_whitespace(obs)
    if not clean:
        return MANUAL_UNGROUP_MARKER
    if MANUAL_UNGROUP_MARKER in clean:
        return clean
    return f"{clean} · {MANUAL_UNGROUP_MARKER}"


def _clear_manual_ungroup_obs(obs: str | None) -> str | None:
    """Remove manual-ungroup opt-out marker when a piece is manually placed back into a group."""
    clean = normalize_whitespace(obs)
    if not clean or MANUAL_UNGROUP_MARKER not in clean:
        return clean or None
    parts = [
        normalize_whitespace(part)
        for part in clean.split("·")
        if normalize_whitespace(part) and normalize_whitespace(part) != MANUAL_UNGROUP_MARKER
    ]
    joined = " · ".join(parts).strip()
    return joined or None


def _is_report_auto_group_eligible(prod: Product, observacoes: str | None) -> bool:
    """Return True if an ungrouped REL- report legging is eligible for automatic grouping."""
    return (
        prod.ativo
        and not prod.eh_kit
        and not prod.fora_de_escopo
        and prod.controla_estoque
        and prod.grupo_id is None
        and prod.codigo_interno.upper().startswith("REL-")
        and MANUAL_UNGROUP_MARKER not in (observacoes or "")
        and bool(normalize_whitespace(prod.cor))
        and bool(normalize_whitespace(prod.tamanho))
    )


class InventoryService:
    """Facade for all Phase 1 inventory operations over SQLite."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path)

    # ------------------------------------------------------------------
    # Configuration & Opening
    # ------------------------------------------------------------------

    def get_config(self) -> dict[str, str | None]:
        """Return the singleton `configuracoes` row if present."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM configuracoes WHERE id = 1;").fetchone()
            if row is None:
                return {
                    "abertura_em": None,
                    "pasta_backup": None,
                    "timezone": "America/Sao_Paulo",
                    "modo_base": ModoBase.REAL.value,
                }
            keys = set(row.keys())
            modo = row["modo_base"] if "modo_base" in keys and row["modo_base"] else ModoBase.REAL.value
            return {
                "abertura_em": row["abertura_em"],
                "pasta_backup": row["pasta_backup"],
                "timezone": row["timezone"],
                "modo_base": modo,
            }
        finally:
            conn.close()

    def ensure_initial_modo_base(self, modo_base: ModoBase | str) -> dict[str, str | None]:
        """Initialize `modo_base` if `configuracoes` has no row yet; reject conflicting mode."""
        mode = ModoBase(str(modo_base).strip().upper())
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                existing = conn.execute(
                    "SELECT * FROM configuracoes WHERE id = 1;"
                ).fetchone()
                if existing is None:
                    if mode == ModoBase.PILOTO_TESTE and conn.execute(
                        "SELECT EXISTS(SELECT 1 FROM produtos) OR EXISTS(SELECT 1 FROM importacoes);"
                    ).fetchone()[0]:
                        raise ValidationError("Esta base já contém dados. Abra o Piloto em uma base separada.")
                    conn.execute(
                        """
                        INSERT INTO configuracoes (id, modo_base, created_at, updated_at)
                        VALUES (1, ?, ?, ?);
                        """,
                        (mode.value, now, now),
                    )
                else:
                    keys = set(existing.keys())
                    current = existing["modo_base"] if "modo_base" in keys else ModoBase.REAL.value
                    if current != mode.value:
                        raise ValidationError(
                            f"Este banco está marcado como {current} e não pode ser aberto como {mode.value}."
                        )
            return self.get_config()
        finally:
            conn.close()

    def configure_backup_folder(self, pasta_backup: str) -> dict[str, str | None]:
        """Validate writability and set `configuracoes.pasta_backup`."""
        cleaned = str(pasta_backup).strip()
        if not cleaned:
            raise ValidationError("Informe o caminho da pasta de backup.")
        target = Path(cleaned).expanduser()
        if target.exists() and not target.is_dir():
            raise ValidationError("O caminho informado não é uma pasta válida.")
        try:
            target.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=target, prefix=".controle_estoque_") as probe:
                probe.write(b"ok")
                probe.flush()
        except OSError as exc:
            raise ValidationError(f"Sem permissão para gravar na pasta {target}: {exc}") from exc

        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                conn.execute(
                    """
                    INSERT INTO configuracoes (id, pasta_backup, created_at, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        pasta_backup = excluded.pasta_backup,
                        updated_at = excluded.updated_at;
                    """,
                    (str(target), now, now),
                )
            return self.get_config()
        finally:
            conn.close()

    def clear_backup_folder(self) -> dict[str, str | None]:
        """Clear `configuracoes.pasta_backup`."""
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                conn.execute(
                    """
                    UPDATE configuracoes
                    SET pasta_backup = NULL,
                        updated_at = ?
                    WHERE id = 1;
                    """,
                    (now,),
                )
            return self.get_config()
        finally:
            conn.close()

    def get_replenishment_config(self) -> ReplenishmentConfig:
        """Return singleton replenishment settings (`config_reposicao`)."""
        conn = self._connect()
        try:
            if not self._has_table(conn, "config_reposicao"):
                return ReplenishmentConfig()
            row = conn.execute("SELECT * FROM config_reposicao WHERE id = 1;").fetchone()
            if row is None:
                return ReplenishmentConfig()
            return self._row_to_replenishment_config(row)
        finally:
            conn.close()

    def update_replenishment_config(
        self,
        *,
        lead_time_full_dias: int | None = None,
        ciclo_reposicao_full_dias: int | None = None,
        lead_time_fornecedor_dias: int | None = None,
        ciclo_compra_dias: int | None = None,
        reserva_minima_casa: int | None = None,
        horizonte_padrao_semanas: int | None = None,
        nivel_seguranca_padrao: NivelSeguranca | str | None = None,
    ) -> ReplenishmentConfig:
        """Update singleton replenishment parameters (`config_reposicao`)."""
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                if not self._has_table(conn, "config_reposicao"):
                    raise ValidationError("Tabela config_reposicao indisponível; execute a migração v5.")
                current = self._fetch_replenishment_config_in_conn(conn)

                new_lead_full = current.lead_time_full_dias if lead_time_full_dias is None else int(lead_time_full_dias)
                new_ciclo_full = (
                    current.ciclo_reposicao_full_dias
                    if ciclo_reposicao_full_dias is None
                    else int(ciclo_reposicao_full_dias)
                )
                new_lead_forn = (
                    current.lead_time_fornecedor_dias if lead_time_fornecedor_dias is None else int(lead_time_fornecedor_dias)
                )
                new_ciclo_compra = (
                    current.ciclo_compra_dias if ciclo_compra_dias is None else int(ciclo_compra_dias)
                )
                new_reserva = current.reserva_minima_casa if reserva_minima_casa is None else int(reserva_minima_casa)
                new_horizonte = (
                    current.horizonte_padrao_semanas if horizonte_padrao_semanas is None else int(horizonte_padrao_semanas)
                )
                if nivel_seguranca_padrao is None:
                    new_seg = current.nivel_seguranca_padrao
                else:
                    try:
                        new_seg = NivelSeguranca(str(nivel_seguranca_padrao).strip().upper())
                    except ValueError as exc:
                        raise ValidationError(
                            "nivel_seguranca_padrao deve ser NORMAL ou CONSERVADOR."
                        ) from exc

                if any(
                    v < 0
                    for v in (
                        new_lead_full,
                        new_ciclo_full,
                        new_lead_forn,
                        new_ciclo_compra,
                        new_reserva,
                    )
                ):
                    raise ValidationError("Prazos, ciclos e reserva mínima devem ser >= 0.")
                if new_horizonte not in (1, 2, 3, 4):
                    raise ValidationError("horizonte_padrao_semanas deve ser 1, 2, 3 ou 4.")

                conn.execute(
                    """
                    INSERT INTO config_reposicao (
                        id, lead_time_full_dias, ciclo_reposicao_full_dias,
                        lead_time_fornecedor_dias, ciclo_compra_dias, reserva_minima_casa,
                        horizonte_padrao_semanas, nivel_seguranca_padrao, created_at, updated_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        lead_time_full_dias = excluded.lead_time_full_dias,
                        ciclo_reposicao_full_dias = excluded.ciclo_reposicao_full_dias,
                        lead_time_fornecedor_dias = excluded.lead_time_fornecedor_dias,
                        ciclo_compra_dias = excluded.ciclo_compra_dias,
                        reserva_minima_casa = excluded.reserva_minima_casa,
                        horizonte_padrao_semanas = excluded.horizonte_padrao_semanas,
                        nivel_seguranca_padrao = excluded.nivel_seguranca_padrao,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        new_lead_full,
                        new_ciclo_full,
                        new_lead_forn,
                        new_ciclo_compra,
                        new_reserva,
                        new_horizonte,
                        new_seg.value,
                        now,
                        now,
                    ),
                )
                return self._fetch_replenishment_config_in_conn(conn)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Catalog & Mappings
    # ------------------------------------------------------------------

    def register_product(
        self,
        *,
        codigo_interno: str,
        nome: str,
        modelo: str | None = None,
        cor: str | None = None,
        tamanho: str | None = None,
        categoria: str = "CALCA",
        eh_kit: bool = False,
        controla_estoque: bool = True,
        fora_de_escopo: bool = False,
        ativo: bool = True,
        origem_ods_aba: str | None = None,
        origem_ods_bloco: str | None = None,
        origem_ods_rotulo: str | None = None,
        observacoes: str | None = None,
    ) -> Product:
        """Create a physical product, kit definition, or out-of-scope catalog entry."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._register_product_in_conn(
                    conn, codigo_interno=codigo_interno, nome=nome, modelo=modelo, cor=cor, tamanho=tamanho,
                    categoria=categoria, eh_kit=eh_kit, controla_estoque=controla_estoque,
                    fora_de_escopo=fora_de_escopo, ativo=ativo, origem_ods_aba=origem_ods_aba,
                    origem_ods_bloco=origem_ods_bloco, origem_ods_rotulo=origem_ods_rotulo,
                    observacoes=observacoes,
                )
        finally:
            conn.close()

    def _register_product_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        codigo_interno: str,
        nome: str,
        modelo: str | None = None,
        cor: str | None = None,
        tamanho: str | None = None,
        categoria: str = "CALCA",
        eh_kit: bool = False,
        controla_estoque: bool = True,
        fora_de_escopo: bool = False,
        ativo: bool = True,
        origem_ods_aba: str | None = None,
        origem_ods_bloco: str | None = None,
        origem_ods_rotulo: str | None = None,
        observacoes: str | None = None,
    ) -> Product:
        code = normalize_code(codigo_interno)
        clean_name = normalize_whitespace(nome)
        if not code or not clean_name:
            raise ValidationError("codigo_interno and nome are required.")
        if fora_de_escopo:
            controla_estoque = False

        now = _now_iso()
        try:
            cur = conn.execute(
                """
                INSERT INTO produtos (
                    codigo_interno, nome, modelo, cor, tamanho, categoria,
                    eh_kit, controla_estoque, fora_de_escopo, ativo,
                    origem_ods_aba, origem_ods_bloco, origem_ods_rotulo,
                    observacoes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    code,
                    clean_name,
                    normalize_whitespace(modelo) or None,
                    normalize_code(cor) or None,
                    normalize_code(tamanho) or None,
                    normalize_code(categoria) or "CALCA",
                    int(eh_kit),
                    int(controla_estoque),
                    int(fora_de_escopo),
                    int(ativo),
                    normalize_whitespace(origem_ods_aba) or None,
                    normalize_whitespace(origem_ods_bloco) or None,
                    normalize_whitespace(origem_ods_rotulo) or None,
                    normalize_whitespace(observacoes) or None,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateError(f"Product with codigo_interno={code!r} already exists.") from exc
        return self._fetch_product(conn, int(cur.lastrowid))

    def register_kit(
        self,
        *,
        codigo_interno: str,
        nome: str,
        components: Sequence[KitComponentSpec],
        modelo: str | None = None,
        cor: str | None = None,
        tamanho: str | None = None,
        observacoes: str | None = None,
    ) -> Product:
        """Create a kit product and its `kits_componentes` composition atomically."""
        if not components:
            raise ValidationError("A kit must have at least one component.")

        code = normalize_code(codigo_interno)
        clean_name = normalize_whitespace(nome)
        if not code or not clean_name:
            raise ValidationError("codigo_interno and nome are required for kit registration.")

        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO produtos (
                            codigo_interno, nome, modelo, cor, tamanho, categoria,
                            eh_kit, controla_estoque, fora_de_escopo, ativo,
                            observacoes, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'KIT', 1, 1, 0, 1, ?, ?, ?);
                        """,
                        (
                            code,
                            clean_name,
                            normalize_whitespace(modelo) or None,
                            normalize_code(cor) or None,
                            normalize_code(tamanho) or None,
                            normalize_whitespace(observacoes) or None,
                            now,
                            now,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise DuplicateError(f"Kit with codigo_interno={code!r} already exists.") from exc

                kit_id = int(cur.lastrowid)
                for comp in components:
                    if comp.quantidade <= 0:
                        raise ValidationError("Kit component quantity must be positive.")
                    if comp.controla_estoque:
                        if comp.componente_produto_id is None:
                            raise ValidationError("Tracked kit component requires componente_produto_id.")
                        target = self._fetch_product(conn, comp.componente_produto_id)
                        if (
                            target.eh_kit
                            or target.fora_de_escopo
                            or not target.controla_estoque
                            or not target.ativo
                        ):
                            raise ValidationError(
                                f"Kit component {target.codigo_interno} must be an active tracked physical product."
                            )
                        conn.execute(
                            """
                            INSERT INTO kits_componentes (
                                kit_produto_id, componente_produto_id, nome_acessorio,
                                quantidade, controla_estoque, created_at
                            ) VALUES (?, ?, NULL, ?, 1, ?);
                            """,
                            (kit_id, target.id, comp.quantidade, now),
                        )
                    else:
                        acc_name = normalize_whitespace(comp.nome_acessorio)
                        if not acc_name:
                            raise ValidationError("Untracked accessory requires nome_acessorio.")
                        conn.execute(
                            """
                            INSERT INTO kits_componentes (
                                kit_produto_id, componente_produto_id, nome_acessorio,
                                quantidade, controla_estoque, created_at
                            ) VALUES (?, NULL, ?, ?, 0, ?);
                            """,
                            (kit_id, acc_name, comp.quantidade, now),
                        )

                return self._fetch_product(conn, kit_id)
        finally:
            conn.close()

    def get_kit_components(self, kit_produto_id: int) -> list[KitComponentSpec]:
        """Fetch components configured for a kit."""
        conn = self._connect()
        try:
            return self._fetch_kit_components(conn, kit_produto_id)
        finally:
            conn.close()

    def add_external_link(
        self,
        *,
        tipo_identificador: TipoIdentificadorExterno,
        produto_id: int | None = None,
        anuncio_id: str | None = None,
        variacao: str | None = None,
        valor: str | None = None,
        fator_quantidade: int = 1,
        fora_de_escopo: bool = False,
        confirmado: bool = True,
        observacoes: str | None = None,
    ) -> ExternalLink:
        """Create a confirmed/configurable external identifier mapping in `vinculos_externos`."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._add_external_link_in_conn(
                    conn,
                    tipo_identificador=tipo_identificador,
                    produto_id=produto_id,
                    anuncio_id=anuncio_id,
                    variacao=variacao,
                    valor=valor,
                    fator_quantidade=fator_quantidade,
                    fora_de_escopo=fora_de_escopo,
                    confirmado=confirmado,
                    observacoes=observacoes,
                )
        finally:
            conn.close()

    def _add_external_link_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        tipo_identificador: TipoIdentificadorExterno,
        produto_id: int | None = None,
        anuncio_id: str | None = None,
        variacao: str | None = None,
        valor: str | None = None,
        fator_quantidade: int = 1,
        fora_de_escopo: bool = False,
        confirmado: bool = True,
        observacoes: str | None = None,
        allow_identical_reuse: bool = False,
    ) -> ExternalLink:
        if fator_quantidade <= 0:
            raise ValidationError("fator_quantidade must be strictly positive.")
        if not fora_de_escopo and produto_id is None:
            raise ValidationError("produto_id is required when fora_de_escopo is False.")

        valor_identificador, anuncio_norm, var_norm = build_external_identifier_value(
            tipo_identificador,
            anuncio_id=anuncio_id,
            variacao=variacao,
            valor=valor,
        )
        now = _now_iso()
        if produto_id is not None:
            self._fetch_product(conn, produto_id)
        try:
            cur = conn.execute(
                """
                INSERT INTO vinculos_externos (
                    produto_id, tipo_identificador, valor_identificador,
                    anuncio_id, variacao_normalizada, variacao_original,
                    fator_quantidade, fora_de_escopo, confirmado,
                    observacoes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    produto_id,
                    tipo_identificador.value,
                    valor_identificador,
                    anuncio_norm,
                    var_norm,
                    normalize_whitespace(variacao) or None,
                    fator_quantidade,
                    int(fora_de_escopo),
                    int(confirmado),
                    normalize_whitespace(observacoes) or None,
                    now,
                    now,
                ),
            )
            return self._fetch_external_link(conn, int(cur.lastrowid))
        except sqlite3.IntegrityError as exc:
            if allow_identical_reuse:
                existing = conn.execute(
                    """
                    SELECT * FROM vinculos_externos
                    WHERE tipo_identificador = ? AND valor_identificador = ?;
                    """,
                    (tipo_identificador.value, valor_identificador),
                ).fetchone()
                if existing is not None:
                    existing_link = self._row_to_external_link(existing)
                    if (
                        existing_link.produto_id == produto_id
                        and existing_link.fora_de_escopo == fora_de_escopo
                        and existing_link.fator_quantidade == fator_quantidade
                    ):
                        if not existing_link.confirmado and confirmado:
                            conn.execute(
                                "UPDATE vinculos_externos SET confirmado = 1, updated_at = ? WHERE id = ?;",
                                (now, existing_link.id),
                            )
                            return self._fetch_external_link(conn, existing_link.id)
                        return existing_link
            raise DuplicateError(
                f"External mapping ({tipo_identificador.value}, {valor_identificador!r}) already exists."
            ) from exc

    def resolve_external_link(
        self,
        *,
        tipo_identificador: TipoIdentificadorExterno,
        anuncio_id: str | None = None,
        variacao: str | None = None,
        valor: str | None = None,
    ) -> ExternalLink | None:
        """Look up an external identifier mapping."""
        valor_identificador, _, _ = build_external_identifier_value(
            tipo_identificador,
            anuncio_id=anuncio_id,
            variacao=variacao,
            valor=valor,
        )
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM vinculos_externos
                WHERE tipo_identificador = ? AND valor_identificador = ?;
                """,
                (tipo_identificador.value, valor_identificador),
            ).fetchone()
            return self._row_to_external_link(row) if row is not None else None
        finally:
            conn.close()

    def list_external_links_for_product(self, produto_id: int) -> list[ExternalLink]:
        """List all external links mapped to a given product or any member of its group."""
        conn = self._connect()
        try:
            _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
            placeholders = ",".join("?" for _ in member_ids)
            rows = conn.execute(
                f"SELECT * FROM vinculos_externos WHERE produto_id IN ({placeholders}) ORDER BY id;",
                tuple(member_ids),
            ).fetchall()
            return [self._row_to_external_link(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Opening & Physical Movements
    # ------------------------------------------------------------------

    def record_opening(
        self,
        *,
        abertura_em: datetime | str,
        physical_counts: Sequence[tuple[int, int] | tuple[int, int, int]],
        pasta_backup: str | None = None,
        expected_product_ids: set[int] | None = None,
        motivo: str = "Contagem física inicial de abertura",
    ) -> list[MovementRecord]:
        """Initialize `abertura_em` and record opening physical counts (never ODS balances).

        Each item in `physical_counts` is `(produto_id, fisico)` or
        `(produto_id, fisico, indisponivel)`.
        """
        conn = self._connect()
        try:
            with transaction(conn):
                return self._record_opening_in_conn(
                    conn, abertura_em=abertura_em, physical_counts=physical_counts,
                    pasta_backup=pasta_backup, motivo=motivo, expected_product_ids=expected_product_ids,
                )
        finally:
            conn.close()

    def _record_opening_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        abertura_em: datetime | str,
        physical_counts: Sequence[tuple[int, int] | tuple[int, int, int]],
        pasta_backup: str | None = None,
        expected_product_ids: set[int] | None = None,
        motivo: str = "Contagem física inicial de abertura",
    ) -> list[MovementRecord]:
        cutoff_iso = format_iso_sao_paulo(abertura_em, field_name="abertura_em")
        now = _now_iso()

        existing_cfg = conn.execute(
            "SELECT * FROM configuracoes WHERE id = 1;"
        ).fetchone()
        if existing_cfg is not None and existing_cfg["abertura_em"]:
            raise DuplicateError(
                f"Opening cutoff already initialized at {existing_cfg['abertura_em']}."
            )

        if expected_product_ids is not None:
            current_ids = {
                p.id
                for p in self._list_stock_unit_products_in_conn(
                    conn, include_inactive=False, include_kits=False
                )
            }
            if current_ids != expected_product_ids:
                resolved_ids: set[int] = set()
                for pid in expected_product_ids:
                    row = conn.execute(
                        """
                        SELECT ativo, eh_kit, fora_de_escopo, controla_estoque
                        FROM produtos WHERE id = ?;
                        """,
                        (pid,),
                    ).fetchone()
                    if (
                        row is None
                        or not row["ativo"]
                        or row["eh_kit"]
                        or row["fora_de_escopo"]
                        or not row["controla_estoque"]
                    ):
                        resolved_ids = set()
                        break
                    principal_id, _, _, _ = self._stock_unit_info(conn, pid)
                    resolved_ids.add(principal_id)
                if resolved_ids != current_ids:
                    raise ValidationError("O catálogo mudou. Confira a lista de peças e envie novamente.")

        backup_val = (
            str(pasta_backup).strip()
            if pasta_backup is not None and str(pasta_backup).strip()
            else (existing_cfg["pasta_backup"] if existing_cfg else None)
        )
        conn.execute(
            """
            INSERT INTO configuracoes (id, abertura_em, pasta_backup, created_at, updated_at)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                abertura_em = excluded.abertura_em,
                pasta_backup = COALESCE(excluded.pasta_backup, configuracoes.pasta_backup),
                updated_at = excluded.updated_at;
            """,
            (cutoff_iso, backup_val, now, now),
        )

        created: list[MovementRecord] = []
        seen_products: set[int] = set()
        for entry in physical_counts:
            if len(entry) == 2:
                produto_id, fisico = entry
                indisponivel = 0
            else:
                produto_id, fisico, indisponivel = entry

            product = self._fetch_product(conn, produto_id)
            if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                raise ValidationError(
                    f"Opening physical count applies only to tracked physical products ({product.codigo_interno})."
                )
            principal_id, _, _, _ = self._stock_unit_info(conn, produto_id)
            if principal_id in seen_products:
                raise ValidationError(f"Duplicate product {principal_id} in opening counts.")
            seen_products.add(principal_id)

            if fisico < 0 or indisponivel < 0:
                raise ValidationError("Opening physical and damaged counts must be >= 0.")
            if indisponivel > fisico:
                raise ValidationError("Opening damaged count cannot exceed physical count.")

            mov = self._insert_movement(
                conn,
                produto_id=principal_id,
                tipo=TipoMovimentacao.ABERTURA,
                delta_fisico=fisico,
                delta_indisponivel=indisponivel,
                quantidade_contada=fisico,
                motivo=motivo,
                referencia_tipo="abertura",
                referencia_id=None,
                ocorrido_em=cutoff_iso,
            )
            created.append(mov)

        for snapshot_date in {
            ensure_aware_sao_paulo(cutoff_iso).date(),
            ensure_aware_sao_paulo(now).date(),
        }:
            self._record_daily_snapshots_in_conn(
                conn, snapshot_date=snapshot_date, produto_ids=None, fonte="ABERTURA"
            )
        return created

    def record_purchase(
        self,
        *,
        produto_id: int,
        quantidade: int,
        ocorrido_em: datetime | str,
        motivo: str | None = None,
    ) -> MovementRecord:
        """Record a supplier stock purchase (`ENTRADA_COMPRA`)."""
        if quantidade <= 0:
            raise ValidationError("Purchase quantity must be strictly positive.")
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")

        conn = self._connect()
        try:
            with transaction(conn):
                product = self._fetch_product(conn, produto_id)
                if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                    raise ValidationError(
                        f"Purchase can only be recorded for tracked physical products ({product.codigo_interno})."
                    )
                principal_id, _, _, _ = self._stock_unit_info(conn, produto_id)
                mov = self._insert_movement(
                    conn,
                    produto_id=principal_id,
                    tipo=TipoMovimentacao.ENTRADA_COMPRA,
                    delta_fisico=quantidade,
                    delta_indisponivel=0,
                    quantidade_contada=None,
                    motivo=normalize_whitespace(motivo) or "Compra de fornecedor",
                    referencia_tipo="compra",
                    referencia_id=None,
                    ocorrido_em=occurred_iso,
                )
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                    produto_ids=[principal_id],
                    fonte="ENTRADA_COMPRA",
                )
                return mov
        finally:
            conn.close()

    def record_physical_count(
        self,
        *,
        produto_id: int,
        quantidade_contada: int,
        motivo: str,
        ocorrido_em: datetime | str,
    ) -> MovementRecord:
        """Record a physical shelf count (`AJUSTE_CONTAGEM`) using counted total + required reason."""
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        conn = self._connect()
        try:
            with transaction(conn):
                return self._record_physical_count_in_conn(
                    conn, produto_id=produto_id, quantidade_contada=quantidade_contada,
                    motivo=motivo, occurred_iso=occurred_iso,
                )
        finally:
            conn.close()

    def _record_physical_count_in_conn(
        self, conn: sqlite3.Connection, *, produto_id: int, quantidade_contada: int,
        motivo: str, occurred_iso: str, request_id: int | None = None,
    ) -> MovementRecord:
        product = self._fetch_product(conn, produto_id)
        if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
            raise ValidationError(
                f"Physical count applies only to tracked physical products ({product.codigo_interno})."
            )
        principal_id, _, _, _ = self._stock_unit_info(conn, produto_id)
        current_fisico, _ = self._get_physical_totals(conn, principal_id)
        delta = compute_count_delta(quantidade_contada, current_fisico, motivo)
        mov = self._insert_movement(
            conn,
            produto_id=principal_id,
            tipo=TipoMovimentacao.AJUSTE_CONTAGEM,
            delta_fisico=delta,
            delta_indisponivel=0,
            quantidade_contada=quantidade_contada,
            motivo=normalize_whitespace(motivo),
            referencia_tipo="contagem",
            referencia_id=request_id,
            ocorrido_em=occurred_iso,
        )
        self._record_daily_snapshots_in_conn(
            conn,
            snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
            produto_ids=[principal_id],
            fonte="CONTAGEM",
        )
        return mov

    def save_count_row(
        self, *, produto_id: int, quantidade: int, version: int, request_id: int,
    ) -> tuple[dict[str, int | None], bool]:
        """Apply a count once, provided no stock movement followed the displayed state."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._save_count_row_in_conn(
                    conn,
                    produto_id=produto_id,
                    quantidade=quantidade,
                    version=version,
                    request_id=request_id,
                )
        finally:
            conn.close()

    def _save_count_row_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        produto_id: int,
        quantidade: int,
        version: int,
        request_id: int,
    ) -> tuple[dict[str, int | None], bool]:
        product = self._fetch_product(conn, produto_id)
        principal_id, member_ids, _, group_id = self._stock_unit_info(conn, produto_id)
        if group_id is not None:
            group_row = conn.execute(
                "SELECT ativo FROM grupos_produtos WHERE id = ?;", (group_id,)
            ).fetchone()
            is_active = bool(group_row["ativo"]) if group_row is not None else product.ativo
        else:
            is_active = product.ativo
        if not is_active:
            raise ValidationError("A peça está inativa.")
        if not conn.execute("SELECT 1 FROM configuracoes WHERE abertura_em IS NOT NULL").fetchone():
            raise ValidationError("Salve a abertura antes de editar a contagem.")
        placeholders = ",".join("?" for _ in member_ids)
        replay = conn.execute(
            f"""SELECT quantidade_contada FROM movimentacoes
            WHERE produto_id IN ({placeholders})
              AND referencia_tipo = 'contagem' AND referencia_id = ?""",
            (*member_ids, request_id),
        ).fetchone()
        state = self._count_row_state(conn, principal_id)
        if replay:
            if replay["quantidade_contada"] != quantidade:
                raise ValidationError("Este envio já foi usado com outra quantidade.")
            return state, False
        if state["version"] != version:
            return state, True
        self._record_physical_count_in_conn(
            conn,
            produto_id=principal_id,
            quantidade_contada=quantidade,
            motivo="Conferência física em casa",
            occurred_iso=_now_iso(),
            request_id=request_id,
        )
        return self._count_row_state(conn, principal_id), False

    def save_count_rows(self, items: Sequence[dict[str, int]]) -> list[dict[str, Any]]:
        """Apply multiple count updates, committing each product independently."""
        if not items:
            raise ValidationError("Nenhuma alteração válida enviada.")
        seen_ids: set[int] = set()
        for item in items:
            pid = int(item["produto_id"])
            if pid <= 0:
                raise ValidationError("Identificador de peça inválido.")
            if pid in seen_ids:
                raise ValidationError("Uma peça foi informada mais de uma vez.")
            seen_ids.add(pid)

        conn = self._connect()
        try:
            if not conn.execute("SELECT 1 FROM configuracoes WHERE abertura_em IS NOT NULL").fetchone():
                raise ValidationError("Salve a abertura antes de editar a contagem.")
            results: list[dict[str, Any]] = []
            for item in items:
                pid = int(item["produto_id"])
                try:
                    with transaction(conn):
                        state, conflict = self._save_count_row_in_conn(
                            conn,
                            produto_id=pid,
                            quantidade=int(item["quantidade"]),
                            version=int(item["version"]),
                            request_id=int(item["request_id"]),
                        )
                    if conflict:
                        qty_text = state["quantity"] if state["quantity"] is not None else "N/A"
                        results.append(
                            {
                                "produto_id": pid,
                                "status": "conflict",
                                "version": state["version"],
                                "quantity": state["quantity"],
                                "message": f"Saldo mudou para {qty_text}. Confira antes de salvar novamente.",
                            }
                        )
                    else:
                        results.append(
                            {
                                "produto_id": pid,
                                "status": "ok",
                                "version": state["version"],
                                "quantity": state["quantity"],
                                "message": "Contagem salva.",
                            }
                        )
                except InventoryError as exc:
                    results.append(
                        {
                            "produto_id": pid,
                            "status": "error",
                            "message": str(exc),
                        }
                    )
            return results
        finally:
            conn.close()

    def _count_row_state(self, conn: sqlite3.Connection, produto_id: int) -> dict[str, int | None]:
        _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
        placeholders = ",".join("?" for _ in member_ids)
        row = conn.execute(
            f"""SELECT COALESCE(MAX(id), 0) AS version, COALESCE(SUM(delta_fisico), 0) AS physical,
                      MAX(CASE WHEN tipo IN ('ABERTURA', 'AJUSTE_CONTAGEM') THEN 1 ELSE 0 END) AS counted
               FROM movimentacoes WHERE produto_id IN ({placeholders})""",
            tuple(member_ids),
        ).fetchone()
        return {"version": row["version"], "quantity": row["physical"] if row["counted"] else None}

    def get_count_row_state(self, produto_id: int) -> dict[str, int | None]:
        """Return the latest physical count state and version for a product row."""
        conn = self._connect()
        try:
            self._fetch_product(conn, produto_id)
            return self._count_row_state(conn, produto_id)
        finally:
            conn.close()

    def set_product_active(self, *, produto_id: int, ativo: bool) -> Product:
        """Activate or deactivate a tracked physical product (or its whole group) in stock counting."""
        conn = self._connect()
        try:
            with transaction(conn):
                product = self._fetch_product(conn, produto_id)
                if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                    raise ValidationError(
                        "Apenas peças físicas controladas podem ser retiradas ou reativadas na contagem."
                    )
                new_flag = 1 if ativo else 0
                now = _now_iso()
                principal_id, _, _, group_id = self._stock_unit_info(conn, produto_id)
                if group_id is not None:
                    conn.execute(
                        "UPDATE grupos_produtos SET ativo = ?, updated_at = ? WHERE id = ?",
                        (new_flag, now, group_id),
                    )
                    conn.execute(
                        "UPDATE produtos SET ativo = ?, updated_at = ? WHERE grupo_id = ?",
                        (new_flag, now, group_id),
                    )
                    group_row = conn.execute(
                        "SELECT * FROM grupos_produtos WHERE id = ?",
                        (group_id,),
                    ).fetchone()
                    anchor = self._fetch_product(conn, principal_id)
                    return self._make_group_product_view(anchor, group_row)
                if int(product.ativo) != new_flag:
                    conn.execute(
                        "UPDATE produtos SET ativo = ?, updated_at = ? WHERE id = ?",
                        (new_flag, now, produto_id),
                    )
                return self._fetch_product(conn, produto_id)
        finally:
            conn.close()

    def record_full_withdrawal(
        self,
        *,
        produto_id: int,
        quantidade: int,
        ocorrido_em: datetime | str,
        avariada: bool = False,
        motivo: str | None = None,
    ) -> MovementRecord:
        """Record withdrawal/return of a piece from Full stock back to home (`RETIRADA_FULL_CASA`)."""
        if quantidade <= 0:
            raise ValidationError("A quantidade retirada do Full deve ser maior que zero.")
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        conn = self._connect()
        try:
            with transaction(conn):
                product = self._fetch_product(conn, produto_id)
                if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                    raise ValidationError(
                        f"Retirada do Full se aplica apenas a peças físicas rastreadas ({product.codigo_interno})."
                    )
                principal_id, _, _, _ = self._stock_unit_info(conn, produto_id)
                default_reason = (
                    "Retirada do Full para casa (avariada)"
                    if avariada
                    else "Retirada do Full para casa"
                )
                mov = self._insert_movement(
                    conn,
                    produto_id=principal_id,
                    tipo=TipoMovimentacao.RETIRADA_FULL_CASA,
                    delta_fisico=quantidade,
                    delta_indisponivel=quantidade if avariada else 0,
                    quantidade_contada=None,
                    motivo=normalize_whitespace(motivo) or default_reason,
                    referencia_tipo="retirada_full",
                    referencia_id=None,
                    ocorrido_em=occurred_iso,
                )
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                    produto_ids=[principal_id],
                    fonte="RETIRADA_FULL_CASA",
                )
                return mov
        finally:
            conn.close()

    def reverse_movement(
        self,
        *,
        movimentacao_id: int,
        motivo: str,
        ocorrido_em: datetime | str,
    ) -> MovementRecord:
        """Create a compensating once-only `ESTORNO` while keeping linked entity states coherent."""
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        conn = self._connect()
        try:
            with transaction(conn):
                return self._reverse_movement_in_conn(
                    conn,
                    movimentacao_id=movimentacao_id,
                    motivo=motivo,
                    occurred_iso=occurred_iso,
                )
        finally:
            conn.close()

    def _reverse_movement_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        movimentacao_id: int,
        motivo: str,
        occurred_iso: str,
    ) -> MovementRecord:
        orig_row = conn.execute(
            "SELECT * FROM movimentacoes WHERE id = ?;",
            (movimentacao_id,),
        ).fetchone()
        if orig_row is None:
            raise NotFoundError(f"Movement {movimentacao_id} not found.")
        original = self._row_to_movement(orig_row)

        rev_row = conn.execute(
            "SELECT id FROM movimentacoes WHERE estorna_movimentacao_id = ?;",
            (movimentacao_id,),
        ).fetchone()
        delta_fisico, delta_indisponivel = compute_reversal_deltas(
            original,
            already_reversed=rev_row is not None,
            reason=motivo,
        )

        self._reconcile_state_before_reversal(conn, original, occurred_iso)

        mov = self._insert_movement(
            conn,
            produto_id=original.produto_id,
            tipo=TipoMovimentacao.ESTORNO,
            delta_fisico=delta_fisico,
            delta_indisponivel=delta_indisponivel,
            quantidade_contada=None,
            motivo=normalize_whitespace(motivo),
            referencia_tipo="estorno",
            referencia_id=original.id,
            estorna_movimentacao_id=original.id,
            ocorrido_em=occurred_iso,
        )
        self._record_daily_snapshots_in_conn(
            conn,
            snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
            produto_ids=[original.produto_id],
            fonte="ESTORNO",
        )
        return mov

    # ------------------------------------------------------------------
    # Supplier Purchases In Transit (`compras_fornecedor`)
    # ------------------------------------------------------------------

    def create_supplier_purchase(
        self,
        *,
        produto_id: int,
        quantidade: int,
        pedido_em: datetime | str,
        previsao_chegada_em: date | datetime | str | None = None,
        observacoes: str | None = None,
    ) -> SupplierPurchase:
        """Register an in-transit supplier purchase (`compras_fornecedor`)."""
        if type(quantidade) is not int or quantidade <= 0:
            raise ValidationError("A quantidade da compra deve ser um inteiro maior que zero.")
        ordered_iso = format_iso_sao_paulo(pedido_em, field_name="pedido_em")
        eta_iso: str | None = None
        if previsao_chegada_em is not None:
            if isinstance(previsao_chegada_em, date) and not isinstance(previsao_chegada_em, datetime):
                eta_iso = datetime(
                    previsao_chegada_em.year,
                    previsao_chegada_em.month,
                    previsao_chegada_em.day,
                    12,
                    0,
                    0,
                    tzinfo=SAO_PAULO_TZ,
                ).isoformat()
            elif isinstance(previsao_chegada_em, str) and len(previsao_chegada_em.strip()) == 10:
                eta_iso = parse_portuguese_datetime_sao_paulo(
                    previsao_chegada_em, field_name="previsao_chegada_em"
                ).isoformat()
            else:
                eta_iso = format_iso_sao_paulo(
                    previsao_chegada_em, field_name="previsao_chegada_em"
                )

        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                product = self._fetch_product(conn, produto_id)
                if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                    raise ValidationError(
                        f"Compra de fornecedor aplica-se apenas a peças físicas rastreadas ({product.codigo_interno})."
                    )
                principal_id, _, _, _ = self._stock_unit_info(conn, produto_id)
                cur = conn.execute(
                    """
                    INSERT INTO compras_fornecedor (
                        produto_id, quantidade, status, pedido_em,
                        previsao_chegada_em, recebida_em, movimentacao_id,
                        observacoes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?);
                    """,
                    (
                        principal_id,
                        quantidade,
                        StatusCompraFornecedor.EM_CAMINHO.value,
                        ordered_iso,
                        eta_iso,
                        normalize_whitespace(observacoes) or None,
                        now,
                        now,
                    ),
                )
                return self._fetch_supplier_purchase(conn, int(cur.lastrowid))
        finally:
            conn.close()

    def confirm_supplier_purchase_receipt(
        self,
        *,
        compra_id: int,
        recebida_em: datetime | str,
        observacoes: str | None = None,
    ) -> SupplierPurchase:
        """Atomically confirm arrival of an `EM_CAMINHO` purchase and post `ENTRADA_COMPRA`."""
        received_iso = format_iso_sao_paulo(recebida_em, field_name="recebida_em")
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM compras_fornecedor WHERE id = ?;", (compra_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Compra de fornecedor {compra_id} não encontrada.")
                current_status = StatusCompraFornecedor(row["status"])
                if current_status == StatusCompraFornecedor.RECEBIDA:
                    return self._fetch_supplier_purchase(conn, compra_id)
                if current_status != StatusCompraFornecedor.EM_CAMINHO:
                    raise StateTransitionError(
                        f"Compra {compra_id} está no status {current_status.value} e não pode ser recebida."
                    )

                produto_id = int(row["produto_id"])
                quantidade = int(row["quantidade"])
                note_clean = normalize_whitespace(observacoes) or row["observacoes"]
                mov = self._insert_movement(
                    conn,
                    produto_id=produto_id,
                    tipo=TipoMovimentacao.ENTRADA_COMPRA,
                    delta_fisico=quantidade,
                    delta_indisponivel=0,
                    quantidade_contada=None,
                    motivo=note_clean or f"Recebimento de compra #{compra_id}",
                    referencia_tipo="compra_fornecedor",
                    referencia_id=compra_id,
                    ocorrido_em=received_iso,
                )
                conn.execute(
                    """
                    UPDATE compras_fornecedor
                    SET status = ?,
                        recebida_em = ?,
                        movimentacao_id = ?,
                        observacoes = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        StatusCompraFornecedor.RECEBIDA.value,
                        received_iso,
                        mov.id,
                        note_clean or None,
                        now,
                        compra_id,
                    ),
                )
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(received_iso).date(),
                    produto_ids=[produto_id],
                    fonte="RECEBIMENTO_COMPRA",
                )
                return self._fetch_supplier_purchase(conn, compra_id)
        finally:
            conn.close()

    def cancel_supplier_purchase(
        self,
        *,
        compra_id: int,
        motivo: str | None = None,
    ) -> SupplierPurchase:
        """Cancel an in-transit (`EM_CAMINHO`) supplier purchase."""
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM compras_fornecedor WHERE id = ?;", (compra_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Compra de fornecedor {compra_id} não encontrada.")
                current_status = StatusCompraFornecedor(row["status"])
                if current_status == StatusCompraFornecedor.CANCELADA:
                    return self._fetch_supplier_purchase(conn, compra_id)
                if current_status == StatusCompraFornecedor.RECEBIDA:
                    raise StateTransitionError(
                        f"Compra {compra_id} já foi recebida; estorne a movimentação ou reabra a compra."
                    )

                obs = row["observacoes"]
                clean_reason = normalize_whitespace(motivo)
                if clean_reason:
                    obs = f"{obs} | Cancelada: {clean_reason}" if obs else f"Cancelada: {clean_reason}"

                conn.execute(
                    """
                    UPDATE compras_fornecedor
                    SET status = ?,
                        observacoes = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (StatusCompraFornecedor.CANCELADA.value, obs, now, compra_id),
                )
                return self._fetch_supplier_purchase(conn, compra_id)
        finally:
            conn.close()

    def reopen_supplier_purchase(
        self,
        *,
        compra_id: int,
        motivo: str | None = None,
        ocorrido_em: datetime | str | None = None,
    ) -> SupplierPurchase:
        """Reopen a `CANCELADA` or `RECEBIDA` supplier purchase back to `EM_CAMINHO`.

        When reopening a `RECEBIDA` purchase, reverses its linked `ENTRADA_COMPRA`
        movement atomically so home physical stock stays consistent.
        """
        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM compras_fornecedor WHERE id = ?;", (compra_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Compra de fornecedor {compra_id} não encontrada.")
                current_status = StatusCompraFornecedor(row["status"])
                if current_status == StatusCompraFornecedor.EM_CAMINHO:
                    return self._fetch_supplier_purchase(conn, compra_id)

                clean_reason = normalize_whitespace(motivo)
                if current_status == StatusCompraFornecedor.RECEBIDA:
                    mov_id = row["movimentacao_id"]
                    if mov_id is not None:
                        already_rev = conn.execute(
                            "SELECT id FROM movimentacoes WHERE estorna_movimentacao_id = ?;",
                            (mov_id,),
                        ).fetchone()
                        if already_rev is None:
                            if not clean_reason:
                                raise ValidationError(
                                    "Motivo obrigatório para reabrir compra já recebida."
                                )
                            occurred_iso = (
                                format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
                                if ocorrido_em is not None
                                else now
                            )
                            self._reverse_movement_in_conn(
                                conn,
                                movimentacao_id=int(mov_id),
                                motivo=clean_reason,
                                occurred_iso=occurred_iso,
                            )
                            return self._fetch_supplier_purchase(conn, compra_id)

                obs = row["observacoes"]
                if clean_reason:
                    obs = f"{obs} | Reaberta: {clean_reason}" if obs else f"Reaberta: {clean_reason}"

                conn.execute(
                    """
                    UPDATE compras_fornecedor
                    SET status = ?,
                        recebida_em = NULL,
                        movimentacao_id = NULL,
                        observacoes = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (StatusCompraFornecedor.EM_CAMINHO.value, obs, now, compra_id),
                )
                return self._fetch_supplier_purchase(conn, compra_id)
        finally:
            conn.close()

    def get_supplier_purchase(self, compra_id: int) -> SupplierPurchase:
        """Fetch one supplier purchase by ID."""
        conn = self._connect()
        try:
            return self._fetch_supplier_purchase(conn, compra_id)
        finally:
            conn.close()

    def list_supplier_purchases(
        self,
        *,
        produto_id: int | None = None,
        status: StatusCompraFornecedor | None = None,
    ) -> list[SupplierPurchase]:
        """List supplier purchases ordered newest first."""
        conn = self._connect()
        try:
            clauses: list[str] = []
            params: list[object] = []
            if produto_id is not None:
                clauses.append("cf.produto_id = ?")
                params.append(produto_id)
            if status is not None:
                clauses.append("cf.status = ?")
                params.append(status.value)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"""
                SELECT cf.*, p.codigo_interno, p.nome AS produto_nome
                FROM compras_fornecedor cf
                JOIN produtos p ON p.id = cf.produto_id
                {where_sql}
                ORDER BY cf.pedido_em DESC, cf.id DESC;
                """,
                tuple(params),
            ).fetchall()
            return [self._row_to_supplier_purchase(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Orders, Reservations, Dispatch, Cancellation & Returns
    # ------------------------------------------------------------------

    def sync_order_item(self, item_input: OrderItemInput) -> OrderItemRecord:
        """Create or monotonically update an order item with cutoff & idempotent dispatch rules."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._sync_order_item_in_conn(conn, item_input, record_snapshot=True)
        finally:
            conn.close()

    @staticmethod
    def _record_sale_revenue(
        conn: sqlite3.Connection, item_id: int, cents: int | None, source: str | None
    ) -> int:
        if cents is None or source is None:
            return 0
        return conn.execute(
            """
            UPDATE itens_pedido SET receita_produtos_centavos = ?, receita_fonte = ?
            WHERE id = ? AND (
                receita_produtos_centavos IS NULL
                OR (? IN ('VENDAS_BR', 'VENDAS_BR_PACOTE') AND receita_fonte = 'API_ML')
            );
            """,
            (cents, source, item_id, source),
        ).rowcount

    def _sync_order_item_in_conn(
        self,
        conn: sqlite3.Connection,
        item_input: OrderItemInput,
        *,
        importacao_id: int | None = None,
        record_snapshot: bool = False,
    ) -> OrderItemRecord:
        sale_iso = format_iso_sao_paulo(item_input.data_venda, field_name="data_venda")
        known_event_iso = (
            format_iso_sao_paulo(item_input.data_evento_efetivo, field_name="data_evento_efetivo")
            if item_input.data_evento_efetivo
            else None
        )
        dispatch_iso = (
            format_iso_sao_paulo(item_input.despachado_em, field_name="despachado_em")
            if item_input.despachado_em
            else known_event_iso
        )
        dispatch_occurred_iso = dispatch_iso or sale_iso
        if item_input.quantidade_pedida <= 0 or item_input.fator_quantidade <= 0:
            raise ValidationError("Order quantities and factors must be strictly positive.")

        now = _now_iso()
        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_em = cfg["abertura_em"] if cfg is not None else None

        pedido_id = self._upsert_order(
            conn,
            numero_venda=item_input.numero_venda,
            data_venda=sale_iso,
            canal=item_input.canal,
            pacote_id=item_input.pacote_id,
            eh_pacote=item_input.eh_pacote,
            status_ml_bruto=item_input.status_ml_bruto,
            importacao_id=importacao_id,
            now=now,
        )

        existing = conn.execute(
            "SELECT * FROM itens_pedido WHERE chave_item_externa = ?;",
            (item_input.chave_item_externa,),
        ).fetchone()

        if existing is None:
            if item_input.fora_de_escopo:
                initial_state, hist_pre_corte, apply_dispatch_now = (
                    item_input.estado_alvo,
                    False,
                    False,
                )
            else:
                initial_state, hist_pre_corte, apply_dispatch_now = classify_initial_order_item(
                    canal=item_input.canal,
                    data_venda=sale_iso,
                    abertura_em=abertura_em,
                    target_state=item_input.estado_alvo,
                    data_evento_efetivo=dispatch_iso,
                )
            cur = conn.execute(
                """
                INSERT INTO itens_pedido (
                    pedido_id, chave_item_externa, produto_id, vinculo_id, canal,
                    quantidade_pedida, fator_quantidade, estado_estoque, fora_de_escopo,
                    historico_pre_corte, baixa_despacho_aplicada, confirmacao_manual_despacho,
                    despachado_em, pertence_a_kit, anuncio_id_bruto, titulo_anuncio_bruto,
                    variacao_bruta, sku_bruto, codigo_ml_bruto, variation_id_bruto,
                    status_ml_bruto, descricao_status_bruto, data_evento_efetivo,
                    importacao_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    pedido_id,
                    item_input.chave_item_externa,
                    item_input.produto_id,
                    item_input.vinculo_id,
                    item_input.canal.value,
                    item_input.quantidade_pedida,
                    item_input.fator_quantidade,
                    initial_state.value,
                    int(item_input.fora_de_escopo),
                    int(hist_pre_corte),
                    int(item_input.confirmacao_manual and apply_dispatch_now),
                    dispatch_occurred_iso
                    if (
                        apply_dispatch_now
                        or (hist_pre_corte and initial_state != EstadoEstoqueItem.CANCELADO)
                    )
                    else (
                        dispatch_iso
                        if item_input.canal == CanalLogistico.FULL and item_input.despachado_em
                        else None
                    ),
                    int(item_input.pertence_a_kit),
                    item_input.anuncio_id_bruto,
                    item_input.titulo_anuncio_bruto,
                    item_input.variacao_bruta,
                    item_input.sku_bruto,
                    item_input.codigo_ml_bruto,
                    item_input.variation_id_bruto,
                    item_input.status_ml_bruto,
                    item_input.descricao_status_bruto,
                    known_event_iso,
                    importacao_id,
                    now,
                    now,
                ),
            )
            item_id = int(cur.lastrowid)
            self._record_sale_revenue(conn, item_id, item_input.receita_produtos_centavos, item_input.receita_fonte)
            pairs = self._freeze_order_item_components_in_conn(conn, item_id)
            if apply_dispatch_now and not item_input.fora_de_escopo:
                self._apply_dispatch_deduction(
                    conn,
                    item_id=item_id,
                    ocorrido_em=dispatch_occurred_iso,
                    confirmacao_manual=item_input.confirmacao_manual,
                )
            if record_snapshot and pairs and item_input.canal == CanalLogistico.CASA and not hist_pre_corte:
                snap_iso = dispatch_occurred_iso if apply_dispatch_now else sale_iso
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(snap_iso).date(),
                    produto_ids=[pid for pid, _ in pairs],
                    fonte="PEDIDO",
                )
            return self._fetch_order_item(conn, item_id)

        # Existing order item: monotonic transition + known-date event ordering
        item_id = int(existing["id"])
        self._record_sale_revenue(conn, item_id, item_input.receita_produtos_centavos, item_input.receita_fonte)
        current_state = EstadoEstoqueItem(existing["estado_estoque"])
        is_casa_tracked = (
            existing["canal"] == CanalLogistico.CASA.value
            and not bool(existing["fora_de_escopo"])
        )
        has_dispatch_evidence = (
            not is_casa_tracked
            or bool(existing["baixa_despacho_aplicada"])
            or bool(existing["historico_pre_corte"])
            or existing["despachado_em"] is not None
            or item_input.confirmacao_manual
        )
        if bool(existing["fora_de_escopo"]) and item_input.fora_de_escopo:
            if (
                existing["data_evento_efetivo"] is not None
                and known_event_iso is not None
                and ensure_aware_sao_paulo(known_event_iso)
                < ensure_aware_sao_paulo(existing["data_evento_efetivo"])
            ):
                return self._fetch_order_item(conn, item_id)
            if current_state == item_input.estado_alvo:
                return self._fetch_order_item(conn, item_id)
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = ?,
                    status_ml_bruto = COALESCE(?, status_ml_bruto),
                    descricao_status_bruto = COALESCE(?, descricao_status_bruto),
                    data_evento_efetivo = COALESCE(?, data_evento_efetivo),
                    despachado_em = COALESCE(despachado_em, ?),
                    importacao_id = COALESCE(?, importacao_id),
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    item_input.estado_alvo.value,
                    item_input.status_ml_bruto,
                    item_input.descricao_status_bruto,
                    known_event_iso,
                    dispatch_iso,
                    importacao_id,
                    now,
                    item_id,
                ),
            )
            return self._fetch_order_item(conn, item_id)

        decision = evaluate_state_transition(
            current_state,
            item_input.estado_alvo,
            current_event_at=existing["data_evento_efetivo"],
            target_event_at=known_event_iso,
            has_dispatch_evidence=has_dispatch_evidence,
        )
        if decision in ("noop", "ignore_older"):
            return self._fetch_order_item(conn, item_id)

        target_state = item_input.estado_alvo
        if target_state == EstadoEstoqueItem.DEVOLVIDO_FINAL:
            raise StateTransitionError(
                "Transitioning to DEVOLVIDO_FINAL requires confirm_return() with sellable/damaged classification."
            )

        pre_opening_dispatch = (
            is_casa_tracked
            and current_state == EstadoEstoqueItem.RESERVADO
            and target_state in (EstadoEstoqueItem.DESPACHADO, EstadoEstoqueItem.ENTREGUE)
            and dispatch_iso is not None
            and abertura_em is not None
            and ensure_aware_sao_paulo(dispatch_iso) < ensure_aware_sao_paulo(abertura_em)
        )
        conn.execute(
            """
            UPDATE itens_pedido
            SET estado_estoque = ?,
                status_ml_bruto = COALESCE(?, status_ml_bruto),
                descricao_status_bruto = COALESCE(?, descricao_status_bruto),
                data_evento_efetivo = COALESCE(?, data_evento_efetivo),
                historico_pre_corte = historico_pre_corte OR ?,
                despachado_em = COALESCE(despachado_em, ?),
                importacao_id = COALESCE(?, importacao_id),
                updated_at = ?
            WHERE id = ?;
            """,
            (
                target_state.value,
                item_input.status_ml_bruto,
                item_input.descricao_status_bruto,
                known_event_iso,
                pre_opening_dispatch,
                dispatch_iso
                if pre_opening_dispatch or (
                    item_input.canal == CanalLogistico.FULL and item_input.despachado_em
                )
                else None,
                importacao_id,
                now,
                item_id,
            ),
        )

        should_dispatch = (
            (
                target_state in (EstadoEstoqueItem.DESPACHADO, EstadoEstoqueItem.ENTREGUE)
                or (
                    target_state == EstadoEstoqueItem.DEVOLUCAO_ABERTA
                    and item_input.confirmacao_manual
                )
            )
            and is_casa_tracked
            and not pre_opening_dispatch
            and not bool(existing["historico_pre_corte"])
            and not bool(existing["baixa_despacho_aplicada"])
        )
        if should_dispatch:
            if dispatch_iso is None:
                dispatch_occurred_iso = (
                    format_iso_sao_paulo(item_input.observado_em, field_name="observado_em")
                    if item_input.observado_em
                    else now
                )
            self._apply_dispatch_deduction(
                conn,
                item_id=item_id,
                ocorrido_em=dispatch_occurred_iso,
                confirmacao_manual=item_input.confirmacao_manual,
            )

        if record_snapshot and is_casa_tracked:
            pairs = self._expand_order_item_row(conn, existing)
            if pairs:
                snap_iso = dispatch_occurred_iso if should_dispatch else (known_event_iso or now)
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(snap_iso).date(),
                    produto_ids=[pid for pid, _ in pairs],
                    fonte="PEDIDO",
                )
        return self._fetch_order_item(conn, item_id)

    def confirm_manual_dispatch(
        self,
        *,
        chave_item_externa: str,
        ocorrido_em: datetime | str,
    ) -> OrderItemRecord:
        """Idempotently confirm physical dispatch for an order item."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._confirm_manual_dispatch_in_conn(
                    conn,
                    chave_item_externa=chave_item_externa,
                    ocorrido_em=ocorrido_em,
                )
        finally:
            conn.close()

    def _confirm_manual_dispatch_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        chave_item_externa: str,
        ocorrido_em: datetime | str,
    ) -> OrderItemRecord:
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()
        row = conn.execute(
            "SELECT * FROM itens_pedido WHERE chave_item_externa = ?;",
            (chave_item_externa,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Order item {chave_item_externa!r} not found.")

        current = EstadoEstoqueItem(row["estado_estoque"])
        if current == EstadoEstoqueItem.CANCELADO:
            raise StateTransitionError("Cannot dispatch a cancelled order item.")
        if bool(row["baixa_despacho_aplicada"]) or bool(row["historico_pre_corte"]):
            return self._fetch_order_item(conn, int(row["id"]))

        if current == EstadoEstoqueItem.RESERVADO:
            cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
            historical = bool(
                cfg and cfg["abertura_em"]
                and ensure_aware_sao_paulo(occurred_iso) < ensure_aware_sao_paulo(cfg["abertura_em"])
            )
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = 'DESPACHADO',
                    data_evento_efetivo = ?,
                    despachado_em = ?,
                    historico_pre_corte = ?,
                    confirmacao_manual_despacho = 1,
                    updated_at = ?
                WHERE id = ?;
                """,
                (occurred_iso, occurred_iso, historical, now, row["id"]),
            )
            if row["canal"] == CanalLogistico.CASA.value and not row["fora_de_escopo"] and not historical:
                self._apply_dispatch_deduction(
                    conn,
                    item_id=int(row["id"]),
                    ocorrido_em=occurred_iso,
                    confirmacao_manual=True,
                )
                pairs = self._expand_order_item_row(conn, row)
                if pairs:
                    self._record_daily_snapshots_in_conn(
                        conn,
                        snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                        produto_ids=[pid for pid, _ in pairs],
                        fonte="DESPACHO_MANUAL",
                    )

        return self._fetch_order_item(conn, int(row["id"]))

    def cancel_order_item(
        self,
        *,
        chave_item_externa: str,
        ocorrido_em: datetime | str | None = None,
    ) -> OrderItemRecord:
        """Cancel a pre-dispatch order item, releasing any active reservation."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._cancel_order_item_in_conn(
                    conn,
                    chave_item_externa=chave_item_externa,
                    ocorrido_em=ocorrido_em,
                )
        finally:
            conn.close()

    def _cancel_order_item_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        chave_item_externa: str,
        ocorrido_em: datetime | str | None = None,
    ) -> OrderItemRecord:
        now = _now_iso()
        event_iso = (
            format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
            if ocorrido_em is not None
            else now
        )
        row = conn.execute(
            "SELECT * FROM itens_pedido WHERE chave_item_externa = ?;",
            (chave_item_externa,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Order item {chave_item_externa!r} not found.")

        current = EstadoEstoqueItem(row["estado_estoque"])
        if current == EstadoEstoqueItem.CANCELADO:
            return self._fetch_order_item(conn, int(row["id"]))

        decision = evaluate_state_transition(current, EstadoEstoqueItem.CANCELADO)
        if decision == "advance":
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = 'CANCELADO',
                    data_evento_efetivo = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (event_iso, now, row["id"]),
            )
            if row["canal"] == CanalLogistico.CASA.value and not row["fora_de_escopo"]:
                pairs = self._expand_order_item_row(conn, row)
                if pairs:
                    self._record_daily_snapshots_in_conn(
                        conn,
                        snapshot_date=ensure_aware_sao_paulo(event_iso).date(),
                        produto_ids=[pid for pid, _ in pairs],
                        fonte="CANCELAMENTO_PEDIDO",
                    )
        return self._fetch_order_item(conn, int(row["id"]))

    def confirm_return(
        self,
        *,
        chave_item_externa: str,
        tipo_retorno: TipoRetorno,
        ocorrido_em: datetime | str,
        motivo: str | None = None,
    ) -> OrderItemRecord:
        """Confirm physical return of a dispatched item as sellable (`VENDA_OK`) or damaged (`AVARIADA`)."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._confirm_return_in_conn(
                    conn,
                    chave_item_externa=chave_item_externa,
                    tipo_retorno=tipo_retorno,
                    ocorrido_em=ocorrido_em,
                    motivo=motivo,
                )
        finally:
            conn.close()

    def record_return_receipt(
        self,
        *,
        item_pedido_id: int,
        produto_id: int,
        tipo_retorno: TipoRetorno,
        quantidade: int,
        ocorrido_em: datetime | str,
        motivo: str | None = None,
    ) -> OrderItemRecord:
        """Confirm full or partial physical return receipt for a specific physical product on an order item."""
        if quantidade <= 0:
            raise ValidationError("A quantidade recebida deve ser maior que zero.")
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()

        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    """
                    SELECT ip.*, ped.numero_venda
                    FROM itens_pedido ip
                    JOIN pedidos ped ON ped.id = ip.pedido_id
                    WHERE ip.id = ?;
                    """,
                    (item_pedido_id,),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Item de pedido {item_pedido_id} não encontrado.")
                if (row["canal"] != "CASA" and row["destino_devolucao"] != "CASA") or row["fora_de_escopo"]:
                    raise StateTransitionError(
                        "Recebimento de devolução em casa aplica-se apenas a pedidos do canal CASA dentro do escopo."
                    )

                current = EstadoEstoqueItem(row["estado_estoque"])
                if current not in (
                    EstadoEstoqueItem.DESPACHADO,
                    EstadoEstoqueItem.ENTREGUE,
                    EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                ):
                    raise StateTransitionError(
                        f"Não é possível registrar recebimento de devolução no estado {current.value}."
                    )

                self._ensure_order_item_components_in_conn(conn, item_pedido_id)
                comp_row = conn.execute(
                    """
                    SELECT * FROM itens_pedido_componentes
                    WHERE item_pedido_id = ? AND produto_id = ?;
                    """,
                    (item_pedido_id, produto_id),
                ).fetchone()
                if comp_row is None:
                    _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
                    if len(member_ids) > 1:
                        placeholders = ",".join("?" for _ in member_ids)
                        comp_row = conn.execute(
                            f"""
                            SELECT * FROM itens_pedido_componentes
                            WHERE item_pedido_id = ?
                              AND produto_id IN ({placeholders})
                              AND (quantidade_total - quantidade_recebida_ok - quantidade_recebida_avariada) > 0
                            ORDER BY id
                            LIMIT 1;
                            """,
                            (item_pedido_id, *member_ids),
                        ).fetchone()
                if comp_row is None:
                    raise NotFoundError("A peça selecionada não faz parte deste pedido.")
                actual_pid = int(comp_row["produto_id"])

                pending = (
                    int(comp_row["quantidade_total"])
                    - int(comp_row["quantidade_recebida_ok"])
                    - int(comp_row["quantidade_recebida_avariada"])
                )
                if quantidade > pending:
                    raise ValidationError(
                        f"A quantidade informada ({quantidade}) supera o saldo pendente de devolução ({pending})."
                    )

                self._apply_component_return_receipt_in_conn(
                    conn,
                    item_pedido_id=item_pedido_id,
                    numero_venda=str(row["numero_venda"]),
                    produto_id=actual_pid,
                    tipo_retorno=tipo_retorno,
                    quantidade=quantidade,
                    occurred_iso=occurred_iso,
                    motivo=motivo,
                    now=now,
                )
                self._refresh_order_item_return_status(conn, item_pedido_id, occurred_iso, now)
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                    produto_ids=[actual_pid],
                    fonte="DEVOLUCAO",
                )
                return self._fetch_order_item(conn, item_pedido_id)
        finally:
            conn.close()

    def _confirm_return_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        chave_item_externa: str,
        tipo_retorno: TipoRetorno,
        ocorrido_em: datetime | str,
        motivo: str | None = None,
    ) -> OrderItemRecord:
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()
        row = conn.execute(
            """
            SELECT ip.*, ped.numero_venda
            FROM itens_pedido ip
            JOIN pedidos ped ON ped.id = ip.pedido_id
            WHERE ip.chave_item_externa = ?;
            """,
            (chave_item_externa,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Order item {chave_item_externa!r} not found.")

        item_id = int(row["id"])
        current = EstadoEstoqueItem(row["estado_estoque"])
        if current == EstadoEstoqueItem.DEVOLVIDO_FINAL:
            if row["tipo_retorno"] == tipo_retorno.value:
                return self._fetch_order_item(conn, item_id)
            raise StateTransitionError(
                f"Order item {chave_item_externa!r} already confirmed return as {row['tipo_retorno'] or 'MISTA'}."
            )

        if current not in (
            EstadoEstoqueItem.DESPACHADO,
            EstadoEstoqueItem.ENTREGUE,
            EstadoEstoqueItem.DEVOLUCAO_ABERTA,
        ):
            raise StateTransitionError(
                f"Cannot confirm physical return for item in state {current.value}."
            )

        if (row["canal"] == "CASA" or row["destino_devolucao"] == "CASA") and not row["fora_de_escopo"]:
            self._ensure_order_item_components_in_conn(conn, item_id)
            comp_rows = conn.execute(
                """
                SELECT * FROM itens_pedido_componentes
                WHERE item_pedido_id = ?
                ORDER BY produto_id;
                """,
                (item_id,),
            ).fetchall()
            for comp in comp_rows:
                pending = (
                    int(comp["quantidade_total"])
                    - int(comp["quantidade_recebida_ok"])
                    - int(comp["quantidade_recebida_avariada"])
                )
                if pending <= 0:
                    continue
                self._apply_component_return_receipt_in_conn(
                    conn,
                    item_pedido_id=item_id,
                    numero_venda=str(row["numero_venda"]),
                    produto_id=int(comp["produto_id"]),
                    tipo_retorno=tipo_retorno,
                    quantidade=pending,
                    occurred_iso=occurred_iso,
                    motivo=motivo,
                    now=now,
                )
            self._refresh_order_item_return_status(conn, item_id, occurred_iso, now)
            if comp_rows:
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                    produto_ids=[int(c["produto_id"]) for c in comp_rows],
                    fonte="DEVOLUCAO",
                )
            return self._fetch_order_item(conn, item_id)

        conn.execute(
            """
            UPDATE itens_pedido
            SET estado_estoque = 'DEVOLVIDO_FINAL',
                retorno_confirmado_em = ?,
                tipo_retorno = ?,
                data_evento_efetivo = ?,
                updated_at = ?
            WHERE id = ?;
            """,
            (occurred_iso, tipo_retorno.value, occurred_iso, now, item_id),
        )
        return self._fetch_order_item(conn, item_id)

    def _apply_component_return_receipt_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        item_pedido_id: int,
        numero_venda: str,
        produto_id: int,
        tipo_retorno: TipoRetorno,
        quantidade: int,
        occurred_iso: str,
        motivo: str | None,
        now: str,
    ) -> int:
        clean_reason = normalize_whitespace(motivo)
        rec_cur = conn.execute(
            """
            INSERT INTO recebimentos_devolucao (
                item_pedido_id, produto_id, tipo_retorno, quantidade,
                recebido_em, motivo, estornado, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?);
            """,
            (
                item_pedido_id,
                produto_id,
                tipo_retorno.value,
                quantidade,
                occurred_iso,
                clean_reason or None,
                now,
            ),
        )
        recebimento_id = int(rec_cur.lastrowid)

        if tipo_retorno == TipoRetorno.VENDA_OK:
            conn.execute(
                """
                UPDATE itens_pedido_componentes
                SET quantidade_recebida_ok = quantidade_recebida_ok + ?
                WHERE item_pedido_id = ? AND produto_id = ?;
                """,
                (quantidade, item_pedido_id, produto_id),
            )
            mov_type = TipoMovimentacao.DEVOLUCAO_CASA_OK
            default_reason = f"Devolução física confirmada em boas condições (Venda {numero_venda})"
        else:
            conn.execute(
                """
                UPDATE itens_pedido_componentes
                SET quantidade_recebida_avariada = quantidade_recebida_avariada + ?
                WHERE item_pedido_id = ? AND produto_id = ?;
                """,
                (quantidade, item_pedido_id, produto_id),
            )
            mov_type = TipoMovimentacao.DEVOLUCAO_AVARIADA
            default_reason = f"Devolução física confirmada com avaria (Venda {numero_venda})"

        self._insert_movement(
            conn,
            produto_id=produto_id,
            tipo=mov_type,
            delta_fisico=quantidade,
            delta_indisponivel=quantidade if tipo_retorno == TipoRetorno.AVARIADA else 0,
            quantidade_contada=None,
            motivo=clean_reason or default_reason,
            referencia_tipo="recebimento_devolucao",
            referencia_id=recebimento_id,
            ocorrido_em=occurred_iso,
        )
        return recebimento_id

    def _refresh_order_item_return_status(
        self,
        conn: sqlite3.Connection,
        item_pedido_id: int,
        occurred_iso: str,
        now: str,
        *,
        reversal_event_iso: str | None = None,
    ) -> None:
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(quantidade_total), 0) AS total,
                COALESCE(SUM(quantidade_recebida_ok), 0) AS ok_qty,
                COALESCE(SUM(quantidade_recebida_avariada), 0) AS av_qty
            FROM itens_pedido_componentes
            WHERE item_pedido_id = ?;
            """,
            (item_pedido_id,),
        ).fetchone()
        total = int(agg["total"]) if agg is not None else 0
        ok_qty = int(agg["ok_qty"]) if agg is not None else 0
        av_qty = int(agg["av_qty"]) if agg is not None else 0
        received = ok_qty + av_qty

        if total > 0 and received >= total:
            if ok_qty > 0 and av_qty == 0:
                tipo_val: str | None = TipoRetorno.VENDA_OK.value
            elif av_qty > 0 and ok_qty == 0:
                tipo_val = TipoRetorno.AVARIADA.value
            else:
                tipo_val = None
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = 'DEVOLVIDO_FINAL',
                    retorno_confirmado_em = ?,
                    tipo_retorno = ?,
                    data_evento_efetivo = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (occurred_iso, tipo_val, occurred_iso, now, item_pedido_id),
            )
            return

        if reversal_event_iso is not None and received == 0:
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = 'DEVOLUCAO_ABERTA',
                    retorno_confirmado_em = NULL,
                    tipo_retorno = NULL,
                    data_evento_efetivo = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (reversal_event_iso, now, item_pedido_id),
            )
        else:
            conn.execute(
                """
                UPDATE itens_pedido
                SET estado_estoque = 'DEVOLUCAO_ABERTA',
                    retorno_confirmado_em = NULL,
                    tipo_retorno = NULL,
                    updated_at = ?
                WHERE id = ?;
                """,
                (now, item_pedido_id),
            )

    # ------------------------------------------------------------------
    # Full Shipments & Official Full Snapshots
    # ------------------------------------------------------------------

    def create_shipment(
        self,
        *,
        codigo: str,
        itens: Sequence[ShipmentItemInput],
        enviada_em: datetime | str,
        observacoes: str | None = None,
    ) -> ShipmentSummary:
        """Send stock from home to Full, deducting home physical stock and opening in-transit."""
        clean_code = normalize_code(codigo)
        if not clean_code:
            raise ValidationError("Informe o código da remessa.")
        if not itens:
            raise ValidationError("Inclua pelo menos uma peça na remessa.")
        sent_iso = format_iso_sao_paulo(enviada_em, field_name="enviada_em")
        now = _now_iso()

        conn = self._connect()
        try:
            with transaction(conn):
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO remessas (codigo, status, enviada_em, observacoes, created_at, updated_at)
                        VALUES (?, 'ABERTA', ?, ?, ?, ?);
                        """,
                        (clean_code, sent_iso, normalize_whitespace(observacoes) or None, now, now),
                    )
                except sqlite3.IntegrityError as exc:
                    raise DuplicateError(f"Já existe uma remessa com o código {clean_code}.") from exc
                remessa_id = int(cur.lastrowid)

                canonical_pids: list[int] = []
                seen_units: set[int] = set()
                for item in itens:
                    if item.quantidade_enviada <= 0:
                        raise ValidationError("Informe uma quantidade maior que zero para cada peça.")
                    product = self._fetch_product(conn, item.produto_id)
                    if product.eh_kit or product.fora_de_escopo or not product.controla_estoque:
                        raise ValidationError(
                            f"A remessa só pode incluir peças com controle de estoque ({product.codigo_interno})."
                        )
                    principal_id, _, group_name, _ = self._stock_unit_info(conn, product.id)
                    if principal_id in seen_units:
                        label = group_name or product.codigo_interno
                        raise ValidationError(f"Peça ou grupo duplicado na mesma remessa ({label}).")
                    seen_units.add(principal_id)
                    canonical_pids.append(principal_id)
                    try:
                        item_cur = conn.execute(
                            """
                            INSERT INTO itens_remessa (remessa_id, produto_id, codigo_ml, quantidade_enviada)
                            VALUES (?, ?, ?, ?);
                            """,
                            (
                                remessa_id,
                                principal_id,
                                normalize_code(item.codigo_ml) or None,
                                item.quantidade_enviada,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ValidationError(
                            f"Produto {product.codigo_interno} duplicado na mesma remessa."
                        ) from exc
                    self._insert_movement(
                        conn,
                        produto_id=principal_id,
                        tipo=TipoMovimentacao.REMESSA_FULL_SAIDA,
                        delta_fisico=-item.quantidade_enviada,
                        delta_indisponivel=0,
                        quantidade_contada=None,
                        motivo=f"Envio de remessa ao Full ({clean_code})",
                        referencia_tipo="item_remessa",
                        referencia_id=int(item_cur.lastrowid),
                        ocorrido_em=sent_iso,
                    )

                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(sent_iso).date(),
                    produto_ids=canonical_pids,
                    fonte="REMESSA_FULL_SAIDA",
                )
                return self._fetch_shipment_summary(conn, remessa_id)
        finally:
            conn.close()

    def record_shipment_receipt(
        self,
        *,
        remessa_id: int,
        produto_id: int,
        tipo: TipoRecebimento,
        quantidade: int,
        recebido_em: datetime | str,
        motivo: str | None = None,
    ) -> ShipmentSummary:
        """Record full/partial Full receipt, store return, or loss clamped to pending transit."""
        if quantidade <= 0:
            raise ValidationError("Informe uma quantidade maior que zero.")
        if tipo == TipoRecebimento.PERDA and (not motivo or not motivo.strip()):
            raise ValidationError("Informe o motivo da perda.")
        received_iso = format_iso_sao_paulo(recebido_em, field_name="recebido_em")
        now = _now_iso()

        conn = self._connect()
        try:
            with transaction(conn):
                rem_row = conn.execute(
                    "SELECT * FROM remessas WHERE id = ?;", (remessa_id,)
                ).fetchone()
                if rem_row is None:
                    raise NotFoundError(f"Remessa {remessa_id} não encontrada.")
                if rem_row["status"] == StatusRemessa.CANCELADA.value:
                    raise StateTransitionError("A remessa está cancelada.")
                if received_iso < rem_row["enviada_em"]:
                    raise ValidationError("A confirmação deve ser na data do envio ou depois.")

                item_row = conn.execute(
                    "SELECT * FROM itens_remessa WHERE remessa_id = ? AND produto_id = ?;",
                    (remessa_id, produto_id),
                ).fetchone()
                if item_row is None:
                    raise NotFoundError(
                        "A peça selecionada não faz parte desta remessa."
                    )

                pending = (
                    int(item_row["quantidade_enviada"])
                    - int(item_row["quantidade_recebida"])
                    - int(item_row["quantidade_retornada"])
                    - int(item_row["quantidade_perdida"])
                )
                if quantidade > pending:
                    raise ValidationError(
                        f"A quantidade informada supera o total em trânsito ({pending})."
                    )

                rec_cur = conn.execute(
                    """
                    INSERT INTO recebimentos (
                        remessa_id, item_remessa_id, tipo, quantidade, recebido_em, motivo, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        remessa_id,
                        item_row["id"],
                        tipo.value,
                        quantidade,
                        received_iso,
                        normalize_whitespace(motivo) or None,
                        now,
                    ),
                )
                recebimento_id = int(rec_cur.lastrowid)

                if tipo == TipoRecebimento.RECEBIMENTO_FULL:
                    conn.execute(
                        "UPDATE itens_remessa SET quantidade_recebida = quantidade_recebida + ? WHERE id = ?;",
                        (quantidade, item_row["id"]),
                    )
                elif tipo == TipoRecebimento.RETORNO_LOJA:
                    conn.execute(
                        "UPDATE itens_remessa SET quantidade_retornada = quantidade_retornada + ? WHERE id = ?;",
                        (quantidade, item_row["id"]),
                    )
                    self._insert_movement(
                        conn,
                        produto_id=produto_id,
                        tipo=TipoMovimentacao.REMESSA_FULL_RETORNO,
                        delta_fisico=quantidade,
                        delta_indisponivel=0,
                        quantidade_contada=None,
                        motivo=normalize_whitespace(motivo) or f"Retorno de remessa {rem_row['codigo']}",
                        referencia_tipo="recebimento",
                        referencia_id=recebimento_id,
                        ocorrido_em=received_iso,
                    )
                else:  # PERDA
                    conn.execute(
                        "UPDATE itens_remessa SET quantidade_perdida = quantidade_perdida + ? WHERE id = ?;",
                        (quantidade, item_row["id"]),
                    )

                self._refresh_shipment_status(conn, remessa_id, now)
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(received_iso).date(),
                    produto_ids=[produto_id],
                    fonte="RECEBIMENTO_REMESSA",
                )
                return self._fetch_shipment_summary(conn, remessa_id)
        finally:
            conn.close()

    def reverse_shipment(
        self,
        *,
        remessa_id: int,
        motivo: str,
        ocorrido_em: datetime | str,
    ) -> list[MovementRecord]:
        """Reverse all dispatch movements of an unsettled shipment and mark it `CANCELADA`."""
        if not motivo or not motivo.strip():
            raise ValidationError("Motivo obrigatório para estornar a remessa.")
        occurred_iso = format_iso_sao_paulo(ocorrido_em, field_name="ocorrido_em")
        now = _now_iso()
        clean_reason = normalize_whitespace(motivo)

        conn = self._connect()
        try:
            with transaction(conn):
                rem = conn.execute(
                    "SELECT * FROM remessas WHERE id = ?;", (remessa_id,)
                ).fetchone()
                if rem is None:
                    raise NotFoundError(f"Remessa {remessa_id} não encontrada.")
                if rem["status"] == StatusRemessa.CANCELADA.value:
                    raise ReversalError(f"Remessa {rem['codigo']} já está cancelada.")

                settled_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantidade_recebida + quantidade_retornada + quantidade_perdida), 0) AS settled
                    FROM itens_remessa
                    WHERE remessa_id = ?;
                    """,
                    (remessa_id,),
                ).fetchone()
                if settled_row is not None and int(settled_row["settled"]) > 0:
                    raise ReversalError(
                        "Não é possível estornar a remessa após registrar recebimento, retorno ou perda."
                    )

                mov_rows = conn.execute(
                    """
                    SELECT m.*
                    FROM itens_remessa ir
                    JOIN movimentacoes m
                      ON m.referencia_tipo = 'item_remessa'
                     AND m.referencia_id = ir.id
                     AND m.tipo = 'REMESSA_FULL_SAIDA'
                    LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                    WHERE ir.remessa_id = ?
                      AND rev.id IS NULL
                    ORDER BY m.id;
                    """,
                    (remessa_id,),
                ).fetchall()
                if not mov_rows:
                    raise ReversalError("Nenhuma movimentação ativa encontrada para esta remessa.")

                reversals: list[MovementRecord] = []
                for mov_row in mov_rows:
                    original = self._row_to_movement(mov_row)
                    delta_f, delta_i = compute_reversal_deltas(
                        original,
                        already_reversed=False,
                        reason=clean_reason,
                    )
                    reversals.append(
                        self._insert_movement(
                            conn,
                            produto_id=original.produto_id,
                            tipo=TipoMovimentacao.ESTORNO,
                            delta_fisico=delta_f,
                            delta_indisponivel=delta_i,
                            quantidade_contada=None,
                            motivo=clean_reason,
                            referencia_tipo="estorno",
                            referencia_id=original.id,
                            estorna_movimentacao_id=original.id,
                            ocorrido_em=occurred_iso,
                        )
                    )

                conn.execute(
                    "UPDATE remessas SET status = 'CANCELADA', updated_at = ? WHERE id = ?;",
                    (now, remessa_id),
                )
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(occurred_iso).date(),
                    produto_ids=[r.produto_id for r in reversals],
                    fonte="ESTORNO_REMESSA",
                )
                return reversals
        finally:
            conn.close()

    def record_full_position_lot(
        self,
        *,
        referencia_em: datetime | str,
        abrangencia: AbrangenciaLoteFull,
        entries: Sequence[FullPositionEntry],
        observacoes: str | None = None,
        importacao_id: int | None = None,
    ) -> int:
        """Persist a dated Full position lot with unique `codigo_ml` balances."""
        conn = self._connect()
        try:
            with transaction(conn):
                lot_id = self._record_full_position_lot_in_conn(
                    conn,
                    referencia_em=referencia_em,
                    abrangencia=abrangencia,
                    entries=entries,
                    observacoes=observacoes,
                    importacao_id=importacao_id,
                )
                self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=ensure_aware_sao_paulo(referencia_em, field_name="referencia_em").date(),
                    produto_ids=None,
                    fonte="LOTE_FULL",
                )
                return lot_id
        finally:
            conn.close()

    def _record_full_position_lot_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        referencia_em: datetime | str,
        abrangencia: AbrangenciaLoteFull,
        entries: Sequence[FullPositionEntry],
        observacoes: str | None = None,
        importacao_id: int | None = None,
    ) -> int:
        ref_iso = format_iso_sao_paulo(referencia_em, field_name="referencia_em")
        now = _now_iso()
        lot_cur = conn.execute(
            """
            INSERT INTO lotes_posicoes_full (
                importacao_id, referencia_em, abrangencia, observacoes, created_at
            ) VALUES (?, ?, ?, ?, ?);
            """,
            (importacao_id, ref_iso, abrangencia.value, normalize_whitespace(observacoes) or None, now),
        )
        lot_id = int(lot_cur.lastrowid)

        for entry in entries:
            code_ml = normalize_code(entry.codigo_ml)
            if not code_ml:
                raise ValidationError("codigo_ml is required in posicoes_full.")
            try:
                conn.execute(
                    """
                    INSERT INTO posicoes_full (
                        lote_id, codigo_ml, produto_id, sku_bruto,
                        aptas_venda, nao_aptas_venda, temporariamente_nao_aptas,
                        entrada_pendente, em_transferencia, devolvidas_comprador, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        lot_id,
                        code_ml,
                        entry.produto_id,
                        normalize_code(entry.sku_bruto) or None,
                        entry.aptas_venda,
                        entry.nao_aptas_venda,
                        entry.temporariamente_nao_aptas,
                        entry.entrada_pendente,
                        entry.em_transferencia,
                        entry.devolvidas_comprador,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateError(
                    f"Duplicate codigo_ml {code_ml!r} in Full lot {lot_id}."
                ) from exc
        return lot_id

    def get_latest_full_positions(self) -> list[FullPositionSnapshot]:
        """Return latest valid Full balance per `codigo_ml` respecting complete vs partial lots."""
        conn = self._connect()
        try:
            return self._get_latest_full_positions_in_conn(conn)
        finally:
            conn.close()

    def get_product_full_positions(self, produto_id: int) -> list[FullPositionSnapshot]:
        conn = self._connect()
        try:
            _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
            member_set = set(member_ids)
            return [
                snap for snap in self._get_official_positions_for_stock(conn)
                if snap.produto_id in member_set
            ]
        finally:
            conn.close()

    def _get_official_positions_for_stock(self, conn: sqlite3.Connection) -> list[FullPositionSnapshot]:
        snapshots = {snap.codigo_ml: snap for snap in self._get_latest_full_positions_in_conn(conn)}
        complete = conn.execute(
            """
            SELECT id, referencia_em FROM lotes_posicoes_full
            WHERE abrangencia = 'completo' ORDER BY referencia_em DESC, id DESC LIMIT 1;
            """
        ).fetchone()
        links = conn.execute(
            """
            SELECT produto_id, valor_identificador FROM vinculos_externos
            WHERE tipo_identificador = 'codigo_ml' AND confirmado = 1 AND fora_de_escopo = 0;
            """
        )
        for product_id, code in links:
            snap = snapshots.get(code)
            if snap is not None:
                if snap.produto_id is None:
                    snapshots[code] = replace(snap, produto_id=product_id)
            elif complete is not None:
                snapshots[code] = FullPositionSnapshot(
                    codigo_ml=code, lote_id=complete["id"], referencia_em=complete["referencia_em"],
                    abrangencia=AbrangenciaLoteFull.COMPLETO, aptas_venda=0, nao_aptas_venda=0,
                    temporariamente_nao_aptas=0, entrada_pendente=0, em_transferencia=0,
                    devolvidas_comprador=0, produto_id=product_id,
                )
        return list(snapshots.values())

    def _get_latest_full_positions_in_conn(
        self, conn: sqlite3.Connection
    ) -> list[FullPositionSnapshot]:
        latest_lot = conn.execute(
            "SELECT * FROM lotes_posicoes_full ORDER BY referencia_em DESC, id DESC LIMIT 1;"
        ).fetchone()
        if latest_lot is None:
            return []

        if latest_lot["abrangencia"] == AbrangenciaLoteFull.COMPLETO.value:
            rows = conn.execute(
                """
                SELECT p.*, l.referencia_em, l.abrangencia
                FROM posicoes_full p
                JOIN lotes_posicoes_full l ON l.id = p.lote_id
                WHERE p.lote_id = ?
                ORDER BY p.codigo_ml;
                """,
                (latest_lot["id"],),
            ).fetchall()
        else:
            latest_complete = conn.execute(
                """
                SELECT id, referencia_em FROM lotes_posicoes_full
                WHERE abrangencia = 'completo'
                ORDER BY referencia_em DESC, id DESC
                LIMIT 1;
                """
            ).fetchone()
            if latest_complete is None:
                rows = conn.execute(
                    """
                    SELECT p.*, l.referencia_em, l.abrangencia
                    FROM posicoes_full p
                    JOIN lotes_posicoes_full l ON l.id = p.lote_id
                    WHERE p.id = (
                        SELECT p2.id
                        FROM posicoes_full p2
                        JOIN lotes_posicoes_full l2 ON l2.id = p2.lote_id
                        WHERE p2.codigo_ml = p.codigo_ml
                        ORDER BY l2.referencia_em DESC, l2.id DESC
                        LIMIT 1
                    )
                    ORDER BY p.codigo_ml;
                    """
                ).fetchall()
            else:
                comp_ref = latest_complete["referencia_em"]
                comp_id = int(latest_complete["id"])
                rows = conn.execute(
                    """
                    SELECT p.*, l.referencia_em, l.abrangencia
                    FROM posicoes_full p
                    JOIN lotes_posicoes_full l ON l.id = p.lote_id
                    WHERE (l.referencia_em > ? OR (l.referencia_em = ? AND l.id >= ?))
                      AND p.id = (
                        SELECT p2.id
                        FROM posicoes_full p2
                        JOIN lotes_posicoes_full l2 ON l2.id = p2.lote_id
                        WHERE p2.codigo_ml = p.codigo_ml
                          AND (l2.referencia_em > ? OR (l2.referencia_em = ? AND l2.id >= ?))
                        ORDER BY l2.referencia_em DESC, l2.id DESC
                        LIMIT 1
                    )
                    ORDER BY p.codigo_ml;
                    """,
                    (comp_ref, comp_ref, comp_id, comp_ref, comp_ref, comp_id),
                ).fetchall()

        excluded_codes = {
            row["valor_identificador"]
            for row in conn.execute(
                """
                SELECT link.valor_identificador
                FROM vinculos_externos link
                LEFT JOIN produtos prod ON prod.id = link.produto_id
                WHERE link.tipo_identificador = 'codigo_ml' AND link.confirmado = 1
                  AND (link.fora_de_escopo = 1 OR prod.fora_de_escopo = 1);
                """
            )
        }
        return [
            FullPositionSnapshot(
                codigo_ml=r["codigo_ml"],
                lote_id=int(r["lote_id"]),
                referencia_em=r["referencia_em"],
                abrangencia=AbrangenciaLoteFull(r["abrangencia"]),
                aptas_venda=int(r["aptas_venda"]),
                nao_aptas_venda=int(r["nao_aptas_venda"]),
                temporariamente_nao_aptas=int(r["temporariamente_nao_aptas"]),
                entrada_pendente=int(r["entrada_pendente"]),
                em_transferencia=int(r["em_transferencia"]),
                devolvidas_comprador=int(r["devolvidas_comprador"]),
                produto_id=int(r["produto_id"]) if r["produto_id"] is not None else None,
            )
            for r in rows if r["codigo_ml"] not in excluded_codes
        ]

    # ------------------------------------------------------------------
    # Queries & Explanations
    # ------------------------------------------------------------------

    def get_stock_balance(self, produto_id: int) -> StockBalance:
        """Compute physical, reserved (derived from active CASA items), damaged, available, and Full transit."""
        conn = self._connect()
        try:
            conn.execute("BEGIN;")
            product = self._fetch_product(conn, produto_id)
            return self._compute_stock_balance(conn, product)
        finally:
            conn.close()

    def list_reserving_orders(self, produto_id: int) -> list[dict[str, object]]:
        """Return active CASA `RESERVADO` order items reserving units of `produto_id` (or its group)."""
        conn = self._connect()
        try:
            self._fetch_product(conn, produto_id)
            _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
            member_set = set(member_ids)
            rows = conn.execute(
                """
                SELECT ip.*, ped.numero_venda, ped.data_venda
                FROM itens_pedido ip
                JOIN pedidos ped ON ped.id = ip.pedido_id
                WHERE ip.canal = 'CASA'
                  AND ip.estado_estoque = 'RESERVADO'
                  AND ip.fora_de_escopo = 0
                ORDER BY ped.data_venda, ip.id;
                """
            ).fetchall()
            matches: list[dict[str, object]] = []
            for r in rows:
                expanded = dict(self._expand_order_item_row(conn, r))
                qty = sum(q for comp_pid, q in expanded.items() if comp_pid in member_set)
                if qty > 0:
                    matches.append(
                        {
                            "numero_venda": r["numero_venda"],
                            "chave_item_externa": r["chave_item_externa"],
                            "data_venda": r["data_venda"],
                            "quantidade_reservada": qty,
                            "pertence_a_kit": bool(r["pertence_a_kit"]),
                        }
                    )
            return matches
        finally:
            conn.close()

    def list_movements(self, produto_id: int | None = None) -> list[MovementRecord]:
        """List movements chronologically."""
        conn = self._connect()
        try:
            if produto_id is None:
                rows = conn.execute(
                    "SELECT * FROM movimentacoes ORDER BY ocorrido_em, id;"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM movimentacoes WHERE produto_id = ? ORDER BY ocorrido_em, id;",
                    (produto_id,),
                ).fetchall()
            return [self._row_to_movement(r) for r in rows]
        finally:
            conn.close()

    def list_pendencias(self, status: StatusPendencia | None = None) -> list[dict[str, object]]:
        """List pending alerts/items (e.g. negative stock visibility alerts)."""
        conn = self._connect()
        try:
            if status is None:
                rows = conn.execute("SELECT * FROM pendencias ORDER BY id;").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pendencias WHERE status = ? ORDER BY id;",
                    (status.value,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def explain_stock(self, produto_id: int) -> StockExplanation:
        """Explain physical changes from opening or latest physical count up to the current balance."""
        conn = self._connect()
        try:
            product = self._fetch_product(conn, produto_id)
            principal_id, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
            anchor_prod = product if principal_id == product.id else self._fetch_product(conn, principal_id)
            balance = self._compute_stock_balance(conn, anchor_prod)
            placeholders = ",".join("?" for _ in member_ids)
            rows = conn.execute(
                f"""
                SELECT * FROM movimentacoes
                WHERE produto_id IN ({placeholders})
                ORDER BY ocorrido_em, id;
                """,
                tuple(member_ids),
            ).fetchall()

            anchor_idx = 0
            for idx, r in enumerate(rows):
                if r["tipo"] in (TipoMovimentacao.ABERTURA.value, TipoMovimentacao.AJUSTE_CONTAGEM.value):
                    anchor_idx = idx

            if not rows:
                return StockExplanation(
                    produto_id=anchor_prod.id,
                    codigo_interno=anchor_prod.codigo_interno,
                    desde_em=None,
                    saldo_inicial=0,
                    deltas_por_tipo={},
                    saldo_atual=balance.fisico,
                    reservado_atual=balance.reservado,
                    indisponivel_atual=balance.indisponivel,
                    disponivel_atual=balance.disponivel,
                    em_transito_full=balance.em_transito_full,
                )

            anchor = rows[anchor_idx]
            saldo_inicial = sum(int(r["delta_fisico"]) for r in rows[: anchor_idx + 1])
            deltas: dict[str, int] = defaultdict(int)
            for r in rows[anchor_idx + 1 :]:
                deltas[str(r["tipo"])] += int(r["delta_fisico"])

            return StockExplanation(
                produto_id=anchor_prod.id,
                codigo_interno=anchor_prod.codigo_interno,
                desde_em=str(anchor["ocorrido_em"]),
                saldo_inicial=saldo_inicial,
                deltas_por_tipo=dict(deltas),
                saldo_atual=balance.fisico,
                reservado_atual=balance.reservado,
                indisponivel_atual=balance.indisponivel,
                disponivel_atual=balance.disponivel,
                em_transito_full=balance.em_transito_full,
            )
        finally:
            conn.close()

    @staticmethod
    def format_stock_explanation_text(explanation: StockExplanation) -> str:
        """Format a clear Portuguese breakdown like `10 no início − 2 vendas − 2 envios = 6 em casa`."""
        labels = {
            TipoMovimentacao.VENDA_LOJA_DESPACHO.value: ("venda", "vendas"),
            TipoMovimentacao.REMESSA_FULL_SAIDA.value: ("envio ao Full", "envios ao Full"),
            TipoMovimentacao.REMESSA_FULL_RETORNO.value: ("retorno de remessa", "retornos de remessa"),
            TipoMovimentacao.ENTRADA_COMPRA.value: ("compra", "compras"),
            TipoMovimentacao.DEVOLUCAO_CASA_OK.value: ("devolução boa", "devoluções boas"),
            TipoMovimentacao.DEVOLUCAO_AVARIADA.value: ("devolução avariada", "devoluções avariadas"),
            TipoMovimentacao.RETIRADA_FULL_CASA.value: ("retirada do Full", "retiradas do Full"),
            TipoMovimentacao.ESTORNO.value: ("estorno", "estornos"),
            TipoMovimentacao.ABERTURA.value: ("abertura", "aberturas"),
            TipoMovimentacao.AJUSTE_CONTAGEM.value: ("ajuste", "ajustes"),
        }
        parts = [f"{explanation.saldo_inicial} no início"]
        for tipo, delta in explanation.deltas_por_tipo.items():
            if delta == 0:
                continue
            singular, plural = labels.get(tipo, (tipo.lower(), tipo.lower()))
            mag = abs(delta)
            noun = singular if mag == 1 else plural
            sign = "+" if delta > 0 else "−"
            parts.append(f"{sign} {mag} {noun}")
        return f"{' '.join(parts)} = {explanation.saldo_atual} em casa"

    def get_product(self, produto_id: int) -> Product:
        """Fetch a single product by ID."""
        conn = self._connect()
        try:
            return self._fetch_product(conn, produto_id)
        finally:
            conn.close()

    def list_products(
        self,
        *,
        query: str | None = None,
        include_inactive: bool = False,
        include_kits: bool = False,
        include_oos: bool = False,
    ) -> list[Product]:
        """List catalog products filtered by visibility flags and optional search query."""
        conn = self._connect()
        try:
            if self._has_table(conn, "grupos_produtos"):
                rows = conn.execute(
                    """
                    SELECT p.*, g.nome AS grupo_nome
                    FROM produtos p
                    LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                    ORDER BY p.modelo, p.nome, p.cor, p.tamanho, p.id;
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM produtos ORDER BY modelo, nome, cor, tamanho, id;"
                ).fetchall()
            q_fold = strip_accents(normalize_whitespace(query)).casefold()
            result: list[Product] = []
            for row in rows:
                prod = self._row_to_product(row)
                if not include_inactive and not prod.ativo:
                    continue
                if not include_kits and prod.eh_kit:
                    continue
                if not include_oos and prod.fora_de_escopo:
                    continue
                if q_fold:
                    haystack = strip_accents(
                        " ".join(
                            part
                            for part in (
                                prod.codigo_interno,
                                prod.nome,
                                prod.grupo_nome,
                                prod.modelo,
                                prod.cor,
                                prod.tamanho,
                            )
                            if part
                        )
                    ).casefold()
                    if q_fold not in haystack:
                        continue
                result.append(prod)
            return result
        finally:
            conn.close()

    def _list_stock_unit_products_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        include_inactive: bool = False,
        include_kits: bool = False,
    ) -> list[Product]:
        groups_by_id, members_by_group, _ = self._load_groups_map(conn)
        if self._has_table(conn, "grupos_produtos"):
            rows = conn.execute(
                """
                SELECT p.*, g.nome AS grupo_nome
                FROM produtos p
                LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                ORDER BY p.modelo, p.nome, p.cor, p.tamanho, p.id;
                """
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM produtos ORDER BY modelo, nome, cor, tamanho, id;"
            ).fetchall()

        all_prods = [self._row_to_product(r) for r in rows]
        by_id = {p.id: p for p in all_prods}
        units: list[Product] = []

        for gid, grow in groups_by_id.items():
            if not include_inactive and not bool(grow["ativo"]):
                continue
            principal_id = int(grow["produto_principal_id"])
            principal = by_id.get(principal_id) or (
                members_by_group[gid][0] if members_by_group.get(gid) else None
            )
            if principal is not None:
                units.append(self._make_group_product_view(principal, grow))

        for prod in all_prods:
            if prod.fora_de_escopo or not prod.controla_estoque:
                continue
            if prod.eh_kit and not include_kits:
                continue
            if prod.grupo_id is not None:
                continue
            if not include_inactive and not prod.ativo:
                continue
            units.append(prod)

        units.sort(key=lambda p: (strip_accents(p.nome).casefold(), p.id))
        return units

    def list_stock_units(
        self, *, include_inactive: bool = False, include_kits: bool = False
    ) -> list[Product]:
        """Return tracked stock units: grouped products once by group name, plus ungrouped products."""
        conn = self._connect()
        try:
            return self._list_stock_unit_products_in_conn(
                conn, include_inactive=include_inactive, include_kits=include_kits
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Product Groups & Renaming
    # ------------------------------------------------------------------

    def _fetch_product_group(self, conn: sqlite3.Connection, grupo_id: int) -> ProductGroup:
        if not self._has_table(conn, "grupos_produtos"):
            raise NotFoundError(f"Grupo {grupo_id} não encontrado.")
        row = conn.execute("SELECT * FROM grupos_produtos WHERE id = ?;", (grupo_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Grupo {grupo_id} não encontrado.")
        member_rows = conn.execute(
            """
            SELECT p.*, g.nome AS grupo_nome
            FROM produtos p
            JOIN grupos_produtos g ON g.id = p.grupo_id
            WHERE p.grupo_id = ?
            ORDER BY p.nome COLLATE NOCASE, p.id;
            """,
            (grupo_id,),
        ).fetchall()
        return ProductGroup(
            id=int(row["id"]),
            nome=str(row["nome"]),
            produto_principal_id=int(row["produto_principal_id"]),
            ativo=bool(row["ativo"]),
            observacoes=row["observacoes"],
            members=tuple(self._row_to_product(r) for r in member_rows),
        )

    def list_product_groups(self) -> list[ProductGroup]:
        """List all home-stock product groups with their member products."""
        conn = self._connect()
        try:
            if not self._has_table(conn, "grupos_produtos"):
                return []
            groups_by_id, members_by_group, _ = self._load_groups_map(conn)
            return [
                ProductGroup(
                    id=gid,
                    nome=str(grow["nome"]),
                    produto_principal_id=int(grow["produto_principal_id"]),
                    ativo=bool(grow["ativo"]),
                    observacoes=grow["observacoes"],
                    members=tuple(members_by_group.get(gid, [])),
                )
                for gid, grow in groups_by_id.items()
            ]
        finally:
            conn.close()

    def list_ungrouped_products(self, *, include_inactive: bool = True) -> list[Product]:
        """List tracked physical products not currently belonging to any group."""
        conn = self._connect()
        try:
            if not self._has_table(conn, "grupos_produtos"):
                return self.list_products(
                    include_inactive=include_inactive, include_kits=False, include_oos=False
                )
            active_clause = "" if include_inactive else "AND p.ativo = 1"
            rows = conn.execute(
                f"""
                SELECT p.*, NULL AS grupo_nome
                FROM produtos p
                WHERE p.eh_kit = 0
                  AND p.controla_estoque = 1
                  AND p.fora_de_escopo = 0
                  AND p.grupo_id IS NULL
                  {active_clause}
                ORDER BY p.ativo DESC, p.nome COLLATE NOCASE, p.id;
                """
            ).fetchall()
            return [self._row_to_product(r) for r in rows]
        finally:
            conn.close()

    def create_product_group(
        self,
        *,
        nome: str,
        produto_ids: Sequence[int],
        estoque_inicial: int | None = None,
    ) -> tuple[ProductGroup, bool]:
        """Create a product group unifying home stock for selected tracked physical products."""
        clean_name = normalize_whitespace(nome)
        if not clean_name:
            raise ValidationError("Informe o nome do grupo.")
        unique_ids = sorted({int(pid) for pid in produto_ids})
        if not unique_ids:
            raise ValidationError("Selecione pelo menos um produto para o grupo.")
        if any(pid <= 0 for pid in unique_ids):
            raise ValidationError("Identificador de produto inválido.")
        if estoque_inicial is not None and (isinstance(estoque_inicial, bool) or estoque_inicial < 0):
            raise ValidationError("O estoque em casa deve ser um número inteiro a partir de zero.")

        now = _now_iso()
        conn = self._connect()
        try:
            with transaction(conn):
                dup = conn.execute(
                    "SELECT id FROM grupos_produtos WHERE nome = ? COLLATE NOCASE;",
                    (clean_name,),
                ).fetchone()
                if dup is not None:
                    raise ValidationError(f"Já existe um grupo chamado “{clean_name}”.")

                for pid in unique_ids:
                    prod = self._fetch_product(conn, pid)
                    if prod.eh_kit or prod.fora_de_escopo or not prod.controla_estoque:
                        raise ValidationError(
                            f"Apenas peças físicas controladas podem entrar em grupos ({prod.nome})."
                        )
                    if prod.grupo_id is not None:
                        raise ValidationError(
                            f"A peça “{prod.nome}” já pertence a outro grupo."
                        )

                placeholders = ",".join("?" for _ in unique_ids)
                counted_count = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(DISTINCT produto_id) FROM movimentacoes
                        WHERE produto_id IN ({placeholders})
                          AND tipo IN ('ABERTURA', 'AJUSTE_CONTAGEM');
                        """,
                        tuple(unique_ids),
                    ).fetchone()[0]
                )
                had_multiple_counts = counted_count > 1

                principal_id = min(unique_ids)
                cur = conn.execute(
                    """
                    INSERT INTO grupos_produtos (
                        nome, produto_principal_id, ativo, observacoes, created_at, updated_at
                    ) VALUES (?, ?, 1, NULL, ?, ?);
                    """,
                    (clean_name, principal_id, now, now),
                )
                group_id = int(cur.lastrowid)
                conn.execute(
                    f"""
                    UPDATE produtos SET grupo_id = ?, ativo = 1, updated_at = ?
                    WHERE id IN ({placeholders});
                    """,
                    (group_id, now, *unique_ids),
                )
                obs_rows = conn.execute(
                    f"SELECT id, observacoes FROM produtos WHERE id IN ({placeholders});",
                    tuple(unique_ids),
                ).fetchall()
                for row in obs_rows:
                    if MANUAL_UNGROUP_MARKER in (row["observacoes"] or ""):
                        conn.execute(
                            "UPDATE produtos SET observacoes = ? WHERE id = ?;",
                            (_clear_manual_ungroup_obs(row["observacoes"]), int(row["id"])),
                        )

                if estoque_inicial is not None:
                    if not conn.execute(
                        "SELECT 1 FROM configuracoes WHERE abertura_em IS NOT NULL;"
                    ).fetchone():
                        raise ValidationError(
                            "Salve a abertura inicial antes de definir o estoque ao criar o grupo."
                        )
                    self._record_physical_count_in_conn(
                        conn,
                        produto_id=principal_id,
                        quantidade_contada=estoque_inicial,
                        motivo=f"Contagem ao criar grupo {clean_name}",
                        occurred_iso=now,
                    )
                    had_multiple_counts = False

                return self._fetch_product_group(conn, group_id), had_multiple_counts
        finally:
            conn.close()

    def rename_product_group(self, *, grupo_id: int, nome: str) -> ProductGroup:
        """Rename an existing product group."""
        clean_name = normalize_whitespace(nome)
        if not clean_name:
            raise ValidationError("Informe o novo nome do grupo.")
        conn = self._connect()
        try:
            with transaction(conn):
                self._fetch_product_group(conn, grupo_id)
                dup = conn.execute(
                    "SELECT id FROM grupos_produtos WHERE nome = ? COLLATE NOCASE AND id != ?;",
                    (clean_name, grupo_id),
                ).fetchone()
                if dup is not None:
                    raise ValidationError(f"Já existe outro grupo chamado “{clean_name}”.")
                conn.execute(
                    "UPDATE grupos_produtos SET nome = ?, updated_at = ? WHERE id = ?;",
                    (clean_name, _now_iso(), grupo_id),
                )
                return self._fetch_product_group(conn, grupo_id)
        finally:
            conn.close()

    def add_product_to_group(self, *, grupo_id: int, produto_id: int) -> tuple[ProductGroup, bool]:
        """Add an ungrouped tracked physical product to an existing group."""
        conn = self._connect()
        try:
            with transaction(conn):
                group = self._fetch_product_group(conn, grupo_id)
                prod = self._fetch_product(conn, produto_id)
                if prod.eh_kit or prod.fora_de_escopo or not prod.controla_estoque:
                    raise ValidationError(
                        f"Apenas peças físicas controladas podem entrar em grupos ({prod.nome})."
                    )
                if prod.grupo_id is not None:
                    raise ValidationError(f"A peça “{prod.nome}” já pertence a um grupo.")

                existing_ids = [m.id for m in group.members]
                group_counted = False
                if existing_ids:
                    placeholders = ",".join("?" for _ in existing_ids)
                    group_counted = bool(
                        conn.execute(
                            f"""
                            SELECT 1 FROM movimentacoes
                            WHERE produto_id IN ({placeholders})
                              AND tipo IN ('ABERTURA', 'AJUSTE_CONTAGEM')
                            LIMIT 1;
                            """,
                            tuple(existing_ids),
                        ).fetchone()
                    )
                new_counted = bool(
                    conn.execute(
                        """
                        SELECT 1 FROM movimentacoes
                        WHERE produto_id = ?
                          AND tipo IN ('ABERTURA', 'AJUSTE_CONTAGEM')
                        LIMIT 1;
                        """,
                        (produto_id,),
                    ).fetchone()
                )
                now = _now_iso()
                obs_row = conn.execute(
                    "SELECT observacoes FROM produtos WHERE id = ?;", (produto_id,)
                ).fetchone()
                raw_obs = obs_row["observacoes"] if obs_row is not None else None
                new_obs = (
                    _clear_manual_ungroup_obs(raw_obs)
                    if MANUAL_UNGROUP_MARKER in (raw_obs or "")
                    else raw_obs
                )
                conn.execute(
                    "UPDATE produtos SET grupo_id = ?, ativo = ?, observacoes = ?, updated_at = ? WHERE id = ?;",
                    (grupo_id, int(group.ativo), new_obs, now, produto_id),
                )
                return self._fetch_product_group(conn, grupo_id), (group_counted and new_counted)
        finally:
            conn.close()

    def remove_product_from_group(
        self, *, grupo_id: int, produto_id: int
    ) -> tuple[ProductGroup | None, bool]:
        """Detach a member from a group, deleting the group if empty or reassigning its principal anchor."""
        conn = self._connect()
        try:
            with transaction(conn):
                group = self._fetch_product_group(conn, grupo_id)
                prod = self._fetch_product(conn, produto_id)
                if prod.grupo_id != grupo_id:
                    raise ValidationError(f"A peça “{prod.nome}” não pertence ao grupo “{group.nome}”.")

                member_ids = [m.id for m in group.members]
                placeholders = ",".join("?" for _ in member_ids)
                had_movements = bool(
                    member_ids
                    and conn.execute(
                        f"SELECT 1 FROM movimentacoes WHERE produto_id IN ({placeholders}) LIMIT 1;",
                        tuple(member_ids),
                    ).fetchone()
                )
                now = _now_iso()
                obs_row = conn.execute(
                    "SELECT observacoes FROM produtos WHERE id = ?;", (produto_id,)
                ).fetchone()
                marked_obs = _mark_manual_ungroup_obs(
                    obs_row["observacoes"] if obs_row is not None else None
                )
                remaining = [mid for mid in member_ids if mid != produto_id]
                if not remaining:
                    conn.execute(
                        "UPDATE produtos SET grupo_id = NULL, observacoes = ?, updated_at = ? WHERE id = ?;",
                        (marked_obs, now, produto_id),
                    )
                    conn.execute("DELETE FROM grupos_produtos WHERE id = ?;", (grupo_id,))
                    return None, had_movements

                if group.produto_principal_id == produto_id:
                    conn.execute(
                        "UPDATE grupos_produtos SET produto_principal_id = ?, updated_at = ? WHERE id = ?;",
                        (min(remaining), now, grupo_id),
                    )
                conn.execute(
                    "UPDATE produtos SET grupo_id = NULL, observacoes = ?, updated_at = ? WHERE id = ?;",
                    (marked_obs, now, produto_id),
                )
                return self._fetch_product_group(conn, grupo_id), had_movements
        finally:
            conn.close()

    def delete_product_group(self, *, grupo_id: int) -> str:
        """Dissolve a product group cleanly without deleting any member products or history."""
        conn = self._connect()
        try:
            with transaction(conn):
                group = self._fetch_product_group(conn, grupo_id)
                now = _now_iso()
                member_rows = conn.execute(
                    "SELECT id, observacoes FROM produtos WHERE grupo_id = ?;",
                    (grupo_id,),
                ).fetchall()
                for row in member_rows:
                    conn.execute(
                        "UPDATE produtos SET grupo_id = NULL, observacoes = ?, updated_at = ? WHERE id = ?;",
                        (_mark_manual_ungroup_obs(row["observacoes"]), now, int(row["id"])),
                    )
                conn.execute("DELETE FROM grupos_produtos WHERE id = ?;", (grupo_id,))
                return group.nome
        finally:
            conn.close()

    def rename_product(self, *, produto_id: int, nome: str) -> Product:
        """Rename a tracked physical product."""
        clean_name = normalize_whitespace(nome)
        if not clean_name:
            raise ValidationError("Informe o novo nome da peça.")
        conn = self._connect()
        try:
            with transaction(conn):
                prod = self._fetch_product(conn, produto_id)
                if prod.eh_kit or prod.fora_de_escopo or not prod.controla_estoque:
                    raise ValidationError("Apenas peças físicas controladas podem ser renomeadas aqui.")
                conn.execute(
                    "UPDATE produtos SET nome = ?, updated_at = ? WHERE id = ?;",
                    (clean_name, _now_iso(), produto_id),
                )
                return self._fetch_product(conn, produto_id)
        finally:
            conn.close()

    @staticmethod
    def _group_modelo_bucket(modelo: str | None, nome: str | None) -> str:
        clean_modelo = normalize_whitespace(modelo)
        fold_modelo = strip_accents(clean_modelo).casefold()
        fold_nome = strip_accents(normalize_whitespace(nome)).casefold()
        if "legging" in fold_modelo or (fold_modelo in {"", "calca"} and "legging" in fold_nome):
            return "Calça Legging"
        if fold_modelo in {"", "calca"}:
            return "Calça Legging"
        return clean_modelo

    def _build_variant_suggestions_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        include_inactive: bool,
        auto_eligible_only: bool,
        target_produto_ids: set[int] | None = None,
    ) -> list[dict[str, object]]:
        if not self._has_table(conn, "grupos_produtos"):
            return []

        active_clause = "" if include_inactive else "AND p.ativo = 1"
        ungrouped_rows = conn.execute(
            f"""
            SELECT p.*, NULL AS grupo_nome
            FROM produtos p
            WHERE p.eh_kit = 0
              AND p.controla_estoque = 1
              AND p.fora_de_escopo = 0
              AND p.grupo_id IS NULL
              {active_clause}
            ORDER BY p.ativo DESC, p.nome COLLATE NOCASE, p.id;
            """
        ).fetchall()
        obs_by_pid = {int(r["id"]): r["observacoes"] for r in ungrouped_rows}
        ungrouped = [self._row_to_product(r) for r in ungrouped_rows]
        if auto_eligible_only:
            ungrouped = [
                p
                for p in ungrouped
                if _is_report_auto_group_eligible(p, obs_by_pid.get(p.id))
            ]
        if not ungrouped:
            return []

        groups_by_id, members_by_group, _ = self._load_groups_map(conn)
        counted_pids = {
            int(r[0])
            for r in conn.execute(
                "SELECT DISTINCT produto_id FROM movimentacoes WHERE tipo IN ('ABERTURA', 'AJUSTE_CONTAGEM');"
            ).fetchall()
        }

        used_names = {
            normalize_whitespace(grow["nome"]).casefold() for grow in groups_by_id.values()
        }
        existing_by_key: dict[tuple[str, str, str], tuple[int, str, bool]] = {}
        existing_group_counted: dict[int, bool] = {}
        for gid, grow in groups_by_id.items():
            members_g = members_by_group.get(gid, [])
            existing_group_counted[gid] = any(m.id in counted_pids for m in members_g)
            variant_keys = {
                (
                    strip_accents(self._group_modelo_bucket(m.modelo, m.nome)).casefold(),
                    strip_accents(normalize_whitespace(m.cor)).casefold(),
                    normalize_whitespace(m.tamanho).upper(),
                )
                for m in members_g
                if normalize_whitespace(m.cor) and normalize_whitespace(m.tamanho)
            }
            if len(variant_keys) == 1:
                existing_by_key.setdefault(
                    next(iter(variant_keys)),
                    (gid, str(grow["nome"]), bool(grow["ativo"])),
                )

        buckets: dict[tuple[str, str, str], list[Product]] = defaultdict(list)
        bucket_labels: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        for prod in ungrouped:
            raw_cor = normalize_whitespace(prod.cor)
            raw_tam = normalize_whitespace(prod.tamanho).upper()
            if not raw_cor or not raw_tam:
                continue
            modelo_label = self._group_modelo_bucket(prod.modelo, prod.nome)
            key_tuple = (
                strip_accents(modelo_label).casefold(),
                strip_accents(raw_cor).casefold(),
                raw_tam,
            )
            buckets[key_tuple].append(prod)
            prev = bucket_labels.get(key_tuple)
            cor_label = format_color_label(raw_cor)
            if prev is None or (prev[1].isascii() and not cor_label.isascii()):
                bucket_labels[key_tuple] = (modelo_label, cor_label, raw_tam)

        suggestions: list[dict[str, object]] = []
        for key_tuple, members in sorted(
            buckets.items(),
            key=lambda kv: (kv[0][1], size_sort_key(kv[0][2]), kv[0][0]),
        ):
            if target_produto_ids is not None and not any(
                m.id in target_produto_ids for m in members
            ):
                continue

            modelo_label, cor_label, size_label = bucket_labels[key_tuple]
            existing_group = existing_by_key.get(key_tuple)
            if existing_group is not None and target_produto_ids is not None:
                members = [m for m in members if m.id in target_produto_ids]
                if not members:
                    continue

            members_sorted = sorted(members, key=lambda p: (not p.ativo, p.id))
            member_ids = [m.id for m in members_sorted]
            counted_members = sum(1 for m in members_sorted if m.id in counted_pids)
            all_optout = all(
                MANUAL_UNGROUP_MARKER in (obs_by_pid.get(m.id) or "") for m in members_sorted
            )

            if existing_group is not None:
                gid, gname, g_ativo = existing_group
                suggestions.append(
                    {
                        "key": f"add:{gid}:{key_tuple[1]}:{size_label}",
                        "action": "adicionar",
                        "nome": gname,
                        "existing_group_id": gid,
                        "existing_group_nome": gname,
                        "existing_group_ativo": g_ativo,
                        "modelo": modelo_label,
                        "cor": cor_label,
                        "color_key": key_tuple[1],
                        "tamanho": size_label,
                        "members": members_sorted,
                        "produto_ids": member_ids,
                        "has_multiple_counts": (
                            existing_group_counted.get(gid, False) and counted_members > 0
                        )
                        or counted_members > 1,
                        "all_manually_ungrouped": all_optout,
                    }
                )
            elif len(members_sorted) >= 2:
                base_name = f"{modelo_label} {cor_label} {size_label}"
                chosen_name = base_name
                suffix = 2
                while chosen_name.casefold() in used_names:
                    chosen_name = f"{base_name} ({suffix})"
                    suffix += 1
                used_names.add(chosen_name.casefold())
                suggestions.append(
                    {
                        "key": f"new:{key_tuple[0]}:{key_tuple[1]}:{size_label}",
                        "action": "criar",
                        "nome": chosen_name,
                        "existing_group_id": None,
                        "existing_group_nome": None,
                        "existing_group_ativo": True,
                        "modelo": modelo_label,
                        "cor": cor_label,
                        "color_key": key_tuple[1],
                        "tamanho": size_label,
                        "members": members_sorted,
                        "produto_ids": member_ids,
                        "has_multiple_counts": counted_members > 1,
                        "all_manually_ungrouped": all_optout,
                    }
                )

        suggestions.sort(
            key=lambda s: (
                str(s["color_key"]),
                size_sort_key(str(s["tamanho"])),
                str(s["nome"]).casefold(),
            )
        )
        return suggestions

    def suggest_product_groups(self) -> list[dict[str, object]]:
        """Suggest unified product groups by `(modelo, cor, tamanho)` for ungrouped pieces."""
        conn = self._connect()
        try:
            return self._build_variant_suggestions_in_conn(
                conn,
                include_inactive=True,
                auto_eligible_only=False,
            )
        finally:
            conn.close()

    def _auto_group_report_products_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        target_produto_ids: set[int] | None = None,
    ) -> dict[str, int]:
        """Automatically create or extend `(modelo, cor, tamanho)` groups for REL- pieces when safe."""
        suggestions = self._build_variant_suggestions_in_conn(
            conn,
            include_inactive=False,
            auto_eligible_only=True,
            target_produto_ids=target_produto_ids,
        )
        grupos_criados = 0
        pecas_adicionadas = 0
        pecas_unificadas = 0
        ignorados_multiplas_contagens = 0
        now = _now_iso()

        for s in suggestions:
            if s["has_multiple_counts"]:
                ignorados_multiplas_contagens += 1
                continue
            member_ids = [int(pid) for pid in s["produto_ids"]]  # type: ignore[attr-defined]
            placeholders = ",".join("?" for _ in member_ids)
            if s["action"] == "adicionar":
                gid = int(s["existing_group_id"])  # type: ignore[arg-type]
                g_ativo = 1 if s["existing_group_ativo"] else 0
                conn.execute(
                    f"""
                    UPDATE produtos SET grupo_id = ?, ativo = ?, updated_at = ?
                    WHERE id IN ({placeholders});
                    """,
                    (gid, g_ativo, now, *member_ids),
                )
                pecas_adicionadas += len(member_ids)
                pecas_unificadas += len(member_ids)
            else:
                principal_id = min(member_ids)
                cur = conn.execute(
                    """
                    INSERT INTO grupos_produtos (
                        nome, produto_principal_id, ativo, observacoes, created_at, updated_at
                    ) VALUES (?, ?, 1, NULL, ?, ?);
                    """,
                    (str(s["nome"]), principal_id, now, now),
                )
                group_id = int(cur.lastrowid)
                conn.execute(
                    f"""
                    UPDATE produtos SET grupo_id = ?, ativo = 1, updated_at = ?
                    WHERE id IN ({placeholders});
                    """,
                    (group_id, now, *member_ids),
                )
                grupos_criados += 1
                pecas_unificadas += len(member_ids)

        return {
            "grupos_criados": grupos_criados,
            "pecas_adicionadas": pecas_adicionadas,
            "pecas_unificadas": pecas_unificadas,
            "ignorados_multiplas_contagens": ignorados_multiplas_contagens,
        }

    def auto_group_report_products(
        self, *, target_produto_ids: set[int] | None = None
    ) -> dict[str, int]:
        """Automatically group ungrouped report leggings sharing `(modelo, cor, tamanho)` when safe."""
        conn = self._connect()
        try:
            with transaction(conn):
                return self._auto_group_report_products_in_conn(
                    conn, target_produto_ids=target_produto_ids
                )
        finally:
            conn.close()

    def apply_suggested_product_groups(
        self,
        *,
        keys: Sequence[str] | None = None,
        exclude_manual_optout: bool = False,
    ) -> dict[str, int]:
        """Apply all, pending, or selected suggested product groups."""
        suggestions = self.suggest_product_groups()
        if keys is not None:
            wanted = {str(k).strip() for k in keys if str(k).strip()}
            suggestions = [s for s in suggestions if s["key"] in wanted]
        elif exclude_manual_optout:
            suggestions = [s for s in suggestions if not s.get("all_manually_ungrouped")]

        grupos_criados = 0
        pecas_adicionadas = 0
        pecas_unificadas = 0
        avisos_multiplas_contagens = 0

        for s in suggestions:
            if s["action"] == "criar":
                _, had_mult = self.create_product_group(
                    nome=str(s["nome"]),
                    produto_ids=list(s["produto_ids"]),  # type: ignore[arg-type]
                )
                grupos_criados += 1
                pecas_unificadas += len(s["produto_ids"])  # type: ignore[arg-type]
                if had_mult:
                    avisos_multiplas_contagens += 1
            else:
                gid = int(s["existing_group_id"])  # type: ignore[arg-type]
                for pid in s["produto_ids"]:  # type: ignore[attr-defined]
                    _, had_mult = self.add_product_to_group(grupo_id=gid, produto_id=int(pid))
                    pecas_adicionadas += 1
                    pecas_unificadas += 1
                    if had_mult:
                        avisos_multiplas_contagens += 1

        return {
            "grupos_criados": grupos_criados,
            "pecas_adicionadas": pecas_adicionadas,
            "pecas_unificadas": pecas_unificadas,
            "avisos_multiplas_contagens": avisos_multiplas_contagens,
        }

    def list_stock_overview(
        self, query: str | None = None, *, include_inactive: bool = False, include_count_state: bool = False
    ) -> list[dict[str, object]]:
        """Return tracked stock units (groups collapsed cleanly + ungrouped products) with balances and Full positions."""
        conn = self._connect()
        try:
            conn.execute("BEGIN;")
            groups_by_id, members_by_group, _ = self._load_groups_map(conn)
            all_products = self.list_products(
                include_inactive=True, include_kits=False, include_oos=False
            )
            by_id = {p.id: p for p in all_products}
            full_snaps = self._get_official_positions_for_stock(conn)
            links_rows = conn.execute(
                "SELECT * FROM vinculos_externos WHERE produto_id IS NOT NULL ORDER BY id;"
            ).fetchall()
            links_by_prod: dict[int, list[ExternalLink]] = defaultdict(list)
            for lr in links_rows:
                link = self._row_to_external_link(lr)
                if link.produto_id is not None:
                    links_by_prod[link.produto_id].append(link)

            full_by_prod: dict[int, list[FullPositionSnapshot]] = defaultdict(list)
            for snap in full_snaps:
                if snap.produto_id is not None:
                    full_by_prod[snap.produto_id].append(snap)

            units: list[tuple[Product, list[Product], list[ExternalLink], list[FullPositionSnapshot]]] = []
            for gid, grow in groups_by_id.items():
                if not include_inactive and not bool(grow["ativo"]):
                    continue
                members = [
                    p
                    for p in members_by_group.get(gid, [])
                    if p.controla_estoque and not p.fora_de_escopo and not p.eh_kit
                ]
                if not members:
                    continue
                principal = by_id.get(int(grow["produto_principal_id"])) or members[0]
                canon_prod = self._make_group_product_view(principal, grow)
                combined_links = sorted(
                    [lnk for m in members for lnk in links_by_prod.get(m.id, [])],
                    key=lambda lnk: lnk.id,
                )
                combined_full = [snap for m in members for snap in full_by_prod.get(m.id, [])]
                units.append((canon_prod, members, combined_links, combined_full))

            for prod in all_products:
                if not prod.controla_estoque or prod.grupo_id is not None:
                    continue
                if not include_inactive and not prod.ativo:
                    continue
                units.append((prod, [], links_by_prod.get(prod.id, []), full_by_prod.get(prod.id, [])))

            units.sort(key=lambda item: (strip_accents(item[0].nome).casefold(), item[0].id))

            q_fold = strip_accents(normalize_whitespace(query)).casefold()
            overview: list[dict[str, object]] = []
            for prod, group_members, prod_links, prod_full in units:
                if q_fold:
                    hay_parts = [
                        prod.codigo_interno,
                        prod.nome,
                        prod.modelo or "",
                        prod.cor or "",
                        prod.tamanho or "",
                        *[lnk.valor_identificador for lnk in prod_links],
                    ]
                    for m in group_members:
                        hay_parts.extend(
                            [m.codigo_interno, m.nome, m.modelo or "", m.cor or "", m.tamanho or ""]
                        )
                    haystack = strip_accents(" ".join(hay_parts)).casefold()
                    if q_fold not in haystack:
                        continue

                bal = self._compute_stock_balance(conn, prod)
                full_aptas = sum(s.aptas_venda for s in prod_full) if prod_full else None
                full_nao_aptas = (
                    sum(s.nao_aptas_venda + s.temporariamente_nao_aptas for s in prod_full)
                    if prod_full
                    else None
                )
                full_a_caminho = (
                    sum(s.entrada_pendente + s.em_transferencia for s in prod_full)
                    if prod_full
                    else None
                )
                full_dates = sorted({s.referencia_em for s in prod_full})
                overview.append(
                    {
                        "product": prod,
                        "group_members": group_members,
                        "balance": bal,
                        "links": prod_links,
                        "full_positions": prod_full,
                        "full_aptas_venda": full_aptas,
                        "full_nao_aptas": full_nao_aptas,
                        "full_a_caminho": full_a_caminho,
                        "full_reference_dates": full_dates,
                    }
                )
            if include_count_state:
                for entry in overview:
                    entry["count_state"] = self._count_row_state(conn, entry["product"].id)
            return overview
        finally:
            conn.close()

    def get_last_report_dates(self) -> dict[str, object]:
        """Return metadata about the latest confirmed `Vendas BR` and `Estoque Geral Full` reports."""
        conn = self._connect()
        try:
            vendas = conn.execute(
                """
                SELECT nome_arquivo, data_referencia, periodo_inicio, periodo_fim, confirmed_at
                FROM importacoes
                WHERE tipo = 'VENDAS_BR' AND status = 'CONFIRMADA'
                ORDER BY COALESCE(data_referencia, confirmed_at) DESC, id DESC
                LIMIT 1;
                """
            ).fetchone()
            full_lot = conn.execute(
                """
                SELECT l.id, l.referencia_em, l.abrangencia, i.nome_arquivo, i.confirmed_at
                FROM lotes_posicoes_full l
                LEFT JOIN importacoes i ON i.id = l.importacao_id
                ORDER BY l.referencia_em DESC, l.id DESC
                LIMIT 1;
                """
            ).fetchone()
            return {
                "vendas_br": dict(vendas) if vendas is not None else None,
                "estoque_full": dict(full_lot) if full_lot is not None else None,
            }
        finally:
            conn.close()

    def list_shipments(self, *, status_filter: str | None = None) -> list[ShipmentSummary]:
        """List Full shipments ordered newest first."""
        conn = self._connect()
        try:
            if status_filter == "ABERTAS":
                rows = conn.execute(
                    "SELECT id FROM remessas WHERE status IN ('ABERTA', 'PARCIAL') ORDER BY enviada_em DESC, id DESC;"
                ).fetchall()
            elif status_filter:
                rows = conn.execute(
                    "SELECT id FROM remessas WHERE status = ? ORDER BY enviada_em DESC, id DESC;",
                    (status_filter,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM remessas ORDER BY enviada_em DESC, id DESC;"
                ).fetchall()
            return [self._fetch_shipment_summary(conn, int(r["id"])) for r in rows]
        finally:
            conn.close()

    def get_shipment_detail(self, remessa_id: int) -> dict[str, object]:
        """Fetch full shipment summary, item lines, receipts history, and reversal eligibility."""
        conn = self._connect()
        try:
            summary = self._fetch_shipment_summary(conn, remessa_id)
            rem_row = conn.execute("SELECT * FROM remessas WHERE id = ?;", (remessa_id,)).fetchone()
            has_groups = self._has_table(conn, "grupos_produtos")
            name_expr = "COALESCE(g.nome, p.nome)" if has_groups else "p.nome"
            group_join = "LEFT JOIN grupos_produtos g ON g.id = p.grupo_id" if has_groups else ""
            items_rows = conn.execute(
                f"""
                SELECT ir.*, p.codigo_interno, {name_expr} AS produto_nome, p.modelo, p.cor, p.tamanho
                FROM itens_remessa ir
                JOIN produtos p ON p.id = ir.produto_id
                {group_join}
                WHERE ir.remessa_id = ?
                ORDER BY ir.id;
                """,
                (remessa_id,),
            ).fetchall()
            items: list[dict[str, object]] = []
            for r in items_rows:
                d = dict(r)
                d["quantidade_pendente"] = 0 if summary.status == StatusRemessa.CANCELADA else (
                    int(r["quantidade_enviada"])
                    - int(r["quantidade_recebida"])
                    - int(r["quantidade_retornada"])
                    - int(r["quantidade_perdida"])
                )
                items.append(d)

            rec_rows = conn.execute(
                f"""
                SELECT rec.*, ir.produto_id, p.codigo_interno, {name_expr} AS produto_nome,
                       m.id AS movimento_id, rev.id AS estorno_id
                FROM recebimentos rec
                JOIN itens_remessa ir ON ir.id = rec.item_remessa_id
                JOIN produtos p ON p.id = ir.produto_id
                {group_join}
                LEFT JOIN movimentacoes m
                  ON m.referencia_tipo = 'recebimento' AND m.referencia_id = rec.id
                LEFT JOIN movimentacoes rev
                  ON rev.estorna_movimentacao_id = m.id
                WHERE rec.remessa_id = ?
                ORDER BY rec.recebido_em DESC, rec.id DESC;
                """,
                (remessa_id,),
            ).fetchall()

            can_reverse = (
                summary.status != StatusRemessa.CANCELADA
                and summary.total_recebida == 0
                and summary.total_retornada == 0
                and summary.total_perdida == 0
            )
            return {
                "summary": summary,
                "observacoes": rem_row["observacoes"] if rem_row else None,
                "items": items,
                "recebimentos": [dict(r) for r in rec_rows],
                "can_reverse": can_reverse,
            }
        finally:
            conn.close()

    def list_eligible_return_items(self, *, query: str | None = None) -> list[dict[str, object]]:
        """List CASA order items eligible for physical return confirmation (`DESPACHADO`, `ENTREGUE`, `DEVOLUCAO_ABERTA`)."""
        conn = self._connect()
        try:
            has_comp_table = self._has_table(conn, "itens_pedido_componentes")
            if has_comp_table:
                rows = conn.execute(
                    """
                    SELECT ip.*, ped.numero_venda, ped.data_venda,
                           p.codigo_interno, p.nome AS produto_nome, p.cor, p.tamanho,
                           COALESCE(SUM(ipc.quantidade_total), 0) AS comp_total,
                           COALESCE(SUM(ipc.quantidade_recebida_ok), 0) AS comp_ok,
                           COALESCE(SUM(ipc.quantidade_recebida_avariada), 0) AS comp_av
                    FROM itens_pedido ip
                    JOIN pedidos ped ON ped.id = ip.pedido_id
                    LEFT JOIN produtos p ON p.id = ip.produto_id
                    LEFT JOIN itens_pedido_componentes ipc ON ipc.item_pedido_id = ip.id
                    WHERE ip.canal = 'CASA'
                      AND ip.fora_de_escopo = 0
                      AND ip.estado_estoque IN ('DESPACHADO', 'ENTREGUE', 'DEVOLUCAO_ABERTA')
                    GROUP BY ip.id
                    ORDER BY CASE ip.estado_estoque WHEN 'DEVOLUCAO_ABERTA' THEN 0 ELSE 1 END,
                             ped.data_venda DESC, ip.id DESC;
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT ip.*, ped.numero_venda, ped.data_venda,
                           p.codigo_interno, p.nome AS produto_nome, p.cor, p.tamanho,
                           0 AS comp_total, 0 AS comp_ok, 0 AS comp_av
                    FROM itens_pedido ip
                    JOIN pedidos ped ON ped.id = ip.pedido_id
                    LEFT JOIN produtos p ON p.id = ip.produto_id
                    WHERE ip.canal = 'CASA'
                      AND ip.fora_de_escopo = 0
                      AND ip.estado_estoque IN ('DESPACHADO', 'ENTREGUE', 'DEVOLUCAO_ABERTA')
                    ORDER BY CASE ip.estado_estoque WHEN 'DEVOLUCAO_ABERTA' THEN 0 ELSE 1 END,
                             ped.data_venda DESC, ip.id DESC;
                    """
                ).fetchall()
            q_fold = strip_accents(normalize_whitespace(query)).casefold()
            result: list[dict[str, object]] = []
            for r in rows:
                if q_fold:
                    hay = strip_accents(
                        " ".join(
                            str(v)
                            for v in (
                                r["numero_venda"],
                                r["chave_item_externa"],
                                r["produto_nome"] or "",
                                r["codigo_interno"] or "",
                            )
                        )
                    ).casefold()
                    if q_fold not in hay:
                        continue
                d = dict(r)
                comp_total = int(d.pop("comp_total", 0) or 0)
                comp_ok = int(d.pop("comp_ok", 0) or 0)
                comp_av = int(d.pop("comp_av", 0) or 0)
                if comp_total == 0:
                    comp_total = sum(qty for _, qty in self._expand_order_item_row(conn, r))
                d["quantidade_total_fisica"] = comp_total
                d["quantidade_recebida"] = comp_ok + comp_av
                d["quantidade_pendente"] = max(0, comp_total - comp_ok - comp_av)
                result.append(d)
            return result
        finally:
            conn.close()

    def list_unrouted_full_returns(self) -> list[dict]:
        conn = self._connect()
        try:
            return [dict(row) for row in conn.execute("""
                SELECT ip.id, ped.numero_venda, p.nome, ip.quantidade_pedida
                FROM itens_pedido ip JOIN pedidos ped ON ped.id = ip.pedido_id
                JOIN produtos p ON p.id = ip.produto_id
                WHERE ip.canal = 'FULL' AND ip.estado_estoque = 'DEVOLUCAO_ABERTA'
                  AND ip.destino_devolucao IS NULL AND ip.fora_de_escopo = 0
                ORDER BY ped.data_venda DESC, ip.id
            """)]
        finally:
            conn.close()

    def route_full_return(self, item_id: int, destination: str) -> None:
        if destination not in ("CASA", "FULL"):
            raise ValidationError("Selecione o destino conferido.")
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute("SELECT * FROM itens_pedido WHERE id=?", (item_id,)).fetchone()
                if row is None or row["canal"] != "FULL" or row["fora_de_escopo"]:
                    raise ValidationError("Selecione uma devolução Full válida.")
                if row["destino_devolucao"] == destination:
                    return
                if row["estado_estoque"] != "DEVOLUCAO_ABERTA" or row["destino_devolucao"]:
                    raise ValidationError("Esta devolução já foi concluída ou encaminhada.")
                if not self._ensure_order_item_components_in_conn(conn, item_id):
                    raise ValidationError("Confira o vínculo da peça antes de definir o destino.")
                now = _now_iso()
                conn.execute("UPDATE itens_pedido SET destino_devolucao=?, updated_at=? WHERE id=?",
                             (destination, now, item_id))
                if destination == "FULL":
                    conn.execute("UPDATE itens_pedido SET estado_estoque='DEVOLVIDO_FINAL', "
                                 "retorno_confirmado_em=?, data_evento_efetivo=? WHERE id=?", (now, now, item_id))
        finally:
            conn.close()

    def list_open_return_orders(self, produto_id: int) -> list[dict[str, object]]:
        """Return CASA `DEVOLUCAO_ABERTA` order items with remaining pending physical units of `produto_id` (or its group)."""
        conn = self._connect()
        try:
            self._fetch_product(conn, produto_id)
            _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
            placeholders = ",".join("?" for _ in member_ids)
            rows = conn.execute(
                f"""
                SELECT ipc.item_pedido_id,
                       ipc.produto_id,
                       ipc.quantidade_total,
                       ipc.quantidade_recebida_ok,
                       ipc.quantidade_recebida_avariada,
                       (ipc.quantidade_total - ipc.quantidade_recebida_ok - ipc.quantidade_recebida_avariada) AS quantidade_pendente,
                       ip.pedido_id,
                       ip.chave_item_externa,
                       ip.produto_id AS produto_origem_id,
                       ip.quantidade_pedida,
                       ip.fator_quantidade,
                       ip.pertence_a_kit,
                       ip.anuncio_id_bruto,
                       ip.variacao_bruta,
                       ip.sku_bruto,
                       ped.numero_venda,
                       ped.data_venda,
                       p_orig.codigo_interno AS produto_origem_codigo,
                       p_orig.nome AS produto_origem_nome,
                       p_orig.eh_kit AS produto_origem_eh_kit
                FROM itens_pedido_componentes ipc
                JOIN itens_pedido ip ON ip.id = ipc.item_pedido_id
                JOIN pedidos ped ON ped.id = ip.pedido_id
                LEFT JOIN produtos p_orig ON p_orig.id = ip.produto_id
                WHERE ipc.produto_id IN ({placeholders})
                  AND (ip.canal = 'CASA' OR ip.destino_devolucao = 'CASA')
                  AND ip.estado_estoque = 'DEVOLUCAO_ABERTA'
                  AND ip.fora_de_escopo = 0
                  AND (ipc.quantidade_total - ipc.quantidade_recebida_ok - ipc.quantidade_recebida_avariada) > 0
                ORDER BY ped.data_venda DESC, ip.id DESC;
                """,
                tuple(member_ids),
            ).fetchall()
            matches: list[dict[str, object]] = []
            for r in rows:
                d = dict(r)
                d["quantidade_recebida"] = int(r["quantidade_recebida_ok"]) + int(
                    r["quantidade_recebida_avariada"]
                )
                d["eh_kit"] = bool(r["pertence_a_kit"]) or bool(r["produto_origem_eh_kit"])
                matches.append(d)
            return matches
        finally:
            conn.close()

    def list_return_receipts(
        self,
        *,
        produto_id: int | None = None,
        item_pedido_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        """List individual return receipts (`recebimentos_devolucao`) with order and reversal state."""
        conn = self._connect()
        try:
            has_groups = self._has_table(conn, "grupos_produtos")
            name_expr = "COALESCE(g.nome, p.nome)" if has_groups else "p.nome"
            group_join = "LEFT JOIN grupos_produtos g ON g.id = p.grupo_id" if has_groups else ""
            clauses: list[str] = []
            params: list[object] = []
            if produto_id is not None:
                _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
                placeholders = ",".join("?" for _ in member_ids)
                clauses.append(f"rd.produto_id IN ({placeholders})")
                params.extend(member_ids)
            if item_pedido_id is not None:
                clauses.append("rd.item_pedido_id = ?")
                params.append(item_pedido_id)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"""
                SELECT rd.*,
                       ped.numero_venda,
                       ip.chave_item_externa,
                       ip.estado_estoque,
                       p.codigo_interno,
                       {name_expr} AS produto_nome,
                       m.id AS movimento_id,
                       rev.id AS estorno_id
                FROM recebimentos_devolucao rd
                JOIN itens_pedido ip ON ip.id = rd.item_pedido_id
                JOIN pedidos ped ON ped.id = ip.pedido_id
                JOIN produtos p ON p.id = rd.produto_id
                {group_join}
                LEFT JOIN movimentacoes m
                  ON m.referencia_tipo = 'recebimento_devolucao' AND m.referencia_id = rd.id
                LEFT JOIN movimentacoes rev
                  ON rev.estorna_movimentacao_id = m.id
                {where_sql}
                ORDER BY rd.recebido_em DESC, rd.id DESC
                LIMIT ?;
                """,
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_movements_enriched(
        self,
        *,
        produto_id: int | None = None,
        limit: int = 120,
    ) -> list[dict[str, object]]:
        """List movements with product labels, reversal status, and guided reversal hints."""
        conn = self._connect()
        try:
            has_rd_table = self._has_table(conn, "recebimentos_devolucao")
            has_groups = self._has_table(conn, "grupos_produtos")
            name_expr = "COALESCE(g.nome, p.nome)" if has_groups else "p.nome"
            canon_expr = "COALESCE(g.produto_principal_id, p.id)" if has_groups else "p.id"
            group_join = "LEFT JOIN grupos_produtos g ON g.id = p.grupo_id" if has_groups else ""
            if has_rd_table:
                base_sql = f"""
                    SELECT m.*,
                           p.codigo_interno, {name_expr} AS produto_nome, p.nome AS membro_original_nome,
                           {canon_expr} AS canonical_produto_id,
                           p.cor, p.tamanho,
                           rev.id AS estorno_id, rev.ocorrido_em AS estornado_em, rev.motivo AS estorno_motivo,
                           COALESCE(ped_ip.numero_venda, ped_rd.numero_venda) AS numero_venda,
                           COALESCE(ip_direct.id, ip_rd.id) AS item_pedido_id_ref,
                           rd.id AS recebimento_devolucao_id
                    FROM movimentacoes m
                    JOIN produtos p ON p.id = m.produto_id
                    {group_join}
                    LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                    LEFT JOIN itens_pedido ip_direct
                      ON m.referencia_tipo = 'item_pedido' AND ip_direct.id = m.referencia_id
                    LEFT JOIN pedidos ped_ip ON ped_ip.id = ip_direct.pedido_id
                    LEFT JOIN recebimentos_devolucao rd
                      ON m.referencia_tipo = 'recebimento_devolucao' AND rd.id = m.referencia_id
                    LEFT JOIN itens_pedido ip_rd ON ip_rd.id = rd.item_pedido_id
                    LEFT JOIN pedidos ped_rd ON ped_rd.id = ip_rd.pedido_id
                """
            else:
                base_sql = f"""
                    SELECT m.*,
                           p.codigo_interno, {name_expr} AS produto_nome, p.nome AS membro_original_nome,
                           {canon_expr} AS canonical_produto_id,
                           p.cor, p.tamanho,
                           rev.id AS estorno_id, rev.ocorrido_em AS estornado_em, rev.motivo AS estorno_motivo,
                           ped_ip.numero_venda AS numero_venda,
                           ip_direct.id AS item_pedido_id_ref,
                           NULL AS recebimento_devolucao_id
                    FROM movimentacoes m
                    JOIN produtos p ON p.id = m.produto_id
                    {group_join}
                    LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                    LEFT JOIN itens_pedido ip_direct
                      ON m.referencia_tipo = 'item_pedido' AND ip_direct.id = m.referencia_id
                    LEFT JOIN pedidos ped_ip ON ped_ip.id = ip_direct.pedido_id
                """
            if produto_id is not None:
                _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
                placeholders = ",".join("?" for _ in member_ids)
                rows = conn.execute(
                    base_sql + f" WHERE m.produto_id IN ({placeholders}) ORDER BY m.ocorrido_em DESC, m.id DESC LIMIT ?;",
                    (*member_ids, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    base_sql + " ORDER BY m.ocorrido_em DESC, m.id DESC LIMIT ?;",
                    (limit,),
                ).fetchall()

            enriched: list[dict[str, object]] = []
            for r in rows:
                d = dict(r)
                ja_estornada = d["estorno_id"] is not None
                eh_estorno = d["tipo"] == TipoMovimentacao.ESTORNO.value
                pode_estornar = (not ja_estornada) and (not eh_estorno)
                orientacao: str | None = None
                remessa_id_ref: int | None = None

                if eh_estorno:
                    orientacao = "Registro de estorno (não pode ser estornado novamente)."
                elif ja_estornada:
                    orientacao = f"Já estornada pelo lançamento #{d['estorno_id']}."
                elif d["tipo"] == TipoMovimentacao.VENDA_LOJA_DESPACHO.value and d["referencia_tipo"] == "item_pedido":
                    unrev_ret = self._find_unreversed_return_movement(conn, int(d["referencia_id"]))
                    if unrev_ret is not None:
                        pode_estornar = False
                        orientacao = (
                            f"Existe devolução ativa (#{unrev_ret['id']}) vinculada ao pedido; "
                            "estorne a devolução primeiro."
                        )
                    else:
                        orientacao = "Ao estornar, o item do pedido volta ao estado RESERVADO."
                elif d["tipo"] in (
                    TipoMovimentacao.DEVOLUCAO_CASA_OK.value,
                    TipoMovimentacao.DEVOLUCAO_AVARIADA.value,
                ):
                    if d["referencia_tipo"] == "recebimento_devolucao":
                        orientacao = (
                            "Ao estornar, este recebimento é revertido e o saldo volta para "
                            "Devoluções em Trânsito (DEVOLUCAO_ABERTA)."
                        )
                    else:
                        orientacao = "Ao estornar, o item volta para DEVOLUCAO_ABERTA."
                elif d["tipo"] == TipoMovimentacao.REMESSA_FULL_SAIDA.value and d["referencia_tipo"] == "item_remessa":
                    ir = conn.execute(
                        "SELECT remessa_id FROM itens_remessa WHERE id = ?;",
                        (d["referencia_id"],),
                    ).fetchone()
                    if ir is not None:
                        remessa_id_ref = int(ir["remessa_id"])
                        settled = conn.execute(
                            """
                            SELECT COALESCE(SUM(quantidade_recebida + quantidade_retornada + quantidade_perdida), 0) AS s,
                                   COUNT(*) AS total_itens
                            FROM itens_remessa WHERE remessa_id = ?;
                            """,
                            (remessa_id_ref,),
                        ).fetchone()
                        if settled and int(settled["s"]) > 0:
                            pode_estornar = False
                            orientacao = "Remessa já possui recebimento, retorno ou perda; estorne o retorno antes."
                        elif settled and int(settled["total_itens"]) > 1:
                            pode_estornar = False
                            orientacao = "Remessa com múltiplos itens: use o estorno completo na tela da remessa."
                        else:
                            orientacao = "Ao estornar, a remessa vinculada é marcada como CANCELADA."
                elif d["tipo"] == TipoMovimentacao.REMESSA_FULL_RETORNO.value:
                    orientacao = "Ao estornar, o saldo em trânsito da remessa é restaurado."
                elif (
                    d["tipo"] == TipoMovimentacao.ENTRADA_COMPRA.value
                    and d["referencia_tipo"] == "compra_fornecedor"
                ):
                    orientacao = "Ao estornar, a compra de fornecedor vinculada volta para EM_CAMINHO."

                d["ja_estornada"] = ja_estornada
                d["eh_estorno"] = eh_estorno
                d["pode_estornar"] = pode_estornar
                d["orientacao_estorno"] = orientacao
                d["remessa_id_ref"] = remessa_id_ref
                enriched.append(d)
            return enriched
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _fetch_product(self, conn: sqlite3.Connection, produto_id: int) -> Product:
        if self._has_table(conn, "grupos_produtos"):
            row = conn.execute(
                """
                SELECT p.*, g.nome AS grupo_nome
                FROM produtos p
                LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                WHERE p.id = ?;
                """,
                (produto_id,),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM produtos WHERE id = ?;", (produto_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Product {produto_id} not found.")
        return self._row_to_product(row)

    @staticmethod
    def _row_to_product(row: sqlite3.Row) -> Product:
        keys = set(row.keys())
        return Product(
            id=int(row["id"]),
            codigo_interno=row["codigo_interno"],
            nome=row["nome"],
            modelo=row["modelo"],
            cor=row["cor"],
            tamanho=row["tamanho"],
            categoria=row["categoria"],
            eh_kit=bool(row["eh_kit"]),
            controla_estoque=bool(row["controla_estoque"]),
            fora_de_escopo=bool(row["fora_de_escopo"]),
            ativo=bool(row["ativo"]),
            origem_ods_aba=row["origem_ods_aba"],
            origem_ods_bloco=row["origem_ods_bloco"],
            origem_ods_rotulo=row["origem_ods_rotulo"],
            grupo_id=(
                int(row["grupo_id"]) if "grupo_id" in keys and row["grupo_id"] is not None else None
            ),
            grupo_nome=(
                str(row["grupo_nome"])
                if "grupo_nome" in keys and row["grupo_nome"] is not None
                else None
            ),
        )

    def _stock_unit_info(
        self, conn: sqlite3.Connection, produto_id: int
    ) -> tuple[int, list[int], str | None, int | None]:
        """Return `(principal_id, member_ids, group_name, group_id)` for a product or its group."""
        if not self._has_table(conn, "grupos_produtos"):
            return produto_id, [produto_id], None, None
        row = conn.execute(
            """
            SELECT p.id, p.grupo_id, g.nome AS grupo_nome, g.produto_principal_id
            FROM produtos p
            LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
            WHERE p.id = ?;
            """,
            (produto_id,),
        ).fetchone()
        if row is None or row["grupo_id"] is None:
            return produto_id, [produto_id], None, None
        gid = int(row["grupo_id"])
        members = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM produtos WHERE grupo_id = ? ORDER BY id;",
                (gid,),
            ).fetchall()
        ]
        principal_id = (
            int(row["produto_principal_id"])
            if row["produto_principal_id"] is not None
            else (members[0] if members else produto_id)
        )
        if principal_id not in members:
            members = sorted({principal_id, *members})
        return principal_id, members or [produto_id], str(row["grupo_nome"]), gid

    def _load_groups_map(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[int, sqlite3.Row], dict[int, list[Product]], dict[int, int]]:
        if not self._has_table(conn, "grupos_produtos"):
            return {}, {}, {}
        group_rows = conn.execute(
            "SELECT * FROM grupos_produtos ORDER BY nome COLLATE NOCASE, id;"
        ).fetchall()
        groups_by_id = {int(r["id"]): r for r in group_rows}
        members_by_group: dict[int, list[Product]] = defaultdict(list)
        member_to_principal: dict[int, int] = {}
        if groups_by_id:
            prod_rows = conn.execute(
                """
                SELECT p.*, g.nome AS grupo_nome
                FROM produtos p
                JOIN grupos_produtos g ON g.id = p.grupo_id
                WHERE p.grupo_id IS NOT NULL
                ORDER BY p.nome COLLATE NOCASE, p.id;
                """
            ).fetchall()
            for pr in prod_rows:
                prod = self._row_to_product(pr)
                if prod.grupo_id is not None and prod.grupo_id in groups_by_id:
                    members_by_group[prod.grupo_id].append(prod)
                    member_to_principal[prod.id] = int(
                        groups_by_id[prod.grupo_id]["produto_principal_id"]
                    )
        return groups_by_id, dict(members_by_group), member_to_principal

    @staticmethod
    def _make_group_product_view(principal: Product, group_row: sqlite3.Row) -> Product:
        return replace(
            principal,
            nome=str(group_row["nome"]),
            ativo=bool(group_row["ativo"]),
            grupo_id=int(group_row["id"]),
            grupo_nome=str(group_row["nome"]),
        )

    def _fetch_kit_components(
        self, conn: sqlite3.Connection, kit_produto_id: int
    ) -> list[KitComponentSpec]:
        rows = conn.execute(
            "SELECT * FROM kits_componentes WHERE kit_produto_id = ? ORDER BY id;",
            (kit_produto_id,),
        ).fetchall()
        return [
            KitComponentSpec(
                componente_produto_id=(
                    int(r["componente_produto_id"])
                    if r["componente_produto_id"] is not None
                    else None
                ),
                quantidade=int(r["quantidade"]),
                controla_estoque=bool(r["controla_estoque"]),
                nome_acessorio=r["nome_acessorio"],
            )
            for r in rows
        ]

    def _fetch_external_link(self, conn: sqlite3.Connection, link_id: int) -> ExternalLink:
        row = conn.execute("SELECT * FROM vinculos_externos WHERE id = ?;", (link_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"External link {link_id} not found.")
        return self._row_to_external_link(row)

    @staticmethod
    def _row_to_external_link(row: sqlite3.Row) -> ExternalLink:
        return ExternalLink(
            id=int(row["id"]),
            produto_id=int(row["produto_id"]) if row["produto_id"] is not None else None,
            tipo_identificador=TipoIdentificadorExterno(row["tipo_identificador"]),
            valor_identificador=row["valor_identificador"],
            anuncio_id=row["anuncio_id"],
            variacao_normalizada=row["variacao_normalizada"],
            variacao_original=row["variacao_original"],
            fator_quantidade=int(row["fator_quantidade"]),
            fora_de_escopo=bool(row["fora_de_escopo"]),
            confirmado=bool(row["confirmado"]),
        )

    @staticmethod
    def _row_to_movement(row: sqlite3.Row) -> MovementRecord:
        return MovementRecord(
            id=int(row["id"]),
            produto_id=int(row["produto_id"]),
            tipo=TipoMovimentacao(row["tipo"]),
            delta_fisico=int(row["delta_fisico"]),
            delta_indisponivel=int(row["delta_indisponivel"]),
            quantidade_contada=(
                int(row["quantidade_contada"]) if row["quantidade_contada"] is not None else None
            ),
            motivo=row["motivo"],
            referencia_tipo=row["referencia_tipo"],
            referencia_id=int(row["referencia_id"]) if row["referencia_id"] is not None else None,
            estorna_movimentacao_id=(
                int(row["estorna_movimentacao_id"])
                if row["estorna_movimentacao_id"] is not None
                else None
            ),
            alerta_estoque_negativo=bool(row["alerta_estoque_negativo"]),
            ocorrido_em=row["ocorrido_em"],
        )

    def _fetch_order_item(self, conn: sqlite3.Connection, item_id: int) -> OrderItemRecord:
        row = conn.execute(
            """
            SELECT ip.*, ped.numero_venda
            FROM itens_pedido ip
            JOIN pedidos ped ON ped.id = ip.pedido_id
            WHERE ip.id = ?;
            """,
            (item_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Order item {item_id} not found.")
        return OrderItemRecord(
            id=int(row["id"]),
            pedido_id=int(row["pedido_id"]),
            numero_venda=row["numero_venda"],
            chave_item_externa=row["chave_item_externa"],
            produto_id=int(row["produto_id"]) if row["produto_id"] is not None else None,
            vinculo_id=int(row["vinculo_id"]) if row["vinculo_id"] is not None else None,
            canal=CanalLogistico(row["canal"]),
            quantidade_pedida=int(row["quantidade_pedida"]),
            fator_quantidade=int(row["fator_quantidade"]),
            estado_estoque=EstadoEstoqueItem(row["estado_estoque"]),
            fora_de_escopo=bool(row["fora_de_escopo"]),
            historico_pre_corte=bool(row["historico_pre_corte"]),
            baixa_despacho_aplicada=bool(row["baixa_despacho_aplicada"]),
            confirmacao_manual_despacho=bool(row["confirmacao_manual_despacho"]),
            despachado_em=row["despachado_em"],
            retorno_confirmado_em=row["retorno_confirmado_em"],
            tipo_retorno=TipoRetorno(row["tipo_retorno"]) if row["tipo_retorno"] else None,
        )

    def _upsert_order(
        self,
        conn: sqlite3.Connection,
        *,
        numero_venda: str,
        data_venda: str,
        canal: CanalLogistico,
        pacote_id: str | None,
        eh_pacote: bool,
        status_ml_bruto: str | None,
        now: str,
        importacao_id: int | None = None,
    ) -> int:
        row = conn.execute(
            "SELECT id FROM pedidos WHERE numero_venda = ?;",
            (numero_venda,),
        ).fetchone()
        if row is not None:
            conn.execute(
                """
                UPDATE pedidos
                SET status_ml_bruto = COALESCE(?, status_ml_bruto),
                    pacote_id = COALESCE(pacote_id, ?),
                    eh_pacote = eh_pacote OR ?,
                    importacao_id = COALESCE(?, importacao_id),
                    updated_at = ?
                WHERE id = ?;
                """,
                (status_ml_bruto, pacote_id, int(eh_pacote), importacao_id, now, row["id"]),
            )
            return int(row["id"])

        cur = conn.execute(
            """
            INSERT INTO pedidos (
                numero_venda, data_venda, canal, pacote_id, eh_pacote,
                status_ml_bruto, importacao_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                numero_venda,
                data_venda,
                canal.value,
                pacote_id,
                int(eh_pacote),
                status_ml_bruto,
                importacao_id,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    def _freeze_order_item_components_in_conn(
        self, conn: sqlite3.Connection, item_id: int
    ) -> list[tuple[int, int]]:
        row = conn.execute("SELECT * FROM itens_pedido WHERE id = ?;", (item_id,)).fetchone()
        if row is None or bool(row["fora_de_escopo"]) or row["produto_id"] is None:
            return []
        product = self._fetch_product(conn, int(row["produto_id"]))
        components = self._fetch_kit_components(conn, product.id) if product.eh_kit else ()
        pairs = expand_kit_components(
            product_id=product.id,
            eh_kit=product.eh_kit,
            controla_estoque=product.controla_estoque,
            fora_de_escopo=product.fora_de_escopo,
            components=components,
            units=int(row["quantidade_pedida"]),
            link_factor=int(row["fator_quantidade"]),
        )
        for comp_pid, total_qty in pairs:
            conn.execute(
                """
                INSERT INTO itens_pedido_componentes (
                    item_pedido_id, produto_id, quantidade_total,
                    quantidade_recebida_ok, quantidade_recebida_avariada
                ) VALUES (?, ?, ?, 0, 0)
                ON CONFLICT(item_pedido_id, produto_id) DO NOTHING;
                """,
                (item_id, comp_pid, total_qty),
            )
        return pairs

    def _ensure_order_item_components_in_conn(
        self, conn: sqlite3.Connection, item_id: int
    ) -> list[tuple[int, int]]:
        existing = conn.execute(
            """
            SELECT produto_id, quantidade_total
            FROM itens_pedido_componentes
            WHERE item_pedido_id = ?
            ORDER BY produto_id;
            """,
            (item_id,),
        ).fetchall()
        if existing:
            return [(int(r["produto_id"]), int(r["quantidade_total"])) for r in existing]
        return self._freeze_order_item_components_in_conn(conn, item_id)

    @staticmethod
    def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1;",
            (table_name,),
        ).fetchone()
        return row is not None

    def _expand_order_item_row(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> list[tuple[int, int]]:
        if bool(row["fora_de_escopo"]) or row["produto_id"] is None:
            return []
        if "id" in row.keys() and row["id"] is not None and self._has_table(conn, "itens_pedido_componentes"):
            frozen = conn.execute(
                """
                SELECT produto_id, quantidade_total
                FROM itens_pedido_componentes
                WHERE item_pedido_id = ?
                ORDER BY produto_id;
                """,
                (row["id"],),
            ).fetchall()
            if frozen:
                return [(int(r["produto_id"]), int(r["quantidade_total"])) for r in frozen]

        product = self._fetch_product(conn, int(row["produto_id"]))
        components = self._fetch_kit_components(conn, product.id) if product.eh_kit else ()
        return expand_kit_components(
            product_id=product.id,
            eh_kit=product.eh_kit,
            controla_estoque=product.controla_estoque,
            fora_de_escopo=product.fora_de_escopo,
            components=components,
            units=int(row["quantidade_pedida"]),
            link_factor=int(row["fator_quantidade"]),
        )

    def _apply_dispatch_deduction(
        self,
        conn: sqlite3.Connection,
        *,
        item_id: int,
        ocorrido_em: str,
        confirmacao_manual: bool,
    ) -> None:
        row = conn.execute("SELECT * FROM itens_pedido WHERE id = ?;", (item_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Order item {item_id} not found.")
        if bool(row["baixa_despacho_aplicada"]) or bool(row["historico_pre_corte"]):
            return

        now = _now_iso()
        # Mark dispatch applied BEFORE inserting movements so reserved derivation sees updated state
        conn.execute(
            """
            UPDATE itens_pedido
            SET baixa_despacho_aplicada = 1,
                confirmacao_manual_despacho = CASE
                    WHEN confirmacao_manual_despacho = 1 THEN 1
                    ELSE ?
                END,
                despachado_em = COALESCE(despachado_em, ?),
                updated_at = ?
            WHERE id = ?;
            """,
            (int(confirmacao_manual), ocorrido_em, now, item_id),
        )

        components = self._expand_order_item_row(conn, row)
        for comp_pid, qty in components:
            self._insert_movement(
                conn,
                produto_id=comp_pid,
                tipo=TipoMovimentacao.VENDA_LOJA_DESPACHO,
                delta_fisico=-qty,
                delta_indisponivel=0,
                quantidade_contada=None,
                motivo=f"Despacho pedido item {row['chave_item_externa']}",
                referencia_tipo="item_pedido",
                referencia_id=item_id,
                ocorrido_em=ocorrido_em,
            )

    def _get_physical_totals(self, conn: sqlite3.Connection, produto_id: int) -> tuple[int, int]:
        _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
        placeholders = ",".join("?" for _ in member_ids)
        row = conn.execute(
            f"""
            SELECT
                COALESCE(SUM(delta_fisico), 0) AS fisico,
                COALESCE(SUM(delta_indisponivel), 0) AS indisponivel
            FROM movimentacoes
            WHERE produto_id IN ({placeholders});
            """,
            tuple(member_ids),
        ).fetchone()
        return int(row["fisico"]), int(row["indisponivel"])

    def _get_reserved_total(self, conn: sqlite3.Connection, produto_id: int) -> int:
        _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
        member_set = set(member_ids)
        rows = conn.execute(
            """
            SELECT * FROM itens_pedido
            WHERE canal = 'CASA'
              AND estado_estoque = 'RESERVADO'
              AND fora_de_escopo = 0;
            """
        ).fetchall()
        total = 0
        for row in rows:
            for comp_pid, qty in self._expand_order_item_row(conn, row):
                if comp_pid in member_set:
                    total += qty
        return total

    def _get_in_transit_full(self, conn: sqlite3.Connection, produto_id: int) -> int:
        _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
        placeholders = ",".join("?" for _ in member_ids)
        row = conn.execute(
            f"""
            SELECT COALESCE(
                SUM(ir.quantidade_enviada - ir.quantidade_recebida - ir.quantidade_retornada - ir.quantidade_perdida),
                0
            ) AS em_transito
            FROM itens_remessa ir
            JOIN remessas r ON r.id = ir.remessa_id
            WHERE ir.produto_id IN ({placeholders})
              AND r.status != 'CANCELADA';
            """,
            tuple(member_ids),
        ).fetchone()
        return int(row["em_transito"])

    def _get_returns_in_transit(self, conn: sqlite3.Connection, produto_id: int) -> int:
        _, member_ids, _, _ = self._stock_unit_info(conn, produto_id)
        member_set = set(member_ids)
        if not self._has_table(conn, "itens_pedido_componentes"):
            rows = conn.execute(
                """
                SELECT * FROM itens_pedido
                WHERE canal = 'CASA'
                  AND estado_estoque = 'DEVOLUCAO_ABERTA'
                  AND fora_de_escopo = 0;
                """
            ).fetchall()
            total = 0
            for row in rows:
                for comp_pid, qty in self._expand_order_item_row(conn, row):
                    if comp_pid in member_set:
                        total += qty
            return total
        scope = "ip.canal = 'CASA'"
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 7:
            scope = "(ip.canal = 'CASA' OR ip.destino_devolucao = 'CASA')"
        placeholders = ",".join("?" for _ in member_ids)
        row = conn.execute(
            f"""
            SELECT COALESCE(
                SUM(ipc.quantidade_total - ipc.quantidade_recebida_ok - ipc.quantidade_recebida_avariada),
                0
            ) AS devolucoes_em_transito
            FROM itens_pedido_componentes ipc
            JOIN itens_pedido ip ON ip.id = ipc.item_pedido_id
            WHERE ipc.produto_id IN ({placeholders})
              AND {scope}
              AND ip.estado_estoque = 'DEVOLUCAO_ABERTA'
              AND ip.fora_de_escopo = 0;
            """,
            tuple(member_ids),
        ).fetchone()
        return int(row["devolucoes_em_transito"])

    def _find_unreversed_return_movement(
        self, conn: sqlite3.Connection, item_pedido_id: int
    ) -> sqlite3.Row | None:
        if not self._has_table(conn, "recebimentos_devolucao"):
            return conn.execute(
                """
                SELECT m2.id
                FROM movimentacoes m2
                LEFT JOIN movimentacoes rev2 ON rev2.estorna_movimentacao_id = m2.id
                WHERE m2.referencia_tipo = 'item_pedido'
                  AND m2.referencia_id = ?
                  AND m2.tipo IN ('DEVOLUCAO_CASA_OK', 'DEVOLUCAO_AVARIADA')
                  AND rev2.id IS NULL
                ORDER BY m2.id
                LIMIT 1;
                """,
                (item_pedido_id,),
            ).fetchone()
        return conn.execute(
            """
            SELECT m2.id
            FROM movimentacoes m2
            LEFT JOIN movimentacoes rev2 ON rev2.estorna_movimentacao_id = m2.id
            LEFT JOIN recebimentos_devolucao rd
              ON m2.referencia_tipo = 'recebimento_devolucao' AND rd.id = m2.referencia_id
            WHERE m2.tipo IN ('DEVOLUCAO_CASA_OK', 'DEVOLUCAO_AVARIADA')
              AND rev2.id IS NULL
              AND (
                  (m2.referencia_tipo = 'item_pedido' AND m2.referencia_id = ?)
                  OR (m2.referencia_tipo = 'recebimento_devolucao' AND rd.item_pedido_id = ?)
              )
            ORDER BY m2.id
            LIMIT 1;
            """,
            (item_pedido_id, item_pedido_id),
        ).fetchone()

    def _compute_stock_balance(self, conn: sqlite3.Connection, product: Product) -> StockBalance:
        principal_id, _, group_name, _ = self._stock_unit_info(conn, product.id)
        fisico, indisponivel = self._get_physical_totals(conn, principal_id)
        reservado = self._get_reserved_total(conn, principal_id)
        disponivel = compute_available(fisico, indisponivel, reservado)
        em_transito = self._get_in_transit_full(conn, principal_id)
        devolucoes_em_transito = self._get_returns_in_transit(conn, principal_id)
        anchor = product if principal_id == product.id else self._fetch_product(conn, principal_id)
        return StockBalance(
            produto_id=principal_id,
            codigo_interno=anchor.codigo_interno,
            nome=group_name or anchor.nome,
            fisico=fisico,
            reservado=reservado,
            indisponivel=indisponivel,
            disponivel=disponivel,
            em_transito_full=em_transito,
            alerta_estoque_negativo=(fisico < 0 or disponivel < 0),
            devolucoes_em_transito=devolucoes_em_transito,
        )

    def _insert_movement(
        self,
        conn: sqlite3.Connection,
        *,
        produto_id: int,
        tipo: TipoMovimentacao,
        delta_fisico: int,
        delta_indisponivel: int,
        quantidade_contada: int | None,
        motivo: str | None,
        referencia_tipo: str | None,
        referencia_id: int | None,
        ocorrido_em: str,
        estorna_movimentacao_id: int | None = None,
    ) -> MovementRecord:
        now = _now_iso()
        prev_fisico, prev_indisp = self._get_physical_totals(conn, produto_id)
        reservado = self._get_reserved_total(conn, produto_id)
        new_fisico = prev_fisico + delta_fisico
        new_indisp = prev_indisp + delta_indisponivel
        new_disp = compute_available(new_fisico, new_indisp, reservado)
        negative_alert = (new_fisico < 0) or (new_disp < 0)

        cur = conn.execute(
            """
            INSERT INTO movimentacoes (
                produto_id, tipo, delta_fisico, delta_indisponivel,
                quantidade_contada, motivo, referencia_tipo, referencia_id,
                estorna_movimentacao_id, alerta_estoque_negativo, ocorrido_em, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                produto_id,
                tipo.value,
                delta_fisico,
                delta_indisponivel,
                quantidade_contada,
                motivo,
                referencia_tipo,
                referencia_id,
                estorna_movimentacao_id,
                int(negative_alert),
                ocorrido_em,
                now,
            ),
        )
        mov_id = int(cur.lastrowid)

        if negative_alert:
            existing_alert = conn.execute(
                """
                SELECT id FROM pendencias
                WHERE tipo = ? AND status = ? AND produto_id = ?
                LIMIT 1;
                """,
                (TipoPendencia.ESTOQUE_NEGATIVO.value, StatusPendencia.ABERTA.value, produto_id),
            ).fetchone()
            if existing_alert is None:
                conn.execute(
                    """
                    INSERT INTO pendencias (
                        tipo, status, produto_id, descricao, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        TipoPendencia.ESTOQUE_NEGATIVO.value,
                        StatusPendencia.ABERTA.value,
                        produto_id,
                        f"Negative stock alert (fisico={new_fisico}, disponivel={new_disp}) after {tipo.value}",
                        now,
                        now,
                    ),
                )

        row = conn.execute("SELECT * FROM movimentacoes WHERE id = ?;", (mov_id,)).fetchone()
        return self._row_to_movement(row)

    def _reconcile_state_before_reversal(
        self,
        conn: sqlite3.Connection,
        original: MovementRecord,
        occurred_iso: str,
    ) -> None:
        now = _now_iso()
        if original.tipo == TipoMovimentacao.VENDA_LOJA_DESPACHO and original.referencia_tipo == "item_pedido":
            item_id = original.referencia_id
            # Block if an unreversed return already exists for this order item
            unreversed_return = (
                self._find_unreversed_return_movement(conn, int(item_id))
                if item_id is not None
                else None
            )
            if unreversed_return is not None:
                raise ReversalError(
                    "Cannot reverse dispatch movement while an unreversed return exists for this order item."
                )

            other_active_dispatch = conn.execute(
                """
                SELECT m.id FROM movimentacoes m
                LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                WHERE m.referencia_tipo = 'item_pedido'
                  AND m.referencia_id = ?
                  AND m.tipo = 'VENDA_LOJA_DESPACHO'
                  AND m.id != ?
                  AND rev.id IS NULL
                LIMIT 1;
                """,
                (item_id, original.id),
            ).fetchone()
            if other_active_dispatch is None:
                conn.execute(
                    """
                    UPDATE itens_pedido
                    SET estado_estoque = 'RESERVADO',
                        baixa_despacho_aplicada = 0,
                        confirmacao_manual_despacho = 0,
                        despachado_em = NULL,
                        data_evento_efetivo = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (occurred_iso, now, item_id),
                )

        elif (
            original.tipo in (TipoMovimentacao.DEVOLUCAO_CASA_OK, TipoMovimentacao.DEVOLUCAO_AVARIADA)
            and original.referencia_tipo == "recebimento_devolucao"
        ):
            rec_row = conn.execute(
                "SELECT * FROM recebimentos_devolucao WHERE id = ?;",
                (original.referencia_id,),
            ).fetchone()
            if rec_row is not None:
                item_id = int(rec_row["item_pedido_id"])
                conn.execute(
                    "UPDATE recebimentos_devolucao SET estornado = 1 WHERE id = ?;",
                    (rec_row["id"],),
                )
                if rec_row["tipo_retorno"] == TipoRetorno.VENDA_OK.value:
                    conn.execute(
                        """
                        UPDATE itens_pedido_componentes
                        SET quantidade_recebida_ok = MAX(0, quantidade_recebida_ok - ?)
                        WHERE item_pedido_id = ? AND produto_id = ?;
                        """,
                        (int(rec_row["quantidade"]), item_id, int(rec_row["produto_id"])),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE itens_pedido_componentes
                        SET quantidade_recebida_avariada = MAX(0, quantidade_recebida_avariada - ?)
                        WHERE item_pedido_id = ? AND produto_id = ?;
                        """,
                        (int(rec_row["quantidade"]), item_id, int(rec_row["produto_id"])),
                    )
                self._refresh_order_item_return_status(
                    conn,
                    item_id,
                    occurred_iso,
                    now,
                    reversal_event_iso=occurred_iso,
                )

        elif (
            original.tipo in (TipoMovimentacao.DEVOLUCAO_CASA_OK, TipoMovimentacao.DEVOLUCAO_AVARIADA)
            and original.referencia_tipo == "item_pedido"
        ):
            item_id = original.referencia_id
            if item_id is not None:
                qty_mag = abs(int(original.delta_fisico))
                if original.tipo == TipoMovimentacao.DEVOLUCAO_CASA_OK:
                    conn.execute(
                        """
                        UPDATE itens_pedido_componentes
                        SET quantidade_recebida_ok = MAX(0, quantidade_recebida_ok - ?)
                        WHERE item_pedido_id = ? AND produto_id = ?;
                        """,
                        (qty_mag, item_id, original.produto_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE itens_pedido_componentes
                        SET quantidade_recebida_avariada = MAX(0, quantidade_recebida_avariada - ?)
                        WHERE item_pedido_id = ? AND produto_id = ?;
                        """,
                        (qty_mag, item_id, original.produto_id),
                    )
            other_active_return = conn.execute(
                """
                SELECT m.id FROM movimentacoes m
                LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                WHERE m.referencia_tipo = 'item_pedido'
                  AND m.referencia_id = ?
                  AND m.tipo IN ('DEVOLUCAO_CASA_OK', 'DEVOLUCAO_AVARIADA')
                  AND m.id != ?
                  AND rev.id IS NULL
                LIMIT 1;
                """,
                (item_id, original.id),
            ).fetchone()
            if other_active_return is None:
                conn.execute(
                    """
                    UPDATE itens_pedido
                    SET estado_estoque = 'DEVOLUCAO_ABERTA',
                        retorno_confirmado_em = NULL,
                        tipo_retorno = NULL,
                        data_evento_efetivo = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (occurred_iso, now, item_id),
                )

        elif original.tipo == TipoMovimentacao.REMESSA_FULL_SAIDA and original.referencia_tipo == "item_remessa":
            item_row = conn.execute(
                "SELECT * FROM itens_remessa WHERE id = ?;", (original.referencia_id,)
            ).fetchone()
            if item_row is not None:
                rem_agg = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantidade_recebida + quantidade_retornada + quantidade_perdida), 0) AS settled
                    FROM itens_remessa
                    WHERE remessa_id = ?;
                    """,
                    (item_row["remessa_id"],),
                ).fetchone()
                if rem_agg is not None and int(rem_agg["settled"]) > 0:
                    raise ReversalError(
                        "Cannot reverse shipment dispatch after receipts/returns/losses were recorded."
                    )
                other_active = conn.execute(
                    """
                    SELECT m.id
                    FROM itens_remessa ir
                    JOIN movimentacoes m
                      ON m.referencia_tipo = 'item_remessa'
                     AND m.referencia_id = ir.id
                     AND m.tipo = 'REMESSA_FULL_SAIDA'
                    LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                    WHERE ir.remessa_id = ?
                      AND m.id != ?
                      AND rev.id IS NULL
                    LIMIT 1;
                    """,
                    (item_row["remessa_id"], original.id),
                ).fetchone()
                if other_active is not None:
                    raise ReversalError(
                        "Remessa possui outros itens ativos; use o estorno da remessa completa."
                    )
                conn.execute(
                    "UPDATE remessas SET status = 'CANCELADA', updated_at = ? WHERE id = ?;",
                    (now, item_row["remessa_id"]),
                )

        elif original.tipo == TipoMovimentacao.REMESSA_FULL_RETORNO and original.referencia_tipo == "recebimento":
            rec_row = conn.execute(
                "SELECT * FROM recebimentos WHERE id = ?;", (original.referencia_id,)
            ).fetchone()
            if rec_row is not None:
                conn.execute(
                    """
                    UPDATE itens_remessa
                    SET quantidade_retornada = quantidade_retornada - ?
                    WHERE id = ?;
                    """,
                    (abs(original.delta_fisico), rec_row["item_remessa_id"]),
                )
                self._refresh_shipment_status(conn, int(rec_row["remessa_id"]), now)

        elif original.tipo == TipoMovimentacao.ENTRADA_COMPRA and self._has_table(conn, "compras_fornecedor"):
            conn.execute(
                """
                UPDATE compras_fornecedor
                SET status = 'EM_CAMINHO', recebida_em = NULL,
                    movimentacao_id = NULL, updated_at = ?
                WHERE movimentacao_id = ? AND status = 'RECEBIDA';
                """,
                (now, original.id),
            )

    def _refresh_shipment_status(self, conn: sqlite3.Connection, remessa_id: int, now: str) -> None:
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(quantidade_enviada), 0) AS enviada,
                COALESCE(SUM(quantidade_recebida), 0) AS recebida,
                COALESCE(SUM(quantidade_retornada), 0) AS retornada,
                COALESCE(SUM(quantidade_perdida), 0) AS perdida
            FROM itens_remessa
            WHERE remessa_id = ?;
            """,
            (remessa_id,),
        ).fetchone()
        enviada = int(agg["enviada"])
        recebida = int(agg["recebida"])
        retornada = int(agg["retornada"])
        perdida = int(agg["perdida"])
        settled = recebida + retornada + perdida

        if settled == 0:
            new_status = StatusRemessa.ABERTA
        elif settled < enviada:
            new_status = StatusRemessa.PARCIAL
        elif retornada > 0 or perdida > 0:
            new_status = StatusRemessa.ENCERRADA
        else:
            new_status = StatusRemessa.RECEBIDA

        conn.execute(
            "UPDATE remessas SET status = ?, updated_at = ? WHERE id = ?;",
            (new_status.value, now, remessa_id),
        )

    def _fetch_shipment_summary(self, conn: sqlite3.Connection, remessa_id: int) -> ShipmentSummary:
        rem = conn.execute("SELECT * FROM remessas WHERE id = ?;", (remessa_id,)).fetchone()
        if rem is None:
            raise NotFoundError(f"Remessa {remessa_id} não encontrada.")
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(quantidade_enviada), 0) AS enviada,
                COALESCE(SUM(quantidade_recebida), 0) AS recebida,
                COALESCE(SUM(quantidade_retornada), 0) AS retornada,
                COALESCE(SUM(quantidade_perdida), 0) AS perdida
            FROM itens_remessa
            WHERE remessa_id = ?;
            """,
            (remessa_id,),
        ).fetchone()
        enviada = int(agg["enviada"])
        recebida = int(agg["recebida"])
        retornada = int(agg["retornada"])
        perdida = int(agg["perdida"])
        status = StatusRemessa(rem["status"])
        return ShipmentSummary(
            id=int(rem["id"]),
            codigo=rem["codigo"],
            status=status,
            enviada_em=rem["enviada_em"],
            total_enviada=enviada,
            total_recebida=recebida,
            total_retornada=retornada,
            total_perdida=perdida,
            total_pendente=0 if status == StatusRemessa.CANCELADA else enviada - recebida - retornada - perdida,
        )

    # ------------------------------------------------------------------
    # Replenishment Config, Purchases Helpers & Daily Balance Snapshots
    # ------------------------------------------------------------------

    def _fetch_replenishment_config_in_conn(self, conn: sqlite3.Connection) -> ReplenishmentConfig:
        row = conn.execute("SELECT * FROM config_reposicao WHERE id = 1;").fetchone()
        if row is None:
            return ReplenishmentConfig()
        return self._row_to_replenishment_config(row)

    @staticmethod
    def _row_to_replenishment_config(row: sqlite3.Row) -> ReplenishmentConfig:
        return ReplenishmentConfig(
            lead_time_full_dias=int(row["lead_time_full_dias"]),
            ciclo_reposicao_full_dias=int(row["ciclo_reposicao_full_dias"]),
            lead_time_fornecedor_dias=int(row["lead_time_fornecedor_dias"]),
            ciclo_compra_dias=int(row["ciclo_compra_dias"]),
            reserva_minima_casa=int(row["reserva_minima_casa"]),
            horizonte_padrao_semanas=int(row["horizonte_padrao_semanas"]),
            nivel_seguranca_padrao=NivelSeguranca(row["nivel_seguranca_padrao"]),
            updated_at=row["updated_at"],
        )

    def _fetch_supplier_purchase(self, conn: sqlite3.Connection, compra_id: int) -> SupplierPurchase:
        row = conn.execute(
            """
            SELECT cf.*, p.codigo_interno, p.nome AS produto_nome
            FROM compras_fornecedor cf
            JOIN produtos p ON p.id = cf.produto_id
            WHERE cf.id = ?;
            """,
            (compra_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Compra de fornecedor {compra_id} não encontrada.")
        return self._row_to_supplier_purchase(row)

    @staticmethod
    def _row_to_supplier_purchase(row: sqlite3.Row) -> SupplierPurchase:
        return SupplierPurchase(
            id=int(row["id"]),
            produto_id=int(row["produto_id"]),
            codigo_interno=str(row["codigo_interno"]),
            produto_nome=str(row["produto_nome"]),
            quantidade=int(row["quantidade"]),
            status=StatusCompraFornecedor(row["status"]),
            pedido_em=str(row["pedido_em"]),
            previsao_chegada_em=row["previsao_chegada_em"],
            recebida_em=row["recebida_em"],
            movimentacao_id=(
                int(row["movimentacao_id"]) if row["movimentacao_id"] is not None else None
            ),
            observacoes=row["observacoes"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def record_daily_snapshots(
        self,
        *,
        snapshot_date: date | datetime | str | None = None,
        produto_ids: Sequence[int] | None = None,
        fonte: str = "MANUAL",
    ) -> list[DailyBalanceSnapshot]:
        """Idempotently record daily São Paulo balance snapshots in `historico_saldos_diarios`."""
        target_date = self._resolve_local_date(snapshot_date)
        conn = self._connect()
        try:
            with transaction(conn):
                return self._record_daily_snapshots_in_conn(
                    conn,
                    snapshot_date=target_date,
                    produto_ids=produto_ids,
                    fonte=fonte,
                )
        finally:
            conn.close()

    def list_daily_snapshots(
        self,
        *,
        produto_id: int | None = None,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
    ) -> list[DailyBalanceSnapshot]:
        """List stored daily snapshots ordered by date, product."""
        conn = self._connect()
        try:
            if not self._has_table(conn, "historico_saldos_diarios"):
                return []
            clauses: list[str] = []
            params: list[object] = []
            if produto_id is not None:
                clauses.append("produto_id = ?")
                params.append(produto_id)
            if start_date is not None:
                clauses.append("data_referencia >= ?")
                params.append(
                    start_date.isoformat() if isinstance(start_date, date) else str(start_date)
                )
            if end_date is not None:
                clauses.append("data_referencia <= ?")
                params.append(
                    end_date.isoformat() if isinstance(end_date, date) else str(end_date)
                )
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM historico_saldos_diarios {where_sql} ORDER BY data_referencia ASC, produto_id ASC;",
                tuple(params),
            ).fetchall()
            return [self._row_to_daily_snapshot(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _resolve_local_date(value: date | datetime | str | None) -> date:
        if value is None:
            return datetime.now(SAO_PAULO_TZ).date()
        if isinstance(value, datetime):
            return ensure_aware_sao_paulo(value, field_name="snapshot_date").date()
        if isinstance(value, date):
            return value
        text = str(value).strip()
        if len(text) == 10:
            return date.fromisoformat(text)
        return ensure_aware_sao_paulo(text, field_name="snapshot_date").date()

    @staticmethod
    def _row_to_daily_snapshot(row: sqlite3.Row) -> DailyBalanceSnapshot:
        return DailyBalanceSnapshot(
            data_referencia=str(row["data_referencia"]),
            produto_id=int(row["produto_id"]),
            casa_disponivel=(
                int(row["casa_disponivel"]) if row["casa_disponivel"] is not None else None
            ),
            casa_fisico=int(row["casa_fisico"]) if row["casa_fisico"] is not None else None,
            casa_reservado=(
                int(row["casa_reservado"]) if row["casa_reservado"] is not None else None
            ),
            full_aptas=int(row["full_aptas"]) if row["full_aptas"] is not None else None,
            full_a_caminho=(
                int(row["full_a_caminho"]) if row["full_a_caminho"] is not None else None
            ),
            casa_status=StatusDisponibilidade(row["casa_status"]),
            full_status=StatusDisponibilidade(row["full_status"]),
            fonte=str(row["fonte"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _compute_full_positions_for_day(
        self, conn: sqlite3.Connection, target_date: date
    ) -> dict[int, tuple[int, int, StatusDisponibilidade]]:
        """Return observed `{produto_id: (aptas, a_caminho, status)}` from Full lots on `target_date`."""
        # Lot timestamps are normalized to São Paulo when persisted.
        date_prefix = target_date.isoformat()
        day_lots = conn.execute(
            """
            SELECT id, abrangencia FROM lotes_posicoes_full
            WHERE referencia_em >= ? AND referencia_em < ?
            ORDER BY referencia_em, id;
            """,
            (date_prefix, (target_date + timedelta(days=1)).isoformat()),
        ).fetchall()
        if not day_lots:
            return {}

        links = conn.execute(
            """
            SELECT produto_id, valor_identificador
            FROM vinculos_externos
            WHERE tipo_identificador = 'codigo_ml'
              AND confirmado = 1
              AND fora_de_escopo = 0
              AND produto_id IS NOT NULL;
            """
        ).fetchall()
        code_to_pid = {str(r["valor_identificador"]): int(r["produto_id"]) for r in links}

        latest_complete_idx = -1
        for idx, lot in enumerate(day_lots):
            if lot["abrangencia"] == AbrangenciaLoteFull.COMPLETO.value:
                latest_complete_idx = idx

        observed_by_code: dict[str, tuple[int | None, int, int]] = {}
        if latest_complete_idx >= 0:
            observed_by_code.update({code: (pid, 0, 0) for code, pid in code_to_pid.items()})
        for lot in day_lots[max(0, latest_complete_idx):]:
            for position in conn.execute(
                """
                SELECT codigo_ml, produto_id, aptas_venda, entrada_pendente, em_transferencia
                FROM posicoes_full WHERE lote_id = ?;
                """,
                (lot["id"],),
            ):
                code = str(position["codigo_ml"])
                pid = position["produto_id"] or code_to_pid.get(code)
                observed_by_code[code] = (
                    pid,
                    int(position["aptas_venda"]),
                    int(position["entrada_pendente"]) + int(position["em_transferencia"]),
                )

        totals: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        for pid, aptas, incoming in observed_by_code.values():
            if pid is not None:
                totals[pid][0] += aptas
                totals[pid][1] += incoming
        missing_pids = {pid for code, pid in code_to_pid.items() if code not in observed_by_code}
        return {
            pid: (
                aptas,
                incoming,
                StatusDisponibilidade.DISPONIVEL if aptas > 0
                else StatusDisponibilidade.DESCONHECIDO if pid in missing_pids
                else StatusDisponibilidade.RUPTURA_CONFIRMADA,
            )
            for pid, (aptas, incoming) in totals.items()
        }

    def _compute_casa_balances_as_of(
        self,
        conn: sqlite3.Connection,
        *,
        produto_ids: Sequence[int],
        target_date: date,
    ) -> dict[int, tuple[int, int, int, int]]:
        """Return `{pid: (fisico, indisponivel, reservado, disponivel)}` at end of `target_date`."""
        pid_set = set(produto_ids)
        if not pid_set:
            return {}

        today_sp = datetime.now(SAO_PAULO_TZ).date()
        placeholders = ",".join("?" for _ in pid_set)
        mov_rows = conn.execute(
            f"""
            SELECT produto_id, delta_fisico, delta_indisponivel, ocorrido_em
            FROM movimentacoes
            WHERE produto_id IN ({placeholders});
            """,
            tuple(pid_set),
        ).fetchall()

        fisico_map: dict[int, int] = defaultdict(int)
        indisp_map: dict[int, int] = defaultdict(int)
        for mr in mov_rows:
            if ensure_aware_sao_paulo(mr["ocorrido_em"]).date() <= target_date:
                pid = int(mr["produto_id"])
                fisico_map[pid] += int(mr["delta_fisico"])
                indisp_map[pid] += int(mr["delta_indisponivel"])

        reservado_map: dict[int, int] = defaultdict(int)
        if target_date >= today_sp:
            order_rows = conn.execute(
                """
                SELECT * FROM itens_pedido
                WHERE canal = 'CASA'
                  AND estado_estoque = 'RESERVADO'
                  AND fora_de_escopo = 0;
                """
            ).fetchall()
            for orow in order_rows:
                for comp_pid, qty in self._expand_order_item_row(conn, orow):
                    if comp_pid in pid_set:
                        reservado_map[comp_pid] += qty
        else:
            order_rows = conn.execute(
                """
                SELECT ip.*, ped.data_venda
                FROM itens_pedido ip
                JOIN pedidos ped ON ped.id = ip.pedido_id
                WHERE ip.canal = 'CASA'
                  AND ip.fora_de_escopo = 0
                  AND ip.historico_pre_corte = 0;
                """
            ).fetchall()
            for orow in order_rows:
                sale_d = ensure_aware_sao_paulo(orow["data_venda"]).date()
                if sale_d > target_date:
                    continue
                est = orow["estado_estoque"]
                is_res = False
                if est == EstadoEstoqueItem.RESERVADO.value:
                    is_res = True
                elif est == EstadoEstoqueItem.CANCELADO.value:
                    ev_raw = orow["data_evento_efetivo"]
                    if ev_raw is not None and target_date < ensure_aware_sao_paulo(ev_raw).date():
                        is_res = True
                else:
                    disp_raw = orow["despachado_em"] or orow["data_evento_efetivo"]
                    if disp_raw is not None and target_date < ensure_aware_sao_paulo(disp_raw).date():
                        is_res = True
                if is_res:
                    for comp_pid, qty in self._expand_order_item_row(conn, orow):
                        if comp_pid in pid_set:
                            reservado_map[comp_pid] += qty

        return {
            pid: (
                fisico_map[pid],
                indisp_map[pid],
                reservado_map[pid],
                compute_available(fisico_map[pid], indisp_map[pid], reservado_map[pid]),
            )
            for pid in fisico_map
        }

    def _record_daily_snapshots_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        snapshot_date: date,
        produto_ids: Sequence[int] | None,
        fonte: str,
    ) -> list[DailyBalanceSnapshot]:
        if not self._has_table(conn, "historico_saldos_diarios"):
            return []

        if produto_ids is None:
            prod_rows = conn.execute(
                """
                SELECT id FROM produtos
                WHERE eh_kit = 0 AND controla_estoque = 1 AND fora_de_escopo = 0 AND ativo = 1
                ORDER BY id;
                """
            ).fetchall()
            target_pids = [int(r["id"]) for r in prod_rows]
        else:
            unique_pids = sorted({int(pid) for pid in produto_ids})
            if not unique_pids:
                return []
            placeholders = ",".join("?" for _ in unique_pids)
            prod_rows = conn.execute(
                f"""
                SELECT id FROM produtos
                WHERE id IN ({placeholders})
                  AND eh_kit = 0 AND controla_estoque = 1 AND fora_de_escopo = 0;
                """,
                tuple(unique_pids),
            ).fetchall()
            target_pids = [int(r["id"]) for r in prod_rows]

        if not target_pids:
            return []

        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_date = (
            ensure_aware_sao_paulo(cfg["abertura_em"]).date()
            if cfg is not None and cfg["abertura_em"]
            else None
        )
        casa_known = abertura_date is not None and snapshot_date >= abertura_date

        casa_balances = (
            self._compute_casa_balances_as_of(conn, produto_ids=target_pids, target_date=snapshot_date)
            if casa_known
            else {}
        )
        full_by_pid = self._compute_full_positions_for_day(conn, snapshot_date) if casa_known else {}

        date_str = snapshot_date.isoformat()
        placeholders = ",".join("?" for _ in target_pids)
        existing_rows = conn.execute(
            f"""
            SELECT * FROM historico_saldos_diarios
            WHERE data_referencia = ? AND produto_id IN ({placeholders});
            """,
            (date_str, *target_pids),
        ).fetchall()
        existing_by_pid = {int(r["produto_id"]): r for r in existing_rows}

        now = _now_iso()
        clean_fonte = normalize_whitespace(fonte) or "SISTEMA"
        saved: list[DailyBalanceSnapshot] = []

        for pid in target_pids:
            existing = existing_by_pid.get(pid)
            if pid in casa_balances:
                fisico, _indisp, reservado, disponivel = casa_balances[pid]
                casa_status = (
                    StatusDisponibilidade.DISPONIVEL
                    if disponivel > 0
                    else StatusDisponibilidade.RUPTURA_CONFIRMADA
                )
            else:
                disponivel = None
                fisico = None
                reservado = None
                casa_status = StatusDisponibilidade.DESCONHECIDO

            if pid in full_by_pid:
                full_aptas, full_a_caminho, full_status = full_by_pid[pid]
            elif (
                casa_known
                and existing is not None
                and existing["full_status"] != StatusDisponibilidade.DESCONHECIDO.value
            ):
                full_aptas = int(existing["full_aptas"]) if existing["full_aptas"] is not None else None
                full_a_caminho = (
                    int(existing["full_a_caminho"]) if existing["full_a_caminho"] is not None else None
                )
                full_status = StatusDisponibilidade(existing["full_status"])
            else:
                full_aptas = None
                full_a_caminho = None
                full_status = StatusDisponibilidade.DESCONHECIDO

            conn.execute(
                """
                INSERT INTO historico_saldos_diarios (
                    data_referencia, produto_id, casa_disponivel, casa_fisico, casa_reservado,
                    full_aptas, full_a_caminho, casa_status, full_status,
                    fonte, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(data_referencia, produto_id) DO UPDATE SET
                    casa_disponivel = excluded.casa_disponivel,
                    casa_fisico = excluded.casa_fisico,
                    casa_reservado = excluded.casa_reservado,
                    full_aptas = excluded.full_aptas,
                    full_a_caminho = excluded.full_a_caminho,
                    casa_status = excluded.casa_status,
                    full_status = excluded.full_status,
                    fonte = excluded.fonte,
                    updated_at = excluded.updated_at;
                """,
                (
                    date_str,
                    pid,
                    disponivel,
                    fisico,
                    reservado,
                    full_aptas,
                    full_a_caminho,
                    casa_status.value,
                    full_status.value,
                    clean_fonte,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM historico_saldos_diarios WHERE data_referencia = ? AND produto_id = ?;",
                (date_str, pid),
            ).fetchone()
            if row is not None:
                saved.append(self._row_to_daily_snapshot(row))

        return saved
