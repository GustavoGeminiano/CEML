"""Service tests for balance_period, new balance metrics, FVB/legacy deduplication, and snapshots."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime

import pytest

from ml_inventory.adapters.sqlite.migrations import DEFAULT_MIGRATIONS
from ml_inventory.application import finance
from ml_inventory.application.finance_balance import balance, balance_period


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


def _product(conn, pid: int, name: str, *, kit: int = 0, excluded: int = 0) -> None:
    conn.execute(
        """INSERT INTO produtos(id, codigo_interno, nome, eh_kit, fora_de_escopo, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, '', '')""",
        (pid, f"P{pid}", name, kit, excluded),
    )


def _cost(conn, pid: int, valid_from: str, cents: int) -> None:
    conn.execute(
        "INSERT INTO finance_cost(product_id, valid_from, cents) VALUES (?, ?, ?)",
        (pid, valid_from, cents),
    )


def _item(
    conn,
    iid: int,
    pid: int | None,
    *,
    day: str = "2026-12-10",
    numero_venda: str | None = None,
    ext_key: str | None = None,
    channel: str = "CASA",
    revenue: int | None = None,
    state: str = "ENTREGUE",
    units: int = 1,
    factor: int = 1,
    package: str | None = None,
    grouped: bool = False,
    returned: str | None = None,
    outcome: str | None = None,
) -> None:
    nv = numero_venda or str(iid)
    ek = ext_key or nv
    conn.execute(
        """INSERT INTO pedidos(id, numero_venda, data_venda, canal, pacote_id, eh_pacote, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, '', '')""",
        (iid, nv, f"{day}T12:00:00-03:00", channel, package, int(grouped)),
    )
    conn.execute(
        """INSERT INTO itens_pedido(id, pedido_id, chave_item_externa, produto_id, canal,
                                    quantidade_pedida, fator_quantidade, estado_estoque,
                                    receita_produtos_centavos, fora_de_escopo, retorno_confirmado_em,
                                    tipo_retorno, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, '', '')""",
        (iid, iid, ek, pid, channel, units, factor, state, revenue, returned, outcome),
    )


def _fvb(
    conn,
    chave: str,
    *,
    numero_venda: str,
    data_venda: str,
    competencia: str,
    pacote_id: str | None = None,
    canal: str = "CASA",
    unidades: int = 1,
    cancelada: int = 0,
    rp: int = 0,
    receita_informada: int = 1,
    ac: int = 0,
    tv: int = 0,
    re_env: int = 0,
    te: int = 0,
    db: int = 0,
    cr: int = 0,
    total: int | None = None,
) -> None:
    conn.execute(
        """INSERT INTO finance_vendas_br(
               chave_financeira, numero_venda, pacote_id, data_venda, competencia, mes_tarifas_ml,
               canal, unidades, estado_ml_bruto, cancelada_integral,
               receita_produtos_centavos, acrescimo_liquido_centavos, tarifa_venda_centavos,
               receita_envio_centavos, tarifa_envio_centavos, descontos_bonus_centavos,
               cancelamentos_reembolsos_centavos, total_centavos, receita_informada, updated_at
           ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
        (
            chave, numero_venda, pacote_id, data_venda, competencia,
            canal, unidades, cancelada,
            rp, ac, tv, re_env, te, db, cr, total, receita_informada,
        ),
    )


def _entry(
    conn,
    kind: str,
    cents: int,
    *,
    day: str = "2026-12-10",
    paid_on: str | None = None,
    category: str = "",
    origin: str | None = None,
) -> None:
    conn.execute(
        """INSERT INTO finance_entry(day, kind, description, category, cents, paid_on, origin)
           VALUES (?, ?, '', ?, ?, ?, ?)""",
        (day, kind, category, cents, paid_on, origin or f"{kind}:{day}:{category}:{cents}"),
    )


def test_balance_period_validation_and_readonly(conn):
    with pytest.raises(ValueError):
        balance_period(conn, date(2026, 12, 10), date(2026, 12, 9))
    with pytest.raises(ValueError):
        balance_period(conn, datetime(2026, 12, 1, 0, 0), date(2026, 12, 2))
    with pytest.raises(ValueError):
        balance_period(conn, "2026-12-01", date(2026, 12, 2))  # type: ignore[arg-type]

    conn.execute("PRAGMA query_only = ON")
    empty = balance_period(conn, date(2026, 12, 1), date(2026, 12, 31))
    assert empty["gross_revenue"] == 0
    assert empty["gross_units"] == 0
    assert empty["gross_orders"] == 0
    assert empty["last_sale_date"] is None
    assert empty["fee_breakdown"] == {}
    assert empty["mismatch_details"] == []
    assert empty["pending"] == []


def test_balance_period_multimonth_inclusive_and_matches_monthly(conn):
    _product(conn, 1, "Calça Preta")
    _cost(conn, 1, "2026-12-01", 2000)
    _cost(conn, 1, "2027-01-01", 2500)

    # Dec 24 (outside Dec 25 - Jan 05)
    _item(conn, 1, 1, day="2026-12-24", revenue=5000)
    _fvb(conn, "item:1", numero_venda="1", data_venda="2026-12-24T23:59:00-03:00", competencia="2026-12", rp=5000, tv=-500)

    # Dec 25 (inclusive start)
    _item(conn, 2, 1, day="2026-12-25", revenue=8000, units=2)
    _fvb(conn, "item:2", numero_venda="2", data_venda="2026-12-25T00:00:00-03:00", competencia="2026-12", unidades=2, rp=8000, tv=-800, te=-1000)

    # Jan 05 (inclusive end)
    _item(conn, 3, 1, day="2027-01-05", revenue=9000)
    _fvb(conn, "item:3", numero_venda="3", data_venda="2027-01-05T23:59:59-03:00", competencia="2027-01", rp=9000, tv=-900, ac=-150)

    # Jan 06 (outside)
    _item(conn, 4, 1, day="2027-01-06", revenue=4000)
    _fvb(conn, "item:4", numero_venda="4", data_venda="2027-01-06T00:00:00-03:00", competencia="2027-01", rp=4000, tv=-400)

    # Prior-month return arriving on Dec 28 must NOT count as a sale in gross metrics / last_sale_date
    _item(conn, 5, 1, day="2026-11-10", revenue=3000, state="DEVOLVIDO_FINAL", returned="2026-12-28", outcome="VENDA_OK")
    conn.execute(
        """INSERT INTO recebimentos_devolucao(item_pedido_id, produto_id, tipo_retorno, quantidade, recebido_em, estornado, created_at)
           VALUES (5, 1, 'VENDA_OK', 1, '2026-12-28', 0, '')"""
    )

    _entry(conn, "expense", 1000, day="2026-12-30", category="Publicidade (ML Ads)", origin="ads-dec")
    _entry(conn, "expense", 500, day="2027-01-02", category="Internet", origin="net-jan")
    _entry(conn, "fee", 0, day="2026-12-31", origin="conferencia:dec")
    _entry(conn, "refund", 0, day="2027-01-03", origin="conferencia:jan")

    cross = balance_period(conn, date(2026, 12, 25), date(2027, 1, 5))
    assert cross["revenue"] == 17000
    assert cross["gross_revenue"] == 17000
    assert cross["gross_units"] == 3
    assert cross["gross_orders"] == 2
    assert cross["last_sale_date"] == "2027-01-05"
    assert cross["fees"] == 800 + 1000 + 900 + 150
    assert cross["fee_breakdown"] == {
        "Tarifa de venda": 1700,
        "Frete líquido": 1000,
        "Acréscimo / parcelamento": 150,
    }
    assert sum(cross["fee_breakdown"].values()) == cross["fees"]
    assert cross["ads_expenses"] == 1000
    assert cross["operating_expenses"] == 500
    # COGS = 2 * 2000 (Dec 25) + 1 * 2500 (Jan 05) = 6500; return of item 5 (no cost in Nov) adds pending
    assert cross["cogs"] == 6500

    # Single-day period
    jan05 = balance_period(conn, date(2027, 1, 5), date(2027, 1, 5))
    assert (jan05["revenue"], jan05["gross_units"], jan05["gross_orders"], jan05["last_sale_date"]) == (9000, 1, 1, "2027-01-05")
    assert jan05["fee_breakdown"] == {"Tarifa de venda": 900, "Acréscimo / parcelamento": 150}

    # Full-month period matches monthly balance identically
    assert balance_period(conn, date(2026, 12, 1), date(2026, 12, 31)) == balance(conn, "2026-12")
    assert balance_period(conn, date(2027, 1, 1), date(2027, 1, 31)) == balance(conn, "2027-01")


def test_fvb_filters_by_data_venda_with_monthly_fallback_only(conn):
    # Mismatched competencia: data_venda in Nov, competencia in Dec -> MUST live in Nov only
    _fvb(conn, "item:A", numero_venda="A", data_venda="2026-11-28T10:00:00-03:00", competencia="2026-12", rp=5000, tv=-500)
    # Blank data_venda with valid competencia Dec -> fallback in monthly Dec, excluded + warned in period
    _fvb(conn, "item:B", numero_venda="B", data_venda="", competencia="2026-12", rp=3000, tv=-300)
    # Invalid calendar date with valid competencia Nov -> fallback in monthly Nov, excluded + warned in period
    _fvb(conn, "item:C", numero_venda="C", data_venda="2026-12-99", competencia="2026-11", rp=2000, tv=-200)
    # Blank data_venda and blank competencia -> excluded + warned everywhere
    _fvb(conn, "item:D", numero_venda="D", data_venda="", competencia="", rp=1000, tv=-100)

    nov = balance(conn, "2026-11")
    assert nov["revenue"] == 7000  # A (by data_venda) + C (fallback competencia 2026-11)
    assert nov["last_sale_date"] == "2026-11-28"  # C has no valid date
    assert any("sem data de venda nem competência válida" in msg for msg in nov["pending"])

    dec = balance(conn, "2026-12")
    assert dec["revenue"] == 3000  # B only (A excluded by data_venda!)
    assert dec["last_sale_date"] is None  # B has blank data_venda
    assert any("sem data de venda nem competência válida" in msg for msg in dec["pending"])

    dec_period = balance_period(conn, date(2026, 12, 1), date(2026, 12, 31))
    assert dec_period["revenue"] == 0  # Neither A nor B nor C nor D has valid Dec data_venda
    assert dec_period["gross_orders"] == 0
    assert dec_period["last_sale_date"] is None
    assert any("sem data de venda válida (não incluídas no período)" in msg for msg in dec_period["pending"])

    nov_period = balance_period(conn, date(2026, 11, 28), date(2026, 11, 28))
    assert nov_period["revenue"] == 5000  # A only
    assert nov_period["last_sale_date"] == "2026-11-28"
    assert any("sem data de venda válida (não incluídas no período)" in msg for msg in nov_period["pending"])


def test_cancellations_package_counting_and_gross_units_recovery(conn):
    _product(conn, 1, "Calça P")
    _cost(conn, 1, "2026-12-01", 1000)

    # 1) Fully cancelled package with parent + 2 children ALL marked cancelada_integral=1 and unidades=0
    _item(conn, 1, 1, day="2026-12-02", numero_venda="C1", package="PKG-CANC", grouped=True, state="CANCELADO", units=1)
    _item(conn, 2, 1, day="2026-12-02", numero_venda="C2", package="PKG-CANC", grouped=True, state="CANCELADO", units=1)
    _fvb(conn, "pkg:PKG-CANC", numero_venda="PKG-CANC", pacote_id="PKG-CANC", data_venda="2026-12-02T10:00:00-03:00", competencia="2026-12", unidades=0, cancelada=1, rp=12000, cr=-12000, total=0)
    _fvb(conn, "item:C1", numero_venda="C1", pacote_id="PKG-CANC", data_venda="2026-12-02T10:00:00-03:00", competencia="2026-12", unidades=0, cancelada=1, rp=0)
    _fvb(conn, "item:C2", numero_venda="C2", pacote_id="PKG-CANC", data_venda="2026-12-02T10:00:00-03:00", competencia="2026-12", unidades=0, cancelada=1, rp=0)

    # 2) Cancelled package with unidades=2 directly in FVB must NOT double-count with itens_pedido
    _item(conn, 3, 1, day="2026-12-03", numero_venda="C3", package="PKG-CANC-2", grouped=True, state="CANCELADO", units=2)
    _fvb(conn, "pkg:PKG-CANC-2", numero_venda="PKG-CANC-2", pacote_id="PKG-CANC-2", data_venda="2026-12-03T10:00:00-03:00", competencia="2026-12", unidades=2, cancelada=1, rp=10000, cr=-10000, total=0)

    # 3) Partial cancellation in a package: parent not cancelled, 1 child cancelled, 1 child active
    _item(conn, 4, 1, day="2026-12-04", numero_venda="PC1", package="PKG-PART", grouped=True, state="CANCELADO", units=1)
    _item(conn, 5, 1, day="2026-12-04", numero_venda="PC2", package="PKG-PART", grouped=True, state="ENTREGUE", units=1)
    _fvb(conn, "pkg:PKG-PART", numero_venda="PKG-PART", pacote_id="PKG-PART", data_venda="2026-12-04T10:00:00-03:00", competencia="2026-12", unidades=0, cancelada=0, rp=0)
    _fvb(conn, "item:PC1", numero_venda="PC1", pacote_id="PKG-PART", data_venda="2026-12-04T10:00:00-03:00", competencia="2026-12", unidades=0, cancelada=1, rp=5000, cr=-5000, total=0)
    _fvb(conn, "item:PC2", numero_venda="PC2", pacote_id="PKG-PART", data_venda="2026-12-04T10:00:00-03:00", competencia="2026-12", unidades=1, cancelada=0, rp=6000, tv=-600, total=5400)

    # 4) Legacy non-FVB package where parent has produto_id set + child has pacote_id=parent.numero_venda
    _item(conn, 6, 1, day="2026-12-05", numero_venda="LEGACY-PKG", grouped=True, revenue=4000, units=1)
    _item(conn, 7, 1, day="2026-12-05", numero_venda="LEGACY-CHILD", package="LEGACY-PKG", grouped=True, revenue=3000, units=1)

    # 5) Legacy non-FVB cancelled standalone item (counted only in gross_revenue, gross_units, gross_orders)
    _item(conn, 8, 1, day="2026-12-06", numero_venda="LEGACY-CANC", state="CANCELADO", revenue=2500, units=3)

    # 6) Cancelled pkg row with units=1 MUST NOT suppress non-cancelled sibling child's channel units
    _fvb(conn, "pkg:PKG-MIX", numero_venda="PKG-MIX", pacote_id="PKG-MIX", data_venda="2026-12-07T10:00:00-03:00", competencia="2026-12", unidades=1, cancelada=1, rp=2000, cr=-2000, total=0)
    _fvb(conn, "item:MIX-OK", numero_venda="MIX-OK", pacote_id="PKG-MIX", data_venda="2026-12-07T10:00:00-03:00", competencia="2026-12", unidades=1, cancelada=0, rp=3500, tv=-350, total=3150)

    dec = balance(conn, "2026-12")
    # Distinct cancelled: PKG-CANC (1, NOT 3!), PKG-CANC-2 (1), item:PC1 (1), PKG-MIX (1), LEGACY-CANC (1) = 5
    assert dec["cancelled_count"] == 5
    assert dec["cancelled_revenue"] == 12000 + 10000 + 5000 + 2000 + 2500
    # Active revenue: PC2 (6000) + LEGACY-PKG (4000) + LEGACY-CHILD (3000) + MIX-OK (3500) = 16500
    assert dec["revenue"] == 16500
    assert dec["gross_revenue"] == 19000 + 29000
    # Distinct orders: PKG-CANC, PKG-CANC-2, PKG-PART, LEGACY-PKG, LEGACY-CANC, PKG-MIX = 6
    assert dec["gross_orders"] == 6
    # Gross units: PKG-CANC (2 recovered), PKG-CANC-2 (2 from FVB), PC1 (1 recovered), PC2 (1),
    #              LEGACY-PKG (1), LEGACY-CHILD (1), LEGACY-CANC (3), PKG-MIX (1), MIX-OK (1) = 13
    assert dec["gross_units"] == 13
    # Channel units (non-cancelled): PC2 (1) + LEGACY-PKG (1) + LEGACY-CHILD (1) + MIX-OK (1) = 4
    assert dec["by_channel"]["CASA"]["units"] == 4
    assert dec["last_sale_date"] == "2026-12-07"


def test_deduplicates_legacy_vendas_br_entries_covered_by_fvb(conn):
    _product(conn, 1, "Calça M")
    _cost(conn, 1, "2026-11-01", 1000)

    # Item 1 in FVB (Nov 28), legacy entry dated in Dec (old mes_tarifas bug) -> skip accrual in Dec!
    _item(conn, 1, 1, day="2026-11-28", numero_venda="V1", ext_key="V1::1", revenue=5000)
    _fvb(conn, "item:V1::1", numero_venda="V1", data_venda="2026-11-28T10:00:00-03:00", competencia="2026-11", rp=5000, tv=-500)
    _entry(conn, "fee", 500, day="2026-12-01", paid_on="2026-12-05", category="Vendas BR", origin="ML:1:venda")

    # Package PKG1 in Dec with total_centavos -> covers BOTH ML:pkg:PKG1:* AND ML:<child>:*
    _item(conn, 2, 1, day="2026-12-05", numero_venda="C1", ext_key="C1::1", package="PKG1", grouped=True, revenue=4000)
    _fvb(conn, "pkg:PKG1", numero_venda="PKG1", pacote_id="PKG1", data_venda="2026-12-05T10:00:00-03:00", competencia="2026-12", unidades=0, te=-1000, total=2600)
    _fvb(conn, "item:C1::1", numero_venda="C1", pacote_id="PKG1", data_venda="2026-12-05T10:00:00-03:00", competencia="2026-12", unidades=1, rp=4000, tv=-400)
    _entry(conn, "fee", 1000, day="2026-12-05", paid_on="2026-12-06", category="Vendas BR", origin="ML:pkg:PKG1:envio")
    _entry(conn, "fee", 400, day="2026-12-05", category="Vendas BR", origin="ML:2:venda")
    _entry(conn, "credit", 999, day="2026-12-05", category="Vendas BR", origin="ML:pkg:PKG1:receita_envio")
    _entry(conn, "refund", 777, day="2026-12-05", category="Vendas BR", origin="ML:pkg:PKG1:reembolso")

    # Package PKG_NOTOT in Dec WITHOUT total_centavos -> child legacy ML:3:venda MUST stay counted!
    _item(conn, 3, 1, day="2026-12-08", numero_venda="C3", ext_key="C3::1", package="PKG_NOTOT", grouped=True, revenue=3000)
    _fvb(conn, "pkg:PKG_NOTOT", numero_venda="PKG_NOTOT", pacote_id="PKG_NOTOT", data_venda="2026-12-08T10:00:00-03:00", competencia="2026-12", unidades=0, te=-700, total=None)
    _entry(conn, "fee", 350, day="2026-12-08", category="Vendas BR", origin="ML:3:venda")

    # Uncovered legacy package + manual fee -> MUST stay counted!
    _entry(conn, "fee", 200, day="2026-12-09", category="Vendas BR", origin="ML:pkg:OUTRO:envio")
    _entry(conn, "fee", 150, day="2026-12-09", category="Ajuste manual", origin="manual:extra")

    dec = balance(conn, "2026-12")
    # Accrual fees = PKG1 (1000 + 400) + PKG_NOTOT (700) + ML:3:venda (350) + OUTRO (200) + manual (150) = 2800
    assert dec["fees"] == 2800
    assert dec["credits"] == 0
    assert dec["refunds"] == 0
    # Cash payments for paid_on entries (500 + 1000) are preserved!
    assert dec["payments"] == 1500
    assert dec["fee_breakdown"] == {
        "Frete líquido": 1900,
        "Tarifa de venda": 750,
        "Ajuste manual": 150,
    }
    assert sum(dec["fee_breakdown"].values()) == dec["fees"]


def test_mismatch_details_standalone_and_package(conn):
    _fvb(conn, "item:S1", numero_venda="S1", data_venda="2026-12-10T10:00:00-03:00", competencia="2026-12", rp=5000, tv=-500, total=4700)
    _fvb(conn, "pkg:P1", numero_venda="P1", pacote_id="P1", data_venda="2026-12-11T10:00:00-03:00", competencia="2026-12", unidades=0, te=-1000, total=8500)
    _fvb(conn, "item:P1A", numero_venda="P1A", pacote_id="P1", data_venda="2026-12-11T10:00:00-03:00", competencia="2026-12", rp=10000, tv=-1000)
    _fvb(conn, "item:OK", numero_venda="OK", data_venda="2026-12-12T10:00:00-03:00", competencia="2026-12", rp=3000, tv=-300, total=2700)

    dec = balance(conn, "2026-12")
    assert dec["mismatch_details"] == [
        {"ref": "item:S1", "cents": 200},
        {"ref": "pkg:P1", "cents": 500},
    ]
    assert sum(d["cents"] for d in dec["mismatch_details"]) == dec["report_adjustment"] == 700
    assert any("2 venda(s) na Vendas BR com diferença" in msg for msg in dec["pending"])


def test_snapshot_compatibility_with_missing_new_keys(conn):
    finance.record(conn, "2026-12", "close", "Fechamento novo")
    fresh_page = finance.page(conn, "2026-12")
    assert fresh_page["closed"] and not fresh_page["stale"]

    # Simulate a snapshot persisted before the 6 new keys were added to balance().
    old_snapshot = json.loads(fresh_page["versions"][0]["snapshot"])
    for new_key in (
        "gross_revenue",
        "gross_units",
        "gross_orders",
        "last_sale_date",
        "fee_breakdown",
        "mismatch_details",
    ):
        assert new_key in old_snapshot["balance"]
        del old_snapshot["balance"][new_key]

    conn.execute(
        "UPDATE finance_history SET snapshot = ? WHERE month = '2026-12'",
        (json.dumps(old_snapshot, ensure_ascii=False, sort_keys=True),),
    )
    assert finance.page(conn, "2026-12")["stale"] is False

    # A real change in a historical balance field must still mark the closed month stale.
    old_snapshot["balance"]["revenue"] += 1
    conn.execute(
        "UPDATE finance_history SET snapshot = ? WHERE month = '2026-12'",
        (json.dumps(old_snapshot, ensure_ascii=False, sort_keys=True),),
    )
    assert finance.page(conn, "2026-12")["stale"] is True
