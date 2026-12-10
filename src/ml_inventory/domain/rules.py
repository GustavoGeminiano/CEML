"""Pure domain rules for stock calculation, kits, cutoffs, state transitions, and reversals."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from ml_inventory.domain.enums import (
    CanalLogistico,
    EstadoEstoqueItem,
    TipoMovimentacao,
)
from ml_inventory.domain.errors import (
    ReversalError,
    StateTransitionError,
    ValidationError,
)
from ml_inventory.domain.models import KitComponentSpec, MovementRecord
from ml_inventory.domain.normalization import (
    ensure_aware_sao_paulo,
    normalize_whitespace,
    strip_accents,
)

# Monotonic lifecycle rank for forward progression of order items.
_CANONICAL_RANK: dict[EstadoEstoqueItem, int] = {
    EstadoEstoqueItem.RESERVADO: 1,
    EstadoEstoqueItem.DESPACHADO: 2,
    EstadoEstoqueItem.ENTREGUE: 3,
    EstadoEstoqueItem.DEVOLUCAO_ABERTA: 4,
    EstadoEstoqueItem.DEVOLVIDO_FINAL: 5,
}


def compute_available(fisico: int, indisponivel: int, reservado: int) -> int:
    """Compute available home stock: `fisico - indisponivel - reservado`."""
    return fisico - indisponivel - reservado


def expand_kit_components(
    *,
    product_id: int,
    eh_kit: bool,
    controla_estoque: bool,
    fora_de_escopo: bool,
    components: Sequence[KitComponentSpec],
    units: int,
    link_factor: int = 1,
) -> list[tuple[int, int]]:
    """Expand an ordered quantity into tracked physical `(produto_id, qty)` pairs.

    Untracked accessories (`controla_estoque=False`) and out-of-scope items
    contribute zero physical deductions and never block tracked components.
    """
    if units <= 0:
        raise ValidationError("Ordered units must be strictly positive.")
    if link_factor <= 0:
        raise ValidationError("External link quantity factor must be strictly positive.")

    if fora_de_escopo:
        return []

    if eh_kit:
        if not components:
            raise ValidationError(
                f"Kit product {product_id} has no components configured in kits_componentes."
            )
        totals: dict[int, int] = defaultdict(int)
        for comp in components:
            if not comp.controla_estoque or comp.componente_produto_id is None:
                continue
            if comp.quantidade <= 0:
                raise ValidationError("Kit component quantity must be strictly positive.")
            totals[comp.componente_produto_id] += comp.quantidade * units * link_factor
        return sorted(totals.items(), key=lambda pair: pair[0])

    if not controla_estoque:
        return []

    return [(product_id, units * link_factor)]


def classify_initial_order_item(
    *,
    canal: CanalLogistico,
    data_venda: datetime | str,
    abertura_em: datetime | str | None,
    target_state: EstadoEstoqueItem,
    data_evento_efetivo: datetime | str | None = None,
) -> tuple[EstadoEstoqueItem, bool, bool]:
    """Determine `(initial_state, historico_pre_corte, apply_dispatch_now)` for a new order item.

    When `data_evento_efetivo` is supplied for a pre-cutoff sale, effective event/dispatch
    evidence determines whether the departure occurred before opening (`historico_pre_corte=True`)
    or at/after opening (`apply_dispatch_now=True`). When absent, falls back to `data_venda`.
    """
    if abertura_em is None:
        raise ValidationError("Opening cutoff (abertura_em) must be configured before registering orders.")

    sale_dt = ensure_aware_sao_paulo(data_venda, field_name="data_venda")
    cutoff_dt = ensure_aware_sao_paulo(abertura_em, field_name="abertura_em")

    if canal == CanalLogistico.FULL:
        return target_state, False, False

    if target_state == EstadoEstoqueItem.RESERVADO:
        return EstadoEstoqueItem.RESERVADO, False, False

    if data_evento_efetivo is not None:
        event_dt = ensure_aware_sao_paulo(data_evento_efetivo, field_name="data_evento_efetivo")
        is_pre_cutoff = sale_dt < cutoff_dt and event_dt < cutoff_dt
    else:
        is_pre_cutoff = sale_dt < cutoff_dt

    if is_pre_cutoff:
        if target_state == EstadoEstoqueItem.CANCELADO:
            return EstadoEstoqueItem.CANCELADO, True, False
        if target_state in {
            EstadoEstoqueItem.DESPACHADO,
            EstadoEstoqueItem.ENTREGUE,
            EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            EstadoEstoqueItem.DEVOLVIDO_FINAL,
        }:
            return target_state, True, False

    # Order at or after opening cutoff (or pre-cutoff sale dispatched at/after opening)
    if target_state in {EstadoEstoqueItem.DESPACHADO, EstadoEstoqueItem.ENTREGUE}:
        return target_state, False, True
    if target_state == EstadoEstoqueItem.CANCELADO:
        return EstadoEstoqueItem.CANCELADO, False, False
    if target_state in {EstadoEstoqueItem.DEVOLUCAO_ABERTA, EstadoEstoqueItem.DEVOLVIDO_FINAL}:
        raise StateTransitionError(
            "An order item appearing for the first time post-cutoff already in return "
            "state requires prior dispatch evidence or manual return confirmation."
        )

    raise StateTransitionError(f"Unsupported initial state: {target_state}")


def evaluate_state_transition(
    current: EstadoEstoqueItem,
    target: EstadoEstoqueItem,
    *,
    current_event_at: datetime | str | None = None,
    target_event_at: datetime | str | None = None,
    has_dispatch_evidence: bool = False,
) -> str:
    """Validate monotonic state transitions and known-date event ordering.

    Returns:
        `'noop'` if `current == target`
        `'ignore_older'` if `target` is strictly behind `current` in monotonic order
            or carries a known event timestamp strictly earlier than `current_event_at`
        `'advance'` if the transition is valid forward progression
    """
    if current == target:
        return "noop"

    if current_event_at is not None and target_event_at is not None:
        cur_dt = ensure_aware_sao_paulo(current_event_at, field_name="current_event_at")
        tgt_dt = ensure_aware_sao_paulo(target_event_at, field_name="target_event_at")
        if tgt_dt < cur_dt:
            return "ignore_older"

    if current == EstadoEstoqueItem.CANCELADO:
        raise StateTransitionError(
            f"Cannot transition cancelled item from {current.value} to {target.value}."
        )

    if target == EstadoEstoqueItem.CANCELADO:
        if current == EstadoEstoqueItem.RESERVADO:
            return "advance"
        raise StateTransitionError(
            f"Post-dispatch item in state {current.value} cannot transition directly to "
            "CANCELADO without physical return confirmation."
        )

    if (
        current == EstadoEstoqueItem.RESERVADO
        and target in {EstadoEstoqueItem.DEVOLUCAO_ABERTA, EstadoEstoqueItem.DEVOLVIDO_FINAL}
        and not has_dispatch_evidence
    ):
        raise StateTransitionError(
            "Cannot transition from RESERVADO to return state without prior dispatch "
            "or explicit dispatch confirmation."
        )

    cur_rank = _CANONICAL_RANK.get(current)
    tgt_rank = _CANONICAL_RANK.get(target)
    if cur_rank is None or tgt_rank is None:
        raise StateTransitionError(f"Invalid transition {current.value} -> {target.value}.")

    if tgt_rank < cur_rank:
        return "ignore_older"
    return "advance"


def compute_count_delta(counted_qty: int, current_fisico: int, reason: str) -> int:
    """Calculate `delta_fisico` from a physical shelf count and validate required reason."""
    if counted_qty < 0:
        raise ValidationError("Counted physical quantity cannot be negative.")
    if not reason or not reason.strip():
        raise ValidationError("A non-empty reason (motivo) is required for physical counting.")
    return counted_qty - current_fisico


def compute_reversal_deltas(
    original: MovementRecord,
    *,
    already_reversed: bool,
    reason: str,
) -> tuple[int, int]:
    """Validate once-only reversal rules and return `(-delta_fisico, -delta_indisponivel)`."""
    if not reason or not reason.strip():
        raise ValidationError("A non-empty reason (motivo) is required to reverse a movement.")
    if original.tipo == TipoMovimentacao.ESTORNO:
        raise ReversalError("An ESTORNO movement cannot itself be reversed.")
    if already_reversed:
        raise ReversalError(f"Movement {original.id} has already been reversed.")
    return -original.delta_fisico, -original.delta_indisponivel


@dataclass(frozen=True)
class VendasBrStatusClassification:
    """Result of mapping a `Vendas BR` row's status & shipping/return columns."""

    target_state: EstadoEstoqueItem | None
    dispatch_evidence: bool
    return_evidence: bool
    is_ambiguous: bool
    ambiguity_reason: str | None = None


_PRE_DISPATCH_PREFIXES = (
    "etiqueta impressa",
    "etiqueta pronta",
    "etiqueta pendente",
    "pronto para enviar",
    "pronto para despachar",
    "vamos enviar",
    "voce deve despachar",
    "voce precisa despachar",
    "em preparacao",
    "aguardando envio",
    "envio pendente",
    "a combinar",
    "acordar entrega",
    "pagamento aprovado",
    "atrasado",
    "despacho atrasado",
    "pendente",
    "aguardando disponibilidade",
    "em processamento",
)

_DISPATCHED_PREFIXES = (
    "a caminho",
    "em transito",
    "enviado",
    "despachado",
    "chegando",
    "chegara",
    "saiu para entrega",
    "pronto para retirada",
    "na agencia",
    "esperando retirada",
    "reprogramado",
    "nao entregue",
    "em rota",
)

_DELIVERED_PREFIXES = (
    "entregue",
    "entrega concluida",
    "comprador retirou",
)

_RETURN_TOKENS = (
    "devolucao",
    "devolvido",
    "devolvida",
    "em devolucao",
    "troca",
)

_CANCEL_TOKENS = (
    "cancelado",
    "cancelada",
    "reembolsado",
    "reembolsada",
)


def classify_vendas_br_channel(
    *,
    deposito: str | None,
    forma_entrega: str | None,
    inherited_channel: CanalLogistico | None = None,
) -> CanalLogistico | None:
    """Resolve `CASA` vs `FULL` from `Depósito`, `Envios -> Forma de entrega`, or package parent."""
    dep_fold = strip_accents(normalize_whitespace(deposito)).casefold()
    forma_fold = strip_accents(normalize_whitespace(forma_entrega)).casefold()

    deposit_channel = None
    if "full" in dep_fold:
        deposit_channel = CanalLogistico.FULL
    elif any(token in dep_fold for token in ("loja", "casa", "proprio", "vendedor", "seller")):
        deposit_channel = CanalLogistico.CASA

    delivery_channel = None
    if "full" in forma_fold:
        delivery_channel = CanalLogistico.FULL
    elif forma_fold == "mercado envios" or any(
        token in forma_fold for token in ("correios", "pontos de envio", "flex", "proprio", "retirada")
    ):
        delivery_channel = CanalLogistico.CASA

    if deposit_channel and delivery_channel and deposit_channel != delivery_channel:
        return None
    if dep_fold or forma_fold:
        return deposit_channel or delivery_channel
    return inherited_channel


def classify_vendas_br_status(
    *,
    estado_ml: str | None,
    descricao_status: str | None = None,
    has_shipped_date: bool = False,
    has_delivered_date: bool = False,
    has_return_activity: bool = False,
) -> VendasBrStatusClassification:
    """Map Mercado Livre `Vendas BR` status + shipping/return signals to canonical item state."""
    estado_fold = strip_accents(normalize_whitespace(estado_ml)).casefold()
    desc_fold = strip_accents(normalize_whitespace(descricao_status)).casefold()
    explicitly_not_shipped = any(
        token in desc_fold
        for token in ("nao foi enviad", "nao foi despachad", "antes do envio", "antes do despacho")
    )

    if has_return_activity or any(tok in estado_fold for tok in _RETURN_TOKENS):
        had_dispatch = has_shipped_date or has_delivered_date or has_return_activity
        if explicitly_not_shipped and not had_dispatch:
            return VendasBrStatusClassification(EstadoEstoqueItem.CANCELADO, False, False, False)
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
            dispatch_evidence=had_dispatch,
            return_evidence=True,
            is_ambiguous=not had_dispatch,
        )

    if any(tok in estado_fold for tok in _CANCEL_TOKENS):
        has_post_dispatch_signal = (
            has_shipped_date
            or has_delivered_date
            or (
                not explicitly_not_shipped
                and any(
                    tok in desc_fold
                    for tok in ("a caminho", "devolv", "entregue", "despachad", "postad")
                )
            )
        )
        if has_post_dispatch_signal:
            return VendasBrStatusClassification(
                target_state=EstadoEstoqueItem.DEVOLUCAO_ABERTA,
                dispatch_evidence=True,
                return_evidence=False,
                is_ambiguous=True,
                ambiguity_reason="Cancelamento com evidência de envio prévio aguardando confirmação física",
            )
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.CANCELADO,
            dispatch_evidence=False,
            return_evidence=False,
            is_ambiguous=False,
        )

    if any(estado_fold.startswith(prefix) for prefix in _DELIVERED_PREFIXES):
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.ENTREGUE,
            dispatch_evidence=True,
            return_evidence=False,
            is_ambiguous=False,
        )

    if any(estado_fold.startswith(prefix) for prefix in _DISPATCHED_PREFIXES):
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.ENTREGUE if has_delivered_date else EstadoEstoqueItem.DESPACHADO,
            dispatch_evidence=True,
            return_evidence=False,
            is_ambiguous=False,
        )

    if any(estado_fold.startswith(prefix) for prefix in _PRE_DISPATCH_PREFIXES):
        if has_delivered_date:
            return VendasBrStatusClassification(
                target_state=EstadoEstoqueItem.ENTREGUE,
                dispatch_evidence=True,
                return_evidence=False,
                is_ambiguous=False,
            )
        if has_shipped_date:
            return VendasBrStatusClassification(
                target_state=EstadoEstoqueItem.DESPACHADO,
                dispatch_evidence=True,
                return_evidence=False,
                is_ambiguous=False,
            )
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.RESERVADO,
            dispatch_evidence=False,
            return_evidence=False,
            is_ambiguous=False,
        )

    if has_delivered_date:
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.ENTREGUE,
            dispatch_evidence=True,
            return_evidence=False,
            is_ambiguous=False,
        )
    if has_shipped_date:
        return VendasBrStatusClassification(
            target_state=EstadoEstoqueItem.DESPACHADO,
            dispatch_evidence=True,
            return_evidence=False,
            is_ambiguous=False,
        )

    return VendasBrStatusClassification(
        target_state=None,
        dispatch_evidence=False,
        return_evidence=False,
        is_ambiguous=True,
        ambiguity_reason="Status ML não reconhecido para transição automática.",
    )
