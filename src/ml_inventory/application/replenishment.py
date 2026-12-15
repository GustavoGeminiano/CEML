"""Phase 6A demand extraction, daily availability reconstruction, and replenishment planner."""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ml_inventory.adapters.sqlite.connection import connect_sqlite
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    CanalLogistico,
    EstadoEstoqueItem,
    NivelSeguranca,
    StatusCompraFornecedor,
    StatusDisponibilidade,
    TipoMovimentacao,
    TipoRetorno,
)
from ml_inventory.domain.errors import ValidationError
from ml_inventory.domain.forecasting import (
    CalendarProfile,
    DailyDemandPoint,
    SkuForecastInput,
    SkuForecastSummary,
    build_horizon_daily_rates,
    forecast_catalog_demand,
    forecast_horizon_quantile,
)
from ml_inventory.domain.models import Product, ReplenishmentConfig, StockBalance
from ml_inventory.domain.normalization import SAO_PAULO_TZ, ensure_aware_sao_paulo
from ml_inventory.domain.rules import expand_kit_components


@dataclass(frozen=True)
class DailyDemandRow:
    """Extracted net daily demand per physical SKU, channel, and local São Paulo date."""

    data: date
    produto_id: int
    canal: CanalLogistico
    demanda_bruta: int
    devolucoes_ok: int
    demanda_liquida: int
    demanda_pre_corte: int = 0


@dataclass(frozen=True)
class DailyAvailabilityRow:
    """Reconstructed or snapshotted daily availability per physical SKU."""

    data: date
    produto_id: int
    casa_disponivel: int | None
    casa_fisico: int | None
    casa_reservado: int | None
    full_aptas: int | None
    full_a_caminho: int | None
    status_casa: StatusDisponibilidade
    status_full: StatusDisponibilidade
    fonte: str


@dataclass(frozen=True)
class ReplenishmentItemPlan:
    """Full send-today and Echelon supplier-purchase plan for one physical SKU."""

    produto_id: int
    codigo_interno: str
    nome: str
    modelo: str | None
    cor: str | None
    tamanho: str | None
    # Stock & transit positions
    casa_fisico: int
    casa_reservado: int
    casa_indisponivel: int
    casa_disponivel: int
    casa_disponivel_livre: int
    full_aptas: int
    remessas_pendentes: int
    full_entrada_pendente: int
    full_em_transferencia: int
    transito_full_reconciliado: int
    divergencia_transito_full: bool
    divergencia_transito_detalhe: str | None
    compras_em_caminho: int
    estoque_echelon: int
    # Forecast summary
    taxa_diaria_total: float
    taxa_diaria_full: float
    taxa_diaria_casa: float
    share_full: float
    share_casa: float
    base_share: str
    base_previsao: str
    dias_disponiveis_total: int
    dias_disponiveis_simultaneos: int
    dias_ruptura_casa: int
    dias_ruptura_full: int
    metodo_protecao: str
    # Full replenishment
    horizonte_full_dias: int
    estoque_full_projetado_chegada: int
    dias_ate_zerar_full: int | None
    risco_ruptura_antes_chegada: bool
    demanda_full_pos_chegada_esperada: float
    alvo_full_pos_chegada: int
    necessidade_full: int
    enviar_hoje: int
    falta_para_completar_full: int
    # Supplier purchase (Echelon)
    horizonte_compra_dias: int
    demanda_total_compra_esperada: float
    alvo_echelon_compra: int
    sugestao_compra: int
    # Plain Portuguese explanations
    explicacao_demanda: str
    explicacao_full: str
    explicacao_compra: str
    explicacao_resumo: str
    alvo_casa_compra: int = 0
    dias_sem_venda_pre_corte: int | None = None


    @property
    def estoque_da_rede(self) -> int:
        return self.casa_disponivel + self.full_aptas + self.transito_full_reconciliado

    @property
    def frase_envio(self) -> str:
        if self.base_previsao == "SEM_VENDAS_RECENTES":
            return "Sem vendas nos últimos 90+ dias; revisar antes de enviar ao Full."
        if self.base_previsao == "SEM_HISTORICO":
            return "Ainda falta histórico de vendas para estimar o envio."
        return (
            f"Na chegada da remessa, a previsão é de {self.estoque_full_projetado_chegada} "
            f"peça(s) no Full para uma meta de {self.alvo_full_pos_chegada}."
        )

    @property
    def frase_compra(self) -> str:
        if self.base_previsao == "SEM_VENDAS_RECENTES":
            return "Sem vendas nos últimos 90+ dias; revisar antes de repor."
        if self.base_previsao == "SEM_HISTORICO" and not self.sugestao_compra:
            return "Ainda falta histórico de vendas para estimar a compra."
        if self.falta_para_completar_full > 0 and self.sugestao_compra > 0:
            casa_part = max(0, self.sugestao_compra - self.falta_para_completar_full)
            return (
                f"Comprar {self.sugestao_compra}: {casa_part} para vendas de Casa "
                f"(meta {self.alvo_casa_compra}) + {self.falta_para_completar_full} "
                f"para completar o envio ao Full."
            )
        compra_echelon = max(0, self.alvo_echelon_compra - self.estoque_echelon)
        if self.sugestao_compra > compra_echelon or self.alvo_casa_compra > 0:
            return (
                f"Em Casa, a meta é {self.alvo_casa_compra} peça(s) (hoje: {self.casa_disponivel} em Casa "
                f"e {self.compras_em_caminho} a caminho); o estoque do Full não atende vendas de Casa."
            )
        return (
            f"A meta é ter {self.alvo_echelon_compra} peça(s), contando "
            f"{self.estoque_da_rede} na rede e {self.compras_em_caminho} a caminho do fornecedor."
        )


@dataclass(frozen=True)
class ReplenishmentPlanResult:
    """Complete replenishment plan snapshot across all active tracked physical SKUs."""

    data_referencia: date
    horizonte_semanas: int
    horizonte_dias: int
    nivel_seguranca: NivelSeguranca
    config: ReplenishmentConfig
    perfil_calendario: CalendarProfile
    itens: tuple[ReplenishmentItemPlan, ...]


def split_replenishment_lists(
    plan: ReplenishmentPlanResult,
) -> tuple[list[ReplenishmentItemPlan], list[ReplenishmentItemPlan]]:
    """Split and sort a plan into actionable `(enviar_full, comprar_casa)` lists."""
    enviar_full = sorted(
        (
            item
            for item in plan.itens
            if item.necessidade_full > 0 or item.risco_ruptura_antes_chegada
        ),
        key=lambda item: (
            not item.risco_ruptura_antes_chegada,
            -item.enviar_hoje,
            -item.necessidade_full,
            item.nome.casefold(),
            item.produto_id,
        ),
    )
    comprar_casa = sorted(
        (item for item in plan.itens if item.sugestao_compra > 0),
        key=lambda item: (
            -item.sugestao_compra,
            item.nome.casefold(),
            item.produto_id,
        ),
    )
    return enviar_full, comprar_casa


def _fmt_rate(val: float) -> str:
    return f"{val:.2f}".replace(".", ",")


class ReplenishmentService:
    """Application service assembling demand/availability series and replenishment plans."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.inventory = InventoryService(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.db_path)

    def _compute_sales_observed_until(
        self, conn: sqlite3.Connection, opening_date: date | None
    ) -> date | None:
        vendas_cov = conn.execute(
            """
            SELECT MAX(periodo_fim) AS max_fim, MAX(data_referencia) AS max_ref
            FROM importacoes
            WHERE tipo = 'VENDAS_BR' AND status = 'CONFIRMADA';
            """
        ).fetchone()
        max_ped_row = conn.execute(
            "SELECT MAX(data_venda) AS max_venda FROM pedidos;"
        ).fetchone()
        max_pedido_date = (
            ensure_aware_sao_paulo(max_ped_row["max_venda"]).date()
            if max_ped_row is not None and max_ped_row["max_venda"]
            else None
        )
        sales_dates: list[date] = []
        if vendas_cov is not None:
            for col in ("max_fim", "max_ref"):
                if vendas_cov[col]:
                    sales_dates.append(ensure_aware_sao_paulo(vendas_cov[col]).date())
        if sales_dates:
            if max_pedido_date is not None:
                sales_dates.append(max_pedido_date)
            return max(sales_dates)
        if (
            max_pedido_date is not None
            and opening_date is not None
            and max_pedido_date < opening_date
        ):
            return max_pedido_date
        return None

    def load_backtest_series(
        self, *, start_date: date, end_date: date
    ) -> tuple[SkuForecastInput, ...]:
        """Load point-in-time availability and reconstructed net sales for an explicit period."""
        if start_date > end_date:
            raise ValidationError("A data inicial deve ser anterior ou igual à data final.")
        database = Path(self.db_path).resolve()
        if not database.is_file():
            raise ValidationError(f"Banco de estoque não encontrado: {database}")
        conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN;")
            _, _, member_to_principal = self.inventory._load_groups_map(conn)

            def _canon(pid: int) -> int:
                return member_to_principal.get(pid, pid)

            opening = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
            opening_date = (
                ensure_aware_sao_paulo(opening["abertura_em"]).date()
                if opening is not None and opening["abertura_em"]
                else None
            )
            sales_observed_until = self._compute_sales_observed_until(conn, opening_date)

            availability = self._build_daily_availability_in_conn(
                conn, start_date=start_date, end_date=end_date
            )
            demand = self._extract_daily_demand_in_conn(
                conn, start_date=start_date, end_date=end_date
            )
            sales_agg: dict[tuple[int, date, CanalLogistico], list[int]] = defaultdict(lambda: [0, 0])
            for row in demand:
                cpid = _canon(row.produto_id)
                bucket = sales_agg[(cpid, row.data, row.canal)]
                bucket[0] += row.demanda_liquida
                bucket[1] += row.demanda_pre_corte

            full_products = {_canon(row.produto_id) for row in demand if row.canal == CanalLogistico.FULL}
            full_products.update(
                {
                    _canon(int(row["produto_id"]))
                    for row in conn.execute(
                        """
                        SELECT DISTINCT produto_id FROM vinculos_externos
                        WHERE tipo_identificador = 'codigo_ml' AND confirmado = 1
                          AND fora_de_escopo = 0 AND produto_id IS NOT NULL;
                        """
                    )
                }
            )
            inputs = []
            for product_id, days in availability.items():
                product = self.inventory._fetch_product(conn, product_id)
                points = []
                for day in days:
                    st_casa = day.status_casa
                    st_full = day.status_full
                    if sales_observed_until is not None and day.data > sales_observed_until:
                        st_casa = StatusDisponibilidade.DESCONHECIDO
                        st_full = StatusDisponibilidade.DESCONHECIDO
                    casa = sales_agg.get((product_id, day.data, CanalLogistico.CASA))
                    full = sales_agg.get((product_id, day.data, CanalLogistico.FULL))
                    points.append(
                        DailyDemandPoint(
                            data=day.data,
                            demanda_casa=casa[0] if casa else 0,
                            demanda_full=full[0] if full else 0,
                            status_casa=st_casa,
                            status_full=st_full,
                            demanda_pre_corte=(casa[1] if casa else 0) + (full[1] if full else 0),
                        )
                    )
                inputs.append(
                    SkuForecastInput(
                        produto_id=product.id,
                        codigo_interno=product.codigo_interno,
                        nome=product.nome,
                        modelo=product.modelo,
                        cor=product.cor,
                        tamanho=product.tamanho,
                        has_full_channel=product_id in full_products or any(
                            day.status_full != StatusDisponibilidade.DESCONHECIDO for day in days
                        ),
                        daily_points=tuple(points),
                    )
                )
            return tuple(inputs)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Daily Demand Extractor & Availability Series
    # ------------------------------------------------------------------

    def extract_daily_demand(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        produto_id: int | None = None,
    ) -> list[DailyDemandRow]:
        """Extract net daily demand by `(data_local_sp, produto_id, canal)` without double-counting."""
        conn = self._connect()
        try:
            return self._extract_daily_demand_in_conn(
                conn,
                start_date=start_date,
                end_date=end_date,
                produto_id=produto_id,
            )
        finally:
            conn.close()

    def _extract_daily_demand_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        produto_id: int | None = None,
    ) -> list[DailyDemandRow]:
        tracked_rows = conn.execute(
            """
            SELECT id FROM produtos
            WHERE eh_kit = 0 AND controla_estoque = 1 AND fora_de_escopo = 0;
            """
        ).fetchall()
        tracked_pids = {int(r["id"]) for r in tracked_rows}
        if not tracked_pids:
            return []
        opening = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        opening_at = (
            ensure_aware_sao_paulo(opening["abertura_em"])
            if opening and opening["abertura_em"]
            else None
        )

        has_comp_table = self.inventory._has_table(conn, "itens_pedido_componentes")
        has_rd_table = self.inventory._has_table(conn, "recebimentos_devolucao")

        item_rows = conn.execute(
            """
            SELECT ip.*, ped.data_venda
            FROM itens_pedido ip
            JOIN pedidos ped ON ped.id = ip.pedido_id
            WHERE ip.fora_de_escopo = 0
              AND ip.produto_id IS NOT NULL
            ORDER BY ped.data_venda, ip.id;
            """
        ).fetchall()

        comp_by_item: dict[int, list[tuple[int, int]]] = defaultdict(list)
        if has_comp_table:
            for cr in conn.execute(
                """
                SELECT item_pedido_id, produto_id, quantidade_total
                FROM itens_pedido_componentes
                ORDER BY item_pedido_id, produto_id;
                """
            ).fetchall():
                comp_by_item[int(cr["item_pedido_id"])].append(
                    (
                        int(cr["produto_id"]),
                        int(cr["quantidade_total"]),
                    )
                )

        # Unreversed VENDA_OK receipts from recebimentos_devolucao (linked to movimentacoes when present)
        rd_ok_by_item_prod: dict[tuple[int, int], int] = defaultdict(int)
        if has_rd_table:
            for rdr in conn.execute(
                """
                SELECT rd.item_pedido_id, rd.produto_id, SUM(
                    CASE WHEN rd.estornado = 0 AND rd.tipo_retorno = 'VENDA_OK'
                              AND NOT EXISTS (
                                SELECT 1 FROM movimentacoes m
                                JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                                WHERE m.referencia_tipo = 'recebimento_devolucao'
                                  AND m.referencia_id = rd.id
                              )
                         THEN rd.quantidade ELSE 0 END
                ) AS qty
                FROM recebimentos_devolucao rd
                GROUP BY rd.item_pedido_id, rd.produto_id;
                """
            ).fetchall():
                rd_ok_by_item_prod[(int(rdr["item_pedido_id"]), int(rdr["produto_id"]))] += int(
                    rdr["qty"]
                )

        # Unreversed legacy DEVOLUCAO_CASA_OK movements linked directly to item_pedido
        mov_ip_ok_by_item_prod: dict[tuple[int, int], int] = defaultdict(int)
        unlinked_ok_movs: list[tuple[date, int, int]] = []
        for mr in conn.execute(
            """
            SELECT m.produto_id, m.delta_fisico, m.referencia_tipo, m.referencia_id,
                   m.ocorrido_em, rev.id AS estorno_id
            FROM movimentacoes m
            LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
            WHERE m.tipo = 'DEVOLUCAO_CASA_OK';
            """
        ).fetchall():
            qty = max(0, int(mr["delta_fisico"])) if mr["estorno_id"] is None else 0
            ref_tipo = mr["referencia_tipo"]
            ref_id = mr["referencia_id"]
            pid = int(mr["produto_id"])
            if ref_tipo == "item_pedido" and ref_id is not None:
                mov_ip_ok_by_item_prod[(int(ref_id), pid)] += qty
            elif ref_tipo == "recebimento_devolucao" and ref_id is not None:
                # Already counted via rd_ok_by_item_prod
                continue
            elif qty > 0:
                ev_d = ensure_aware_sao_paulo(mr["ocorrido_em"]).date()
                unlinked_ok_movs.append((ev_d, pid, qty))

        kit_cache: dict[int, list[tuple[int, int]]] = {}
        prod_cache: dict[int, Product] = {}

        # Aggregate (date, pid, canal) -> [gross, ok_returns, net pre-cutoff sales]
        agg: dict[tuple[date, int, CanalLogistico], list[int]] = defaultdict(lambda: [0, 0, 0])

        for row in item_rows:
            estado = EstadoEstoqueItem(row["estado_estoque"])
            if estado == EstadoEstoqueItem.CANCELADO:
                has_dispatch = (
                    bool(row["baixa_despacho_aplicada"])
                    or bool(row["confirmacao_manual_despacho"])
                    or row["despachado_em"] is not None
                )
                if not has_dispatch:
                    continue

            sale_at = ensure_aware_sao_paulo(row["data_venda"])
            sale_date = sale_at.date()
            if start_date is not None and sale_date < start_date:
                continue
            if end_date is not None and sale_date > end_date:
                continue

            item_id = int(row["id"])
            canal = CanalLogistico(row["canal"])
            pre_cutoff = bool(row["historico_pre_corte"]) or (
                canal == CanalLogistico.FULL and opening_at is not None and sale_at < opening_at
            )
            frozen = comp_by_item.get(item_id)

            if frozen:
                pairs = frozen
            else:
                orig_pid = int(row["produto_id"])
                if orig_pid not in prod_cache:
                    prod_cache[orig_pid] = self.inventory._fetch_product(conn, orig_pid)
                prod_obj = prod_cache[orig_pid]
                if orig_pid not in kit_cache:
                    components = self.inventory._fetch_kit_components(conn, orig_pid) if prod_obj.eh_kit else ()
                    kit_cache[orig_pid] = expand_kit_components(
                        product_id=orig_pid,
                        eh_kit=prod_obj.eh_kit,
                        controla_estoque=prod_obj.controla_estoque,
                        fora_de_escopo=prod_obj.fora_de_escopo,
                        components=components,
                        units=1,
                        link_factor=1,
                    )
                multiplier = int(row["quantidade_pedida"]) * int(row["fator_quantidade"])
                pairs = [(pid, qty * multiplier) for pid, qty in kit_cache[orig_pid]]

            for comp_pid, total_qty in pairs:
                if comp_pid not in tracked_pids:
                    continue
                if produto_id is not None and comp_pid != produto_id:
                    continue

                key = (item_id, comp_pid)
                ok_qty = rd_ok_by_item_prod.get(key, 0) + mov_ip_ok_by_item_prod.get(key, 0)

                # Full and older records can have a confirmed return without a Casa receipt.
                if (
                    key not in rd_ok_by_item_prod
                    and key not in mov_ip_ok_by_item_prod
                    and estado == EstadoEstoqueItem.DEVOLVIDO_FINAL
                    and row["tipo_retorno"] == TipoRetorno.VENDA_OK.value
                    and row["retorno_confirmado_em"]
                ):
                    ok_qty = total_qty

                # AVARIADA returns are never deducted (remain real consumption)
                ok_qty = min(total_qty, max(0, ok_qty))
                bucket = agg[(sale_date, comp_pid, canal)]
                bucket[0] += total_qty
                bucket[1] += ok_qty
                if pre_cutoff:
                    bucket[2] += total_qty - ok_qty

        for ev_d, pid, qty in unlinked_ok_movs:
            if pid not in tracked_pids:
                continue
            if produto_id is not None and pid != produto_id:
                continue
            if start_date is not None and ev_d < start_date:
                continue
            if end_date is not None and ev_d > end_date:
                continue
            agg[(ev_d, pid, CanalLogistico.CASA)][1] += qty

        rows: list[DailyDemandRow] = []
        for (d, pid, canal), (gross, ret_ok, pre_cutoff) in sorted(
            agg.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2].value)
        ):
            net = max(0, gross - ret_ok)
            rows.append(
                DailyDemandRow(
                    data=d,
                    produto_id=pid,
                    canal=canal,
                    demanda_bruta=gross,
                    devolucoes_ok=ret_ok,
                    demanda_liquida=net,
                    demanda_pre_corte=min(pre_cutoff, net),
                )
            )
        return rows

    def build_daily_availability(
        self,
        *,
        start_date: date,
        end_date: date,
        produto_id: int | None = None,
    ) -> dict[int, list[DailyAvailabilityRow]]:
        """Reconstruct daily availability over `[start_date, end_date]` combining snapshots, movements, and Full lots."""
        if end_date < start_date:
            return {}
        conn = self._connect()
        try:
            return self._build_daily_availability_in_conn(
                conn,
                start_date=start_date,
                end_date=end_date,
                produto_id=produto_id,
            )
        finally:
            conn.close()

    def _build_daily_availability_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        start_date: date,
        end_date: date,
        produto_id: int | None = None,
    ) -> dict[int, list[DailyAvailabilityRow]]:
        _, members_by_group, member_to_principal = self.inventory._load_groups_map(conn)

        def _canon(pid: int) -> int:
            return member_to_principal.get(pid, pid)

        if produto_id is not None:
            prod_rows = conn.execute(
                """
                SELECT id, grupo_id FROM produtos
                WHERE id = ? AND eh_kit = 0 AND controla_estoque = 1 AND fora_de_escopo = 0;
                """,
                (produto_id,),
            ).fetchall()
            if not prod_rows:
                return {}
            pids = [produto_id]
            pid_set = {produto_id}
            gid = prod_rows[0]["grupo_id"]
            if gid is not None and int(gid) in members_by_group:
                query_pids = sorted({m.id for m in members_by_group[int(gid)]} | pid_set)
                raw_to_unit = {mid: produto_id for mid in query_pids}
            else:
                query_pids = [produto_id]
                raw_to_unit = {produto_id: produto_id}
        else:
            tracked_units = self.inventory._list_stock_unit_products_in_conn(
                conn, include_inactive=False, include_kits=False
            )
            pids = [p.id for p in tracked_units]
            if not pids:
                return {}
            pid_set = set(pids)
            raw_to_unit = {pid: pid for pid in pids}
            for raw_pid, principal_pid in member_to_principal.items():
                if principal_pid in pid_set:
                    raw_to_unit[raw_pid] = principal_pid
            query_pids = sorted(raw_to_unit.keys())

        cfg = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
        abertura_date = (
            ensure_aware_sao_paulo(cfg["abertura_em"]).date()
            if cfg is not None and cfg["abertura_em"]
            else None
        )

        # Load persisted snapshots keyed by stock unit
        snap_map: dict[tuple[date, int], sqlite3.Row] = {}
        if self.inventory._has_table(conn, "historico_saldos_diarios"):
            for sr in conn.execute(
                """
                SELECT * FROM historico_saldos_diarios
                WHERE data_referencia >= ? AND data_referencia <= ?;
                """,
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall():
                pid = int(sr["produto_id"])
                if pid in pid_set:
                    snap_map[(date.fromisoformat(sr["data_referencia"]), pid)] = sr

        # Precompute movements aggregated per stock unit and date
        mov_deltas: dict[int, dict[date, list[int]]] = defaultdict(
            lambda: defaultdict(lambda: [0, 0])
        )
        first_movement: dict[int, date] = {}
        base_fisico: dict[int, int] = defaultdict(int)
        base_indisp: dict[int, int] = defaultdict(int)
        placeholders = ",".join("?" for _ in query_pids)
        for mr in conn.execute(
            f"""
            SELECT produto_id, delta_fisico, delta_indisponivel, ocorrido_em
            FROM movimentacoes
            WHERE produto_id IN ({placeholders});
            """,
            tuple(query_pids),
        ).fetchall():
            unit_pid = raw_to_unit.get(int(mr["produto_id"]))
            if unit_pid is None:
                continue
            ev_d = ensure_aware_sao_paulo(mr["ocorrido_em"]).date()
            first_movement[unit_pid] = min(ev_d, first_movement.get(unit_pid, ev_d))
            df = int(mr["delta_fisico"])
            di = int(mr["delta_indisponivel"])
            if ev_d < start_date:
                base_fisico[unit_pid] += df
                base_indisp[unit_pid] += di
            elif ev_d <= end_date:
                mov_deltas[unit_pid][ev_d][0] += df
                mov_deltas[unit_pid][ev_d][1] += di

        # Precompute daily reserved intervals for CASA post-cutoff orders
        # Reservation active on day D if sale_date <= D < end_res_date (or still RESERVADO)
        res_events: dict[int, dict[date, int]] = defaultdict(lambda: defaultdict(int))
        base_res: dict[int, int] = defaultdict(int)
        for orow in conn.execute(
            """
            SELECT ip.*, ped.data_venda
            FROM itens_pedido ip
            JOIN pedidos ped ON ped.id = ip.pedido_id
            WHERE ip.canal = 'CASA'
              AND ip.fora_de_escopo = 0
              AND ip.historico_pre_corte = 0;
            """
        ).fetchall():
            sale_d = ensure_aware_sao_paulo(orow["data_venda"]).date()
            if sale_d > end_date:
                continue
            est = orow["estado_estoque"]
            end_res_d: date | None = None
            if est == EstadoEstoqueItem.CANCELADO.value:
                if orow["data_evento_efetivo"]:
                    end_res_d = ensure_aware_sao_paulo(orow["data_evento_efetivo"]).date()
                else:
                    end_res_d = sale_d
            elif est != EstadoEstoqueItem.RESERVADO.value:
                raw_ev = orow["despachado_em"] or orow["data_evento_efetivo"]
                end_res_d = ensure_aware_sao_paulo(raw_ev).date() if raw_ev else sale_d

            if end_res_d is not None and end_res_d <= sale_d:
                continue

            for comp_pid, qty in self.inventory._expand_order_item_row(conn, orow):
                unit_pid = raw_to_unit.get(comp_pid)
                if unit_pid is None:
                    continue
                if sale_d < start_date:
                    if end_res_d is None or end_res_d >= start_date:
                        base_res[unit_pid] += qty
                else:
                    res_events[unit_pid][sale_d] += qty
                if end_res_d is not None and start_date <= end_res_d <= end_date:
                    res_events[unit_pid][end_res_d] -= qty

        # Precompute Full lots grouped by local São Paulo date and consolidated per stock unit
        lot_dates: set[date] = set()
        for lr in conn.execute("SELECT referencia_em FROM lotes_posicoes_full;").fetchall():
            ld = ensure_aware_sao_paulo(lr["referencia_em"]).date()
            if start_date <= ld <= end_date:
                lot_dates.add(ld)
        full_by_day: dict[date, dict[int, tuple[int, int, StatusDisponibilidade]]] = {}
        for ld in sorted(lot_dates):
            raw_full = self.inventory._compute_full_positions_for_day(conn, ld)
            merged_day: dict[int, list[int | bool]] = {}
            for raw_pid, (aptas, a_cam, st) in raw_full.items():
                unit_pid = raw_to_unit.get(raw_pid)
                if unit_pid is None:
                    continue
                slot = merged_day.get(unit_pid)
                is_avail = st == StatusDisponibilidade.DISPONIVEL or aptas > 0
                if slot is None:
                    merged_day[unit_pid] = [aptas, a_cam, is_avail]
                else:
                    slot[0] = int(slot[0]) + aptas
                    slot[1] = int(slot[1]) + a_cam
                    slot[2] = bool(slot[2]) or is_avail
            full_by_day[ld] = {
                unit_pid: (
                    int(vals[0]),
                    int(vals[1]),
                    StatusDisponibilidade.DISPONIVEL
                    if bool(vals[2]) or int(vals[0]) > 0
                    else StatusDisponibilidade.RUPTURA_CONFIRMADA,
                )
                for unit_pid, vals in merged_day.items()
            }

        total_days = (end_date - start_date).days + 1
        all_dates = [start_date + timedelta(days=i) for i in range(total_days)]

        result: dict[int, list[DailyAvailabilityRow]] = {pid: [] for pid in pids}
        for pid in pids:
            cur_fis = base_fisico[pid]
            cur_ind = base_indisp[pid]
            cur_res = base_res[pid]
            for d in all_dates:
                if d in mov_deltas[pid]:
                    cur_fis += mov_deltas[pid][d][0]
                    cur_ind += mov_deltas[pid][d][1]
                if d in res_events[pid]:
                    cur_res += res_events[pid][d]

                snap = snap_map.get((d, pid))

                # Casa status & values
                if abertura_date is None or d < abertura_date:
                    c_disp = None
                    c_fis = None
                    c_res = None
                    st_casa = StatusDisponibilidade.DESCONHECIDO
                    fonte_casa = "PRE_ABERTURA"
                elif (
                    snap is not None
                    and snap["casa_status"] != StatusDisponibilidade.DESCONHECIDO.value
                ):
                    c_disp = int(snap["casa_disponivel"]) if snap["casa_disponivel"] is not None else None
                    c_fis = int(snap["casa_fisico"]) if snap["casa_fisico"] is not None else None
                    c_res = int(snap["casa_reservado"]) if snap["casa_reservado"] is not None else None
                    st_casa = StatusDisponibilidade(snap["casa_status"])
                    fonte_casa = str(snap["fonte"])
                elif pid in first_movement and first_movement[pid] <= d:
                    c_fis = cur_fis
                    c_res = cur_res
                    c_disp = cur_fis - cur_ind - cur_res
                    st_casa = (
                        StatusDisponibilidade.DISPONIVEL
                        if c_disp > 0
                        else StatusDisponibilidade.RUPTURA_CONFIRMADA
                    )
                    fonte_casa = "RECONSTRUCAO"
                else:
                    c_disp = c_fis = c_res = None
                    st_casa = StatusDisponibilidade.DESCONHECIDO
                    fonte_casa = "SEM_CONTAGEM"

                # Full status & values
                day_full = full_by_day.get(d, {})
                if abertura_date is None or d < abertura_date:
                    f_aptas = f_cam = None
                    st_full = StatusDisponibilidade.DESCONHECIDO
                    fonte_full = ""
                elif pid in day_full:
                    f_aptas, f_cam, st_full = day_full[pid]
                    fonte_full = "LOTE_FULL"
                elif (
                    snap is not None
                    and snap["full_status"] != StatusDisponibilidade.DESCONHECIDO.value
                ):
                    f_aptas = int(snap["full_aptas"]) if snap["full_aptas"] is not None else None
                    f_cam = int(snap["full_a_caminho"]) if snap["full_a_caminho"] is not None else None
                    st_full = StatusDisponibilidade(snap["full_status"])
                    fonte_full = str(snap["fonte"])
                else:
                    f_aptas = None
                    f_cam = None
                    st_full = StatusDisponibilidade.DESCONHECIDO
                    fonte_full = ""

                fonte = (
                    fonte_casa
                    if not fonte_full or fonte_casa == fonte_full
                    else f"{fonte_casa}+{fonte_full}"
                )
                result[pid].append(
                    DailyAvailabilityRow(
                        data=d,
                        produto_id=pid,
                        casa_disponivel=c_disp,
                        casa_fisico=c_fis,
                        casa_reservado=c_res,
                        full_aptas=f_aptas,
                        full_a_caminho=f_cam,
                        status_casa=st_casa,
                        status_full=st_full,
                        fonte=fonte,
                    )
                )
        return result

    # ------------------------------------------------------------------
    # Full Transit, Lost-Sales Projection & Echelon Replenishment Plan
    # ------------------------------------------------------------------

    def generate_plan(
        self,
        *,
        today: date | datetime | str | None = None,
        horizonte_semanas: int | None = None,
        nivel_seguranca: NivelSeguranca | str | None = None,
        lead_time_full_dias: int | None = None,
        ciclo_reposicao_full_dias: int | None = None,
        lead_time_fornecedor_dias: int | None = None,
        ciclo_compra_dias: int | None = None,
        reserva_minima_casa: int | None = None,
        lookback_days: int = 730,
    ) -> ReplenishmentPlanResult:
        """Plan with current balances. The reference date anchors demand and lead times."""
        ref_date = (
            self.inventory._resolve_local_date(today)
            if today is not None
            else datetime.now(SAO_PAULO_TZ).date()
        )
        conn = self._connect()
        try:
            conn.execute("BEGIN;")
            base_cfg = self.inventory._fetch_replenishment_config_in_conn(conn)
            chosen_weeks = base_cfg.horizonte_padrao_semanas if horizonte_semanas is None else int(horizonte_semanas)
            if chosen_weeks not in (1, 2, 3, 4):
                chosen_weeks = base_cfg.horizonte_padrao_semanas

            chosen_seg = (
                base_cfg.nivel_seguranca_padrao
                if nivel_seguranca is None
                else NivelSeguranca(str(nivel_seguranca).strip().upper())
            )
            effective_cfg = ReplenishmentConfig(
                lead_time_full_dias=(
                    base_cfg.lead_time_full_dias if lead_time_full_dias is None else max(0, int(lead_time_full_dias))
                ),
                ciclo_reposicao_full_dias=(
                    base_cfg.ciclo_reposicao_full_dias
                    if ciclo_reposicao_full_dias is None
                    else max(0, int(ciclo_reposicao_full_dias))
                ),
                lead_time_fornecedor_dias=(
                    base_cfg.lead_time_fornecedor_dias
                    if lead_time_fornecedor_dias is None
                    else max(0, int(lead_time_fornecedor_dias))
                ),
                ciclo_compra_dias=(
                    base_cfg.ciclo_compra_dias
                    if ciclo_compra_dias is None
                    else max(0, int(ciclo_compra_dias))
                ),
                reserva_minima_casa=(
                    base_cfg.reserva_minima_casa
                    if reserva_minima_casa is None
                    else max(0, int(reserva_minima_casa))
                ),
                horizonte_padrao_semanas=chosen_weeks,
                nivel_seguranca_padrao=chosen_seg,
                updated_at=base_cfg.updated_at,
            )

            horizonte_dias = effective_cfg.horizonte_padrao_semanas * 7
            h_full = effective_cfg.lead_time_full_dias + max(
                horizonte_dias,
                effective_cfg.ciclo_reposicao_full_dias,
            )
            h_compra = effective_cfg.lead_time_fornecedor_dias + max(
                horizonte_dias,
                effective_cfg.ciclo_compra_dias,
            )

            _, _, member_to_principal = self.inventory._load_groups_map(conn)

            def _canon(pid: int) -> int:
                return member_to_principal.get(pid, pid)

            tracked_products = self.inventory._list_stock_unit_products_in_conn(
                conn, include_inactive=False, include_kits=False
            )
            if not tracked_products:
                return ReplenishmentPlanResult(
                    data_referencia=ref_date,
                    horizonte_semanas=effective_cfg.horizonte_padrao_semanas,
                    horizonte_dias=horizonte_dias,
                    nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                    config=effective_cfg,
                    perfil_calendario=CalendarProfile(
                        weekday_multipliers=(1.0,) * 7,
                        month_band_multipliers={"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0},
                    ),
                    itens=(),
                )

            # Read the historical sales window.
            window_start = ref_date - timedelta(days=max(30, lookback_days))
            demand_rows = self._extract_daily_demand_in_conn(
                conn, start_date=window_start, end_date=ref_date
            )
            demand_map: dict[tuple[int, date], list[int]] = defaultdict(lambda: [0, 0, 0])
            opening = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1;").fetchone()
            earliest = ref_date
            opening_date: date | None = None
            if opening and opening["abertura_em"]:
                opening_date = ensure_aware_sao_paulo(opening["abertura_em"]).date()
                earliest = min(earliest, max(window_start, opening_date))

            sales_observed_until = self._compute_sales_observed_until(conn, opening_date)
            pre_cutoff_candidates = [ref_date]
            if opening_date is not None:
                pre_cutoff_candidates.append(opening_date - timedelta(days=1))
            if sales_observed_until is not None:
                pre_cutoff_candidates.append(sales_observed_until)
            pre_cutoff_end = min(pre_cutoff_candidates)

            skus_with_full_sales: set[int] = set()
            for dr in demand_rows:
                earliest = min(earliest, dr.data)
                cpid = _canon(dr.produto_id)
                idx = 0 if dr.canal == CanalLogistico.CASA else 1
                demand = demand_map[(cpid, dr.data)]
                demand[idx] += dr.demanda_liquida
                demand[2] += dr.demanda_pre_corte
                if dr.canal == CanalLogistico.FULL and dr.demanda_liquida > 0:
                    skus_with_full_sales.add(cpid)

            raw_avail_by_pid = self._build_daily_availability_in_conn(
                conn, start_date=earliest, end_date=ref_date
            )
            avail_prio = {
                StatusDisponibilidade.DISPONIVEL: 3,
                StatusDisponibilidade.RUPTURA_CONFIRMADA: 2,
                StatusDisponibilidade.DESCONHECIDO: 1,
            }
            avail_merged: dict[int, dict[date, tuple[StatusDisponibilidade, StatusDisponibilidade]]] = defaultdict(dict)
            for raw_pid, day_list in raw_avail_by_pid.items():
                cpid = _canon(raw_pid)
                by_day = avail_merged[cpid]
                for av in day_list:
                    st_casa = av.status_casa
                    st_full = av.status_full
                    if sales_observed_until is not None and av.data > sales_observed_until:
                        st_casa = StatusDisponibilidade.DESCONHECIDO
                        st_full = StatusDisponibilidade.DESCONHECIDO
                    prev = by_day.get(av.data)
                    if prev is None:
                        by_day[av.data] = (st_casa, st_full)
                    else:
                        by_day[av.data] = (
                            st_casa if avail_prio[st_casa] > avail_prio[prev[0]] else prev[0],
                            st_full if avail_prio[st_full] > avail_prio[prev[1]] else prev[1],
                        )

            # Confirmed codigo_ml links + latest official Full positions
            full_link_pids = {
                _canon(int(r["produto_id"]))
                for r in conn.execute(
                    """
                    SELECT DISTINCT produto_id FROM vinculos_externos
                    WHERE tipo_identificador = 'codigo_ml'
                      AND confirmado = 1
                      AND fora_de_escopo = 0
                      AND produto_id IS NOT NULL;
                    """
                ).fetchall()
            }
            official_full = self.inventory._get_official_positions_for_stock(conn)
            official_full_pids = {
                _canon(snap.produto_id) for snap in official_full if snap.produto_id is not None
            }
            full_aptas_map: dict[int, int] = defaultdict(int)
            full_ent_pend_map: dict[int, int] = defaultdict(int)
            full_trans_map: dict[int, int] = defaultdict(int)
            for snap in official_full:
                if snap.produto_id is None:
                    continue
                cpid = _canon(snap.produto_id)
                full_aptas_map[cpid] += snap.aptas_venda
                full_ent_pend_map[cpid] += snap.entrada_pendente
                full_trans_map[cpid] += snap.em_transferencia
                full_link_pids.add(cpid)

            # Open shipments in transit (`remessas` != CANCELADA) with ages for arrival schedule
            open_shipments_by_pid: dict[int, list[tuple[int, int]]] = defaultdict(list)
            for sr in conn.execute(
                """
                SELECT ir.produto_id,
                       r.enviada_em,
                       (ir.quantidade_enviada - ir.quantidade_recebida - ir.quantidade_retornada - ir.quantidade_perdida) AS pend
                FROM itens_remessa ir
                JOIN remessas r ON r.id = ir.remessa_id
                WHERE r.status != 'CANCELADA'
                  AND (ir.quantidade_enviada - ir.quantidade_recebida - ir.quantidade_retornada - ir.quantidade_perdida) > 0;
                """
            ).fetchall():
                cpid = _canon(int(sr["produto_id"]))
                pend = int(sr["pend"])
                sent_d = ensure_aware_sao_paulo(sr["enviada_em"]).date()
                age_days = max(0, (ref_date - sent_d).days)
                open_shipments_by_pid[cpid].append((pend, age_days))

            # Supplier purchases EM_CAMINHO
            compras_map: dict[int, int] = defaultdict(int)
            if self.inventory._has_table(conn, "compras_fornecedor"):
                for cr in conn.execute(
                    """
                    SELECT produto_id, COALESCE(SUM(quantidade), 0) AS qty
                    FROM compras_fornecedor
                    WHERE status = ?
                    GROUP BY produto_id;
                    """,
                    (StatusCompraFornecedor.EM_CAMINHO.value,),
                ).fetchall():
                    compras_map[_canon(int(cr["produto_id"]))] += int(cr["qty"])

            # Assemble Forecast Inputs
            sku_inputs: list[SkuForecastInput] = []
            balances: dict[int, StockBalance] = {}
            for prod in tracked_products:
                balances[prod.id] = self.inventory._compute_stock_balance(conn, prod)
                day_statuses = sorted(avail_merged.get(prod.id, {}).items())
                daily_points = []
                for day_val, (st_casa, st_full) in day_statuses:
                    casa_sales, full_sales, pre_cutoff_sales = demand_map.get(
                        (prod.id, day_val), (0, 0, 0)
                    )
                    daily_points.append(
                        DailyDemandPoint(
                            data=day_val,
                            demanda_casa=casa_sales,
                            demanda_full=full_sales,
                            status_casa=st_casa,
                            status_full=st_full,
                            demanda_pre_corte=pre_cutoff_sales,
                        )
                    )
                has_full = prod.id in full_link_pids or prod.id in skus_with_full_sales
                sku_inputs.append(
                    SkuForecastInput(
                        produto_id=prod.id,
                        codigo_interno=prod.codigo_interno,
                        nome=prod.nome,
                        modelo=prod.modelo,
                        cor=prod.cor,
                        tamanho=prod.tamanho,
                        has_full_channel=has_full,
                        daily_points=tuple(daily_points),
                    )
                )

            summaries, profile = forecast_catalog_demand(
                sku_inputs,
                reference_date=ref_date,
                pre_cutoff_end=pre_cutoff_end,
            )

            plan_items: list[ReplenishmentItemPlan] = []
            for prod in tracked_products:
                bal = balances[prod.id]
                summary = summaries[prod.id]

                casa_fisico = bal.fisico
                casa_reservado = bal.reservado
                casa_indisp = bal.indisponivel
                casa_disponivel = bal.disponivel
                casa_livre = max(0, casa_disponivel)

                full_aptas = full_aptas_map.get(prod.id, 0)
                full_ent_pend = full_ent_pend_map.get(prod.id, 0)
                full_em_transf = full_trans_map.get(prod.id, 0)
                rem_pendentes = sum(q for q, _ in open_shipments_by_pid.get(prod.id, []))

                entrada_reconciliada = max(rem_pendentes, full_ent_pend)
                transito_full = entrada_reconciliada + full_em_transf
                divergencia_transito = prod.id in official_full_pids and (rem_pendentes != full_ent_pend)
                div_detalhe = (
                    f"Remessas abertas ({rem_pendentes}) diferem da entrada pendente no Full ({full_ent_pend}); usando o maior valor ({entrada_reconciliada})."
                    if divergencia_transito
                    else None
                )

                # Lost-sales arrival projection during [1 .. L_Full]
                l_full = effective_cfg.lead_time_full_dias
                lead_full_rates = build_horizon_daily_rates(
                    summary.taxa_diaria_full,
                    start_date=ref_date,
                    horizon_days=l_full,
                    profile=profile,
                    perfil_medio_recente=summary.perfil_medio_recente,
                )
                arrivals_by_day: dict[int, float] = defaultdict(float)
                if l_full == 0:
                    last_zero_day = 0
                    projected_full_arrival = float(full_aptas + transito_full)
                    dias_ate_zerar = None
                    alerta_ruptura = False
                else:
                    if full_em_transf > 0:
                        transf_day = min(l_full, max(1, l_full // 3))
                        arrivals_by_day[transf_day] += float(full_em_transf)
                    if rem_pendentes > 0:
                        for qty, age in open_shipments_by_pid.get(prod.id, []):
                            arr_day = min(l_full, max(1, l_full - age))
                            arrivals_by_day[arr_day] += float(qty)
                        excess_ent = max(0, entrada_reconciliada - rem_pendentes)
                        if excess_ent > 0:
                            arrivals_by_day[min(l_full, max(1, l_full // 2))] += float(excess_ent)
                    elif entrada_reconciliada > 0:
                        arrivals_by_day[min(l_full, max(1, l_full // 2))] += float(
                            entrada_reconciliada
                        )

                    last_zero_day = 0
                    stock_sim = float(full_aptas)
                    dias_ate_zerar = 0 if full_aptas == 0 and any(lead_full_rates) else None
                    for day_t in range(1, l_full + 1):
                        stock_sim += arrivals_by_day.get(day_t, 0.0)
                        dem_t = lead_full_rates[day_t - 1]
                        if stock_sim <= 1e-9 and dem_t > 0 and dias_ate_zerar is None:
                            dias_ate_zerar = day_t - 1
                        stock_sim = max(0.0, stock_sim - dem_t)
                        if stock_sim <= 1e-9:
                            last_zero_day = day_t
                            if dem_t > 0 and dias_ate_zerar is None:
                                dias_ate_zerar = day_t
                    alerta_ruptura = dias_ate_zerar is not None and dias_ate_zerar < l_full
                    projected_full_arrival = stock_sim

                estoque_full_chegada = math.floor(projected_full_arrival + 1e-9)

                post_arrival_days = max(0, h_full - l_full)
                alvo_full_pos, exp_full_pos, metodo_full = forecast_horizon_quantile(
                    summary,
                    channel="FULL",
                    start_date=ref_date + timedelta(days=l_full),
                    horizon_days=post_arrival_days,
                    nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                    profile=profile,
                )

                if summary.base_previsao == "SEM_VENDAS_RECENTES":
                    necessidade_full = 0
                    enviar_hoje = 0
                    falta_para_completar_full = 0
                    alerta_ruptura = False
                else:
                    if last_zero_day < l_full:
                        win_days = (l_full - last_zero_day) + post_arrival_days
                        estoque_apos_t0 = math.floor(
                            projected_full_arrival + sum(lead_full_rates[last_zero_day:]) + 1e-9
                        )
                        alvo_full_janela, _, metodo_win = forecast_horizon_quantile(
                            summary,
                            channel="FULL",
                            start_date=ref_date + timedelta(days=last_zero_day),
                            horizon_days=win_days,
                            nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                            profile=profile,
                        )
                        necessidade_full = max(0, alvo_full_janela - estoque_apos_t0)
                        if metodo_win == "BOOTSTRAP_BLOCOS_7":
                            metodo_full = metodo_win
                    else:
                        necessidade_full = max(0, alvo_full_pos - estoque_full_chegada)

                    disp_envio_casa = max(0, casa_livre - effective_cfg.reserva_minima_casa)
                    enviar_hoje = min(necessidade_full, disp_envio_casa)
                    falta_para_completar_full = max(0, necessidade_full - enviar_hoje)

                # Two-channel purchase: Casa lost-sales over L_forn + Casa target + pending Full shortfall
                compras_caminho = compras_map.get(prod.id, 0)
                estoque_echelon = casa_disponivel + compras_caminho + full_aptas + transito_full
                alvo_compra_dem, exp_compra_dem, metodo_compra = forecast_horizon_quantile(
                    summary,
                    channel="TOTAL",
                    start_date=ref_date,
                    horizon_days=h_compra,
                    nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                    profile=profile,
                )
                alvo_echelon = alvo_compra_dem

                l_forn = effective_cfg.lead_time_fornecedor_dias
                post_compra_days = max(horizonte_dias, effective_cfg.ciclo_compra_dias)
                casa_pos_envio = max(0, casa_disponivel - enviar_hoje)
                if l_forn == 0:
                    estoque_casa_chegada = casa_pos_envio
                else:
                    lead_casa_rates = build_horizon_daily_rates(
                        summary.taxa_diaria_casa,
                        start_date=ref_date,
                        horizon_days=l_forn,
                        profile=profile,
                        perfil_medio_recente=summary.perfil_medio_recente,
                    )
                    stock_casa_sim = float(casa_pos_envio)
                    for day_t in range(1, l_forn + 1):
                        stock_casa_sim = max(0.0, stock_casa_sim - lead_casa_rates[day_t - 1])
                    estoque_casa_chegada = math.floor(stock_casa_sim + 1e-9)

                alvo_casa_compra, _, _ = forecast_horizon_quantile(
                    summary,
                    channel="CASA",
                    start_date=ref_date + timedelta(days=l_forn),
                    horizon_days=post_compra_days,
                    nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                    profile=profile,
                )
                if summary.base_previsao == "SEM_VENDAS_RECENTES":
                    sugestao_compra = 0
                else:
                    necessidade_liquida_casa = alvo_casa_compra - estoque_casa_chegada - compras_caminho
                    sugestao_compra = max(0, necessidade_liquida_casa + falta_para_completar_full)

                metodo_protecao = (
                    metodo_compra
                    if metodo_compra == "BOOTSTRAP_BLOCOS_7"
                    else metodo_full
                )

                exp_demanda, exp_full, exp_compra, exp_resumo = _build_portuguese_explanations(
                    prod=prod,
                    summary=summary,
                    cfg=effective_cfg,
                    casa_livre=casa_livre,
                    casa_disponivel=casa_disponivel,
                    full_aptas=full_aptas,
                    transito_full=transito_full,
                    divergencia_detalhe=div_detalhe,
                    l_full=l_full,
                    post_arrival_days=post_arrival_days,
                    estoque_full_chegada=estoque_full_chegada,
                    dias_ate_zerar=dias_ate_zerar,
                    alerta_ruptura=alerta_ruptura,
                    alvo_full_pos=alvo_full_pos,
                    necessidade_full=necessidade_full,
                    enviar_hoje=enviar_hoje,
                    falta_para_completar_full=falta_para_completar_full,
                    compras_caminho=compras_caminho,
                    estoque_echelon=estoque_echelon,
                    h_compra=h_compra,
                    alvo_echelon=alvo_echelon,
                    sugestao_compra=sugestao_compra,
                    alvo_casa_compra=alvo_casa_compra,
                )

                plan_items.append(
                    ReplenishmentItemPlan(
                        produto_id=prod.id,
                        codigo_interno=prod.codigo_interno,
                        nome=prod.nome,
                        modelo=prod.modelo,
                        cor=prod.cor,
                        tamanho=prod.tamanho,
                        casa_fisico=casa_fisico,
                        casa_reservado=casa_reservado,
                        casa_indisponivel=casa_indisp,
                        casa_disponivel=casa_disponivel,
                        casa_disponivel_livre=casa_livre,
                        full_aptas=full_aptas,
                        remessas_pendentes=rem_pendentes,
                        full_entrada_pendente=full_ent_pend,
                        full_em_transferencia=full_em_transf,
                        transito_full_reconciliado=transito_full,
                        divergencia_transito_full=divergencia_transito,
                        divergencia_transito_detalhe=div_detalhe,
                        compras_em_caminho=compras_caminho,
                        estoque_echelon=estoque_echelon,
                        taxa_diaria_total=summary.taxa_diaria_ajustada,
                        taxa_diaria_full=summary.taxa_diaria_full,
                        taxa_diaria_casa=summary.taxa_diaria_casa,
                        share_full=summary.share_full,
                        share_casa=summary.share_casa,
                        base_share=summary.base_share,
                        base_previsao=summary.base_previsao,
                        dias_disponiveis_total=summary.dias_disponiveis_total,
                        dias_disponiveis_simultaneos=summary.dias_disponiveis_simultaneos,
                        dias_ruptura_casa=summary.dias_ruptura_casa,
                        dias_ruptura_full=summary.dias_ruptura_full,
                        metodo_protecao=metodo_protecao,
                        horizonte_full_dias=h_full,
                        estoque_full_projetado_chegada=estoque_full_chegada,
                        dias_ate_zerar_full=dias_ate_zerar,
                        risco_ruptura_antes_chegada=alerta_ruptura,
                        demanda_full_pos_chegada_esperada=exp_full_pos,
                        alvo_full_pos_chegada=alvo_full_pos,
                        necessidade_full=necessidade_full,
                        enviar_hoje=enviar_hoje,
                        falta_para_completar_full=falta_para_completar_full,
                        horizonte_compra_dias=h_compra,
                        demanda_total_compra_esperada=exp_compra_dem,
                        alvo_echelon_compra=alvo_echelon,
                        sugestao_compra=sugestao_compra,
                        explicacao_demanda=exp_demanda,
                        explicacao_full=exp_full,
                        explicacao_compra=exp_compra,
                        explicacao_resumo=exp_resumo,
                        alvo_casa_compra=alvo_casa_compra,
                        dias_sem_venda_pre_corte=summary.dias_sem_venda_pre_corte,
                    )
                )

            return ReplenishmentPlanResult(
                data_referencia=ref_date,
                horizonte_semanas=effective_cfg.horizonte_padrao_semanas,
                horizonte_dias=horizonte_dias,
                nivel_seguranca=effective_cfg.nivel_seguranca_padrao,
                config=effective_cfg,
                perfil_calendario=profile,
                itens=tuple(plan_items),
            )
        finally:
            conn.close()


def _build_portuguese_explanations(
    *,
    prod: Product,
    summary: SkuForecastSummary,
    cfg: ReplenishmentConfig,
    casa_livre: int,
    casa_disponivel: int,
    full_aptas: int,
    transito_full: int,
    divergencia_detalhe: str | None,
    l_full: int,
    post_arrival_days: int,
    estoque_full_chegada: int,
    dias_ate_zerar: int | None,
    alerta_ruptura: bool,
    alvo_full_pos: int,
    necessidade_full: int,
    enviar_hoje: int,
    falta_para_completar_full: int,
    compras_caminho: int,
    estoque_echelon: int,
    h_compra: int,
    alvo_echelon: int,
    sugestao_compra: int,
    alvo_casa_compra: int = 0,
) -> tuple[str, str, str, str]:
    """Generate simple, jargon-free Brazilian Portuguese explanations per piece."""
    if summary.base_previsao == "SEM_VENDAS_RECENTES":
        exp_demanda = (
            f"{prod.nome}: sem vendas registradas nos últimos {summary.dias_sem_venda_pre_corte or 90} dias "
            f"(revisar antes de repor)."
        )
    elif summary.base_previsao == "SEM_HISTORICO":
        exp_demanda = (
            f"{prod.nome}: ainda sem histórico de vendas disponível para estimar o giro diário."
        )
    elif summary.base_previsao == "HISTORICO_PRE_CORTE":
        exp_demanda = (
            f"{prod.nome}: ritmo estimado de {_fmt_rate(summary.taxa_diaria_ajustada)} peça/dia "
            f"({_fmt_rate(summary.taxa_diaria_full)} no Full e {_fmt_rate(summary.taxa_diaria_casa)} em Casa), "
            f"usando o histórico antigo de vendas antes da contagem inicial."
        )
    elif summary.base_previsao == "HIERARQUICO":
        exp_demanda = (
            f"{prod.nome}: sem dias recentes em estoque; estimativa de "
            f"{_fmt_rate(summary.taxa_diaria_ajustada)} peça/dia apoiada em peças da mesma cor e modelo."
        )
    else:
        exp_demanda = (
            f"{prod.nome}: vende cerca de {_fmt_rate(summary.taxa_diaria_ajustada * 7)} peças por semana "
            f"({_fmt_rate(summary.taxa_diaria_full)} no Full e {_fmt_rate(summary.taxa_diaria_casa)} em Casa), "
            f"calculada em {summary.dias_disponiveis_total} dia(s) com estoque."
        )

    full_parts = [
        f"Full tem {full_aptas} apta(s) e {transito_full} a caminho."
    ]
    if divergencia_detalhe:
        full_parts.append(divergencia_detalhe)
    if alerta_ruptura and dias_ate_zerar is not None:
        full_parts.append(
            f"Risco de faltar no Full em {dias_ate_zerar} dia(s), antes da chegada em {l_full} dias."
        )
    if summary.base_previsao == "SEM_VENDAS_RECENTES":
        full_parts.append("Sem vendas nos últimos 90+ dias; revisar antes de enviar ao Full.")
    elif necessidade_full > 0:
        full_parts.append(
            f"Na chegada ({l_full}d), sobram cerca de {estoque_full_chegada}. "
            f"para cobrir mais {post_arrival_days} dia(s) (alvo {alvo_full_pos}), faltam {necessidade_full}. "
            f"Enviar hoje de Casa: {enviar_hoje} (Casa livre: {casa_livre}, reserva: {cfg.reserva_minima_casa})."
        )
        if falta_para_completar_full > 0:
            full_parts.append(
                f"Faltam {falta_para_completar_full} peça(s) em Casa para completar o envio ao Full."
            )
    else:
        full_parts.append(
            f"Estoque atual e em trânsito cobrem os próximos dias (sobra estimada na chegada: {estoque_full_chegada} para alvo de {alvo_full_pos})."
        )
    exp_full = " ".join(full_parts)

    if summary.base_previsao == "SEM_VENDAS_RECENTES":
        exp_compra = (
            f"Sem vendas nos últimos {summary.dias_sem_venda_pre_corte or 90} dias; revisar antes de repor."
        )
    elif falta_para_completar_full > 0 and sugestao_compra > 0:
        casa_part = max(0, sugestao_compra - falta_para_completar_full)
        exp_compra = (
            f"Comprar {sugestao_compra}: {casa_part} para vendas de Casa (meta {alvo_casa_compra}) "
            f"+ {falta_para_completar_full} que faltam para completar o envio ao Full."
        )
    elif sugestao_compra > 0:
        exp_compra = (
            f"Canal Casa ({h_compra} dias): {casa_disponivel} em Casa + {compras_caminho} comprada(s) "
            f"a caminho. Para cobrir a meta de {alvo_casa_compra} peça(s) das vendas de Casa, sugerimos comprar "
            f"{sugestao_compra} (o saldo atual no Full de {full_aptas} aptas + {transito_full} em trânsito não atende vendas de Casa)."
        )
    else:
        exp_compra = (
            f"Canal Casa e Full ({h_compra} dias): {casa_disponivel} em Casa + {compras_caminho} a caminho "
            f"e {full_aptas} no Full (+{transito_full} em trânsito) já cobrem a meta de Casa ({alvo_casa_compra})."
        )

    if summary.base_previsao == "SEM_VENDAS_RECENTES":
        exp_resumo = f"Sem vendas nos últimos {summary.dias_sem_venda_pre_corte or 90} dias; revisar antes de repor."
    elif summary.base_previsao == "SEM_HISTORICO":
        exp_resumo = "Histórico insuficiente para estimar vendas."
    else:
        exp_resumo = f"Vende cerca de {_fmt_rate(summary.taxa_diaria_ajustada * 7)} peças por semana."
        if summary.dias_disponiveis_total < 14:
            exp_resumo = f"Histórico curto. {exp_resumo}"
    if summary.dias_ruptura_full_ultimos_14:
        exp_resumo += f" Em falta no Full em {summary.dias_ruptura_full_ultimos_14} dos últimos 14 dias."
    return exp_demanda, exp_full, exp_compra, exp_resumo
