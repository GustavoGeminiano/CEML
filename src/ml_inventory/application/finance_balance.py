"""Monthly accrual and cash totals from inventory evidence and the finance ledger."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import date

from ml_inventory.domain.normalization import normalize_whitespace, strip_accents

_OUTFLOWS = {"expense": "expenses", "purchase": "purchases", "fee": "fees", "refund": "refunds"}
ADS_CANONICAL_CATEGORY = "Publicidade (ML Ads)"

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


def is_ads_category(category: str | None) -> bool:
    """Return True when a ledger expense category represents Mercado Livre Ads spend."""
    fold = strip_accents(normalize_whitespace(category)).casefold()
    if not fold:
        return False
    if fold in {
        "publici",
        "ads",
        "ads direto",
        "ml ads",
        "publicidade",
        "publicidade (ml ads)",
        "publicidade ml ads",
        "mercado ads",
    }:
        return True
    tokens = set(re.findall(r"[a-z0-9]+", fold))
    return "publici" in fold or "publicidade" in tokens or "ads" in tokens


def normalize_pj_category(category: str | None, fallback: str) -> str:
    """Normalize legacy Ads aliases (`PUBLICI`, `Ads Direto`) into one canonical category."""
    cleaned = normalize_whitespace(category)
    if not cleaned:
        return fallback
    if is_ads_category(cleaned) and strip_accents(cleaned).casefold() in {
        "publici",
        "ads direto",
        "ads",
        "ml ads",
        "publicidade",
        "publicidade ml ads",
        "publicidade (ml ads)",
    }:
        return ADS_CANONICAL_CATEGORY
    return cleaned


def _table_exists(cursor: sqlite3.Cursor, table_name: str) -> bool:
    return bool(
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
    )


def _cost_rule_for_day(cursor: sqlite3.Cursor, day: str, has_rules_table: bool) -> tuple[int, int]:
    """Return `(casa_extra_cents, full_extra_cents)` effective on `day`."""
    if not has_rules_table:
        return 0, 0
    row = cursor.execute(
        """
        SELECT casa_extra_cents, full_extra_cents
        FROM finance_cost_rules
        WHERE valid_from <= ?
        ORDER BY valid_from DESC
        LIMIT 1
        """,
        (day,),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["casa_extra_cents"]), int(row["full_extra_cents"])


def balance(conn: sqlite3.Connection, month: str) -> dict:
    """Calculate store-wide accrual (DRE + Pós-Ads) and cash totals in integer cents.

    Stock tracking stays limited to pants (`fora_de_escopo = 0`), while store finances
    include all store items (`fora_de_escopo = 0` and `1`), separated into Casa and Full
    unit costs (`base + casa_extra` for Casa, `+ full_extra` for Full).

    Sellable returns reverse Casa cost when returning home, or Full cost only when
    confirmed back to Full without a home receipt.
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
    month_str = start[:7]
    totals = dict.fromkeys(
        (
            "revenue",
            "refunds",
            "cogs",
            "fees",
            "expenses",
            "receipts",
            "payments",
            "credits",
            "purchases",
            "cogs_reversals",
        ),
        0,
    )
    pending: list[str] = []
    manual_revenue = defaultdict(list)
    confirmed = set()
    ads_expenses = 0
    expense_cats: dict[str, dict] = {}

    has_rules_table = _table_exists(cursor, "finance_cost_rules")
    has_ext_cost_table = _table_exists(cursor, "finance_external_cost")
    has_fvb_table = _table_exists(cursor, "finance_vendas_br")

    finance_start_month: str | None = None
    try:
        cfg_row = cursor.execute("SELECT finance_start_month FROM configuracoes WHERE id = 1").fetchone()
        if cfg_row is not None and cfg_row["finance_start_month"]:
            finance_start_month = str(cfg_row["finance_start_month"])
    except sqlite3.OperationalError:
        finance_start_month = None

    fvb_rows = (
        cursor.execute(
            "SELECT * FROM finance_vendas_br WHERE competencia = ? ORDER BY chave_financeira",
            (month_str,),
        ).fetchall()
        if has_fvb_table
        else []
    )
    has_fvb = bool(fvb_rows)
    package_totals = {
        row["pacote_id"]: int(row["total_centavos"])
        for row in fvb_rows
        if row["chave_financeira"].startswith("pkg:") and row["total_centavos"] is not None
    }
    packages_with_revenue = {
        row["pacote_id"] for row in fvb_rows
        if row["chave_financeira"].startswith("pkg:") and row["receita_informada"]
    }
    packages_with_units = {
        row["pacote_id"] for row in fvb_rows
        if row["chave_financeira"].startswith("pkg:") and row["unidades"] > 0
    }
    package_components = defaultdict(int)
    report_adjustment = 0
    missing_report_revenue = 0
    totals["discounts"] = 0

    for entry in cursor.execute(
        """
        SELECT id, kind, category, cents, origin, day >= :start AND day < :end AS accrual,
               paid_on >= :start AND paid_on < :end AS settled
        FROM finance_entry
        WHERE (day >= :start AND day < :end) OR (paid_on >= :start AND paid_on < :end)
        ORDER BY id
        """,
        {"start": start, "end": end},
    ):
        kind, amount_cents = entry["kind"], int(entry["cents"])
        if entry["settled"]:
            if kind == "receipt":
                totals["receipts"] += amount_cents
            elif kind in _OUTFLOWS:
                totals["payments"] += amount_cents
        if entry["accrual"]:
            if kind in _OUTFLOWS:
                totals[_OUTFLOWS[kind]] += amount_cents
                if amount_cents == 0 and not entry["origin"].startswith(("ML:", "item:")):
                    confirmed.add(kind)
                if kind == "expense" and amount_cents > 0:
                    cat_name = normalize_pj_category(entry["category"], "Despesa")
                    cat_is_ads = is_ads_category(cat_name)
                    if cat_is_ads:
                        ads_expenses += amount_cents
                    bucket = expense_cats.setdefault(
                        cat_name,
                        {"category": cat_name, "cents": 0, "is_ads": cat_is_ads},
                    )
                    bucket["cents"] += amount_cents
            elif kind == "credit":
                totals["credits"] += amount_cents
            elif kind == "revenue":
                manual_revenue[entry["origin"]].append(entry)

    fvb_item_keys: set[str] = set()
    fvb_pkg_ids: set[str] = set()
    fvb_cancelled_keys: set[str] = set()
    fvb_cancelled_pkgs: set[str] = set()
    cancelled_count = 0
    cancelled_revenue = 0
    fvb_mismatch_count = 0
    has_sales = has_returns = False
    by_channel = {
        "CASA": {"revenue": 0, "cogs": 0, "units": 0},
        "FULL": {"revenue": 0, "cogs": 0, "units": 0},
    }

    for frow in fvb_rows:
        ckey = str(frow["chave_financeira"])
        is_canc = bool(frow["cancelada_integral"])
        rp = int(frow["receita_produtos_centavos"])
        ac = int(frow["acrescimo_liquido_centavos"])
        tv = int(frow["tarifa_venda_centavos"])
        re_env = int(frow["receita_envio_centavos"])
        te = int(frow["tarifa_envio_centavos"])
        db = int(frow["descontos_bonus_centavos"])
        cr = int(frow["cancelamentos_reembolsos_centavos"])
        tot = frow["total_centavos"]
        calc_tot = rp + ac + tv + re_env + te + db + cr
        canal_key = "FULL" if frow["canal"] == "FULL" else "CASA"
        units_val = int(frow["unidades"])

        if ckey.startswith("item:"):
            ext_k = ckey[5:]
            fvb_item_keys.add(ext_k)
            if is_canc:
                fvb_cancelled_keys.add(ext_k)
        elif ckey.startswith("pkg:"):
            pkg_k = ckey[4:]
            if rp > 0 or units_val > 0 or is_canc:
                fvb_pkg_ids.add(pkg_k)
            if is_canc:
                fvb_cancelled_pkgs.add(pkg_k)

        if cr < 0 or is_canc:
            has_returns = True

        if is_canc:
            cancelled_count += 1
            cancelled_revenue += max(0, rp)
        else:
            if rp > 0 or units_val > 0:
                has_sales = True
            if not frow["receita_informada"] and frow["pacote_id"] not in packages_with_revenue:
                missing_report_revenue += 1
            totals["revenue"] += rp
            by_channel[canal_key]["revenue"] += rp
            if ckey.startswith("pkg:") or frow["pacote_id"] not in packages_with_units:
                by_channel[canal_key]["units"] += units_val

        # A full cancellation excludes product revenue from gross sales. Offset only
        # the matching refund, retaining any charges or unclassified differences.
        booked_revenue = 0 if is_canc else rp
        booked_refund = min(0, cr + rp) if is_canc and cr < 0 else cr

        if tv < 0:
            totals["fees"] += abs(tv)
        elif tv > 0:
            totals["credits"] += tv

        frete_liq = re_env + te
        if frete_liq < 0:
            totals["fees"] += abs(frete_liq)
        elif frete_liq > 0:
            totals["credits"] += frete_liq

        if db < 0:
            totals["discounts"] += abs(db)
        elif db > 0:
            totals["credits"] += db

        if ac < 0:
            totals["fees"] += abs(ac)
        elif ac > 0:
            totals["credits"] += ac

        if booked_refund < 0:
            totals["refunds"] += abs(booked_refund)
        elif booked_refund > 0:
            totals["credits"] += booked_refund

        booked_total = booked_revenue + ac + tv + re_env + te + db + booked_refund
        if frow["pacote_id"] in package_totals:
            package_components[frow["pacote_id"]] += booked_total
        else:
            delta = (int(tot) if tot is not None else calc_tot) - booked_total
            report_adjustment += delta
            fvb_mismatch_count += delta != 0

    for pkg_id, total in package_totals.items():
        delta = total - package_components[pkg_id]
        report_adjustment += delta
        fvb_mismatch_count += delta != 0

    if fvb_mismatch_count > 0:
        pending.append(
            f"Conferir {fvb_mismatch_count} venda(s) na Vendas BR com diferença entre as colunas e o Total (BRL)."
        )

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
        SELECT ip.*, p.data_venda, p.numero_venda, p.pacote_id, pr.nome, pr.eh_kit, pr.controla_estoque,
               COALESCE(pr.fora_de_escopo, 0) AS prod_fora_de_escopo,
               p.data_venda >= :start AND p.data_venda < :end AS sold
        FROM relevant r JOIN itens_pedido ip ON ip.id = r.item_id
        JOIN pedidos p ON p.id = ip.pedido_id
        LEFT JOIN produtos pr ON pr.id = ip.produto_id
        WHERE NOT (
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

    products: dict[tuple, dict] = {}
    item_details = []
    incomplete = set()
    external_missing_map: dict[str, dict] = {}

    for item in items:
        item_id = item["id"]
        ref = f"item:{item_id}"
        label = f"Venda {item['numero_venda']} ({ref})"
        is_oos = bool(item["fora_de_escopo"]) or bool(item["prod_fora_de_escopo"])
        pkg_id_str = str(item["pacote_id"]) if item["pacote_id"] else None
        is_fvb_covered = (
            item["chave_item_externa"] in fvb_item_keys
            or (pkg_id_str is not None and pkg_id_str in fvb_pkg_ids)
            or (str(item["numero_venda"]) in fvb_pkg_ids)
        )
        is_fvb_cancelled = (
            item["chave_item_externa"] in fvb_cancelled_keys
            or (pkg_id_str is not None and pkg_id_str in fvb_cancelled_pkgs)
            or (str(item["numero_venda"]) in fvb_cancelled_pkgs)
        )

        if item["produto_id"] is not None:
            prod_key: tuple = ("prod", int(item["produto_id"]))
            prod_name = item["nome"] or item["titulo_anuncio_bruto"] or "Sem vínculo"
        elif item["anuncio_id_bruto"]:
            prod_key = ("ext", str(item["anuncio_id_bruto"]))
            prod_name = item["titulo_anuncio_bruto"] or str(item["anuncio_id_bruto"])
        else:
            prod_key = ("unlinked", None)
            prod_name = item["titulo_anuncio_bruto"] or "Sem vínculo"

        product = products.setdefault(
            prod_key,
            {
                "product_id": item["produto_id"],
                "name": prod_name,
                "revenue": 0,
                "cogs": 0,
            },
        )
        state = item["estado_estoque"]
        canal_key = "FULL" if item["canal"] == "FULL" else "CASA"

        if state == "CANCELADO":
            pkg_refund_origin = f"ML:pkg:{pkg_id_str}:reembolso" if pkg_id_str else ""
            if (
                item["sold"]
                and not is_fvb_covered
                and not cursor.execute(
                    "SELECT 1 FROM finance_entry WHERE kind='refund' AND origin IN (?, ?, ?)",
                    (ref, f"ML:{item_id}:reembolso", pkg_refund_origin),
                ).fetchone()
            ):
                pending.append(
                    f"{label}: confira o cancelamento no extrato e registre o reembolso "
                    f"na data efetiva com referência {ref}, inclusive zero se não houve débito."
                )
            has_returns = True

        return_day = item["retorno_confirmado_em"] or item["data_evento_efetivo"]
        return_in_month = bool(
            return_day and start <= return_day < end and state in ("DEVOLUCAO_ABERTA", "DEVOLVIDO_FINAL")
        )
        has_returns |= bool(events[item_id]) or return_in_month or (
            bool(item["sold"]) and state == "DEVOLUCAO_ABERTA"
        )

        revenue = None
        if item["sold"]:
            entries = manual_revenue.pop(ref, [])
            imported = item["receita_produtos_centavos"]
            if len(entries) > 1:
                pending.append(f"{label}: há receitas manuais duplicadas; confira a referência.")
            revenue = imported
            if revenue is None and len(entries) == 1:
                revenue = entries[0]["cents"]
            if is_fvb_covered:
                if not is_fvb_cancelled and revenue is not None:
                    product["revenue"] += revenue
            else:
                has_sales = True
                if revenue is None:
                    incomplete.add("revenue")
                    product["partial"] = True
                    pending.append(
                        f"{label}: informe a receita em um lançamento de receita de item com referência {ref}."
                    )
                else:
                    totals["revenue"] += revenue
                    product["revenue"] += revenue
                    by_channel[canal_key]["revenue"] += revenue

        detail = dict(
            item=item_id,
            state=state,
            product=item["produto_id"],
            anuncio_id=item["anuncio_id_bruto"],
            canal=canal_key,
            in_stock_scope=not is_oos,
            revenue=revenue,
            units=item["quantidade_pedida"],
            sale_date=item["data_venda"],
            cogs=0,
        )
        item_details.append(detail)
        if state == "CANCELADO" and not (item["despachado_em"] or item["baixa_despacho_aplicada"]):
            continue

        if item["sold"] and not is_fvb_covered:
            by_channel[canal_key]["units"] += int(item["quantidade_pedida"])

        before_cost = len(pending)
        cogs, reversal, missing_ext = _item_cost(
            cursor,
            item,
            events[item_id],
            return_in_month,
            pending,
            label,
            is_oos=is_oos,
            has_rules_table=has_rules_table,
            has_ext_cost_table=has_ext_cost_table,
        )
        if len(pending) != before_cost:
            incomplete.add("cogs")
            product["partial"] = True
        if missing_ext is not None:
            external_missing_map.setdefault(missing_ext["anuncio_id"], missing_ext)

        detail.update(cogs=cogs, reversal=reversal)
        net_cogs = cogs - reversal
        totals["cogs"] += net_cogs
        totals["cogs_reversals"] += reversal
        product["cogs"] += net_cogs
        by_channel[canal_key]["cogs"] += net_cogs

    unmatched_sales = cursor.execute(
        """
        SELECT id, payload_json FROM pendencias
        WHERE status='ABERTA' AND item_pedido_id IS NULL AND chave_referencia LIKE 'VENDAS_BR::%'
        """
    ).fetchall()
    for unresolved in unmatched_sales:
        try:
            payload = json.loads(unresolved["payload_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and start <= str(payload.get("data_venda", "")) < end:
            p_ext = payload.get("chave_item_externa")
            p_pkg = str(payload["pacote_id"]) if payload.get("pacote_id") else None
            covered_pending = (p_ext in fvb_item_keys) or (p_pkg is not None and p_pkg in fvb_pkg_ids)
            if covered_pending:
                incomplete.add("cogs")
                pending.append(
                    f"Pendência {unresolved['id']}: faturamento já somado pela Vendas BR; vincule em Pendências para apurar o custo (CMV)."
                )
            else:
                incomplete.update(("revenue", "cogs"))
                pending.append(f"Pendência {unresolved['id']}: confira a venda sem vínculo em Pendências.")

    for entries in manual_revenue.values():
        for entry in entries:
            pending.append(f"Lançamento {entry['id']}: vincule a receita a um item elegível do mês (origem item:<id>).")

    if missing_report_revenue:
        incomplete.add("revenue")
        pending.append(
            f"A Vendas BR deixou a receita de produtos em branco em {missing_report_revenue} venda(s)."
        )

    if (has_sales or totals["fees"]) and "fee" not in confirmed:
        incomplete.add("fees")
        pending.append("Confira as tarifas e fretes do extrato. Registre diferenças e confirme a conferência mensal.")
    if has_returns and "refund" not in confirmed:
        incomplete.add("refunds")
        pending.append("Confira os reembolsos do extrato. Registre os valores e confirme a conferência mensal.")

    net_revenue = totals["revenue"] - totals["refunds"]
    ml_net_payout = net_revenue + totals["credits"] - totals["fees"] - totals["discounts"] + report_adjustment
    margin_before_ads = ml_net_payout - totals["cogs"]
    post_ads_result = margin_before_ads - ads_expenses
    operating_expenses = totals["expenses"] - ads_expenses
    result = post_ads_result - operating_expenses
    ads_pct_revenue = (100 * ads_expenses / net_revenue) if net_revenue > 0 else None

    return {
        **totals,
        "items": item_details,
        "incomplete": sorted(incomplete),
        "net_revenue": net_revenue,
        "ml_net_payout": ml_net_payout,
        "report_adjustment": report_adjustment,
        "cancelled_count": cancelled_count,
        "cancelled_revenue": cancelled_revenue,
        "has_vendas_br_finance": has_fvb,
        "margin_before_ads": margin_before_ads,
        "ads_expenses": ads_expenses,
        "post_ads_result": post_ads_result,
        "ads_pct_revenue": ads_pct_revenue,
        "operating_expenses": operating_expenses,
        "result": result,
        "margin": 100 * result / net_revenue if net_revenue > 0 else None,
        "cash_result": totals["receipts"] - totals["payments"],
        "pending": pending,
        "products": sorted(products.values(), key=lambda row: (row["name"].casefold(), row["product_id"] or 0)),
        "by_channel": by_channel,
        "expenses_by_category": sorted(
            expense_cats.values(),
            key=lambda row: (-row["cents"], row["category"].casefold()),
        ),
        "external_items_missing_cost": sorted(
            external_missing_map.values(),
            key=lambda row: row["label"].casefold(),
        ),
        "before_start_month": bool(finance_start_month and month_str < finance_start_month),
        "finance_start_month": finance_start_month,
    }


def _item_cost(
    cursor: sqlite3.Cursor,
    item: sqlite3.Row,
    events: list[sqlite3.Row],
    return_in_month: bool,
    pending: list[str],
    label: str,
    *,
    is_oos: bool,
    has_rules_table: bool,
    has_ext_cost_table: bool,
) -> tuple[int, int, dict | None]:
    sale_day = item["data_venda"][:10]
    casa_extra, full_extra = _cost_rule_for_day(cursor, sale_day, has_rules_table)
    is_full = item["canal"] == "FULL"
    sold_extra = casa_extra + (full_extra if is_full else 0)

    if is_oos:
        return _out_of_scope_item_cost(
            cursor,
            item,
            events,
            return_in_month,
            pending,
            label,
            sale_day=sale_day,
            casa_extra=casa_extra,
            full_extra=full_extra,
            sold_extra=sold_extra,
            has_ext_cost_table=has_ext_cost_table,
        )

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

    returned_to_full = False
    if return_in_month and item["estado_estoque"] == "DEVOLVIDO_FINAL":
        has_receipt = events or cursor.execute(
            f"SELECT 1 FROM ({_RETURN_EVENTS}) WHERE item_pedido_id = ? LIMIT 1",
            (item["id"],),
        ).fetchone()
        if not has_receipt:
            if is_full and item["tipo_retorno"] == "VENDA_OK":
                if components:
                    returned.update(components)
                    returned_to_full = item["destino_devolucao"] == "FULL"
                else:
                    pending.append(f"{label}: faltam componentes históricos para estornar o CMV.")
            elif item["tipo_retorno"] != "AVARIADA" or not is_full:
                pending.append(f"{label}: confira condição, quantidade e data do retorno para apurar o CMV.")

    if not components and (item["sold"] or returned):
        pending.append(f"{label}: faltam produto vinculado ou componentes históricos para apurar o CMV.")

    return_extra = casa_extra + (full_extra if returned_to_full else 0)
    cogs = reversal = 0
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
            (product_id, sale_day),
        ).fetchone()
        if cost is None or cost["cents"] is None:
            pending.append(f"{label}: informe o custo do produto {product_id} vigente em {sale_day}.")
        else:
            base = int(cost["cents"])
            cogs += (base + sold_extra) * sold_units if item["sold"] else 0
            reversal += (base + return_extra) * returned_units
    return cogs, reversal, None


def _out_of_scope_item_cost(
    cursor: sqlite3.Cursor,
    item: sqlite3.Row,
    events: list[sqlite3.Row],
    return_in_month: bool,
    pending: list[str],
    label: str,
    *,
    sale_day: str,
    casa_extra: int,
    full_extra: int,
    sold_extra: int,
    has_ext_cost_table: bool,
) -> tuple[int, int, dict | None]:
    units = int(item["quantidade_pedida"]) * max(1, int(item["fator_quantidade"] or 1))
    returned_units = 0
    returned_to_full = False
    if return_in_month and item["estado_estoque"] == "DEVOLVIDO_FINAL" and item["tipo_retorno"] == "VENDA_OK":
        returned_units = units
        returned_to_full = (
            item["canal"] == "FULL" and item["destino_devolucao"] == "FULL" and not events
        )
    if not (item["sold"] or returned_units):
        return 0, 0, None

    base_cents: int | None = None
    apply_globals = True

    if item["produto_id"] is not None:
        cost = cursor.execute(
            """
            SELECT cents FROM finance_cost WHERE product_id = ? AND valid_from <= ?
            ORDER BY valid_from DESC LIMIT 1
            """,
            (item["produto_id"], sale_day),
        ).fetchone()
        if cost is not None and cost["cents"] is not None:
            base_cents = int(cost["cents"])

    anuncio_id = item["anuncio_id_bruto"]
    if base_cents is None and has_ext_cost_table and anuncio_id:
        ext = cursor.execute(
            """
            SELECT cents, usa_extras_globais FROM finance_external_cost
            WHERE anuncio_id = ? AND valid_from <= ?
            ORDER BY valid_from DESC LIMIT 1
            """,
            (anuncio_id, sale_day),
        ).fetchone()
        if ext is not None and ext["cents"] is not None:
            base_cents = int(ext["cents"])
            apply_globals = bool(ext["usa_extras_globais"])

    if base_cents is None:
        title = item["titulo_anuncio_bruto"] or item["nome"] or anuncio_id or "Outro produto"
        if anuncio_id:
            pending.append(f"{label}: informe o custo de '{title}' (anúncio {anuncio_id}) vigente em {sale_day}.")
            return (
                0,
                0,
                {
                    "anuncio_id": anuncio_id,
                    "label": title,
                    "sale_day": sale_day,
                },
            )
        pending.append(f"{label}: informe o custo do produto {item['produto_id'] or title} vigente em {sale_day}.")
        return 0, 0, None

    eff_sold_extra = sold_extra if apply_globals else 0
    eff_return_extra = (casa_extra + (full_extra if returned_to_full else 0)) if apply_globals else 0
    cogs = (base_cents + eff_sold_extra) * units if item["sold"] else 0
    reversal = (base_cents + eff_return_extra) * returned_units
    return cogs, reversal, None
