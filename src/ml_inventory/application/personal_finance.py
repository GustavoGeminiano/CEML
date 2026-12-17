"""Personal finances (PF) stored in `pf_entries`, completely isolated from store PJ ledgers."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import sqlite3
from typing import Any

from ml_inventory.application.finance import cents, day, first
from ml_inventory.domain.normalization import SAO_PAULO_TZ, normalize_whitespace

PF_PRESET_CATEGORIES: tuple[str, ...] = (
    "Pet Shop",
    "Shopee",
    "Mercado",
    "Saúde",
    "Contas de Casa",
    "Cartão / Fatura",
    "Lazer",
    "Transporte",
    "Outros",
)

PF_KINDS: dict[str, str] = {
    "expense": "Gasto",
    "income": "Entrada / Receita",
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


def month_summary(conn: sqlite3.Connection, month: str, *, category_filter: str = "") -> dict[str, Any]:
    """Return monthly personal expenses/incomes, category breakdown, and previous-month totals."""
    prev_month = (first(month) - timedelta(days=1)).strftime("%Y-%m")
    clean_filter = normalize_whitespace(category_filter)
    cur = _row_cursor(conn)
    try:
        if not _table_exists(cur, "pf_entries"):
            return {
                "month": month,
                "previous_month": prev_month,
                "category_filter": clean_filter,
                "total_expenses": 0,
                "total_incomes": 0,
                "net_total": 0,
                "prev_expenses": 0,
                "categories": [],
                "top_categories": [],
                "entries": [],
                "all_entries_count": 0,
                "category_suggestions": list(PF_PRESET_CATEGORIES),
                "kinds": PF_KINDS,
            }

        all_rows = [
            dict(r)
            for r in cur.execute(
                """
                SELECT id, day, kind, description, category, cents, notes, created_at, updated_at
                FROM pf_entries
                WHERE substr(day, 1, 7) = ?
                ORDER BY day DESC, id DESC
                """,
                (month,),
            ).fetchall()
        ]
        prev_row = cur.execute(
            """
            SELECT COALESCE(SUM(cents), 0) AS total
            FROM pf_entries
            WHERE substr(day, 1, 7) = ? AND kind = 'expense'
            """,
            (prev_month,),
        ).fetchone()
        prev_expenses = int(prev_row["total"]) if prev_row else 0

        total_expenses = 0
        total_incomes = 0
        cat_totals: dict[str, int] = defaultdict(int)
        cat_counts: dict[str, int] = defaultdict(int)
        filtered_entries: list[dict[str, Any]] = []

        for r in all_rows:
            amount = int(r["cents"])
            if r["kind"] == "income":
                total_incomes += amount
            else:
                total_expenses += amount
                cat_name = normalize_whitespace(r["category"]) or "Outros"
                cat_totals[cat_name] += amount
                cat_counts[cat_name] += 1
            if not clean_filter or normalize_whitespace(r["category"]).casefold() == clean_filter.casefold():
                filtered_entries.append(r)

        categories = sorted(
            (
                {"category": name, "cents": val, "count": cat_counts[name]}
                for name, val in cat_totals.items()
            ),
            key=lambda item: (-item["cents"], item["category"].casefold()),
        )

        used_cats = {
            normalize_whitespace(r["category"])
            for r in cur.execute("SELECT DISTINCT category FROM pf_entries").fetchall()
            if normalize_whitespace(r["category"])
        }
        suggestions = list(PF_PRESET_CATEGORIES) + sorted(
            c for c in used_cats if c.casefold() not in {p.casefold() for p in PF_PRESET_CATEGORIES}
        )

        return {
            "month": month,
            "previous_month": prev_month,
            "category_filter": clean_filter,
            "total_expenses": total_expenses,
            "total_incomes": total_incomes,
            "net_total": total_incomes - total_expenses,
            "prev_expenses": prev_expenses,
            "categories": categories,
            "top_categories": categories[:3],
            "entries": filtered_entries,
            "all_entries_count": len(all_rows),
            "category_suggestions": suggestions,
            "kinds": PF_KINDS,
        }
    finally:
        cur.close()


def create_entry(conn: sqlite3.Connection, form: Any) -> int:
    kind = str(form.get("kind") or "expense").strip().lower()
    if kind not in PF_KINDS:
        raise ValueError("Tipo de lançamento pessoal inválido.")
    entry_day = day(form.get("day"))
    desc = normalize_whitespace(form.get("description", ""))
    cat = normalize_whitespace(form.get("category", ""))
    if not desc or not cat:
        raise ValueError("Informe a descrição e a categoria do gasto pessoal.")
    amount_cents = cents(form.get("amount", ""))
    notes = normalize_whitespace(form.get("notes", "")) or None
    now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
    cur = conn.execute(
        """
        INSERT INTO pf_entries(day, kind, description, category, cents, notes, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (entry_day, kind, desc, cat, amount_cents, notes, now, now),
    )
    return int(cur.lastrowid)


def update_entry(conn: sqlite3.Connection, entry_id: int, form: Any) -> None:
    cur = _row_cursor(conn)
    try:
        existing = cur.execute("SELECT id FROM pf_entries WHERE id = ?", (entry_id,)).fetchone()
        if existing is None:
            raise ValueError("Lançamento pessoal não encontrado.")
        kind = str(form.get("kind") or "expense").strip().lower()
        if kind not in PF_KINDS:
            raise ValueError("Tipo de lançamento pessoal inválido.")
        entry_day = day(form.get("day"))
        desc = normalize_whitespace(form.get("description", ""))
        cat = normalize_whitespace(form.get("category", ""))
        if not desc or not cat:
            raise ValueError("Informe a descrição e a categoria do gasto pessoal.")
        amount_cents = cents(form.get("amount", ""))
        notes = normalize_whitespace(form.get("notes", "")) or None
        now = datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds")
        cur.execute(
            """
            UPDATE pf_entries
            SET day = ?, kind = ?, description = ?, category = ?, cents = ?, notes = ?, updated_at = ?
            WHERE id = ?
            """,
            (entry_day, kind, desc, cat, amount_cents, notes, now, entry_id),
        )
    finally:
        cur.close()


def delete_entry(conn: sqlite3.Connection, entry_id: int) -> None:
    cur = conn.execute("DELETE FROM pf_entries WHERE id = ?", (entry_id,))
    if cur.rowcount == 0:
        raise ValueError("Lançamento pessoal não encontrado.")
