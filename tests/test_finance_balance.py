import sqlite3

import pytest

from ml_inventory.adapters.sqlite.migrations import DEFAULT_MIGRATIONS
from ml_inventory.application.finance_balance import balance


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    for step in DEFAULT_MIGRATIONS:
        step.apply(db)
    db.row_factory = None
    yield db
    db.close()


def product(conn, pid, name, *, kit=0, excluded=0):
    conn.execute(
        """INSERT INTO produtos(id, codigo_interno, nome, eh_kit, fora_de_escopo, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, '', '')""",
        (pid, str(pid), name, kit, excluded),
    )


def item(conn, iid, pid, *, day="2026-01-15", channel="CASA", revenue=None, state="ENTREGUE",
         units=1, factor=1, package=None, grouped=False, excluded=0, returned=None, outcome=None):
    conn.execute(
        """INSERT INTO pedidos(id, numero_venda, data_venda, canal, pacote_id, eh_pacote,
                               created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, '', '')""",
        (iid, str(iid), day + "T12:00:00-03:00", channel, package, grouped),
    )
    conn.execute(
        """INSERT INTO itens_pedido(id, pedido_id, chave_item_externa, produto_id, canal,
                                    quantidade_pedida, fator_quantidade, estado_estoque,
                                    receita_produtos_centavos, fora_de_escopo, retorno_confirmado_em,
                                    tipo_retorno, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
        (iid, iid, str(iid), pid, channel, units, factor, state, revenue, excluded, returned, outcome),
    )


def entry(conn, kind, cents, *, day="2026-01-31", paid=None, origin=None):
    conn.execute(
        """INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
           VALUES (?, ?, '', '', ?, ?, ?)""",
        (day, kind, cents, paid, origin or f"{kind}:{day}"),
    )


def test_accrual_and_cash_are_dated_independently(conn):
    product(conn, 1, "Calça")
    item(conn, 1, 1, factor=2, revenue=5000)
    conn.executemany("INSERT INTO finance_cost VALUES (1, ?, ?)", [
        ("2025-12-31", 750), ("2026-01-15", 1000), ("2026-01-16", 1200),
    ])
    entry(conn, "purchase", 1200, paid="2026-02-01")
    entry(conn, "fee", 500)
    entry(conn, "refund", 300)
    entry(conn, "expense", 100, day="2025-12-31", paid="2026-01-02")
    entry(conn, "expense", 200)
    entry(conn, "receipt", 4200, paid="2026-02-01")

    entry(conn, "fee", 0, origin="conferencia:2026-01")
    conn.execute("PRAGMA query_only = ON")
    jan = balance(conn, "2026-01")
    assert {key: jan[key] for key in (
        "revenue", "refunds", "net_revenue", "cogs", "fees", "expenses", "purchases",
        "result", "receipts", "payments", "cash_result", "pending",
    )} == dict(revenue=5000, refunds=300, net_revenue=4700, cogs=2000, fees=500, expenses=200,
              purchases=1200, result=2000, receipts=0, payments=100, cash_result=-100, pending=[])
    assert jan["margin"] == pytest.approx(2000 / 4700 * 100)
    feb = balance(conn, "2026-02")
    assert (feb["receipts"], feb["payments"], feb["cash_result"], feb["margin"]) == (4200, 1200, 3000, None)


def test_revenue_fallback_and_package_items(conn):
    product(conn, 1, "Calça")
    product(conn, 2, "Fora do escopo", excluded=1)
    conn.execute("INSERT INTO finance_cost VALUES (1, '2026-01-01', 100)")
    conn.execute("INSERT INTO finance_cost VALUES (1, '2026-01-20', NULL)")
    item(conn, 1, None, grouped=True, revenue=25000)
    item(conn, 2, 1, package="1", grouped=True, revenue=999)
    item(conn, 3, 1, package="1", grouped=True)
    item(conn, 4, 1, state="CANCELADO", revenue=1111)
    item(conn, 5, 2, revenue=3333)
    item(conn, 6, 1, excluded=1, revenue=2000)
    item(conn, 7, 1, day="2026-01-31", revenue=0)
    item(conn, 8, None)
    entry(conn, "revenue", 5000, origin="item:2")
    entry(conn, "revenue", 1234, origin="item:3")
    entry(conn, "revenue", 9999, origin="item:4")
    entry(conn, "revenue", 1000, origin="item:7")
    entry(conn, "revenue", 1000, origin="sem-vinculo")
    entry(conn, "fee", 0)

    jan = balance(conn, "2026-01")
    assert (jan["revenue"], jan["cogs"]) == (7566, 300)
    assert jan["gross_revenue"] == 8677 and jan["cancelled_revenue"] == 1111
    assert any("cancelamento" in msg for msg in jan["pending"])
    assert any("vigente em 2026-01-31" in msg for msg in jan["pending"])
    assert any("receita em um lançamento" in msg and "item:8" in msg for msg in jan["pending"])
    assert jan["products"][0] == dict(product_id=1, name="Calça", revenue=4233, cogs=300, partial=True)
    assert jan["products"][1] == dict(product_id=2, name="Fora do escopo", revenue=3333, cogs=0, partial=True)


def test_kit_partial_returns_use_frozen_quantities_and_original_cost(conn):
    product(conn, 1, "Calça")
    product(conn, 2, "Camisa")
    product(conn, 3, "Kit", kit=1)
    item(conn, 1, 3, units=2, revenue=9000, state="DEVOLUCAO_ABERTA")
    conn.executemany(
        """INSERT INTO itens_pedido_componentes(item_pedido_id, produto_id, quantidade_total,
                                                quantidade_recebida_ok, quantidade_recebida_avariada)
           VALUES (1, ?, ?, ?, ?)""",
        [(1, 4, 1, 1), (2, 2, 1, 0)],
    )
    conn.executemany("INSERT INTO finance_cost VALUES (?, ?, ?)", [
        (1, "2026-01-01", 500), (2, "2026-01-01", 1200), (3, "2026-01-01", 999),
        (1, "2026-02-01", 800),
    ])
    conn.executemany(
        """INSERT INTO recebimentos_devolucao(item_pedido_id, produto_id, tipo_retorno, quantidade,
                                              recebido_em, estornado, created_at)
           VALUES (1, ?, ?, 1, ?, ?, '')""",
        [(1, "VENDA_OK", "2026-02-02", 0), (1, "AVARIADA", "2026-02-03", 0),
         (1, "VENDA_OK", "2026-02-03", 1), (2, "VENDA_OK", "2026-03-01", 0)],
    )
    entry(conn, "fee", 0)
    jan = balance(conn, "2026-01")
    assert jan["products"] == [dict(product_id=3, name="Kit", revenue=9000, cogs=4400)]
    feb = balance(conn, "2026-02")
    assert (feb["cogs"], feb["cogs_reversals"], feb["refunds"]) == (-500, 500, 0)
    assert any("reembolsos" in msg for msg in feb["pending"])
    entry(conn, "refund", 0, day="2026-02-01", origin="conferencia:2026-02")
    entry(conn, "refund", 700, day="2026-02-05", paid="2026-02-07")
    feb = balance(conn, "2026-02")
    assert (feb["cogs"], feb["refunds"], feb["payments"], feb["result"], feb["pending"]) == (-500, 700, 700, -200, [])
    assert balance(conn, "2026-03")["cogs"] == -1200


def test_full_return_destination_alone_does_not_reverse_cost(conn):
    product(conn, 1, "Calça")
    conn.execute("INSERT INTO finance_cost VALUES (1, '2026-01-01', 100)")
    item(conn, 1, 1, channel="FULL", revenue=500, state="DEVOLVIDO_FINAL", returned="2026-02-01")
    conn.execute("UPDATE itens_pedido SET destino_devolucao='FULL' WHERE id=1")
    item(conn, 2, 1, channel="FULL", revenue=500, state="DEVOLVIDO_FINAL",
         returned="2026-02-01", outcome="VENDA_OK")
    item(conn, 3, 1, channel="FULL", revenue=500, state="DEVOLVIDO_FINAL",
         returned="2026-02-01", outcome="AVARIADA")
    entry(conn, "refund", 0, day="2026-02-02")

    feb = balance(conn, "2026-02")
    assert feb["cogs"] == -100
    assert len(feb["pending"]) == 1
    assert "item:1" in feb["pending"][0]


def test_legacy_return_movements_and_their_reversals(conn):
    product(conn, 1, "Calça")
    conn.execute("INSERT INTO finance_cost VALUES (1, '2026-01-01', 100)")
    item(conn, 1, 1, units=2, revenue=500, state="DEVOLUCAO_ABERTA")
    conn.executemany(
        """INSERT INTO movimentacoes(id, produto_id, tipo, delta_fisico, referencia_tipo, referencia_id,
                                     estorna_movimentacao_id, ocorrido_em, created_at)
           VALUES (?, 1, ?, ?, ?, 1, ?, '2026-02-28T23:59:00-03:00', '')""",
        [(1, "DEVOLUCAO_CASA_OK", 1, "item_pedido", None),
         (2, "DEVOLUCAO_CASA_OK", 1, "item_pedido", None),
         (3, "ESTORNO", -1, "item_pedido", 2),
         (4, "DEVOLUCAO_CASA_OK", 1, "recebimento_devolucao", None)],
    )
    entry(conn, "refund", 0, day="2026-02-28")
    feb = balance(conn, "2026-02")
    assert feb["cogs"] == -100
    assert feb["pending"] == []


@pytest.mark.parametrize("month", ["2026-1", "2026-13", "2026-02-01"])
def test_invalid_month(conn, month):
    with pytest.raises(ValueError):
        balance(conn, month)


def test_report_fees_idempotent_billing_month(conn):
    from ml_inventory.application.finance import import_fees
    from types import SimpleNamespace

    product(conn, 1, "Calça")
    item(conn, 1, 1, day="2026-01-29", revenue=1200)
    conn.execute("UPDATE itens_pedido SET anuncio_id_bruto='MLB1'")
    conn.row_factory = sqlite3.Row
    row = SimpleNamespace(
        numero_venda="1",
        data_venda="2026-01-29T10:00:00-03:00",
        mes_tarifas="2026-02",
        eh_pacote=False,
        requer_revisao_troca=False,
        anuncio_id_bruto="MLB1",
        quantidade_pedida=1,
        receita_produtos_centavos=1200,
        tarifa_venda_centavos=-120,
        tarifa_envio_centavos=None,
    )
    report = SimpleNamespace(items=[row])
    assert import_fees(conn, report, "2026-02") == 0
    assert import_fees(conn, report, "2026-01") == 1
    assert import_fees(conn, report, "2026-01") == 1
    jan = balance(conn, "2026-01")
    feb = balance(conn, "2026-02")
    assert jan["fees"] == 120 and jan["payments"] == 0 and jan["pending"]
    assert feb["fees"] == 0
    row.tarifa_venda_centavos = -100
    import_fees(conn, report, "2026-01")
    assert balance(conn, "2026-01")["fees"] == 100
