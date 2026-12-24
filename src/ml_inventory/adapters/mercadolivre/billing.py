"""Leitura das cobranças do Mercado Livre pela API de faturamento (Billing Reports).

Cada cobrança ou estorno tem um `detail_id` único. Ele permite gravar a mesma
cobrança várias vezes sem descontá-la em dobro, mesmo quando os períodos se repetem.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from ml_inventory.domain.normalization import normalize_whitespace, strip_accents

# Categorias usadas pelo Financeiro.
CATEGORIA_VENDA = "venda"
CATEGORIA_MERCADO_PAGO = "mercado_pago"
CATEGORIA_ENVIO = "envio"
CATEGORIA_PARCELAMENTO = "parcelamento"
CATEGORIA_PUBLICIDADE = "publicidade"
CATEGORIA_AFILIADOS = "afiliados"
CATEGORIA_FULL = "full"
CATEGORIA_ASSINATURA = "assinatura"
CATEGORIA_JUROS = "juros"
CATEGORIA_OUTROS = "outros"

CATEGORIA_ROTULOS: dict[str, str] = {
    CATEGORIA_VENDA: "Tarifa de venda",
    CATEGORIA_MERCADO_PAGO: "Mercado Pago e recebimento",
    CATEGORIA_ENVIO: "Envio",
    CATEGORIA_PARCELAMENTO: "Parcelamento coberto pelo comprador",
    CATEGORIA_PUBLICIDADE: "Publicidade (ML Ads)",
    CATEGORIA_AFILIADOS: "Afiliados",
    CATEGORIA_FULL: "Full (armazenamento e coleta)",
    CATEGORIA_ASSINATURA: "Assinatura de conteúdo digital",
    CATEGORIA_JUROS: "Juros de empréstimo",
    CATEGORIA_OUTROS: "Outras cobranças do Mercado Livre",
}

_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # A ordem importa: "parcelamento" e "publicidade" antes de "venda".
    # Só a taxa equivalente ao acréscimo pago pelo comprador fica fora do resultado;
    # a taxa de parcelamento de anúncios Premium é custo da loja.
    (CATEGORIA_PARCELAMENTO, ("equivalente ao acrescimo",)),
    (CATEGORIA_PUBLICIDADE, ("publicidade", "product ads", "products ads")),
    (CATEGORIA_AFILIADOS, ("afiliad",)),
    (CATEGORIA_FULL, ("full", "armazenamento", "fulfillment")),
    (CATEGORIA_ASSINATURA, ("assinatura",)),
    (CATEGORIA_JUROS, ("juros", "emprestimo")),
    (CATEGORIA_ENVIO, ("envio", "frete", "shipping")),
    (CATEGORIA_MERCADO_PAGO, ("mercado pago", "recebimento")),
    (CATEGORIA_VENDA, ("vender", "venda", "comissao", "parcelamento")),
)


def classify_charge(descricao: str | None, subtipo: str | None = None) -> str:
    """Classifica uma cobrança pelo texto exibido pelo Mercado Livre."""
    fold = strip_accents(normalize_whitespace(descricao or "")).casefold()
    for categoria, termos in _RULES:
        if any(t in fold for t in termos):
            return categoria
    sub = (subtipo or "").upper()
    if sub.startswith("CV"):
        return CATEGORIA_VENDA
    if sub.startswith("CF"):
        return CATEGORIA_FULL
    if sub.startswith("PADS"):
        return CATEGORIA_PUBLICIDADE
    return CATEGORIA_OUTROS


@dataclass(frozen=True)
class MLCharge:
    """Uma cobrança (`CHARGE`) ou estorno (`BONUS`) já normalizada.

    `valor_centavos` é positivo quando é custo para a loja e negativo quando é estorno.
    """

    detail_id: str
    periodo: str | None
    data: str
    tipo: str
    subtipo: str | None
    descricao: str
    categoria: str
    valor_centavos: int
    na_operacao: bool
    order_id: str | None
    pack_id: str | None
    shipping_id: str | None
    item_id: str | None
    documento: str | None


def _to_cents(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    return int((amount * 100).quantize(Decimal("1")))


def _text(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _first(seq: Any) -> dict[str, Any]:
    if isinstance(seq, list):
        for entry in seq:
            if isinstance(entry, dict):
                return entry
    if isinstance(seq, dict):
        return seq
    return {}


def parse_billing_detail(raw: dict[str, Any], *, periodo: str | None = None) -> MLCharge | None:
    """Converte um item de `/billing/integration/periods/key/{key}/group/ML/details`."""
    if not isinstance(raw, dict):
        return None
    charge = raw.get("charge_info") if isinstance(raw.get("charge_info"), dict) else raw
    detail_id = _text(charge.get("detail_id") or raw.get("detail_id"))
    amount = _to_cents(charge.get("detail_amount"))
    if not detail_id or amount is None:
        return None

    discount = raw.get("discount_info") if isinstance(raw.get("discount_info"), dict) else {}
    original = _to_cents(discount.get("charge_amount_without_discount"))
    desconto = _to_cents(discount.get("discount_amount")) or 0
    if desconto > 0 and original is not None and original == amount:
        amount -= desconto

    tipo = (_text(charge.get("detail_type")) or "CHARGE").upper()
    descricao = (
        _text(charge.get("transaction_detail"))
        or _text(charge.get("detail_sub_type_description"))
        or _text(charge.get("detail_sub_type"))
        or "Cobrança do Mercado Livre"
    )
    subtipo = _text(charge.get("detail_sub_type"))
    data = _text(charge.get("creation_date_time")) or _text(raw.get("creation_date_time")) or ""
    debitado = str(charge.get("debited_from_operation") or "").strip().upper()

    sale = _first(raw.get("sales_info"))
    shipping = raw.get("shipping_info") if isinstance(raw.get("shipping_info"), dict) else {}
    item = _first(raw.get("items_info"))
    doc = raw.get("document_info") if isinstance(raw.get("document_info"), dict) else {}

    sinal = -1 if tipo == "BONUS" else 1
    return MLCharge(
        detail_id=detail_id,
        periodo=periodo,
        data=data,
        tipo="BONUS" if tipo == "BONUS" else "CHARGE",
        subtipo=subtipo,
        descricao=descricao,
        categoria=classify_charge(descricao, subtipo),
        valor_centavos=sinal * abs(amount),
        na_operacao=debitado in {"YES", "SI", "SIM", "TRUE", "1"},
        order_id=_text(sale.get("order_id")),
        pack_id=_text(shipping.get("pack_id")),
        shipping_id=_text(shipping.get("shipping_id")),
        item_id=_text(item.get("item_id")),
        documento=_text(doc.get("document_id") or charge.get("legal_document_number")),
    )


def recent_period_keys(today: date, *, months_back: int = 1) -> list[str]:
    """Chaves de período (sempre dia 1) do mês anterior até o próximo mês.

    A fatura desta conta fecha no dia 6, então as cobranças do fim do mês
    podem cair no período seguinte.
    """
    keys: list[str] = []
    year, month = today.year, today.month
    for offset in range(-months_back, 2):
        m = month + offset
        y = year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        keys.append(f"{y:04d}-{m:02d}-01")
    return keys


def iter_period_charges(client: Any, period_key: str, *, page_size: int = 1000) -> Iterable[MLCharge]:
    """Percorre todas as páginas de um período, para as faturas e notas de crédito."""
    if not re.fullmatch(r"\d{4}-\d{2}-01", period_key):
        raise ValueError(f"Período inválido: {period_key}")
    for document_type in ("BILL", "CREDIT_NOTE"):
        from_id = 0
        seen: set[str] = set()
        while True:
            page = client.get_billing_details(
                period_key, document_type=document_type, from_id=from_id, limit=page_size
            )
            results = page.get("results") if isinstance(page, dict) else None
            if not isinstance(results, list) or not results:
                break
            new_ids = 0
            for raw in results:
                parsed = parse_billing_detail(raw, periodo=period_key)
                if parsed is None or parsed.detail_id in seen:
                    continue
                seen.add(parsed.detail_id)
                new_ids += 1
                yield parsed
            last_id = page.get("last_id") if isinstance(page, dict) else None
            if last_id in (None, "", from_id) or new_ids == 0 or len(results) < page_size:
                break
            from_id = last_id
