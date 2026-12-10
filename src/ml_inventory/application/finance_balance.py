"""Monthly accrual and cash totals from inventory evidence and the finance ledger."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import date

_OUTFLOWS = {"expense": "expenses", "purchase": "purchases", "fee": "fees", "refund": "refunds"}


# Legacy in-scope receipts referenced the order item directly. Current movements
# reference the receipt, so only the old reference belongs in this union.
_RETURN_EVENTS = """
    SELECT r.item_pedido_id, r.produto_id, r.tipo_retorno, r.quantidade,
           r.recebido_em AS event_date
    FROM recebimentos_devolucao r
    WHERE r.estornado = 0
    UNION ALL
    SELECT m.referencia_id, m.produto_id,
           CASE m.tipo WHEN 'DEVOLUCAO_CASA_OK' THEN 'VENDA_OK' ELSE 'AVARIADA' END,
           m.delta_fisico, m.ocorrido_em
    FROM movimentacoes m
    WHERE m.referencia_tipo = 'item_pedido'
      AND m.tipo IN ('DEVOLUCAO_CASA_OK', 'DEVOLUCAO_AVARIADA')
      AND m.delta_fisico > 0
      AND NOT EXISTS (SELECT 1 FROM movimentacoes e WHERE e.estorna_movimentacao_id = m.id)
"""


def balance(conn: sqlite3.Connection, month: str) -> dict:
    """Calculate an inventory-scope balance using local ISO dates and integer cents.

    Product rows use the sold catalog item (including kits), with kit cost
    based on frozen inventory components. Untracked accessories have no
    historical component quantities in the inventory schema.

    Accrual sale date is the order date. A sellable return reverses historical
    unit cost in the receipt month. Refunds use the ledger, since stock receipts
    do not establish how much the buyer was refunded.

    Ledger cents are unsigned. An item revenue entry with origin item:<id>
    fills missing imported revenue in the sale month. Fee/refund entries of
    zero cents can certify the month's reconciliation. For cash, use explicit
    receipt entries and settled expense/purchase/fee/refund entries (paid_on).
    Record only distinct cash flows, e.g. a fee withheld from a net settlement
    should have no separate paid_on. Totals reflect known amounts when pending
    entries indicate missing evidence.
    """
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("Informe o mês no formato AAAA-MM.")
    start = date.fromisoformat(f"{month}-01").isoformat()
    # ISO dates/timestamps sort by local calendar day; day 32 is an exclusive bound.
    end = f"{month}-32"
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        return _calculate(cursor, start, end)
    finally:
        cursor.close()


def _calculate(cursor: sqlite3.Cursor, start: str, end: str) -> dict:
    totals = dict.fromkeys(("revenue", "refunds", "cogs", "fees", "expenses",
                            "receipts", "payments", "credits", "purchases", "cogs_reversals"), 0)
    pending: list[str] = []
    manual_revenue = defaultdict(list)
    confirmed = set()
    for entry in cursor.execute(
        """
        SELECT id, kind, cents, origin, day >= :start AND day < :end AS accrual,
               paid_on >= :start AND paid_on < :end AS settled
        FROM finance_entry
        WHERE (day >= :start AND day < :end) OR (paid_on >= :start AND paid_on < :end)
        ORDER BY id
        """,
        {"start": start, "end": end},
    ):
        kind, cents = entry["kind"], entry["cents"]
        if entry["settled"]:
            if kind == "receipt":
                totals["receipts"] += cents
            elif kind in _OUTFLOWS:
                totals["payments"] += cents
        if entry["accrual"]:
            if kind in _OUTFLOWS:
                totals[_OUTFLOWS[kind]] += cents
                if cents == 0 and not entry["origin"].startswith(("ML:", "item:")):
                    confirmed.add(kind)
            elif kind == "credit":
                totals["credits"] += cents
            elif kind == "revenue":
                manual_revenue[entry["origin"]].append(entry)

    params = {"start": start, "end": end}
    events = defaultdict(list)
    for event in cursor.execute(
        f"SELECT * FROM ({_RETURN_EVENTS}) WHERE event_date >= :start AND event_date < :end",
        params,
    ):
        events[event["item_pedido_id"]].append(event)

    items = cursor.execute(
        f"""
        WITH relevant(item_id) AS (
            SELECT ip.id FROM itens_pedido ip JOIN pedidos p ON p.id = ip.pedido_id
            WHERE p.data_venda >= :start AND p.data_venda < :end
            UNION
            SELECT item_pedido_id FROM ({_RETURN_EVENTS})
            WHERE event_date >= :start AND event_date < :end
            UNION
            SELECT id FROM itens_pedido
            WHERE estado_estoque IN ('DEVOLUCAO_ABERTA', 'DEVOLVIDO_FINAL')
              AND COALESCE(retorno_confirmado_em, data_evento_efetivo) >= :start
              AND COALESCE(retorno_confirmado_em, data_evento_efetivo) < :end
        )
        SELECT ip.*, p.data_venda, p.numero_venda, pr.nome, pr.eh_kit, pr.controla_estoque,
               p.data_venda >= :start AND p.data_venda < :end AS sold
        FROM relevant r JOIN itens_pedido ip ON ip.id = r.item_id
        JOIN pedidos p ON p.id = ip.pedido_id
        LEFT JOIN produtos pr ON pr.id = ip.produto_id
        WHERE ip.fora_de_escopo = 0
          AND COALESCE(pr.fora_de_escopo, 0) = 0
          AND NOT (
              p.eh_pacote = 1 AND ip.produto_id IS NULL AND ip.anuncio_id_bruto IS NULL
              AND EXISTS (
                  SELECT 1 FROM pedidos filho
                  WHERE filho.pacote_id = p.numero_venda AND filho.id != p.id
              )
          )
        ORDER BY ip.id
        """,
        params,
    ).fetchall()

    products: dict[int | None, dict] = {}
    item_details = []
    incomplete = set()
    has_sales = has_returns = False
    for item in items:
        item_id = item["id"]
        ref = f"item:{item_id}"
        label = f"Venda {item['numero_venda']} ({ref})"
        product = products.setdefault(item["produto_id"], {
            "product_id": item["produto_id"], "name": item["nome"] or "Sem vínculo",
            "revenue": 0, "cogs": 0,
        })
        state = item["estado_estoque"]
        if state == "CANCELADO":
            if item["sold"] and not cursor.execute(
                "SELECT 1 FROM finance_entry WHERE kind='refund' AND origin=?", (ref,)
            ).fetchone():
                pending.append(f"{label}: confira o cancelamento no extrato e registre o reembolso "
                               f"na data efetiva com referência {ref}, inclusive zero se não houve débito.")
            has_returns = True
        return_day = item["retorno_confirmado_em"] or item["data_evento_efetivo"]
        return_in_month = bool(
            return_day and start <= return_day < end
            and state in ("DEVOLUCAO_ABERTA", "DEVOLVIDO_FINAL")
        )
        has_returns |= bool(events[item_id]) or return_in_month or (
            bool(item["sold"]) and state == "DEVOLUCAO_ABERTA"
        )
        revenue = None
        if item["sold"]:
            has_sales = True
            entries = manual_revenue.pop(ref, [])
            imported = item["receita_produtos_centavos"]
            if len(entries) > 1:
                pending.append(f"{label}: há receitas manuais duplicadas; confira a referência.")
            revenue = imported
            if revenue is None and len(entries) == 1:
                revenue = entries[0]["cents"]
            if revenue is None:
                incomplete.add("revenue")
                product["partial"] = True
                pending.append(f"{label}: informe a receita em um lançamento de receita de item com referência {ref}.")
            else:
                totals["revenue"] += revenue
                product["revenue"] += revenue

        detail = dict(item=item_id, state=state, product=item["produto_id"], revenue=revenue,
                      units=item["quantidade_pedida"], sale_date=item["data_venda"], cogs=0)
        item_details.append(detail)
        if state == "CANCELADO" and not (item["despachado_em"] or item["baixa_despacho_aplicada"]):
            continue
        before_cost = len(pending)
        cogs, reversal = _item_cost(cursor, item, events[item_id], return_in_month, pending, label)
        if len(pending) != before_cost:
            incomplete.add("cogs")
            product["partial"] = True
        detail.update(cogs=cogs, reversal=reversal)
        totals["cogs"] += cogs - reversal
        totals["cogs_reversals"] += reversal
        product["cogs"] += cogs - reversal

    unmatched_sales = cursor.execute("""
        SELECT id, payload_json FROM pendencias
        WHERE status='ABERTA' AND item_pedido_id IS NULL AND chave_referencia LIKE 'VENDAS_BR::%'
    """).fetchall()
    for unresolved in unmatched_sales:
        try:
            payload = json.loads(unresolved["payload_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and start <= str(payload.get("data_venda", "")) < end:
            incomplete.update(("revenue", "cogs"))
            pending.append(f"Pendência {unresolved['id']}: confira a venda sem vínculo em Pendências.")
    for entries in manual_revenue.values():
        for entry in entries:
            pending.append(f"Lançamento {entry['id']}: vincule a receita a um item elegível do mês (origem item:<id>).")
    if (has_sales or totals["fees"]) and "fee" not in confirmed:
        incomplete.add("fees")
        pending.append("Confira as tarifas e fretes do extrato. Registre diferenças e confirme a conferência mensal.")
    if has_returns and "refund" not in confirmed:
        incomplete.add("refunds")
        pending.append("Confira os reembolsos do extrato. Registre os valores e confirme a conferência mensal.")

    net_revenue = totals["revenue"] - totals["refunds"]
    result = net_revenue + totals["credits"] - totals["cogs"] - totals["fees"] - totals["expenses"]
    return {
        **totals,
        "items": item_details,
        "incomplete": sorted(incomplete),
        "net_revenue": net_revenue,
        "result": result,
        "margin": 100 * result / net_revenue if net_revenue > 0 else None,
        "cash_result": totals["receipts"] - totals["payments"],
        "pending": pending,
        "products": sorted(products.values(), key=lambda row: (row["name"].casefold(), row["product_id"] or 0)),
    }


def _item_cost(cursor, item, events, return_in_month, pending, label) -> tuple[int, int]:
    components = {
        row["produto_id"]: row["quantidade_total"]
        for row in cursor.execute(
            "SELECT produto_id, quantidade_total FROM itens_pedido_componentes WHERE item_pedido_id = ?",
            (item["id"],),
        )
    }
    if not components and item["controla_estoque"] and not item["eh_kit"]:
        components[item["produto_id"]] = item["quantidade_pedida"] * item["fator_quantidade"]

    returned = defaultdict(int)
    for event in events:
        if event["tipo_retorno"] == "VENDA_OK":
            returned[event["produto_id"]] += event["quantidade"]
    if return_in_month and item["estado_estoque"] == "DEVOLVIDO_FINAL":
        # Older, explicitly classified Full confirmations stored only the whole-item outcome.
        # Routing to Full alone only establishes destination (tipo_retorno is NULL).
        has_receipt = events or cursor.execute(
            f"SELECT 1 FROM ({_RETURN_EVENTS}) WHERE item_pedido_id = ? LIMIT 1",
            (item["id"],),
        ).fetchone()
        if not has_receipt:
            if item["canal"] == "FULL" and item["tipo_retorno"] == "VENDA_OK":
                if components:
                    returned.update(components)
                else:
                    pending.append(f"{label}: faltam componentes históricos para estornar o CMV.")
            elif item["tipo_retorno"] != "AVARIADA" or item["canal"] != "FULL":
                pending.append(f"{label}: confira condição, quantidade e data do retorno para apurar o CMV.")

    if not components and (item["sold"] or returned):
        pending.append(f"{label}: faltam produto vinculado ou componentes históricos para apurar o CMV.")

    cogs = reversal = 0
    day = item["data_venda"][:10]
    for product_id in sorted(components.keys() | returned.keys()):
        sold_units = components.get(product_id, 0)
        returned_units = returned[product_id]
        if returned_units > sold_units:
            pending.append(f"{label}: retorno do produto {product_id} excede a quantidade apurada na venda.")
            returned_units = sold_units
        if not (item["sold"] or returned_units):
            continue
        cost = cursor.execute(
            """
            SELECT cents FROM finance_cost WHERE product_id = ? AND valid_from <= ?
            ORDER BY valid_from DESC LIMIT 1
            """,
            (product_id, day),
        ).fetchone()
        if cost is None or cost["cents"] is None:
            pending.append(f"{label}: informe o custo do produto {product_id} vigente em {day}.")
        else:
            cogs += cost["cents"] * sold_units if item["sold"] else 0
            reversal += cost["cents"] * returned_units
    return cogs, reversal
