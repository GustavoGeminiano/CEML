"""Synchronization service converting official Mercado Livre API payloads into domain imports."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ml_inventory.adapters.mercadolivre.billing import iter_period_charges, recent_period_keys
from ml_inventory.adapters.mercadolivre.catalog import fetch_item_details
from ml_inventory.adapters.mercadolivre.client import (
    MercadoLivreAPIError,
    MercadoLivreClient,
)
from ml_inventory.adapters.mercadolivre.credentials import MercadoLivreConfigStore
from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_brl_cents
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.application import ml_finance
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
)
from ml_inventory.domain.errors import DuplicateError, ValidationError
from ml_inventory.domain.models import (
    FullPositionEntry,
    ParsedEstoqueFullReport,
    ParsedVendasBrReport,
    ParsedVendasBrRow,
)
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    ensure_aware_sao_paulo,
    format_iso_sao_paulo,
    normalize_code,
    normalize_variation,
)

_CASA_LOGISTIC_TYPES = {
    "drop_off",
    "xd_drop_off",
    "cross_docking",
    "self_service",
    "default",
    "custom",
    "not_specified",
}

_RETURN_SUBSTATUSES = {
    "returning",
    "returned",
    "return_in_progress",
    "buyer_returning",
    "not_delivered",
}

_POST_SHIP_CANCEL_SUBSTATUSES = {
    "returning",
    "returned",
    "damaged",
    "lost",
    "stolen",
}


@dataclass(frozen=True)
class MercadoLivreSyncResult:
    """Summary returned after a manual or background Mercado Livre API synchronization."""

    success: bool
    status: str  # "ok" | "parcial" | "erro"
    summary: str
    full_synced: bool = False
    full_entries: int = 0
    full_abrangencia: str | None = None
    orders_seen: int = 0
    vendas_applied: int = 0
    vendas_pending: int = 0
    skipped_sales_no_abertura: bool = False
    errors: tuple[str, ...] = ()
    cobrancas_novas: int = 0
    financeiro_atualizado: bool = False


def _extract_item_sku(payload: dict[str, Any]) -> str | None:
    direct = normalize_code(payload.get("seller_custom_field") or payload.get("seller_sku"))
    if direct:
        return direct
    for attr in payload.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        if str(attr.get("id") or "").upper() == "SELLER_SKU":
            val = normalize_code(attr.get("value_name") or attr.get("value_id"))
            if val:
                return val
    return None


def _parse_fulfillment_stock_payload(
    codigo_ml: str,
    payload: dict[str, Any],
    *,
    sku_bruto: str | None,
) -> FullPositionEntry:
    aptas = max(0, int(payload.get("available_quantity") or 0))
    not_avail_total = max(0, int(payload.get("not_available_quantity") or 0))

    nao_aptas = 0
    temp_nao_aptas = 0
    entrada_pendente = 0
    em_transferencia = 0
    devolvidas = 0

    details = payload.get("not_available_detail")
    detail_sum = 0
    if isinstance(details, list):
        for bucket in details:
            if not isinstance(bucket, dict):
                continue
            qty = max(0, int(bucket.get("quantity") or 0))
            if qty == 0:
                continue
            detail_sum += qty
            st = str(bucket.get("status") or "").strip().lower()
            if st in {"transfer", "in_transfer", "meli_transfer"}:
                em_transferencia += qty
            elif st in {"lost", "damaged", "no_fiscal_coverage", "nofiscalcoverage", "withdrawal", "unfulfillable", "expired"}:
                nao_aptas += qty
            elif st in {"return", "returned", "buyer_return"}:
                devolvidas += qty
            elif st in {"waiting_for_confirmation", "pending", "inbound", "receiving"}:
                entrada_pendente += qty
            else:
                temp_nao_aptas += qty

    if not_avail_total > detail_sum:
        temp_nao_aptas += not_avail_total - detail_sum

    return FullPositionEntry(
        codigo_ml=codigo_ml,
        aptas_venda=aptas,
        nao_aptas_venda=nao_aptas,
        temporariamente_nao_aptas=temp_nao_aptas,
        entrada_pendente=entrada_pendente,
        em_transferencia=em_transferencia,
        devolvidas_comprador=devolvidas,
        sku_bruto=sku_bruto,
    )


def _format_api_iso(dt: datetime) -> str:
    aware = dt.astimezone(SAO_PAULO_TZ) if dt.tzinfo else dt.replace(tzinfo=SAO_PAULO_TZ)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.000%z")[:-2] + ":" + aware.strftime("%z")[-2:]


def _map_ml_logistic_canal(logistic_type: str | None) -> CanalLogistico | None:
    cleaned = (logistic_type or "").strip().lower()
    if not cleaned:
        return None
    if cleaned == "fulfillment":
        return CanalLogistico.FULL
    if cleaned in _CASA_LOGISTIC_TYPES:
        return CanalLogistico.CASA
    return None


def _map_order_and_shipment_state(
    order: dict[str, Any],
    shipment: dict[str, Any] | None,
    *,
    data_venda_iso: str,
) -> tuple[
    EstadoEstoqueItem | None,
    bool,
    str | None,
    bool,
    bool,
    str | None,
    str | None,
    str | None,
    str | None,
]:
    order_status = str(order.get("status") or "").strip().lower()
    ship_status = str((shipment or {}).get("status") or "").strip().lower() or None
    ship_sub = str((shipment or {}).get("substatus") or "").strip().lower() or None
    status_hist = (shipment or {}).get("status_history") or {}
    if not isinstance(status_hist, dict):
        status_hist = {}

    date_shipped_raw = status_hist.get("date_shipped") or (shipment or {}).get("date_shipped")
    date_delivered_raw = status_hist.get("date_delivered") or (shipment or {}).get("date_delivered")
    date_cancelled_raw = status_hist.get("date_cancelled") or order.get("last_updated")
    date_returned_raw = (
        status_hist.get("date_returned")
        or status_hist.get("date_not_delivered")
        or order.get("last_updated")
    )

    date_shipped_iso = (
        format_iso_sao_paulo(date_shipped_raw, field_name="date_shipped")
        if date_shipped_raw
        else None
    )
    date_delivered_iso = (
        format_iso_sao_paulo(date_delivered_raw, field_name="date_delivered")
        if date_delivered_raw
        else None
    )
    date_cancelled_iso = (
        format_iso_sao_paulo(date_cancelled_raw, field_name="date_cancelled")
        if date_cancelled_raw
        else None
    )
    date_returned_iso = (
        format_iso_sao_paulo(date_returned_raw, field_name="date_returned")
        if date_returned_raw
        else None
    )

    raw_status = f"order:{order_status}" + (f" / ship:{ship_status}" if ship_status else "")
    raw_desc = ship_sub or ""

    has_mediations = bool(order.get("mediations"))
    if ship_status == "not_delivered" or (ship_sub in _RETURN_SUBSTATUSES) or (
        has_mediations and ship_status in {"shipped", "delivered", "not_delivered"}
    ):
        return (
            EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            False,
            None,
            True,
            True,
            date_shipped_iso,
            date_returned_iso or date_delivered_iso or date_shipped_iso or data_venda_iso,
            raw_status,
            raw_desc,
        )

    if order_status in {"cancelled", "invalid"} or ship_status == "cancelled":
        has_shipped = bool(date_shipped_iso) or (ship_sub in _POST_SHIP_CANCEL_SUBSTATUSES)
        return (
            EstadoEstoqueItem.CANCELADO,
            False,
            None,
            has_shipped,
            False,
            date_shipped_iso,
            date_cancelled_iso or date_shipped_iso or data_venda_iso,
            raw_status,
            raw_desc,
        )

    if ship_status == "delivered":
        return (
            EstadoEstoqueItem.ENTREGUE,
            False,
            None,
            True,
            False,
            date_shipped_iso or date_delivered_iso,
            date_delivered_iso or date_shipped_iso or data_venda_iso,
            raw_status,
            raw_desc,
        )

    if ship_status == "shipped":
        return (
            EstadoEstoqueItem.DESPACHADO,
            False,
            None,
            True,
            False,
            date_shipped_iso or data_venda_iso,
            date_shipped_iso or data_venda_iso,
            raw_status,
            raw_desc,
        )

    if order_status == "paid" and ship_status in {"pending", "handling", "ready_to_ship", None}:
        return (
            EstadoEstoqueItem.RESERVADO,
            False,
            None,
            False,
            False,
            None,
            data_venda_iso,
            raw_status,
            raw_desc,
        )

    return (
        None,
        True,
        f"Status da API ML não reconhecido ({raw_status}, substatus={ship_sub or '-'})",
        bool(date_shipped_iso),
        False,
        date_shipped_iso,
        data_venda_iso,
        raw_status,
        raw_desc,
    )


class MercadoLivreSyncService:
    """Coordinates pulling Full stock and recent orders from Mercado Livre into local SQLite."""

    def __init__(
        self,
        db_path: str | Path,
        client: MercadoLivreClient,
        store: MercadoLivreConfigStore,
    ) -> None:
        self.db_path = Path(db_path)
        self.client = client
        self.store = store
        self.inventory = InventoryService(self.db_path)
        self.imports = ImportService(self.db_path)

    def sync_all(
        self, *, lookback_days: int | None = None, force_finance: bool = False
    ) -> MercadoLivreSyncResult:
        """Fetch official Full stock + recent sales from ML API and import atomically."""
        state = self.store.load()
        if not state.connected:
            raise ValidationError("Conecte sua conta do Mercado Livre antes de sincronizar.")

        self.client.ensure_valid_access_token()
        state = self.store.load()
        seller_id = state.seller_id
        if not seller_id:
            me = self.client.get_me()
            seller_id = str(me.get("id") or "").strip()
            if not seller_id:
                raise MercadoLivreAPIError("Não foi possível obter seller_id da conta Mercado Livre.")
            state = self.store.update(
                seller_id=seller_id,
                seller_nickname=str(me.get("nickname") or f"Vendedor {seller_id}"),
            )

        now_dt = datetime.now(SAO_PAULO_TZ)
        now_iso = now_dt.isoformat()
        now_tag = now_dt.strftime("%Y%m%d_%H%M%S")
        errors: list[str] = []

        # ------------------------------------------------------------------
        # 1. Official Full Stock Sync
        # ------------------------------------------------------------------
        full_synced = False
        full_entries_count = 0
        full_abrangencia: AbrangenciaLoteFull | None = None
        full_note = ""

        try:
            item_ids = self.client.list_seller_item_ids(seller_id)
            item_details, missing_ids = fetch_item_details(self.client, item_ids)
            if missing_ids:
                errors.append(f"Full: faltam detalhes de {len(missing_ids)} anúncio(s).")
            collected: dict[str, tuple[str | None, bool, str | None]] = {}
            # value = (sku_bruto, is_full_logistic, user_product_id_fallback)
            user_product_candidates: list[tuple[str, str | None]] = []

            for item in item_details.values():
                item_sku = _extract_item_sku(item)
                shipping = item.get("shipping") or {}
                item_is_full = str((shipping or {}).get("logistic_type") or "").lower() == "fulfillment"
                variations = item.get("variations") or []
                if isinstance(variations, list) and variations:
                    for var in variations:
                        if not isinstance(var, dict):
                            continue
                        var_sku = _extract_item_sku(var)
                        inv_id = normalize_code(var.get("inventory_id"))
                        if inv_id:
                            if inv_id not in collected:
                                collected[inv_id] = (var_sku, item_is_full, None)
                        elif item_is_full and var.get("user_product_id"):
                            up_id = normalize_code(var.get("user_product_id"))
                            if up_id:
                                user_product_candidates.append((up_id, var_sku))
                else:
                    inv_id = normalize_code(item.get("inventory_id"))
                    if inv_id:
                        if inv_id not in collected:
                            collected[inv_id] = (item_sku, item_is_full, None)
                    elif item_is_full and item.get("user_product_id"):
                        up_id = normalize_code(item.get("user_product_id"))
                        if up_id:
                            user_product_candidates.append((up_id, item_sku))

            entries_by_code: dict[str, FullPositionEntry] = {}
            full_partial = bool(missing_ids)

            for inv_id, (sku_bruto, is_full_item, _) in sorted(collected.items()):
                try:
                    stock_payload = self.client.get_fulfillment_stock(inv_id)
                    entries_by_code[inv_id] = _parse_fulfillment_stock_payload(
                        inv_id, stock_payload, sku_bruto=sku_bruto
                    )
                except MercadoLivreAPIError as exc:
                    if exc.status_code == 404 and not is_full_item:
                        continue
                    full_partial = True
                    errors.append(f"Full {inv_id}: {exc}")

            seen_up: set[str] = set()
            for up_id, sku_bruto in user_product_candidates:
                if up_id in seen_up or up_id in entries_by_code:
                    continue
                seen_up.add(up_id)
                try:
                    up_payload = self.client.get_user_product_stock(up_id)
                    meli_qty = 0
                    for loc in up_payload.get("locations") or []:
                        if isinstance(loc, dict) and str(loc.get("type") or "").lower() == "meli_facility":
                            meli_qty += max(0, int(loc.get("quantity") or 0))
                    code_key = normalize_code(up_payload.get("inventory_id")) or up_id
                    if code_key not in entries_by_code:
                        entries_by_code[code_key] = FullPositionEntry(
                            codigo_ml=code_key,
                            aptas_venda=meli_qty,
                            sku_bruto=sku_bruto,
                        )
                except MercadoLivreAPIError as exc:
                    full_partial = True
                    errors.append(f"Full UP {up_id}: {exc}")

            entries = tuple(entries_by_code[k] for k in sorted(entries_by_code))
            if entries:
                full_abrangencia = (
                    AbrangenciaLoteFull.PARCIAL if full_partial else AbrangenciaLoteFull.COMPLETO
                )
                canonical_full = [
                    (
                        e.codigo_ml,
                        e.aptas_venda,
                        e.nao_aptas_venda,
                        e.temporariamente_nao_aptas,
                        e.entrada_pendente,
                        e.em_transferencia,
                        e.devolvidas_comprador,
                        e.sku_bruto,
                    )
                    for e in entries
                ]
                full_hash = hashlib.sha256(
                    json.dumps([full_abrangencia.value, canonical_full], ensure_ascii=False).encode("utf-8")
                ).hexdigest()
                full_report = ParsedEstoqueFullReport(
                    nome_arquivo=f"API_ML_FULL_{now_tag}",
                    arquivo_hash=full_hash,
                    referencia_em=now_iso,
                    total_linhas_lidas=len(entries),
                    entries=entries,
                )
                try:
                    exec_full = self.imports.confirm_parsed_report(
                        full_report,
                        abrangencia=full_abrangencia,
                    )
                    full_synced = True
                    full_entries_count = len(entries)
                    full_note = f"Full: {full_entries_count} código(s) atualizado(s)"
                    if exec_full.pendencias_abertas:
                        full_note += f" ({exec_full.pendencias_abertas} pendência(s))"
                except DuplicateError:
                    full_synced = True
                    full_entries_count = len(entries)
                    full_note = f"Full: sem alteração ({full_entries_count} código(s))"
            else:
                full_note = "Full: nenhum código no Fulfillment"
        except MercadoLivreAPIError as exc:
            errors.append(f"Falha ao buscar estoque Full: {exc}")

        # ------------------------------------------------------------------
        # 2. Recent Orders / Sales Sync
        # ------------------------------------------------------------------
        orders_seen = 0
        vendas_applied = 0
        vendas_pending = 0
        skipped_sales_no_abertura = False
        sales_note = ""

        abertura_em = self.inventory.get_config().get("abertura_em")
        if not abertura_em:
            skipped_sales_no_abertura = True
            sales_note = (
                "Vendas aguardando contagem inicial (configure em Cadastros API ou Conferir estoque)."
            )
        else:
            try:
                days = lookback_days if lookback_days is not None else (state.sync_lookback_days or 14)
                window_start = now_dt - timedelta(days=max(1, int(days)))
                if state.last_sync_at:
                    try:
                        prev_sync = ensure_aware_sao_paulo(state.last_sync_at) - timedelta(days=2)
                        if prev_sync < window_start:
                            window_start = prev_sync
                    except ValueError:
                        pass

                orders = self.client.search_orders(
                    seller_id,
                    date_from_iso=_format_api_iso(window_start),
                )
                orders_seen = len(orders)

                shipment_cache: dict[str, dict[str, Any] | None] = {}
                for ord_obj in orders:
                    ship = ord_obj.get("shipping") or {}
                    ship_id = ship.get("id") if isinstance(ship, dict) else None
                    if ship_id is not None:
                        sid_str = str(ship_id).strip()
                        if sid_str and sid_str not in shipment_cache:
                            try:
                                shipment_cache[sid_str] = self.client.get_shipment(sid_str)
                            except MercadoLivreAPIError as exc:
                                shipment_cache[sid_str] = None
                                if exc.status_code != 404:
                                    errors.append(f"Envio {sid_str}: {exc}")

                seen_keys: dict[str, int] = {}
                parsed_rows: list[ParsedVendasBrRow] = []
                periodo_inicio: str | None = None
                periodo_fim: str | None = None

                # Sort orders deterministically so hash & #occ remain stable
                sorted_orders = sorted(
                    orders,
                    key=lambda o: (str(o.get("date_created") or ""), str(o.get("id") or "")),
                )
                row_idx = 0
                for ord_obj in sorted_orders:
                    numero_venda = str(ord_obj.get("id") or "").strip()
                    raw_created = ord_obj.get("date_created")
                    if not numero_venda or not raw_created:
                        continue
                    data_venda_iso = format_iso_sao_paulo(raw_created, field_name="date_created")

                    ship_ref = ord_obj.get("shipping") or {}
                    sid_str = str(ship_ref.get("id") or "").strip() if isinstance(ship_ref, dict) else ""
                    shipment = shipment_cache.get(sid_str) if sid_str else None
                    logistic_raw = (
                        (shipment or {}).get("logistic_type")
                        or (ship_ref.get("logistic_type") if isinstance(ship_ref, dict) else None)
                    )
                    canal = _map_ml_logistic_canal(logistic_raw)

                    (
                        estado_alvo,
                        is_ambig,
                        ambig_reason,
                        dispatch_ev,
                        return_ev,
                        despachado_em,
                        data_evento_efetivo,
                        raw_status,
                        raw_desc,
                    ) = _map_order_and_shipment_state(
                        ord_obj, shipment, data_venda_iso=data_venda_iso
                    )

                    pack_id_raw = ord_obj.get("pack_id")
                    pacote_id = str(pack_id_raw).strip() if pack_id_raw else None
                    eh_pacote = bool(pacote_id)

                    for oi in ord_obj.get("order_items") or []:
                        if not isinstance(oi, dict):
                            continue
                        row_idx += 1
                        qty = max(1, int(oi.get("quantity") or 1))
                        item_obj = oi.get("item") or {}
                        if not isinstance(item_obj, dict):
                            item_obj = {}

                        anuncio_norm = normalize_code(item_obj.get("id")) or None
                        sku_norm = normalize_code(
                            oi.get("seller_sku")
                            or item_obj.get("seller_sku")
                            or item_obj.get("seller_custom_field")
                        ) or None
                        var_id_raw = item_obj.get("variation_id")
                        variation_id_bruto = str(var_id_raw).strip() if var_id_raw else None

                        var_attrs = item_obj.get("variation_attributes") or []
                        var_parts = [
                            str(a.get("value_name")).strip()
                            for a in var_attrs
                            if isinstance(a, dict) and a.get("value_name")
                        ]
                        var_raw = " | ".join(var_parts)
                        var_norm = normalize_variation(var_raw)

                        base_key = (
                            f"{numero_venda}::{anuncio_norm or '-'}::{var_norm or '-'}::{sku_norm or '-'}"
                        )
                        occ = seen_keys.get(base_key, 0) + 1
                        seen_keys[base_key] = occ
                        chave_item_externa = base_key if occ == 1 else f"{base_key}#{occ}"

                        if periodo_inicio is None or data_venda_iso < periodo_inicio:
                            periodo_inicio = data_venda_iso
                        if periodo_fim is None or data_venda_iso > periodo_fim:
                            periodo_fim = data_venda_iso

                        parsed_rows.append(
                            ParsedVendasBrRow(
                                row_number=row_idx,
                                numero_venda=numero_venda,
                                chave_item_externa=chave_item_externa,
                                data_venda=data_venda_iso,
                                canal=canal,
                                quantidade_pedida=qty,
                                estado_alvo=estado_alvo,
                                is_ambiguous_status=is_ambig,
                                ambiguity_reason=ambig_reason,
                                dispatch_evidence=dispatch_ev,
                                return_evidence=return_ev,
                                pacote_id=pacote_id,
                                eh_pacote=eh_pacote,
                                pertence_a_kit=False,
                                anuncio_id_bruto=anuncio_norm,
                                titulo_anuncio_bruto=(
                                    str(item_obj.get("title")).strip()
                                    if item_obj.get("title")
                                    else None
                                ),
                                variacao_bruta=var_raw or None,
                                sku_bruto=sku_norm,
                                variation_id_bruto=variation_id_bruto,
                                status_ml_bruto=raw_status,
                                descricao_status_bruto=raw_desc or None,
                                data_evento_efetivo=data_evento_efetivo,
                                despachado_em=despachado_em,
                                observado_em=now_iso,
                                receita_produtos_centavos=(
                                    parse_brl_cents(oi.get("unit_price"), quantity=qty)
                                    if (oi.get("currency_id") or ord_obj.get("currency_id")) == "BRL"
                                    else None
                                ),
                                receita_fonte="API_ML",
                            )
                        )

                if parsed_rows:
                    canonical_sales = [
                        (
                            r.chave_item_externa,
                            r.canal.value if r.canal else None,
                            r.quantidade_pedida,
                            r.estado_alvo.value if r.estado_alvo else None,
                            r.anuncio_id_bruto,
                            r.variacao_bruta,
                            r.sku_bruto,
                            r.variation_id_bruto,
                            r.data_evento_efetivo,
                            r.despachado_em,
                            r.receita_produtos_centavos,
                        )
                        for r in sorted(parsed_rows, key=lambda x: x.chave_item_externa)
                    ]
                    vendas_hash = hashlib.sha256(
                        json.dumps(canonical_sales, ensure_ascii=False).encode("utf-8")
                    ).hexdigest()
                    vendas_report = ParsedVendasBrReport(
                        nome_arquivo=f"API_ML_VENDAS_{now_tag}",
                        arquivo_hash=vendas_hash,
                        data_referencia=now_iso,
                        periodo_inicio=periodo_inicio,
                        periodo_fim=periodo_fim,
                        total_linhas_lidas=len(parsed_rows),
                        pacotes_pai_ignorados=0,
                        items=tuple(parsed_rows),
                    )
                    try:
                        exec_sales = self.imports.confirm_parsed_report(vendas_report)
                        vendas_applied = exec_sales.novos_aplicados + exec_sales.atualizados_aplicados
                        vendas_pending = exec_sales.pendencias_abertas
                        sales_note = (
                            f"Vendas: {vendas_applied} item(ns) atualizado(s), "
                            f"{vendas_pending} pendência(s)"
                        )
                    except DuplicateError:
                        sales_note = f"Vendas: sem novidades ({orders_seen} pedido(s) conferido(s))"
                else:
                    sales_note = "Vendas: nenhum pedido no período"
            except MercadoLivreAPIError as exc:
                errors.append(f"Falha ao buscar vendas: {exc}")

        # ------------------------------------------------------------------
        # 3. Finance: charges from the billing API + sales not covered by Vendas BR
        # ------------------------------------------------------------------
        finance_note = ""
        cobrancas_novas = 0
        financeiro_atualizado = False
        try:
            finance_out = self._sync_finance(seller_id, now_dt, force=force_finance)
            if finance_out is not None:
                cobrancas_novas, vendas_fin, lancamentos = finance_out
                financeiro_atualizado = True
                finance_note = (
                    f"Financeiro: {cobrancas_novas} cobrança(s) nova(s), "
                    f"{vendas_fin} venda(s) e {lancamentos} lançamento(s) atualizados"
                )
        except MercadoLivreAPIError as exc:
            if exc.status_code in (401, 403):
                finance_note = (
                    "Financeiro: o Mercado Livre ainda não liberou o acesso ao faturamento "
                    "(confira se o aplicativo foi aprovado e reconecte a conta)."
                )
            elif exc.status_code == 404:
                finance_note = "Financeiro: relatório de faturamento indisponível para esta conta."
            else:
                errors.append(f"Falha ao buscar cobranças: {exc}")

        parts = [p for p in (full_note, sales_note, finance_note) if p]
        if errors and not full_synced and vendas_applied == 0 and not skipped_sales_no_abertura:
            status = "erro"
            success = False
        elif errors:
            status = "parcial"
            success = True
        else:
            status = "ok"
            success = True

        summary_text = " | ".join(parts) if parts else (errors[0] if errors else "Sincronização concluída.")
        if full_synced or abertura_em:
            self.inventory.record_daily_snapshots(
                snapshot_date=now_dt.date(),
                produto_ids=None,
                fonte="API_ML",
            )
        self.store.update(
            last_sync_at=now_iso,
            last_sync_status=status,
            last_sync_summary=summary_text,
            last_sync_error="; ".join(errors) if errors else None,
        )
        return MercadoLivreSyncResult(
            success=success,
            status=status,
            summary=summary_text,
            full_synced=full_synced,
            full_entries=full_entries_count,
            full_abrangencia=full_abrangencia.value if full_abrangencia else None,
            orders_seen=orders_seen,
            vendas_applied=vendas_applied,
            vendas_pending=vendas_pending,
            skipped_sales_no_abertura=skipped_sales_no_abertura,
            errors=tuple(errors),
            cobrancas_novas=cobrancas_novas,
            financeiro_atualizado=financeiro_atualizado,
        )

    # Billing reports change slowly; the docs ask for about one call per day.
    _FINANCE_MIN_INTERVAL = timedelta(hours=3)

    def _sync_finance(
        self, seller_id: str, now_dt: datetime, *, force: bool
    ) -> tuple[int, int, int] | None:
        """Pull charges and month-to-date orders into the finance tables.

        Returns `(new_charges, sales_rows_changed, entries_changed)` or None when skipped.
        """
        conn = connect_sqlite(self.db_path)
        try:
            if not ml_finance.api_finance_available(conn):
                return None
            row = conn.execute("SELECT valor FROM ml_sync_meta WHERE chave = 'financeiro_em'").fetchone()
            if row and row[0] and not force:
                try:
                    if now_dt - ensure_aware_sao_paulo(row[0]) < self._FINANCE_MIN_INTERVAL:
                        return None
                except ValueError:
                    pass
        finally:
            conn.close()

        charges = []
        for key in recent_period_keys(now_dt.date()):
            try:
                charges.extend(iter_period_charges(self.client, key))
            except MercadoLivreAPIError as exc:
                # A future period that does not exist yet answers 404.
                if exc.status_code == 404:
                    continue
                raise

        first_of_prev = (now_dt.replace(day=1) - timedelta(days=1)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        orders = self.client.search_orders(seller_id, date_from_iso=_format_api_iso(first_of_prev))

        now_iso = now_dt.isoformat()
        conn = connect_sqlite(self.db_path)
        try:
            with transaction(conn):
                novas, _alteradas = ml_finance.store_charges(conn, charges, now=now_iso)
                vendas = ml_finance.apply_order_finance(conn, orders, now=now_iso)
                lancamentos = ml_finance.sync_monthly_entries(conn)
                conn.execute(
                    "INSERT INTO ml_sync_meta(chave, valor) VALUES ('financeiro_em', ?) "
                    "ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor",
                    (now_iso,),
                )
        finally:
            conn.close()
        return novas, vendas, lancamentos
