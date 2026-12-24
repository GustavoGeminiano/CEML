"""Transactional `PRAGMA user_version` schema migrations with pre-upgrade backup."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from ml_inventory.adapters.sqlite.connection import (
    backup_database,
    connect_sqlite,
    transaction,
)
from ml_inventory.adapters.sqlite.schema import (
    SCHEMA_V1_STATEMENTS,
    SCHEMA_V2_STATEMENTS,
    SCHEMA_V3_STATEMENTS,
    SCHEMA_V4_STATEMENTS,
    SCHEMA_V5_STATEMENTS,
    SCHEMA_V9_STATEMENTS,
    SCHEMA_V10_STATEMENTS,
    SCHEMA_V11_STATEMENTS,
)
from ml_inventory.domain.errors import MigrationError
from ml_inventory.domain.models import KitComponentSpec
from ml_inventory.domain.normalization import SAO_PAULO_TZ
from ml_inventory.domain.rules import expand_kit_components


@dataclass(frozen=True)
class MigrationStep:
    """Single versioned SQLite migration."""

    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class MigrationResult:
    """Result summary returned by `migrate_database`."""

    previous_version: int
    current_version: int
    applied_versions: tuple[int, ...]
    backup_path: Path | None


def _apply_v1(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V1_STATEMENTS:
        conn.execute(stmt)


def _apply_v2(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V2_STATEMENTS:
        conn.execute(stmt)


def _apply_v3(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V3_STATEMENTS:
        conn.execute(stmt)


def _apply_v4(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V4_STATEMENTS:
        conn.execute(stmt)

    item_rows = conn.execute(
        """
        SELECT ip.id, ip.produto_id, ip.quantidade_pedida, ip.fator_quantidade,
               ip.estado_estoque, ip.tipo_retorno,
               p.eh_kit, p.controla_estoque, p.fora_de_escopo
        FROM itens_pedido ip
        JOIN produtos p ON p.id = ip.produto_id
        WHERE ip.fora_de_escopo = 0 AND ip.produto_id IS NOT NULL
        ORDER BY ip.id;
        """
    ).fetchall()

    for item in item_rows:
        eh_kit = bool(item["eh_kit"])
        comp_specs: list[KitComponentSpec] = []
        if eh_kit:
            comp_rows = conn.execute(
                "SELECT * FROM kits_componentes WHERE kit_produto_id = ? ORDER BY id;",
                (item["produto_id"],),
            ).fetchall()
            comp_specs = [
                KitComponentSpec(
                    componente_produto_id=(
                        int(cr["componente_produto_id"])
                        if cr["componente_produto_id"] is not None
                        else None
                    ),
                    quantidade=int(cr["quantidade"]),
                    controla_estoque=bool(cr["controla_estoque"]),
                    nome_acessorio=cr["nome_acessorio"],
                )
                for cr in comp_rows
            ]
            if not any(c.controla_estoque and c.componente_produto_id is not None for c in comp_specs):
                continue

        pairs = expand_kit_components(
            product_id=int(item["produto_id"]),
            eh_kit=eh_kit,
            controla_estoque=bool(item["controla_estoque"]),
            fora_de_escopo=bool(item["fora_de_escopo"]),
            components=comp_specs,
            units=int(item["quantidade_pedida"]),
            link_factor=int(item["fator_quantidade"]),
        )
        for comp_pid, total_qty in pairs:
            ok_qty = 0
            av_qty = 0
            if item["estado_estoque"] == "DEVOLVIDO_FINAL":
                mov_rows = conn.execute(
                    """
                    SELECT m.tipo, COALESCE(SUM(m.delta_fisico), 0) AS qty
                    FROM movimentacoes m
                    LEFT JOIN movimentacoes rev ON rev.estorna_movimentacao_id = m.id
                    WHERE m.referencia_tipo = 'item_pedido'
                      AND m.referencia_id = ?
                      AND m.produto_id = ?
                      AND m.tipo IN ('DEVOLUCAO_CASA_OK', 'DEVOLUCAO_AVARIADA')
                      AND rev.id IS NULL
                    GROUP BY m.tipo;
                    """,
                    (item["id"], comp_pid),
                ).fetchall()
                mov_map = {str(mr["tipo"]): max(0, int(mr["qty"])) for mr in mov_rows}
                if mov_map:
                    ok_qty = min(total_qty, mov_map.get("DEVOLUCAO_CASA_OK", 0))
                    av_qty = min(total_qty - ok_qty, mov_map.get("DEVOLUCAO_AVARIADA", 0))
                elif item["tipo_retorno"] == "AVARIADA":
                    av_qty = total_qty
                else:
                    ok_qty = total_qty

            conn.execute(
                """
                INSERT INTO itens_pedido_componentes (
                    item_pedido_id, produto_id, quantidade_total,
                    quantidade_recebida_ok, quantidade_recebida_avariada
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (item["id"], comp_pid, total_qty, ok_qty, av_qty),
            )


def _apply_v5(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA_V5_STATEMENTS:
        conn.execute(stmt)
    now = datetime.now(SAO_PAULO_TZ).isoformat()
    conn.execute(
        """
        INSERT INTO config_reposicao (id, created_at, updated_at) VALUES (1, ?, ?);
        """,
        (now, now),
    )


def _apply_v6(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE itens_pedido ADD COLUMN receita_produtos_centavos INTEGER "
                 "CHECK (receita_produtos_centavos >= 0);")
    conn.execute("ALTER TABLE itens_pedido ADD COLUMN receita_fonte TEXT;")


def _apply_v8(conn: sqlite3.Connection) -> None:
    statements = (
        """CREATE TABLE finance_cost (
            product_id INTEGER NOT NULL REFERENCES produtos(id), valid_from TEXT NOT NULL,
            cents INTEGER CHECK(cents >= 0), PRIMARY KEY(product_id, valid_from))""",
        """CREATE TABLE finance_entry (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL,
            description TEXT NOT NULL, category TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents >= 0),
            paid_on TEXT, origin TEXT NOT NULL, UNIQUE(kind, origin))""",
        "CREATE INDEX finance_entry_day ON finance_entry(day)",
        "CREATE INDEX finance_entry_paid ON finance_entry(paid_on)",
        """CREATE TABLE finance_recurring (
            origin TEXT PRIMARY KEY, start TEXT NOT NULL, description TEXT NOT NULL,
            category TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents >= 0), end_month TEXT)""",
        """CREATE TABLE finance_history (
            id INTEGER PRIMARY KEY, month TEXT NOT NULL, event TEXT NOT NULL,
            recorded TEXT NOT NULL, reason TEXT NOT NULL, snapshot TEXT NOT NULL)""",
    )
    for statement in statements:
        conn.execute(statement)


def _apply_v9(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_V9_STATEMENTS:
        conn.execute(statement)


def _apply_v10(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_V10_STATEMENTS:
        conn.execute(statement)


def _apply_v11(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_V11_STATEMENTS:
        conn.execute(statement)


def _apply_v13(conn: sqlite3.Connection) -> None:
    # Raw listing metrics have a different grain from package-level settlements.
    conn.execute("""CREATE TABLE finance_sales_metrics (
        item_key TEXT PRIMARY KEY, sale_id TEXT NOT NULL, sale_day TEXT NOT NULL,
        units INTEGER NOT NULL CHECK(units > 0), unit_price INTEGER CHECK(unit_price >= 0),
        report_date TEXT NOT NULL, import_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL
    )""")
    conn.execute("CREATE INDEX finance_metrics_day ON finance_sales_metrics(sale_day)")
    conn.execute("CREATE INDEX finance_vendas_day ON finance_vendas_br(data_venda)")


def _apply_v14(conn: sqlite3.Connection) -> None:
    # Vendas BR continua sendo a fonte preferida quando existir; a API só preenche
    # as vendas que a planilha não cobriu.
    conn.execute(
        "ALTER TABLE finance_vendas_br ADD COLUMN origem TEXT NOT NULL DEFAULT 'VENDAS_BR' "
        "CHECK (origem IN ('VENDAS_BR', 'API_ML'))"
    )
    conn.execute("""CREATE TABLE ml_cobrancas (
        detail_id TEXT PRIMARY KEY,
        periodo TEXT,
        data TEXT NOT NULL,
        tipo TEXT NOT NULL CHECK (tipo IN ('CHARGE', 'BONUS')),
        subtipo TEXT,
        descricao TEXT NOT NULL,
        categoria TEXT NOT NULL,
        valor_centavos INTEGER NOT NULL,
        na_operacao INTEGER NOT NULL DEFAULT 0 CHECK (na_operacao IN (0, 1)),
        order_id TEXT,
        pack_id TEXT,
        shipping_id TEXT,
        item_id TEXT,
        documento TEXT,
        atualizado_em TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX ml_cobrancas_order ON ml_cobrancas(order_id)")
    conn.execute("CREATE INDEX ml_cobrancas_data ON ml_cobrancas(data)")
    conn.execute("CREATE TABLE ml_sync_meta (chave TEXT PRIMARY KEY, valor TEXT)")


DEFAULT_MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(
        version=1,
        description="Initial Phase 1 schema with all core inventory tables",
        apply=_apply_v1,
    ),
    MigrationStep(
        version=2,
        description="Phase 2 pending queue reference keys and Full snapshot index",
        apply=_apply_v2,
    ),
    MigrationStep(
        version=3,
        description="Phase 4 database environment mode (REAL vs PILOTO_TESTE)",
        apply=_apply_v3,
    ),
    MigrationStep(
        version=4,
        description="Phase 5 frozen order components and partial/mixed return receipts",
        apply=_apply_v4,
    ),
    MigrationStep(
        version=5,
        description="Phase 6A replenishment config, supplier purchases, and daily stock snapshots",
        apply=_apply_v5,
    ),
    MigrationStep(6, "Receita de produtos por item para os gráficos de vendas", _apply_v6),
    MigrationStep(7, "Destino conferido das devoluções Full", lambda conn: conn.execute(
        "ALTER TABLE itens_pedido ADD COLUMN destino_devolucao TEXT "
        "CHECK (destino_devolucao IN ('CASA', 'FULL'))"
    )),
    MigrationStep(8, "Custos, lançamentos e fechamentos financeiros", _apply_v8),
    MigrationStep(9, "Grupos de produtos para unificação do estoque em casa", _apply_v9),
    MigrationStep(10, "CEFML: custos Casa/Full, checklist variável, patrimônio e finanças pessoais", _apply_v10),
    MigrationStep(11, "Projeção financeira detalhada da Vendas BR por competência de venda", _apply_v11),
    MigrationStep(12, "Identifica receita ausente nos relatórios de vendas", lambda conn: conn.execute(
        "ALTER TABLE finance_vendas_br ADD COLUMN receita_informada INTEGER NOT NULL DEFAULT 1 "
        "CHECK (receita_informada IN (0, 1))"
    )),
    MigrationStep(13, "Métricas por anúncio separadas do repasse financeiro", _apply_v13),
    MigrationStep(14, "Cobranças do Mercado Livre pela API de faturamento", _apply_v14),
)

LATEST_SCHEMA_VERSION = DEFAULT_MIGRATIONS[-1].version


def get_user_version(conn: sqlite3.Connection) -> int:
    """Read `PRAGMA user_version`."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    return int(row[0]) if row is not None else 0


def _has_existing_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1;"
    ).fetchone()
    return row is not None


def _resolve_backup_dir(conn: sqlite3.Connection, db_path: Path, backup_dir: str | Path | None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)

    has_cfg = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='configuracoes' LIMIT 1;"
    ).fetchone()
    if has_cfg is not None:
        row = conn.execute("SELECT pasta_backup FROM configuracoes WHERE id = 1;").fetchone()
        if row is not None and row["pasta_backup"]:
            return Path(row["pasta_backup"])

    return db_path.parent / "backups"


def migrate_database(
    db_path: str | Path,
    *,
    backup_dir: str | Path | None = None,
    migrations: Sequence[MigrationStep] = DEFAULT_MIGRATIONS,
    target_version: int | None = None,
) -> MigrationResult:
    """Upgrade `db_path` transactionally via `PRAGMA user_version`.

    If `db_path` already exists with prior schema/data (`user_version > 0` or existing
    tables) and needs an upgrade, a consistent native SQLite backup is created before
    running any migration step.
    """
    ordered = sorted(migrations, key=lambda m: m.version)
    if not ordered:
        raise MigrationError("No migrations registered.")

    goal = target_version if target_version is not None else ordered[-1].version
    path_str = str(db_path)
    is_memory = path_str == ":memory:"
    path_obj = Path(path_str)
    existed_nonempty = not is_memory and path_obj.exists() and path_obj.stat().st_size > 0

    conn = connect_sqlite(db_path)
    try:
        with transaction(conn):
            current_version = get_user_version(conn)
            if current_version > goal:
                raise MigrationError(
                    f"Database user_version ({current_version}) is newer than target ({goal})."
                )

            pending = [step for step in ordered if current_version < step.version <= goal]
            if not pending:
                return MigrationResult(
                    previous_version=current_version,
                    current_version=current_version,
                    applied_versions=(),
                    backup_path=None,
                )

            backup_path: Path | None = None
            if existed_nonempty and (current_version > 0 or _has_existing_tables(conn)):
                resolved_backup_dir = _resolve_backup_dir(conn, path_obj, backup_dir)
                # Take pre-migration backup via a separate reader connection while holding
                # the writer lock (BEGIN IMMEDIATE) so no other writer can race the upgrade.
                backup_path = backup_database(
                    path_obj,
                    resolved_backup_dir,
                    prefix=f"pre_v{current_version}_to_v{goal}",
                )

            applied: list[int] = []
            for step in pending:
                try:
                    step.apply(conn)
                    conn.execute(f"PRAGMA user_version = {int(step.version)};")
                    applied.append(step.version)
                except Exception as exc:
                    raise MigrationError(
                        f"Migration to v{step.version} ({step.description}) failed and was rolled back: {exc}"
                    ) from exc

            final_version = get_user_version(conn)
            return MigrationResult(
                previous_version=current_version,
                current_version=final_version,
                applied_versions=tuple(applied),
                backup_path=backup_path,
            )
    finally:
        conn.close()
