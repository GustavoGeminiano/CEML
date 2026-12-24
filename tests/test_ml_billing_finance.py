"""Financeiro pela API do Mercado Livre: cobranças, vendas sem Vendas BR e lançamentos mensais."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ml_inventory.adapters.mercadolivre.billing import (
    classify_charge,
    iter_period_charges,
    parse_billing_detail,
    recent_period_keys,
)
from ml_inventory.adapters.mercadolivre.client import MercadoLivreClient
from ml_inventory.adapters.mercadolivre.credentials import MercadoLivreConfigStore
from ml_inventory.adapters.mercadolivre.sync import MercadoLivreSyncService
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.application import ml_finance
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def _detail(detail_id: int, desc: str, amount: float, *, tipo: str = "CHARGE", order: int | None = None,
            day: str, debited: str = "NO", discount: tuple[float, float] | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "charge_info": {
            "detail_id": detail_id,
            "transaction_detail": desc,
            "detail_amount": amount,
            "detail_type": tipo,
            "detail_sub_type": "X",
            "creation_date_time": f"{day}T10:00:00",
            "debited_from_operation": debited,
        },
        "sales_info": [{"order_id": order}] if order else [],
        "shipping_info": {},
    }
    if discount:
        raw["discount_info"] = {"charge_amount_without_discount": discount[0], "discount_amount": discount[1]}
    return raw


def test_parse_classify_discount_and_bonus_sign() -> None:
    c = parse_billing_detail(
        _detail(1, "Tarifa de envio extra ou intermunicipal (Por sua conta)", 11.79, day="2026-12-20",
                debited="YES", order=55, discount=(11.79, 3.54))
    )
    assert c is not None
    assert (c.categoria, c.valor_centavos, c.na_operacao, c.order_id) == ("envio", 825, True, "55")
    b = parse_billing_detail(_detail(2, "Cancelamento da tarifa por campanha de publicidade de Products Ads",
                                     0.72, tipo="BONUS", day="2026-12-20"))
    assert b is not None and (b.categoria, b.valor_centavos) == ("publicidade", -72)
    assert classify_charge("Taxa de parcelamento (equivalente ao acréscimo no preço pago pelo comprador)") == "parcelamento"
    assert classify_charge("Tarifa de venda com afiliados") == "afiliados"
    assert classify_charge("Taxa de parcelamento - Premium") == "venda"
    assert classify_charge("Custo por cobrar no Mercado Pago - Clássico") == "mercado_pago"
    assert classify_charge("Tarifa pelo serviço de armazenamento Full") == "full"
    assert classify_charge("Custo por vender no Mercado Livre - Clássico") == "venda"
    assert parse_billing_detail({"charge_info": {"detail_amount": 1}}) is None


def test_period_keys_and_pagination() -> None:
    assert recent_period_keys(date(2026, 1, 15)) == ["2025-12-01", "2026-01-01", "2026-02-01"]

    class _Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def get_billing_details(self, key: str, *, document_type: str, from_id: Any, limit: int) -> dict:
            self.calls.append((document_type, from_id))
            if document_type == "CREDIT_NOTE":
                return {"results": []}
            pages = {0: ([_detail(1, "Custo por vender", 1, day="2026-01-02"),
                          _detail(2, "Custo por vender", 2, day="2026-01-02")], 2),
                     2: ([_detail(3, "Custo por vender", 3, day="2026-01-03")], 3)}
            results, last = pages[int(from_id)]
            return {"results": results, "last_id": last}

    client = _Client()
    got = list(iter_period_charges(client, "2026-01-01", page_size=2))
    assert [c.detail_id for c in got] == ["1", "2", "3"]
    assert client.calls == [("BILL", 0), ("BILL", 2), ("CREDIT_NOTE", 0)]


class _Router:
    def __init__(self, details: list[dict[str, Any]], orders: list[dict[str, Any]]) -> None:
        self.details = details
        self.orders = orders
        self.billing_status = 200

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        path = parsed.path
        if path == "/users/me":
            payload: Any = {"id": 999, "nickname": "LOJA"}
        elif path.endswith("/items/search"):
            payload = {"results": [], "paging": {"total": 0}}
        elif path == "/orders/search":
            payload = {"results": self.orders if qs.get("offset", ["0"])[0] == "0" else [],
                       "paging": {"total": len(self.orders)}}
        elif path.startswith("/billing/integration/"):
            if self.billing_status != 200:
                return self.billing_status, json.dumps({"message": "forbidden"}).encode()
            payload = {"results": self.details if qs["document_type"][0] == "BILL" else [], "last_id": None}
        else:
            return 404, json.dumps({"message": "not found"}).encode()
        return 200, json.dumps(payload).encode()


def _setup(tmp_path: Path, router: _Router) -> tuple[Path, MercadoLivreSyncService]:
    db = tmp_path / "fin.db"
    migrate_database(db)
    store = MercadoLivreConfigStore(tmp_path / "ml.json")
    store.update(client_id="A", client_secret="S", redirect_uri="https://example.com/cb", access_token="T",
                 refresh_token="R", seller_id="999", seller_nickname="LOJA",
                 token_expires_at=(datetime.now(SAO_PAULO_TZ) + timedelta(hours=4)).isoformat())
    return db, MercadoLivreSyncService(db, MercadoLivreClient(store, http_request=router), store)


def test_sync_builds_sales_without_vendas_br_and_monthly_entries(tmp_path: Path) -> None:
    today = datetime.now(SAO_PAULO_TZ).date()
    day = today.replace(day=min(today.day, 2)).isoformat()
    month = day[:7]
    order = {
        "id": 7001, "status": "paid", "date_created": f"{day}T09:00:00.000-03:00",
        "order_items": [{"quantity": 2, "unit_price": 60.0, "item": {"id": "MLB1", "title": "Calça"}}],
        "payments": [{"status": "approved", "shipping_cost": 5.0, "transaction_amount_refunded": 0}],
    }
    cancelled = {
        "id": 7002, "status": "cancelled", "date_created": f"{day}T10:00:00.000-03:00",
        "order_items": [{"quantity": 1, "unit_price": 50.0, "item": {"id": "MLB2"}}],
        "payments": [{"status": "refunded", "transaction_amount_refunded": 50.0}],
    }
    details = [
        _detail(1, "Custo por vender no Mercado Livre - Clássico", 14.0, order=7001, day=day, debited="YES"),
        _detail(2, "Custo por cobrar no Mercado Pago - Clássico", 1.0, order=7001, day=day, debited="YES"),
        _detail(3, "Tarifa de envio extra ou intermunicipal (Por sua conta)", 9.0, order=7001, day=day, debited="YES"),
        _detail(4, "Taxa de parcelamento (equivalente ao acréscimo no preço pago pelo comprador)", 4.0,
                order=7001, day=day, debited="YES"),
        _detail(5, "Tarifa de venda com afiliados", 3.0, order=7001, day=day),
        _detail(6, "Tarifa por campanha de publicidade de Product Ads", 20.0, day=day),
        _detail(7, "Cancelamento da tarifa por campanha de publicidade de Products Ads", 2.0, tipo="BONUS", day=day),
        _detail(8, "Tarifa pelo serviço de armazenamento Full", 0.61, day=day),
        _detail(9, "Juros do empréstimo", 100.0, day=day),
    ]
    router = _Router(details, [order, cancelled])
    db, svc = _setup(tmp_path, router)

    res = svc.sync_all(force_finance=True)
    assert res.financeiro_atualizado and res.cobrancas_novas == 9

    conn = connect_sqlite(db)
    try:
        row = conn.execute(
            """SELECT receita_produtos_centavos, tarifa_venda_centavos, receita_envio_centavos,
                      tarifa_envio_centavos, cancelamentos_reembolsos_centavos, origem, cancelada_integral
               FROM finance_vendas_br WHERE numero_venda = '7001'"""
        ).fetchone()
        # Tarifa de venda = venda + Mercado Pago + afiliados; parcelamento fica fora.
        assert tuple(row) == (12000, -1800, 500, -900, 0, "API_ML", 0)
        cancel = conn.execute(
            "SELECT cancelamentos_reembolsos_centavos, cancelada_integral FROM finance_vendas_br WHERE numero_venda='7002'"
        ).fetchone()
        assert tuple(cancel) == (-5000, 1)
        entries = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT origin, kind, category, cents FROM finance_entry WHERE origin LIKE 'mlapi:%'")}
        assert entries == {
            f"mlapi:publicidade:{month}": ("expense", "Publicidade (ML Ads)", 1800),
            f"mlapi:full:{month}": ("fee", "Full (armazenamento e coleta)", 61),
        }
    finally:
        conn.close()

    # Repetir a sincronização não duplica nada.
    res2 = svc.sync_all(force_finance=True)
    assert res2.cobrancas_novas == 0
    conn = connect_sqlite(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM ml_cobrancas").fetchone()[0] == 9
        assert conn.execute("SELECT COUNT(*) FROM finance_entry WHERE origin LIKE 'mlapi:%'").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM finance_vendas_br").fetchone()[0] == 2
    finally:
        conn.close()

    # Sem forçar, a busca de cobranças espera o intervalo mínimo.
    assert svc.sync_all().financeiro_atualizado is False


def test_vendas_br_takes_precedence_and_afiliados_move_to_monthly(tmp_path: Path) -> None:
    today = datetime.now(SAO_PAULO_TZ).date()
    day = today.replace(day=1).isoformat()
    month = day[:7]
    order = {
        "id": 8001, "status": "paid", "date_created": f"{day}T09:00:00.000-03:00",
        "order_items": [{"quantity": 1, "unit_price": 70.0, "item": {"id": "MLB1"}}],
        "payments": [{"status": "approved"}],
    }
    details = [
        _detail(1, "Custo por vender no Mercado Livre", 10.0, order=8001, day=day, debited="YES"),
        _detail(2, "Tarifa de venda com afiliados", 3.0, order=8001, day=day),
    ]
    db, svc = _setup(tmp_path, _Router(details, [order]))
    svc.sync_all(force_finance=True)

    conn = connect_sqlite(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM finance_entry WHERE origin LIKE 'mlapi:%'").fetchone()[0] == 0
        # Simula a Vendas BR chegando depois: a linha da API sai e o afiliado vira lançamento mensal.
        with conn:
            removed = ml_finance.drop_api_rows_covered_by_vendas_br(conn, {"8001"}, set(), set())
        assert removed == 1
        assert conn.execute("SELECT COUNT(*) FROM finance_vendas_br").fetchone()[0] == 0
        entries = {r[0]: r[1] for r in conn.execute(
            "SELECT origin, cents FROM finance_entry WHERE origin LIKE 'mlapi:%'")}
        assert entries == {f"mlapi:afiliados:{month}": 300}
        # Uma linha da Vendas BR para a mesma venda impede a API de sobrescrever.
        with conn:
            conn.execute(
                """INSERT INTO finance_vendas_br (chave_financeira, numero_venda, data_venda, competencia, canal,
                       receita_produtos_centavos, updated_at)
                   VALUES ('item:8001::MLB1::-::-', '8001', ?, ?, 'CASA', 7000, ?)""",
                (f"{day}T09:00:00-03:00", month, day),
            )
            assert ml_finance.apply_order_finance(conn, [order], now=day) == 0
        assert [tuple(r) for r in conn.execute("SELECT origem FROM finance_vendas_br")] == [("VENDAS_BR",)]
    finally:
        conn.close()


def test_closed_month_untouched_and_forbidden_billing_is_not_fatal(tmp_path: Path) -> None:
    today = datetime.now(SAO_PAULO_TZ).date()
    day = today.replace(day=1).isoformat()
    month = day[:7]
    router = _Router([_detail(1, "Tarifa por campanha de publicidade de Product Ads", 5.0, day=day)], [])
    db, svc = _setup(tmp_path, router)
    conn = connect_sqlite(db)
    with conn:
        conn.execute("INSERT INTO finance_history(month, event, recorded, reason, snapshot) "
                     "VALUES (?, 'Fechado', ?, 'teste', '{}')", (month, day))
    conn.close()
    svc.sync_all(force_finance=True)
    conn = connect_sqlite(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM ml_cobrancas").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM finance_entry WHERE origin LIKE 'mlapi:%'").fetchone()[0] == 0
    finally:
        conn.close()

    router.billing_status = 403
    res = svc.sync_all(force_finance=True)
    assert res.success and "faturamento" in res.summary and not res.financeiro_atualizado


def test_financeiro_page_shows_ml_charges(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from ml_inventory.adapters.web.app import create_app

    today = datetime.now(SAO_PAULO_TZ).date()
    day = today.replace(day=1).isoformat()
    details = [
        _detail(1, "Tarifa por campanha de publicidade de Product Ads", 20.0, day=day),
        _detail(2, "Taxa de parcelamento (equivalente ao acréscimo no preço pago pelo comprador) - Clássico", 4.0, order=1, day=day, debited="YES"),
    ]
    db, svc = _setup(tmp_path, _Router(details, []))
    svc.sync_all(force_finance=True)
    html = TestClient(create_app(db, run_startup_tasks=False), base_url="http://127.0.0.1").get(f"/financeiro?month={day[:7]}").text
    assert "Cobranças do Mercado Livre" in html
    assert "Publicidade (ML Ads)" in html and "(fora do total)" in html
    assert "R$ 20,00" in html
