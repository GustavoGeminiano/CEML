"""Financial inputs, Casa/Full cost rules, bill checklist, patrimony, and monthly close records."""

from __future__ import annotations

import calendar
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import re
import secrets
import sqlite3
from typing import Any

from ml_inventory.application.finance_balance import (
    ADS_CANONICAL_CATEGORY,
    _cost_rule_for_day,
    balance,
    normalize_pj_category,
)
from ml_inventory.domain.normalization import SAO_PAULO_TZ, normalize_whitespace, strip_accents

KINDS = {
    "expense": "Despesa",
    "purchase": "Compra de estoque",
    "fee": "Taxa ou frete",
    "credit": "Crédito ou bonificação",
    "refund": "Reembolso",
    "receipt": "Recebimento",
    "revenue": "Receita de item",
}

PJ_CATEGORY_SUGGESTIONS: tuple[str, ...] = (
    ADS_CANONICAL_CATEGORY,
    "Fornecedor (LOOK)",
    "Aluguel",
    "Impostos (DAS)",
    "Contabilidade",
    "INSS",
    "Energia / Luz",
    "Internet",
    "Fatura Cartão PJ",
    "Outros",
)

_ACCOUNT_KINDS = {
    "CONTA": "Conta bancária / MP",
    "COFRINHO": "Cofrinho / Reserva",
    "DINHEIRO": "Dinheiro em espécie",
    "OUTRO": "Outro",
}


def _row_cursor(conn: sqlite3.Connection) -> sqlite3.Cursor:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur


def _table_exists(cur: sqlite3.Cursor, name: str) -> bool:
    return bool(
        cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
    )


def day(value: str | None) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (ValueError, TypeError):
        raise ValueError("Informe uma data válida.") from None


def first(month: str | None) -> date:
    if not month or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", str(month)):
        raise ValueError("Informe uma data válida.")
    return date.fromisoformat(day(f"{month}-01"))


def cents(value: str) -> int:
    value = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,12}([,.][0-9]{1,2})?", value):
        raise ValueError("Informe um valor positivo ou zero, com até duas casas decimais.")
    return int(Decimal(value.replace(",", ".")) * 100)


def signed_cents(value: str) -> int:
    value = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,12}([,.][0-9]{1,2})?", value):
        raise ValueError("Informe um valor numérico válido, com até duas casas decimais.")
    return int(Decimal(value.replace(",", ".")) * 100)


def _slug_origin(text: str, prefix: str = "conta") -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", strip_accents(normalize_whitespace(text)).casefold()).strip("-")
    return f"{prefix}:{clean or 'item'}"


def ensure_initial_cefml_defaults(conn: sqlite3.Connection) -> None:
    """Seed initial CEFML cost extras (R$ 2 Casa / R$ 1 Full), accounts, and start month once."""
    cur = _row_cursor(conn)
    try:
        now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
        if _table_exists(cur, "finance_cost_rules"):
            has_rule = cur.execute("SELECT 1 FROM finance_cost_rules LIMIT 1").fetchone()
            if has_rule is None:
                cur.execute(
                    "INSERT INTO finance_cost_rules(valid_from, casa_extra_cents, full_extra_cents, updated_at) VALUES (?, ?, ?, ?)",
                    ("2000-01-01", 200, 100, now),
                )
        if _table_exists(cur, "finance_accounts"):
            has_acc = cur.execute("SELECT 1 FROM finance_accounts LIMIT 1").fetchone()
            if has_acc is None:
                defaults = (
                    ("Mercado Pago", "CONTA", 10),
                    ("Cofrinho / Reserva", "COFRINHO", 20),
                    ("Banco", "CONTA", 30),
                    ("Dinheiro", "DINHEIRO", 40),
                )
                for name, kind, sort_order in defaults:
                    cur.execute(
                        "INSERT INTO finance_accounts(name, kind, active, sort_order, created_at) VALUES (?, ?, 1, ?, ?)",
                        (name, kind, sort_order, now),
                    )
        if _table_exists(cur, "configuracoes"):
            cols = {r["name"] for r in cur.execute("PRAGMA table_info(configuracoes)").fetchall()}
            if "finance_start_month" in cols:
                start_month = datetime.now(SAO_PAULO_TZ).strftime("%Y-%m")
                cfg = cur.execute("SELECT id, finance_start_month FROM configuracoes WHERE id = 1").fetchone()
                if cfg is None:
                    cur.execute(
                        "INSERT INTO configuracoes(id, finance_start_month, created_at, updated_at) VALUES (1, ?, ?, ?)",
                        (start_month, now, now),
                    )
                elif cfg["finance_start_month"] is None:
                    cur.execute(
                        "UPDATE configuracoes SET finance_start_month = ?, updated_at = ? WHERE id = 1",
                        (start_month, now),
                    )
    finally:
        cur.close()


def current_cost_rule(conn: sqlite3.Connection, ref_day: str) -> dict[str, Any]:
    cur = _row_cursor(conn)
    try:
        if not _table_exists(cur, "finance_cost_rules"):
            return {"valid_from": None, "casa_extra_cents": 0, "full_extra_cents": 0}
        row = cur.execute(
            """
            SELECT valid_from, casa_extra_cents, full_extra_cents
            FROM finance_cost_rules
            WHERE valid_from <= ?
            ORDER BY valid_from DESC
            LIMIT 1
            """,
            (day(ref_day),),
        ).fetchone()
        if row is None:
            return {"valid_from": None, "casa_extra_cents": 0, "full_extra_cents": 0}
        return dict(row)
    finally:
        cur.close()


def list_cost_rules(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = _row_cursor(conn)
    try:
        if not _table_exists(cur, "finance_cost_rules"):
            return []
        return [
            dict(r)
            for r in cur.execute(
                "SELECT valid_from, casa_extra_cents, full_extra_cents, updated_at FROM finance_cost_rules ORDER BY valid_from DESC"
            ).fetchall()
        ]
    finally:
        cur.close()


def save_cost_rules(conn: sqlite3.Connection, valid_from: str, casa_extra: str, full_extra: str) -> None:
    vf = day(valid_from)
    casa_c = cents(casa_extra)
    full_c = cents(full_extra)
    now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO finance_cost_rules(valid_from, casa_extra_cents, full_extra_cents, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(valid_from) DO UPDATE SET
            casa_extra_cents = excluded.casa_extra_cents,
            full_extra_cents = excluded.full_extra_cents,
            updated_at = excluded.updated_at
        """,
        (vf, casa_c, full_c, now),
    )


def save_cost(conn: sqlite3.Connection, ids, start: str, value: str) -> None:
    if not ids:
        raise ValueError("Selecione pelo menos uma peça.")
    cur = _row_cursor(conn)
    try:
        has_groups = _table_exists(cur, "grupos_produtos")
        target_ids = set()
        for product in set(ids):
            row = cur.execute(
                "SELECT id, grupo_id FROM produtos WHERE id=? AND eh_kit=0 AND controla_estoque=1 AND fora_de_escopo=0",
                (product,),
            ).fetchone()
            if not row:
                raise ValueError("Peça inválida.")
            if has_groups and row["grupo_id"] is not None:
                for member in cur.execute(
                    "SELECT id FROM produtos WHERE grupo_id=? AND eh_kit=0 AND controla_estoque=1 AND fora_de_escopo=0",
                    (row["grupo_id"],),
                ):
                    target_ids.add(int(member["id"]))
            else:
                target_ids.add(int(row["id"]))
        valid_from = day(start)
        cost_cents = cents(value) if str(value).strip() else None
        for product in sorted(target_ids):
            cur.execute(
                """INSERT INTO finance_cost(product_id, valid_from, cents) VALUES (?,?,?)
                   ON CONFLICT(product_id,valid_from) DO UPDATE SET cents=excluded.cents""",
                (product, valid_from, cost_cents),
            )
    finally:
        cur.close()


def save_external_cost(
    conn: sqlite3.Connection,
    anuncio_id: str,
    start: str,
    value: str,
    *,
    usa_extras_globais: bool = True,
    label: str | None = None,
) -> None:
    clean_anuncio = str(anuncio_id or "").strip().upper()
    if not clean_anuncio:
        raise ValueError("Informe o código do anúncio (# MLB).")
    valid_from = day(start)
    cost_cents = cents(value) if str(value or "").strip() else None
    clean_label = normalize_whitespace(label) or None
    conn.execute(
        """
        INSERT INTO finance_external_cost(anuncio_id, valid_from, cents, usa_extras_globais, label)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(anuncio_id, valid_from) DO UPDATE SET
            cents = excluded.cents,
            usa_extras_globais = excluded.usa_extras_globais,
            label = COALESCE(excluded.label, finance_external_cost.label)
        """,
        (clean_anuncio, valid_from, cost_cents, int(bool(usa_extras_globais)), clean_label),
    )


def list_external_costs(conn: sqlite3.Connection, month: str) -> list[dict[str, Any]]:
    cur = _row_cursor(conn)
    try:
        if not _table_exists(cur, "finance_external_cost"):
            return []
        end_day = f"{month}-{calendar.monthrange(int(month[:4]), int(month[5:7]))[1]:02d}"
        casa_extra, full_extra = _cost_rule_for_day(cur, end_day, _table_exists(cur, "finance_cost_rules"))
        rows = cur.execute(
            """
            SELECT e.anuncio_id, e.valid_from, e.cents, e.usa_extras_globais, e.label
            FROM finance_external_cost e
            WHERE e.valid_from = (
                SELECT MAX(e2.valid_from)
                FROM finance_external_cost e2
                WHERE e2.anuncio_id = e.anuncio_id AND substr(e2.valid_from, 1, 7) <= ?
            )
            ORDER BY COALESCE(e.label, e.anuncio_id), e.anuncio_id
            """,
            (month,),
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            if d["cents"] is not None:
                extra_c = casa_extra if d["usa_extras_globais"] else 0
                extra_f = (casa_extra + full_extra) if d["usa_extras_globais"] else 0
                d["casa_cents"] = d["cents"] + extra_c
                d["full_cents"] = d["cents"] + extra_f
            else:
                d["casa_cents"] = None
                d["full_cents"] = None
            items.append(d)
        return items
    finally:
        cur.close()


def save_entry(conn: sqlite3.Connection, form: Any) -> None:
    kind = form.get("kind")
    ref = str(form.get("origin", "")).strip()
    desc = str(form.get("description", "")).strip()
    if kind not in KINDS or not ref or not desc:
        raise ValueError("Informe tipo, descrição e referência do lançamento.")
    start = day(form["day"])
    amount = cents(form["amount"])
    paid = day(form["paid_on"]) if form.get("paid_on") else None
    if kind == "credit" and paid:
        raise ValueError("Registre a data efetiva em um lançamento de recebimento.")
    if kind == "receipt" and not paid:
        raise ValueError("Informe a data efetiva do recebimento.")
    category = normalize_pj_category(form.get("category"), KINDS[kind])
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
        cur = _row_cursor(conn)
        try:
            prior = cur.execute("SELECT * FROM finance_recurring WHERE origin=?", (ref,)).fetchone()
            if prior and (
                prior["start"],
                prior["description"],
                prior["category"],
                prior["cents"],
                prior["end_month"],
            ) != (start, desc, category, amount, end):
                raise ValueError("Esta série já existe. Para corrigir uma parcela, use a referência mensal exibida.")
            cur.execute(
                """INSERT INTO finance_recurring(origin, start, description, category, cents, end_month, is_variable, active)
                   VALUES (?,?,?,?,?,?,0,1)
                   ON CONFLICT(origin) DO NOTHING""",
                (ref, start, desc, category, amount, end),
            )
        finally:
            cur.close()
        ref = f"mensal:{ref}:{start[:7]}"
    conn.execute(
        """INSERT INTO finance_entry(day,kind,description,category,cents,paid_on,origin)
           VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind,origin) DO UPDATE SET day=excluded.day,
           description=excluded.description, category=excluded.category, cents=excluded.cents,
           paid_on=excluded.paid_on""",
        (start, kind, desc, category, amount, paid, ref),
    )


def delete_entry(conn: sqlite3.Connection, entry_id: int) -> None:
    cur = _row_cursor(conn)
    try:
        row = cur.execute("SELECT id, day, paid_on, origin FROM finance_entry WHERE id = ?", (entry_id,)).fetchone()
        if row is None:
            raise ValueError("Lançamento não encontrado.")
        months_to_check = {str(row["day"])[:7]}
        if row["paid_on"]:
            months_to_check.add(str(row["paid_on"])[:7])
        for month in months_to_check:
            hist = cur.execute(
                "SELECT event FROM finance_history WHERE month=? ORDER BY id DESC LIMIT 1",
                (month,),
            ).fetchone()
            if hist and hist["event"] == "Fechado":
                raise ValueError(f"Reabra o mês {month} fechado antes de excluir um lançamento desta competência.")
        cur.execute("DELETE FROM finance_entry WHERE id = ?", (entry_id,))
    finally:
        cur.close()


def save_bill_template(conn: sqlite3.Connection, form: Any) -> None:
    desc = normalize_whitespace(form.get("description", ""))
    if not desc:
        raise ValueError("Informe a descrição da conta mensal.")
    is_var = 1 if str(form.get("is_variable") or "").lower() in {"1", "true", "on", "sim", "variavel"} else 0
    raw_start = str(form.get("start") or "").strip()
    start = day(raw_start) if raw_start else (day(f"{form.get('month')}-01") if form.get("month") else datetime.now(SAO_PAULO_TZ).date().isoformat())
    end = str(form.get("end_month") or "").strip() or None
    if end and first(end) < first(start[:7]):
        raise ValueError("O término deve ser posterior ao início.")
    category = normalize_pj_category(form.get("category"), "Despesa")
    raw_amount = str(form.get("amount") or "").strip()
    if is_var:
        amount_cents = cents(raw_amount) if raw_amount else 0
    else:
        if not raw_amount:
            raise ValueError("Informe o valor mensal da conta fixa.")
        amount_cents = cents(raw_amount)
    origin = normalize_whitespace(form.get("origin")) or _slug_origin(desc)
    cur = _row_cursor(conn)
    try:
        existing = cur.execute("SELECT origin FROM finance_recurring WHERE origin = ?", (origin,)).fetchone()
        if existing and not form.get("origin"):
            origin = f"{origin}-{secrets.token_hex(3)}"
        cur.execute(
            """
            INSERT INTO finance_recurring(origin, start, description, category, cents, end_month, is_variable, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(origin) DO UPDATE SET
                start = excluded.start,
                description = excluded.description,
                category = excluded.category,
                cents = excluded.cents,
                end_month = excluded.end_month,
                is_variable = excluded.is_variable,
                active = 1
            """,
            (origin, start, desc, category, amount_cents, end, is_var),
        )
    finally:
        cur.close()


def toggle_bill_template(conn: sqlite3.Connection, origin: str, active: bool) -> None:
    cur = _row_cursor(conn)
    try:
        row = cur.execute("SELECT origin FROM finance_recurring WHERE origin = ?", (origin,)).fetchone()
        if row is None:
            raise ValueError("Modelo de conta mensal não encontrado.")
        cur.execute("UPDATE finance_recurring SET active = ? WHERE origin = ?", (1 if active else 0, origin))
    finally:
        cur.close()


def save_checklist_item(conn: sqlite3.Connection, month: str, template_origin: str, amount: str, paid_on: str | None = None) -> None:
    start_dt = first(month)
    cur = _row_cursor(conn)
    try:
        tmpl = cur.execute("SELECT * FROM finance_recurring WHERE origin = ?", (template_origin,)).fetchone()
        if tmpl is None:
            raise ValueError("Conta do checklist não encontrada.")
        amount_cents = cents(amount)
        paid_iso = day(paid_on) if (paid_on and str(paid_on).strip()) else None
        due_day = min(int(tmpl["start"][-2:]), calendar.monthrange(start_dt.year, start_dt.month)[1])
        entry_day = start_dt.replace(day=due_day).isoformat()
        entry_origin = f"mensal:{template_origin}:{month}"
        cur.execute(
            """
            INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
            VALUES (?, 'expense', ?, ?, ?, ?, ?)
            ON CONFLICT(kind, origin) DO UPDATE SET
                description = excluded.description,
                category = excluded.category,
                cents = excluded.cents,
                paid_on = excluded.paid_on
            """,
            (entry_day, tmpl["description"], tmpl["category"], amount_cents, paid_iso, entry_origin),
        )
    finally:
        cur.close()


def end_series(conn: sqlite3.Connection, ref: str, month: str) -> None:
    first(month)
    cur = _row_cursor(conn)
    try:
        series = cur.execute("SELECT * FROM finance_recurring WHERE origin=?", (ref,)).fetchone()
        if not series or month < series["start"][:7]:
            raise ValueError("Escolha um último mês a partir do início da série.")
        # Preserve occurrences already consulted or paid. They may be part of a close.
        cur.execute("UPDATE finance_recurring SET end_month=? WHERE origin=?", (month, ref))
    finally:
        cur.close()


def materialize(conn: sqlite3.Connection, month: str) -> None:
    start = first(month)
    cur = _row_cursor(conn)
    try:
        has_var = "is_variable" in {r["name"] for r in cur.execute("PRAGMA table_info(finance_recurring)").fetchall()}
        sql = (
            "SELECT * FROM finance_recurring WHERE substr(start,1,7)<=? AND (end_month IS NULL OR end_month>=?)"
            + (" AND is_variable=0 AND active=1" if has_var else "")
        )
        for row in cur.execute(sql, (month, month)).fetchall():
            due = min(int(row["start"][-2:]), calendar.monthrange(start.year, start.month)[1])
            cur.execute(
                """INSERT INTO finance_entry(day,kind,description,category,cents,origin)
                   VALUES (?,'expense',?,?,?,?) ON CONFLICT(kind,origin) DO NOTHING""",
                (
                    start.replace(day=due).isoformat(),
                    row["description"],
                    normalize_pj_category(row["category"], "Despesa"),
                    row["cents"],
                    f"mensal:{row['origin']}:{month}",
                ),
            )
    finally:
        cur.close()


def checklist_for_month(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    materialize(conn, month)
    cur = _row_cursor(conn)
    try:
        cols = {r["name"] for r in cur.execute("PRAGMA table_info(finance_recurring)").fetchall()}
        has_var = "is_variable" in cols
        where_active = " AND active=1" if "active" in cols else ""
        templates = cur.execute(
            f"""
            SELECT * FROM finance_recurring
            WHERE substr(start,1,7)<=? AND (end_month IS NULL OR end_month>=?){where_active}
            ORDER BY {"is_variable DESC, " if has_var else ""}description COLLATE NOCASE
            """,
            (month, month),
        ).fetchall()

        items: list[dict[str, Any]] = []
        filled = paid = pending_variable = 0
        for row in templates:
            entry_origin = f"mensal:{row['origin']}:{month}"
            entry = cur.execute(
                "SELECT id, day, cents, paid_on FROM finance_entry WHERE kind='expense' AND origin=?",
                (entry_origin,),
            ).fetchone()
            is_var = bool(row["is_variable"]) if has_var else False
            if entry is None:
                status = "PENDENTE_VALOR" if is_var else "EM_ABERTO"
                amount_cents = None if is_var else int(row["cents"])
                paid_on = None
                entry_id = None
                if is_var:
                    pending_variable += 1
            else:
                filled += 1
                amount_cents = int(entry["cents"])
                paid_on = entry["paid_on"]
                entry_id = int(entry["id"])
                if paid_on:
                    paid += 1
                    status = "PAGA"
                else:
                    status = "EM_ABERTO"
            items.append(
                {
                    "origin": row["origin"],
                    "description": row["description"],
                    "category": normalize_pj_category(row["category"], "Despesa"),
                    "is_variable": is_var,
                    "default_cents": int(row["cents"]),
                    "cents": amount_cents,
                    "paid_on": paid_on,
                    "entry_id": entry_id,
                    "entry_origin": entry_origin,
                    "status": status,
                }
            )
        return {
            "items": items,
            "total": len(items),
            "filled": filled,
            "paid": paid,
            "pending_variable": pending_variable,
        }
    finally:
        cur.close()


def save_account(conn: sqlite3.Connection, name: str, kind: str = "CONTA") -> None:
    clean_name = normalize_whitespace(name)
    if not clean_name:
        raise ValueError("Informe o nome da conta ou cofrinho.")
    clean_kind = str(kind or "CONTA").strip().upper()
    if clean_kind not in _ACCOUNT_KINDS:
        raise ValueError("Tipo de conta inválido.")
    now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
    cur = _row_cursor(conn)
    try:
        max_order = cur.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM finance_accounts").fetchone()["m"]
        cur.execute(
            """
            INSERT INTO finance_accounts(name, kind, active, sort_order, created_at)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET kind = excluded.kind, active = 1
            """,
            (clean_name, clean_kind, int(max_order) + 10, now),
        )
    finally:
        cur.close()


def toggle_account(conn: sqlite3.Connection, account_id: int, active: bool) -> None:
    cur = _row_cursor(conn)
    try:
        row = cur.execute("SELECT id FROM finance_accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise ValueError("Conta não encontrada.")
        cur.execute("UPDATE finance_accounts SET active = ? WHERE id = ?", (1 if active else 0, account_id))
    finally:
        cur.close()


def save_month_balances(
    conn: sqlite3.Connection,
    month: str,
    balances_by_account: dict[int, str],
    *,
    extra_stock: str = "",
    notes: str = "",
) -> None:
    first(month)
    now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
    cur = _row_cursor(conn)
    try:
        for account_id, raw_val in balances_by_account.items():
            cleaned = str(raw_val or "").strip()
            if not cleaned:
                cur.execute(
                    "DELETE FROM finance_account_balances WHERE month = ? AND account_id = ?",
                    (month, account_id),
                )
                continue
            val_cents = signed_cents(cleaned)
            cur.execute(
                """
                INSERT INTO finance_account_balances(month, account_id, cents, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(month, account_id) DO UPDATE SET
                    cents = excluded.cents,
                    updated_at = excluded.updated_at
                """,
                (month, account_id, val_cents, now),
            )
        extra_cents = cents(extra_stock) if str(extra_stock or "").strip() else 0
        clean_notes = normalize_whitespace(notes) or None
        cur.execute(
            """
            INSERT INTO finance_month_patrimony(month, extra_stock_cents, notes, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(month) DO UPDATE SET
                extra_stock_cents = excluded.extra_stock_cents,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (month, extra_cents, clean_notes, now),
        )
    finally:
        cur.close()


def compute_stock_valuation(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    """Value active tracked pants stock (Casa + Full + In Transit) using month-end cost rules."""
    from ml_inventory.application.services import InventoryService

    dt = first(month)
    end_day = f"{month}-{calendar.monthrange(dt.year, dt.month)[1]:02d}"
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        has_rules = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='finance_cost_rules'").fetchone()
        )
        casa_extra, full_extra = _cost_rule_for_day(conn.cursor(), end_day, has_rules)
        has_groups = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grupos_produtos'").fetchone()
        )

        inv = InventoryService(":memory:")
        groups_by_id, members_by_group, _ = inv._load_groups_map(conn)
        if has_groups:
            rows = conn.execute(
                """
                SELECT p.*, g.nome AS grupo_nome
                FROM produtos p
                LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                WHERE p.eh_kit = 0 AND p.fora_de_escopo = 0 AND p.controla_estoque = 1 AND p.ativo = 1
                ORDER BY p.nome COLLATE NOCASE, p.id
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT p.*, NULL AS grupo_nome
                FROM produtos p
                WHERE p.eh_kit = 0 AND p.fora_de_escopo = 0 AND p.controla_estoque = 1 AND p.ativo = 1
                ORDER BY p.nome COLLATE NOCASE, p.id
                """
            ).fetchall()
        all_products = [inv._row_to_product(r) for r in rows]
        by_id = {p.id: p for p in all_products}
        full_snaps = inv._get_official_positions_for_stock(conn)
        full_by_prod: dict[int, list] = defaultdict(list)
        for snap in full_snaps:
            if snap.produto_id is not None:
                full_by_prod[snap.produto_id].append(snap)

        units: list[tuple[Any, list, list]] = []
        for gid, grow in groups_by_id.items():
            if not bool(grow["ativo"]):
                continue
            members = [
                p
                for p in members_by_group.get(gid, [])
                if p.controla_estoque and not p.fora_de_escopo and not p.eh_kit
            ]
            if not members:
                continue
            principal = by_id.get(int(grow["produto_principal_id"])) or members[0]
            canon_prod = inv._make_group_product_view(principal, grow)
            combined_full = [snap for m in members for snap in full_by_prod.get(m.id, [])]
            units.append((canon_prod, members, combined_full))

        for prod in all_products:
            if prod.grupo_id is not None:
                continue
            units.append((prod, [], full_by_prod.get(prod.id, [])))

        casa_units = 0
        full_units = 0
        casa_cents = 0
        full_cents = 0
        unpriced_units = 0

        for prod, members, prod_full in units:
            bal = inv._compute_stock_balance(conn, prod)
            c_qty = max(0, int(bal.fisico))
            f_aptas = sum(max(0, int(s.aptas_venda)) for s in prod_full)
            f_qty = f_aptas + max(0, int(bal.em_transito_full))
            casa_units += c_qty
            full_units += f_qty

            if has_groups and members and prod.grupo_id is not None:
                cost_row = conn.execute(
                    """
                    SELECT c.cents
                    FROM finance_cost c
                    JOIN produtos m ON m.id = c.product_id
                    WHERE m.grupo_id = ? AND substr(c.valid_from, 1, 7) <= ?
                    ORDER BY c.valid_from DESC, CASE WHEN c.product_id = ? THEN 0 ELSE 1 END, c.product_id
                    LIMIT 1
                    """,
                    (prod.grupo_id, month, prod.id),
                ).fetchone()
            else:
                cost_row = conn.execute(
                    """
                    SELECT cents FROM finance_cost
                    WHERE product_id = ? AND substr(valid_from, 1, 7) <= ?
                    ORDER BY valid_from DESC LIMIT 1
                    """,
                    (prod.id, month),
                ).fetchone()

            if cost_row is None or cost_row["cents"] is None:
                unpriced_units += c_qty + f_qty
            else:
                base = int(cost_row["cents"])
                casa_cents += c_qty * (base + casa_extra)
                full_cents += f_qty * (base + casa_extra + full_extra)

        return {
            "casa_units": casa_units,
            "full_units": full_units,
            "casa_cents": casa_cents,
            "full_cents": full_cents,
            "total_calcas_cents": casa_cents + full_cents,
            "unpriced_units": unpriced_units,
            "casa_extra_cents": casa_extra,
            "full_extra_cents": full_extra,
        }
    finally:
        conn.row_factory = prev_factory


def _saved_patrimony_inputs(cur: sqlite3.Cursor, month: str) -> dict[str, Any]:
    if not _table_exists(cur, "finance_accounts"):
        return {"accounts": [], "extra_stock_cents": 0, "notes": ""}
    rows = cur.execute(
        """
        SELECT a.id AS account_id, a.name, b.cents
        FROM finance_account_balances b
        JOIN finance_accounts a ON a.id = b.account_id
        WHERE b.month = ?
        ORDER BY a.sort_order, a.id
        """,
        (month,),
    ).fetchall()
    extra_row = cur.execute(
        "SELECT extra_stock_cents, notes FROM finance_month_patrimony WHERE month = ?",
        (month,),
    ).fetchone()
    return {
        "accounts": [
            {"account_id": int(r["account_id"]), "name": r["name"], "cents": int(r["cents"])}
            for r in rows
        ],
        "extra_stock_cents": int(extra_row["extra_stock_cents"]) if extra_row else 0,
        "notes": str(extra_row["notes"] or "") if extra_row else "",
    }


def patrimony_summary(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    previous_month = (first(month) - timedelta(days=1)).strftime("%Y-%m")
    cur = _row_cursor(conn)
    try:
        has_accounts = _table_exists(cur, "finance_accounts")
        accounts_list: list[dict[str, Any]] = []
        accounts_total = 0
        prev_accounts_total = 0
        has_saved_prev = False
        extra_stock = 0
        prev_extra_stock = 0
        notes = ""

        if has_accounts:
            acc_rows = cur.execute(
                "SELECT id, name, kind, active, sort_order FROM finance_accounts ORDER BY active DESC, sort_order, id"
            ).fetchall()
            cur_bal = {
                int(r["account_id"]): int(r["cents"])
                for r in cur.execute(
                    "SELECT account_id, cents FROM finance_account_balances WHERE month = ?",
                    (month,),
                ).fetchall()
            }
            prev_bal = {
                int(r["account_id"]): int(r["cents"])
                for r in cur.execute(
                    "SELECT account_id, cents FROM finance_account_balances WHERE month = ?",
                    (previous_month,),
                ).fetchall()
            }
            has_saved_prev = bool(prev_bal)
            for a in acc_rows:
                aid = int(a["id"])
                c_val = cur_bal.get(aid)
                p_val = prev_bal.get(aid)
                if c_val is not None:
                    accounts_total += c_val
                if p_val is not None:
                    prev_accounts_total += p_val
                accounts_list.append(
                    {
                        "id": aid,
                        "name": a["name"],
                        "kind": a["kind"],
                        "kind_label": _ACCOUNT_KINDS.get(a["kind"], a["kind"]),
                        "active": bool(a["active"]),
                        "cents": c_val,
                        "prev_cents": p_val,
                    }
                )
            pat_cur = cur.execute(
                "SELECT extra_stock_cents, notes FROM finance_month_patrimony WHERE month = ?",
                (month,),
            ).fetchone()
            if pat_cur is not None:
                extra_stock = int(pat_cur["extra_stock_cents"])
                notes = str(pat_cur["notes"] or "")
            pat_prev = cur.execute(
                "SELECT extra_stock_cents FROM finance_month_patrimony WHERE month = ?",
                (previous_month,),
            ).fetchone()
            if pat_prev is not None:
                prev_extra_stock = int(pat_prev["extra_stock_cents"])
                has_saved_prev = True

        stock_val = compute_stock_valuation(conn, month)
        total_stock = stock_val["total_calcas_cents"] + extra_stock
        total_patrimony = accounts_total + total_stock

        prev_patrimony: int | None = None
        delta_patrimony: int | None = None
        if has_saved_prev:
            prev_stock = compute_stock_valuation(conn, previous_month)["total_calcas_cents"] + prev_extra_stock
            prev_patrimony = prev_accounts_total + prev_stock
            delta_patrimony = total_patrimony - prev_patrimony

        return {
            "accounts": accounts_list,
            "account_kinds": _ACCOUNT_KINDS,
            "accounts_total_cents": accounts_total,
            "stock_valuation": stock_val,
            "extra_stock_cents": extra_stock,
            "total_stock_cents": total_stock,
            "notes": notes,
            "total_patrimony_cents": total_patrimony,
            "previous_patrimony_cents": prev_patrimony,
            "patrimony_delta_cents": delta_patrimony,
            "previous_month": previous_month,
        }
    finally:
        cur.close()


def post_ads_history(conn: sqlite3.Connection, month: str, count: int = 6) -> list[dict[str, Any]]:
    anchor = first(month)
    months: list[str] = []
    cur_dt = anchor
    for _ in range(count):
        months.append(cur_dt.strftime("%Y-%m"))
        cur_dt = (cur_dt.replace(day=1) - timedelta(days=1)).replace(day=1)

    rows: list[dict[str, Any]] = []
    for m in reversed(months):
        b = balance(conn, m)
        if b["revenue"] or b["ads_expenses"] or b["expenses"] or m == month:
            rows.append(
                {
                    "month": m,
                    "net_revenue": b["net_revenue"],
                    "ads_expenses": b["ads_expenses"],
                    "ads_pct_revenue": b["ads_pct_revenue"],
                    "post_ads_result": b["post_ads_result"],
                    "result": b["result"],
                }
            )
    return rows


def snapshot(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    materialize(conn, month)
    result = balance(conn, month)
    cur = _row_cursor(conn)
    try:
        entries = [
            dict(r)
            for r in cur.execute(
                """SELECT * FROM finance_entry
                   WHERE substr(day,1,7)=? OR substr(paid_on,1,7)=? ORDER BY id""",
                (month, month),
            )
        ]
        patrimony_saved = _saved_patrimony_inputs(cur, month)
        return {"balance": result, "entries": entries, "patrimony_saved": patrimony_saved}
    finally:
        cur.close()


def history(conn: sqlite3.Connection, month: str) -> list[sqlite3.Row]:
    cur = _row_cursor(conn)
    try:
        return cur.execute("SELECT * FROM finance_history WHERE month=? ORDER BY id DESC", (month,)).fetchall()
    finally:
        cur.close()


def record(conn: sqlite3.Connection, month: str, action: str, reason: str) -> None:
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
    conn.execute(
        "INSERT INTO finance_history(month,event,recorded,reason,snapshot) VALUES (?,?,?,?,?)",
        (
            month,
            event,
            datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds"),
            reason.strip(),
            json.dumps(current, ensure_ascii=False, sort_keys=True),
        ),
    )


def page(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    previous_month = (first(month) - timedelta(days=1)).strftime("%Y-%m")
    current = snapshot(conn, month)
    materialize(conn, previous_month)
    rows = history(conn, month)
    versions = [dict(r) | {"data": json.loads(r["snapshot"])} for r in rows]
    closed = bool(rows and rows[0]["event"] == "Fechado")
    cur = _row_cursor(conn)
    try:
        has_groups = _table_exists(cur, "grupos_produtos")
        end_day = f"{month}-{calendar.monthrange(int(month[:4]), int(month[5:7]))[1]:02d}"
        rule = current_cost_rule(conn, end_day)
        casa_extra = int(rule["casa_extra_cents"])
        full_extra = int(rule["full_extra_cents"])

        if has_groups:
            ungrouped = cur.execute(
                """SELECT p.id,p.nome,p.codigo_interno,p.cor,p.tamanho,c.valid_from,c.cents FROM produtos p
                LEFT JOIN finance_cost c ON c.product_id=p.id AND c.valid_from=(SELECT MAX(valid_from)
                FROM finance_cost WHERE product_id=p.id AND substr(valid_from,1,7)<=?)
                WHERE p.grupo_id IS NULL AND p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0
                ORDER BY p.nome,p.codigo_interno""",
                (month,),
            ).fetchall()
            pieces = [dict(r) for r in ungrouped]
            for gr in cur.execute(
                """SELECT g.id AS grupo_id, g.nome AS grupo_nome, p.id, p.codigo_interno, p.cor, p.tamanho
                   FROM grupos_produtos g
                   JOIN produtos p ON p.id = g.produto_principal_id
                   WHERE p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0"""
            ).fetchall():
                latest = cur.execute(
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
            pieces = [
                dict(r)
                for r in cur.execute(
                    """SELECT p.id,p.nome,p.codigo_interno,p.cor,p.tamanho,c.valid_from,c.cents FROM produtos p
                       LEFT JOIN finance_cost c ON c.product_id=p.id AND c.valid_from=(SELECT MAX(valid_from)
                       FROM finance_cost WHERE product_id=p.id AND substr(valid_from,1,7)<=?)
                       WHERE p.eh_kit=0 AND p.controla_estoque=1 AND p.fora_de_escopo=0 ORDER BY p.nome,p.codigo_interno""",
                    (month,),
                ).fetchall()
            ]

        for p in pieces:
            if p["cents"] is not None:
                p["casa_cents"] = int(p["cents"]) + casa_extra
                p["full_cents"] = int(p["cents"]) + casa_extra + full_extra
            else:
                p["casa_cents"] = None
                p["full_cents"] = None

        series = [dict(r) for r in cur.execute("SELECT * FROM finance_recurring ORDER BY description").fetchall()]
        checklist = checklist_for_month(conn, month)
        patrimony = patrimony_summary(conn, month)
        cost_rules = list_cost_rules(conn)
        external_costs = list_external_costs(conn, month)
        ads_history = post_ads_history(conn, month)

        return dict(
            month=month,
            b=current["balance"],
            entries=current["entries"],
            versions=versions,
            previous=balance(conn, previous_month),
            previous_month=previous_month,
            pieces=pieces,
            series=series,
            closed=closed,
            stale=closed and versions[0]["data"] != current,
            kinds=KINDS,
            cost_rule=rule,
            cost_rules=cost_rules,
            external_costs=external_costs,
            checklist=checklist,
            patrimony=patrimony,
            ads_history=ads_history,
            category_suggestions=PJ_CATEGORY_SUGGESTIONS,
        )
    finally:
        cur.close()


def _upsert_ml_entry(
    cur: sqlite3.Cursor,
    *,
    month: str,
    kind: str,
    description: str,
    cents_val: int,
    origin: str,
) -> None:
    cur.execute(
        """
        INSERT INTO finance_entry(day, kind, description, category, cents, origin)
        VALUES (?, ?, ?, 'Vendas BR', ?, ?)
        ON CONFLICT(kind, origin) DO UPDATE SET
            cents = excluded.cents,
            day = excluded.day,
            description = excluded.description
        """,
        (f"{month}-01", kind, description, cents_val, origin),
    )


def import_fees(conn: sqlite3.Connection, report: Any, month: str) -> int:
    """Import ML fees, shipping bonuses/credits, refunds, and package rows across the whole store."""
    cur = _row_cursor(conn)
    try:
        counts = Counter(row.numero_venda for row in report.items)
        covered_pkg_keys: dict[str, set[str]] = defaultdict(set)
        applied = 0

        for row in report.items:
            if row.mes_tarifas != month or row.requer_revisao_troca:
                continue

            item = None
            ext_key = getattr(row, "chave_item_externa", None)
            if ext_key:
                item = cur.execute(
                    """
                    SELECT ip.id, ip.anuncio_id_bruto, ip.quantidade_pedida, p.pacote_id
                    FROM itens_pedido ip
                    JOIN pedidos p ON p.id = ip.pedido_id
                    WHERE ip.chave_item_externa = ?
                    """,
                    (ext_key,),
                ).fetchone()

            if item is None and counts[row.numero_venda] == 1 and row.anuncio_id_bruto:
                items = cur.execute(
                    """
                    SELECT ip.id, ip.anuncio_id_bruto, ip.quantidade_pedida, p.pacote_id
                    FROM itens_pedido ip
                    JOIN pedidos p ON p.id = ip.pedido_id
                    WHERE p.numero_venda = ?
                    """,
                    (row.numero_venda,),
                ).fetchall()
                if len(items) == 1:
                    cand = items[0]
                    if (
                        cand["anuncio_id_bruto"] == row.anuncio_id_bruto
                        and cand["quantidade_pedida"] == row.quantidade_pedida
                    ):
                        item = cand

            if item is None:
                continue

            pkg_id = item["pacote_id"] or getattr(row, "pacote_id", None)
            charges = (
                ("venda", "fee", "Tarifa de venda e impostos", getattr(row, "tarifa_venda_centavos", None)),
                ("envio", "fee", "Tarifas de envio", getattr(row, "tarifa_envio_centavos", None)),
                (
                    "bonus_envio",
                    "credit",
                    "Bonificação / estorno de envio ML",
                    getattr(row, "bonificacao_envio_centavos", None),
                ),
                (
                    "receita_envio",
                    "credit",
                    "Receita por envio ML",
                    getattr(row, "receita_envio_centavos", None),
                ),
                (
                    "reembolso",
                    "refund",
                    "Cancelamento / reembolso ML",
                    getattr(row, "reembolso_centavos", None),
                ),
            )
            for key, kind, label, amount in charges:
                if amount is None:
                    continue
                origin = f"ML:{item['id']}:{key}"
                _upsert_ml_entry(
                    cur,
                    month=month,
                    kind=kind,
                    description=f"{label} · venda {row.numero_venda}",
                    cents_val=int(amount),
                    origin=origin,
                )
                if pkg_id:
                    covered_pkg_keys[str(pkg_id)].add(key)
                applied += 1

        for pkg in getattr(report, "pacotes_financeiro", ()) or ():
            pkg_month = pkg.mes_tarifas or (pkg.data_venda[:7] if pkg.data_venda else None)
            if pkg_month != month:
                continue
            pkg_charges = (
                ("venda", "fee", "Tarifa de venda e impostos", pkg.tarifa_venda_centavos),
                ("envio", "fee", "Tarifas de envio", pkg.tarifa_envio_centavos),
                ("bonus_envio", "credit", "Bonificação / estorno de envio ML", pkg.bonificacao_envio_centavos),
                ("receita_envio", "credit", "Receita por envio ML", pkg.receita_envio_centavos),
                ("reembolso", "refund", "Cancelamento / reembolso ML", pkg.reembolso_centavos),
            )
            for key, kind, label, amount in pkg_charges:
                if amount is None or key in covered_pkg_keys.get(pkg.pacote_id, set()):
                    continue
                origin = f"ML:pkg:{pkg.pacote_id}:{key}"
                _upsert_ml_entry(
                    cur,
                    month=month,
                    kind=kind,
                    description=f"{label} · pacote {pkg.pacote_id}",
                    cents_val=int(amount),
                    origin=origin,
                )
                applied += 1

        return applied
    finally:
        cur.close()
