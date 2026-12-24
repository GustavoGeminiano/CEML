"""Financeiro alimentado pela API do Mercado Livre, sem depender da planilha Vendas BR.

Regras principais:
- Cada cobrança é gravada uma vez, pelo `detail_id`, em `ml_cobrancas`.
- Vendas que a Vendas BR já cobriu continuam com os números da planilha. A API só
  preenche as vendas que ela não cobriu (`finance_vendas_br.origem = 'API_ML'`).
- Cobranças que não pertencem a uma venda do Financeiro, como publicidade, Full,
  assinatura e as cobradas depois da venda, viram lançamentos mensais automáticos
  com a referência `mlapi:<categoria>:<AAAA-MM>`.
- A taxa de parcelamento coberta pelo comprador fica fora, como no painel do Mercado Livre.
- Meses fechados nunca são alterados.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from ml_inventory.adapters.mercadolivre.billing import (
    CATEGORIA_AFILIADOS,
    CATEGORIA_ENVIO,
    CATEGORIA_JUROS,
    CATEGORIA_MERCADO_PAGO,
    CATEGORIA_OUTROS,
    CATEGORIA_PARCELAMENTO,
    CATEGORIA_PUBLICIDADE,
    CATEGORIA_ROTULOS,
    CATEGORIA_VENDA,
    MLCharge,
)
from ml_inventory.application import finance
from ml_inventory.application.finance_balance import ADS_CANONICAL_CATEGORY
from ml_inventory.domain.normalization import (
    format_iso_sao_paulo,
    normalize_code,
    normalize_variation,
)

ORIGEM_API = "API_ML"
ENTRY_PREFIX = "mlapi:"

_STATUS_IGNORADOS = {"payment_required", "payment_in_process", "pending", "invalid"}


@dataclass(frozen=True)
class APIFinanceResult:
    cobrancas_novas: int = 0
    cobrancas_alteradas: int = 0
    vendas_gravadas: int = 0
    lancamentos_alterados: int = 0


def _cents(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError):
        return 0


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def api_finance_available(conn: sqlite3.Connection) -> bool:
    """True when the database already has the tables created by migration 14."""
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ml_cobrancas'").fetchone()
    return row is not None and _has_column(conn, "finance_vendas_br", "origem")


# ---------------------------------------------------------------------------
# Cobranças
# ---------------------------------------------------------------------------


def store_charges(conn: sqlite3.Connection, charges: Iterable[MLCharge], *, now: str) -> tuple[int, int]:
    """Grava ou atualiza cobranças pelo `detail_id`. Retorna (novas, alteradas)."""
    novas = alteradas = 0
    for c in charges:
        values = (
            c.periodo, c.data, c.tipo, c.subtipo, c.descricao, c.categoria, c.valor_centavos,
            int(c.na_operacao), c.order_id, c.pack_id, c.shipping_id, c.item_id, c.documento,
        )
        old = conn.execute(
            """SELECT periodo, data, tipo, subtipo, descricao, categoria, valor_centavos, na_operacao,
                      order_id, pack_id, shipping_id, item_id, documento
               FROM ml_cobrancas WHERE detail_id = ?""",
            (c.detail_id,),
        ).fetchone()
        if old is not None and tuple(old) == values:
            continue
        conn.execute(
            """INSERT INTO ml_cobrancas (
                   detail_id, periodo, data, tipo, subtipo, descricao, categoria, valor_centavos,
                   na_operacao, order_id, pack_id, shipping_id, item_id, documento, atualizado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(detail_id) DO UPDATE SET
                   periodo=excluded.periodo, data=excluded.data, tipo=excluded.tipo,
                   subtipo=excluded.subtipo, descricao=excluded.descricao, categoria=excluded.categoria,
                   valor_centavos=excluded.valor_centavos, na_operacao=excluded.na_operacao,
                   order_id=excluded.order_id, pack_id=excluded.pack_id,
                   shipping_id=excluded.shipping_id, item_id=excluded.item_id,
                   documento=excluded.documento, atualizado_em=excluded.atualizado_em""",
            (c.detail_id, *values, now),
        )
        if old is None:
            novas += 1
        else:
            alteradas += 1
    return novas, alteradas


# ---------------------------------------------------------------------------
# Vendas calculadas pela API
# ---------------------------------------------------------------------------


def _item_keys(order: dict[str, Any]) -> list[tuple[str, dict[str, Any], int, str | None]]:
    """Mesma chave por item usada pela baixa de estoque e pela Vendas BR."""
    numero_venda = str(order.get("id") or "").strip()
    seen: dict[str, int] = {}
    out: list[tuple[str, dict[str, Any], int, str | None]] = []
    for oi in order.get("order_items") or []:
        if not isinstance(oi, dict):
            continue
        item = oi.get("item") if isinstance(oi.get("item"), dict) else {}
        qty = max(1, int(oi.get("quantity") or 1))
        anuncio = normalize_code(item.get("id")) or None
        sku = normalize_code(
            oi.get("seller_sku") or item.get("seller_sku") or item.get("seller_custom_field")
        ) or None
        parts = [
            str(a.get("value_name")).strip()
            for a in item.get("variation_attributes") or []
            if isinstance(a, dict) and a.get("value_name")
        ]
        var_norm = normalize_variation(" | ".join(parts))
        base = f"{numero_venda}::{anuncio or '-'}::{var_norm or '-'}::{sku or '-'}"
        occ = seen.get(base, 0) + 1
        seen[base] = occ
        out.append((base if occ == 1 else f"{base}#{occ}", oi, qty, anuncio))
    return out


def _covered_by_vendas_br(conn: sqlite3.Connection, numero_venda: str, pack_id: str | None) -> bool:
    row = conn.execute(
        """SELECT 1 FROM finance_vendas_br
           WHERE origem = 'VENDAS_BR'
             AND (numero_venda = ? OR (? IS NOT NULL AND (pacote_id = ? OR chave_financeira = 'pkg:' || ?)))
           LIMIT 1""",
        (numero_venda, pack_id, pack_id, pack_id),
    ).fetchone()
    return row is not None


def _order_canal(conn: sqlite3.Connection, keys: list[str], order: dict[str, Any]) -> str:
    for key in keys:
        row = conn.execute("SELECT canal FROM itens_pedido WHERE chave_item_externa = ?", (key,)).fetchone()
        if row is not None and row[0] in ("CASA", "FULL"):
            return str(row[0])
    shipping = order.get("shipping") if isinstance(order.get("shipping"), dict) else {}
    if str(shipping.get("logistic_type") or "").lower() == "fulfillment" or "fulfillment" in (
        order.get("tags") or []
    ):
        return "FULL"
    return "CASA"


def apply_order_finance(conn: sqlite3.Connection, orders: Iterable[dict[str, Any]], *, now: str) -> int:
    """Grava no Financeiro as vendas que a Vendas BR não cobriu. Retorna linhas alteradas."""
    closed = finance._closed_months(conn.cursor())
    changed = 0
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    for order in orders:
        numero_venda = str(order.get("id") or "").strip()
        created = order.get("date_created")
        status = str(order.get("status") or "").strip().lower()
        if not numero_venda or not created or status in _STATUS_IGNORADOS:
            continue
        data_venda = format_iso_sao_paulo(created, field_name="date_created")
        competencia = data_venda[:7]
        if competencia in closed:
            continue
        pack_id = str(order["pack_id"]).strip() if order.get("pack_id") else None
        if _covered_by_vendas_br(conn, numero_venda, pack_id):
            continue
        items = _item_keys(order)
        if not items:
            continue

        por_categoria: dict[str, int] = defaultdict(int)
        for cat, total in conn.execute(
            "SELECT categoria, SUM(valor_centavos) FROM ml_cobrancas WHERE order_id = ? GROUP BY categoria",
            (numero_venda,),
        ):
            por_categoria[str(cat)] += int(total or 0)
        tarifa_venda = -sum(
            por_categoria[c] for c in (CATEGORIA_VENDA, CATEGORIA_MERCADO_PAGO, CATEGORIA_AFILIADOS, CATEGORIA_OUTROS)
        )
        tarifa_envio = -por_categoria[CATEGORIA_ENVIO]

        receita_envio = 0
        reembolsado = 0
        for pay in order.get("payments") or []:
            if not isinstance(pay, dict):
                continue
            if str(pay.get("status") or "").lower() in {"approved", "refunded", "partially_refunded", "charged_back"}:
                receita_envio += _cents(pay.get("shipping_cost"))
            reembolsado += _cents(pay.get("transaction_amount_refunded"))

        receitas = [_cents(oi.get("unit_price")) * qty for _, oi, qty, _ in items]
        receita_total = sum(receitas)
        if status == "cancelled" and reembolsado == 0:
            reembolsado = receita_total + receita_envio
        reembolsado = min(reembolsado, receita_total + receita_envio)
        cancelada = int(status == "cancelled" or (reembolsado > 0 and reembolsado >= receita_total + receita_envio))
        canal = _order_canal(conn, [k for k, *_ in items], order)

        for idx, ((key, _oi, qty, _anuncio), receita) in enumerate(zip(items, receitas)):
            first_row = idx == 0
            components = (
                receita,
                tarifa_venda if first_row else 0,
                receita_envio if first_row else 0,
                tarifa_envio if first_row else 0,
                -reembolsado if first_row else 0,
            )
            chave = f"item:{key}"
            existing = conn.execute(
                "SELECT origem FROM finance_vendas_br WHERE chave_financeira = ?", (chave,)
            ).fetchone()
            if existing is not None and existing[0] != ORIGEM_API:
                continue
            if finance._upsert_finance_vendas_br_row(
                cur,
                chave_financeira=chave,
                numero_venda=numero_venda,
                pacote_id=pack_id,
                data_venda=data_venda,
                competencia=competencia,
                mes_tarifas_ml=None,
                canal=canal,
                unidades=qty,
                estado_ml_bruto=status or None,
                cancelada_integral=cancelada,
                receita_produtos=components[0],
                receita_informada=True,
                acrescimo_liquido=0,
                tarifa_venda=components[1],
                receita_envio=components[2],
                tarifa_envio=components[3],
                descontos_bonus=0,
                reembolso=components[4],
                total_centavos=None,
                importacao_id=None,
                now=now,
                closed_months=closed,
                report_date=None,
            ):
                changed += 1
            conn.execute(
                "UPDATE finance_vendas_br SET origem = ? WHERE chave_financeira = ?", (ORIGEM_API, chave)
            )
    cur.close()
    return changed


# ---------------------------------------------------------------------------
# Lançamentos mensais automáticos
# ---------------------------------------------------------------------------


def _entry_kind_and_category(categoria: str, total: int) -> tuple[str, str]:
    if total < 0:
        return "credit", f"Estorno — {CATEGORIA_ROTULOS.get(categoria, categoria)}"
    if categoria == CATEGORIA_PUBLICIDADE:
        return "expense", ADS_CANONICAL_CATEGORY
    return "fee", CATEGORIA_ROTULOS.get(categoria, CATEGORIA_ROTULOS[CATEGORIA_OUTROS])


def sync_monthly_entries(conn: sqlite3.Connection) -> int:
    """Atualiza os lançamentos `mlapi:*` dos meses abertos. Retorna quantos mudaram."""
    closed = finance._closed_months(conn.cursor())
    rows = conn.execute(
        """
        SELECT c.categoria, substr(c.data, 1, 7) AS mes, MAX(substr(c.data, 1, 10)) AS ultimo_dia,
               SUM(c.valor_centavos) AS total
        FROM ml_cobrancas c
        WHERE c.categoria NOT IN (:parcelamento, :juros)
          AND length(c.data) >= 10
          AND NOT (
              c.order_id IS NOT NULL AND (
                  -- Já está dentro de uma venda calculada pela API.
                  (c.categoria IN (:venda, :mp, :afiliados, :envio, :outros) AND EXISTS (
                      SELECT 1 FROM finance_vendas_br f
                      WHERE f.numero_venda = c.order_id AND f.origem = 'API_ML'))
                  OR
                  -- Cobrada na operação: já está na Vendas BR ou pertence a uma venda fora do Financeiro.
                  (c.na_operacao = 1 AND NOT EXISTS (
                      SELECT 1 FROM finance_vendas_br f
                      WHERE f.numero_venda = c.order_id AND f.origem = 'API_ML'))
              )
          )
        GROUP BY c.categoria, mes
        """,
        {
            "parcelamento": CATEGORIA_PARCELAMENTO,
            # Juros de empréstimo não são tarifa de venda e costumam ser lançados à parte.
            "juros": CATEGORIA_JUROS,
            "venda": CATEGORIA_VENDA,
            "mp": CATEGORIA_MERCADO_PAGO,
            "afiliados": CATEGORIA_AFILIADOS,
            "envio": CATEGORIA_ENVIO,
            "outros": CATEGORIA_OUTROS,
        },
    ).fetchall()

    desired: dict[str, tuple[str, str, str, str, int]] = {}
    for categoria, mes, ultimo_dia, total in rows:
        total = int(total or 0)
        if mes in closed or total == 0:
            continue
        kind, category = _entry_kind_and_category(str(categoria), total)
        origin = f"{ENTRY_PREFIX}{categoria}:{mes}"
        rotulo = CATEGORIA_ROTULOS.get(str(categoria), str(categoria))
        desired[origin] = (kind, str(ultimo_dia), f"{rotulo} (automático pela API do Mercado Livre)", category, abs(total))

    changed = 0
    existing = conn.execute(
        "SELECT id, kind, origin, day, description, category, cents FROM finance_entry WHERE origin LIKE ?",
        (f"{ENTRY_PREFIX}%",),
    ).fetchall()
    for entry_id, kind, origin, day, desc, category, cents in existing:
        if str(day)[:7] in closed:
            continue
        want = desired.get(origin)
        if want is None or want[0] != kind:
            conn.execute("DELETE FROM finance_entry WHERE id = ?", (entry_id,))
            changed += 1
        elif (day, desc, category, cents) == want[1:]:
            desired.pop(origin)
    for origin, (kind, day, desc, category, cents) in desired.items():
        conn.execute(
            """INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
               VALUES (?, ?, ?, ?, ?, NULL, ?)
               ON CONFLICT(kind, origin) DO UPDATE SET day=excluded.day, description=excluded.description,
                   category=excluded.category, cents=excluded.cents""",
            (day, kind, desc, category, cents, origin),
        )
        changed += 1
    return changed


def drop_api_rows_covered_by_vendas_br(
    conn: sqlite3.Connection, numeros: set[str], pacotes: set[str], closed: set[str]
) -> int:
    """Remove vendas calculadas pela API quando a Vendas BR passa a cobri-las."""
    if not _has_column(conn, "finance_vendas_br", "origem") or not (numeros or pacotes):
        return 0
    removed = 0
    for chunk_ids, column in ((sorted(numeros), "numero_venda"), (sorted(pacotes), "pacote_id")):
        for start in range(0, len(chunk_ids), 500):
            part = chunk_ids[start : start + 500]
            marks = ",".join("?" * len(part))
            params: list[Any] = list(part)
            closed_sql = ""
            if closed:
                closed_sql = f" AND competencia NOT IN ({','.join('?' * len(closed))})"
                params.extend(sorted(closed))
            removed += conn.execute(
                f"DELETE FROM finance_vendas_br WHERE origem = 'API_ML' AND {column} IN ({marks}){closed_sql}",
                params,
            ).rowcount
    if removed and api_finance_available(conn):
        # Cobranças pós-venda dessas vendas voltam para os lançamentos mensais.
        sync_monthly_entries(conn)
    return removed


def charges_summary(conn: sqlite3.Connection, month: str) -> list[dict[str, Any]]:
    """Totais do mês por categoria, para conferência com o painel do Mercado Livre."""
    rows = conn.execute(
        """SELECT categoria, SUM(valor_centavos), COUNT(*) FROM ml_cobrancas
           WHERE substr(data, 1, 7) = ? GROUP BY categoria ORDER BY SUM(valor_centavos) DESC""",
        (month,),
    ).fetchall()
    return [
        {"categoria": c, "rotulo": CATEGORIA_ROTULOS.get(c, c), "centavos": int(t or 0), "quantidade": int(n)}
        for c, t, n in rows
    ]


__all__ = [
    "APIFinanceResult",
    "api_finance_available",
    "apply_order_finance",
    "charges_summary",
    "drop_api_rows_covered_by_vendas_br",
    "store_charges",
    "sync_monthly_entries",
]
