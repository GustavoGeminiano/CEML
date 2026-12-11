"""Financial inputs and immutable monthly close records."""
import calendar
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from ml_inventory.domain.normalization import SAO_PAULO_TZ
from ml_inventory.application.finance_balance import balance


KINDS = {"expense": "Despesa", "purchase": "Compra de estoque", "fee": "Taxa ou frete",
         "credit": "Crédito ou bonificação", "refund": "Reembolso", "receipt": "Recebimento", "revenue": "Receita de item"}


def day(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        raise ValueError("Informe uma data válida.") from None


def first(month):
    return date.fromisoformat(day(month + "-01"))


def cents(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{1,12}([,.][0-9]{1,2})?", value):
        raise ValueError("Informe um valor positivo ou zero, com até duas casas decimais.")
    return int(Decimal(value.replace(",", ".")) * 100)


def save_cost(conn, ids, start, value):
    if not ids:
        raise ValueError("Selecione pelo menos uma peça.")
    has_groups = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grupos_produtos'").fetchone()
    )
    target_ids = set()
    for product in set(ids):
        row = conn.execute(
            "SELECT id, grupo_id FROM produtos WHERE id=? AND eh_kit=0 AND controla_estoque=1 AND fora_de_escopo=0",
            (product,),
        ).fetchone()
        if not row:
            raise ValueError("Peça inválida.")
        if has_groups and row["grupo_id"] is not None:
            for member in conn.execute(
                "SELECT id FROM produtos WHERE grupo_id=? AND eh_kit=0 AND controla_estoque=1 AND fora_de_escopo=0",
                (row["grupo_id"],),
            ):
                target_ids.add(int(member["id"]))
        else:
            target_ids.add(int(row["id"]))
    valid_from = day(start)
    cost_cents = cents(value) if value.strip() else None
    for product in sorted(target_ids):
        conn.execute(
            """INSERT INTO finance_cost VALUES (?,?,?) ON CONFLICT(product_id,valid_from)
               DO UPDATE SET cents=excluded.cents""",
            (product, valid_from, cost_cents),
        )


def save_entry(conn, form):
    kind = form.get("kind")
    ref = form.get("origin", "").strip()
    desc = form.get("description", "").strip()
    if kind not in KINDS or not ref or not desc:
        raise ValueError("Informe tipo, descrição e referência do lançamento.")
    start = day(form["day"])
    amount = cents(form["amount"])
    paid = day(form["paid_on"]) if form.get("paid_on") else None
    if kind == "credit" and paid:
        raise ValueError("Registre a data efetiva em um lançamento de recebimento.")
    if kind == "receipt" and not paid:
        raise ValueError("Informe a data efetiva do recebimento.")
    category = form.get("category", "").strip() or KINDS[kind]
    if kind == "revenue":
        match = re.fullmatch(r"item:([0-9]+)", ref)
        if not match or not conn.execute("SELECT 1 FROM itens_pedido WHERE id=?", (match[1],)).fetchone():
            raise ValueError("Informe a referência item:N indicada na conferência.")
    if form.get("recurring"):
        if kind != "expense":
            raise ValueError("A recorrência mensal se aplica a despesas.")
        end = form.get("end_month") or None
        if end and first(end) < first(start[:7]):
            raise ValueError("O fim da recorrência deve ser posterior ao início.")
        prior = conn.execute("SELECT * FROM finance_recurring WHERE origin=?", (ref,)).fetchone()
        if prior and (prior["start"], prior["description"], prior["category"], prior["cents"], prior["end_month"]) != (
            start, desc, category, amount, end
        ):
            raise ValueError("Esta série já existe. Para corrigir uma parcela, use a referência mensal exibida.")
        conn.execute("""INSERT INTO finance_recurring VALUES (?,?,?,?,?,?)
                     ON CONFLICT(origin) DO NOTHING""", (ref,start,desc,category,amount,end))
        ref = f"mensal:{ref}:{start[:7]}"
    conn.execute("""INSERT INTO finance_entry(day,kind,description,category,cents,paid_on,origin)
                 VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind,origin) DO UPDATE SET day=excluded.day,
                 description=excluded.description, category=excluded.category, cents=excluded.cents,
                 paid_on=excluded.paid_on""", (start,kind,desc,category,amount,paid,ref))


def end_series(conn, ref, month):
    first(month)
    series = conn.execute("SELECT * FROM finance_recurring WHERE origin=?", (ref,)).fetchone()
    if not series or month < series["start"][:7]:
        raise ValueError("Escolha um último mês a partir do início da série.")
    # Preserve occurrences already consulted or paid. They may be part of a close.
    conn.execute("UPDATE finance_recurring SET end_month=? WHERE origin=?", (month,ref))


def materialize(conn, month):
    start = first(month)
    for row in conn.execute("SELECT * FROM finance_recurring WHERE substr(start,1,7)<=? AND (end_month IS NULL OR end_month>=?)", (month,month)):
        due = min(int(row["start"][-2:]), calendar.monthrange(start.year,start.month)[1])
        conn.execute("""INSERT INTO finance_entry(day,kind,description,category,cents,origin)
                     VALUES (?,'expense',?,?,?,?) ON CONFLICT(kind,origin) DO NOTHING""",
                     (start.replace(day=due).isoformat(),row["description"],row["category"],
                      row["cents"],f"mensal:{row['origin']}:{month}"))


def snapshot(conn, month):
    materialize(conn, month)
    result = balance(conn, month)
    entries = [dict(r) for r in conn.execute("""SELECT * FROM finance_entry
        WHERE substr(day,1,7)=? OR substr(paid_on,1,7)=? ORDER BY id""", (month, month))]
    return {"balance": result, "entries": entries}


def history(conn, month):
    return conn.execute("SELECT * FROM finance_history WHERE month=? ORDER BY id DESC", (month,)).fetchall()


def record(conn, month, action, reason):
    current = snapshot(conn, month)
    rows = history(conn, month)
    closed = rows and rows[0]["event"] == "Fechado"
    if action == "reopen":
        if not closed or not reason.strip():
            raise ValueError("Informe o motivo para reabrir um mês fechado.")
        event = "Reaberto"
    elif action == "close" and not closed:
        event = "Fechado"
    else:
        raise ValueError("Confira a situação atual do fechamento.")
    conn.execute("INSERT INTO finance_history(month,event,recorded,reason,snapshot) VALUES (?,?,?,?,?)",
                 (month,event,datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds"),reason.strip(),
                  json.dumps(current,ensure_ascii=False,sort_keys=True)))


def page(conn, month):
    previous_month = (first(month) - timedelta(days=1)).strftime("%Y-%m")
    current = snapshot(conn, month)
    materialize(conn, previous_month)
    rows = history(conn, month)
    versions = [dict(r) | {"data": json.loads(r["snapshot"])} for r in rows]
    closed = bool(rows and rows[0]["event"] == "Fechado")
    has_groups = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grupos_produtos'").fetchone()
    )
    if has_groups:
        ungrouped = conn.execute(
            """SELECT p.id,p.nome,p.codigo_interno,p.cor,p.tamanho,c.valid_from,c.cents FROM produtos p
            LEFT JOIN finance_cost c ON c.product_id=p.id AND c.valid_from=(SELECT MAX(valid_from)
            FROM finance_cost WHERE product_id=p.id AND substr(valid_from,1,7)<=?)
            WHERE p.grupo_id IS NULL AND p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0
            ORDER BY p.nome,p.codigo_interno""",
            (month,),
        ).fetchall()
        pieces = [dict(r) for r in ungrouped]
        for gr in conn.execute(
            """SELECT g.id AS grupo_id, g.nome AS grupo_nome, p.id, p.codigo_interno, p.cor, p.tamanho
               FROM grupos_produtos g
               JOIN produtos p ON p.id = g.produto_principal_id
               WHERE p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0"""
        ).fetchall():
            latest = conn.execute(
                """SELECT c.valid_from, c.cents
                   FROM finance_cost c
                   JOIN produtos m ON m.id = c.product_id
                   WHERE m.grupo_id = ? AND substr(c.valid_from, 1, 7) <= ?
                   ORDER BY c.valid_from DESC, CASE WHEN c.product_id = ? THEN 0 ELSE 1 END, c.product_id
                   LIMIT 1""",
                (gr["grupo_id"], month, gr["id"]),
            ).fetchone()
            pieces.append(
                {
                    "id": gr["id"],
                    "nome": gr["grupo_nome"],
                    "codigo_interno": gr["codigo_interno"],
                    "cor": gr["cor"],
                    "tamanho": gr["tamanho"],
                    "valid_from": latest["valid_from"] if latest else None,
                    "cents": latest["cents"] if latest else None,
                }
            )
        pieces.sort(key=lambda item: (str(item["nome"]).casefold(), str(item["codigo_interno"])))
    else:
        pieces = conn.execute("""SELECT p.id,p.nome,p.codigo_interno,p.cor,p.tamanho,c.valid_from,c.cents FROM produtos p
            LEFT JOIN finance_cost c ON c.product_id=p.id AND c.valid_from=(SELECT MAX(valid_from)
            FROM finance_cost WHERE product_id=p.id AND substr(valid_from,1,7)<=?)
            WHERE p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0 ORDER BY p.nome,p.codigo_interno""", (month,)).fetchall()
    return dict(month=month, b=current["balance"], entries=current["entries"], versions=versions,
                previous=balance(conn,previous_month),previous_month=previous_month,pieces=pieces,
                series=conn.execute("SELECT * FROM finance_recurring ORDER BY description").fetchall(),
                closed=closed, stale=closed and versions[0]["data"] != current,kinds=KINDS)


def import_fees(conn, report, month):
    """Only unique, in-scope sold lines and explicit BRL debits with a billing month."""
    from collections import Counter
    counts = Counter(row.numero_venda for row in report.items)
    applied = 0
    for row in report.items:
        if row.mes_tarifas != month or counts[row.numero_venda] != 1 or row.eh_pacote or row.requer_revisao_troca:
            continue
        items = conn.execute("""SELECT ip.id, ip.anuncio_id_bruto, ip.quantidade_pedida,
            ip.fora_de_escopo, pr.fora_de_escopo AS excluded FROM itens_pedido ip
            JOIN pedidos p ON p.id=ip.pedido_id LEFT JOIN produtos pr ON pr.id=ip.produto_id
            WHERE p.numero_venda=?""", (row.numero_venda,)).fetchall()
        if len(items) != 1 or not row.anuncio_id_bruto:
            continue
        item = items[0]
        if (item["anuncio_id_bruto"] != row.anuncio_id_bruto or item["fora_de_escopo"]
                or item["excluded"] != 0 or item["quantidade_pedida"] != row.quantidade_pedida):
            continue
        for key,label,amount in [("venda","Tarifa de venda e impostos",row.tarifa_venda_centavos),
                                 ("envio","Tarifas de envio",row.tarifa_envio_centavos)]:
            if amount is None:
                continue
            origin = f"ML:{item['id']}:{key}"
            conn.execute("""INSERT INTO finance_entry(day,kind,description,category,cents,origin)
                VALUES (?,'fee',?,'Vendas BR',?,?) ON CONFLICT(kind,origin) DO UPDATE SET
                cents=excluded.cents,day=excluded.day,description=excluded.description""",
                (month+"-01",f"{label} · venda {row.numero_venda}",amount,origin))
            applied += 1
    return applied
