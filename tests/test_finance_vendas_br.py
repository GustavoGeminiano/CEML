"""Tests for Vendas BR operation-level financial accuracy, packages, cancellations, and closed-month safety."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_xlsx_bytes
from ml_inventory.adapters.sqlite import connect_sqlite, migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application import finance
from ml_inventory.application.finance_balance import balance
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import TipoIdentificadorExterno


_FULL_VENDAS_HEADERS = [
    "N.º de venda",
    "Data de venda",
    "Depósito",
    "Estado",
    "Descrição do status",
    "Pacote de diversos produtos",
    "Pertence a um kit",
    "Unidades",
    "Receita por produtos (BRL)",
    "Receita por acréscimo no preço (pago pelo comprador)",
    "Taxa de parcelamento equivalente ao acréscimo",
    "Tarifa de venda e impostos (BRL)",
    "Receita por envio (BRL)",
    "Tarifas de envio (BRL)",
    "Custo de envio por troca de produto",
    "Custo de envio com base nas medidas e peso declarados",
    "Custo por diferenças nas medidas e no peso do pacote",
    "Descontos e bônus",
    "Cancelamentos e reembolsos (BRL)",
    "Total (BRL)",
    "Mês de faturamento das suas tarifas",
    "SKU",
    "# de anúncio",
    "Título do anúncio",
    "Variação",
    "Preço unitário de venda do anúncio (BRL)",
    "Forma de entrega",
    "Data a caminho",
    "Data de entrega",
]


def _build_full_vendas_xlsx(rows_data: list[dict]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Vendas BR"
    ws.append(["", "", "", "", "Relatório Vendas BR em 16 de dezembro de 2026 12:00 hs."])
    ws.append([])
    ws.append([])
    ws.append([])
    ws.append([])
    ws.append(_FULL_VENDAS_HEADERS)
    for row in rows_data:
        ws.append([row.get(h, "") for h in _FULL_VENDAS_HEADERS])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_real_ml_packages_shipping_passthrough_competence_and_cancellations(tmp_path: Path) -> None:
    db_path = tmp_path / "real_ml_math.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    c1 = inv.register_product(codigo_interno="C1", nome="Calça Legging Preta P", cor="PRETO", tamanho="P")
    c2 = inv.register_product(codigo_interno="C2", nome="Calça Legging Azul M", cor="AZUL", tamanho="M")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, produto_id=c1.id, anuncio_id="MLB1", variacao="Preto P")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, produto_id=c2.id, anuncio_id="MLB2", variacao="Azul M")
    inv.record_opening(abertura_em="2026-11-01T08:00:00-03:00", physical_counts=[(c1.id, 20), (c2.id, 20)])

    # Seed legacy Nov ML fee incorrectly dated in Dec (simulates old mes_tarifas bug cleanup)
    with closing(connect_sqlite(db_path)) as conn:
        finance.ensure_initial_cefml_defaults(conn)
        conn.execute(
            """
            INSERT INTO finance_entry(day, kind, description, category, cents, origin)
            VALUES ('2026-12-01', 'fee', 'Tarifa legada errada', 'Vendas BR', 9999, 'ML:pkg:2000016455054531:venda')
            """
        )
        # Seed manual PJ entry in Dec that MUST be preserved during open-month cleanup
        conn.execute(
            """
            INSERT INTO finance_entry(day, kind, description, category, cents, origin)
            VALUES ('2026-12-05', 'expense', 'Aluguel', 'Aluguel', 170000, 'aluguel-dez')
            """
        )
        conn.commit()

    xlsx_bytes = _build_full_vendas_xlsx([
        # 1) Nov 28 cancelled order billed in Dezembro 2026 (nets to 0,00 in Nov, MUST NOT enter Dec!)
        {
            "N.º de venda": "NOV-CANC",
            "Data de venda": "28 de novembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Cancelada pelo comprador",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Título do anúncio": "Calça Legging Preta P",
            "Variação": "Preto P",
            "Receita por produtos (BRL)": 67.76,
            "Tarifa de venda e impostos (BRL)": -8.47,
            "Receita por envio (BRL)": 5.99,
            "Tarifas de envio (BRL)": -14.24,
            "Descontos e bônus": 1.04,
            "Cancelamentos e reembolsos (BRL)": -52.08,
            "Total (BRL)": 0.0,
            "Mês de faturamento das suas tarifas": "Dezembro 2026",
            "Forma de entrega": "Correios e pontos de envio",
        },
        # 2) Dec ML real package (all revenue/fees on parent, blank children with unit prices)
        {
            "N.º de venda": "2000016455054531",
            "Data de venda": "5 de dezembro de 2026 14:00 hs.",
            "Depósito": "Loja",
            "Estado": "Pacote de 2 produtos",
            "Pacote de diversos produtos": "",
            "Pertence a um kit": "",
            "Unidades": "",
            "Receita por produtos (BRL)": 138.25,
            "Tarifa de venda e impostos (BRL)": -17.28,
            "Tarifas de envio (BRL)": -16.30,
            "Descontos e bônus": 4.13,
            "Total (BRL)": 108.80,
            "Mês de faturamento das suas tarifas": "Dezembro 2026",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "5 de dezembro de 2026 16:00 hs.",
            "Data de entrega": "7 de dezembro de 2026 16:00 hs.",
        },
        {
            "N.º de venda": "2000019994695162",
            "Data de venda": "5 de dezembro de 2026 14:00 hs.",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Título do anúncio": "Calça Legging Preta P",
            "Variação": "Preto P",
            "Preço unitário de venda do anúncio (BRL)": 68.09,
        },
        {
            "N.º de venda": "2000019994695160",
            "Data de venda": "5 de dezembro de 2026 14:00 hs.",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C2",
            "# de anúncio": "MLB2",
            "Título do anúncio": "Calça Legging Azul M",
            "Variação": "Azul M",
            "Preço unitário de venda do anúncio (BRL)": 70.16,
        },
        # 3) Dec individual sale with IEEE float noise, buyer-paid shipping pass-through & Jane/2027 billing month
        {
            "N.º de venda": "2000016520114533",
            "Data de venda": "14 de dezembro de 2026 11:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Título do anúncio": "Calça Legging Preta P",
            "Variação": "Preto P",
            "Receita por produtos (BRL)": 69.40000000000001,
            "Receita por acréscimo no preço (pago pelo comprador)": 13.58,
            "Taxa de parcelamento equivalente ao acréscimo": -13.58,
            "Tarifa de venda e impostos (BRL)": -8.68,
            "Receita por envio (BRL)": 38.99,
            "Tarifas de envio (BRL)": -47.24,
            "Descontos e bônus": 2.22,
            "Total (BRL)": 54.69,
            "Mês de faturamento das suas tarifas": "Janeiro 2027",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "14 de dezembro de 2026 14:00 hs.",
            "Data de entrega": "16 de dezembro de 2026 14:00 hs.",
        },
        # 4) Dec unlinked pending sale (goes to Pendências, still MUST count in Dec revenue & fees!)
        {
            "N.º de venda": "DEC-UNLINKED",
            "Data de venda": "15 de dezembro de 2026 09:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "SEM-VINCULO",
            "# de anúncio": "MLB9999",
            "Título do anúncio": "Anúncio Novo Ainda Sem Vínculo",
            "Variação": "Preto G",
            "Receita por produtos (BRL)": 50.00,
            "Tarifa de venda e impostos (BRL)": -6.00,
            "Tarifas de envio (BRL)": -10.00,
            "Total (BRL)": 34.00,
            "Mês de faturamento das suas tarifas": "",
            "Forma de entrega": "Correios e pontos de envio",
            "Data a caminho": "15 de dezembro de 2026 11:00 hs.",
            "Data de entrega": "16 de dezembro de 2026 11:00 hs.",
        },
        # 5) Dec full cancel with seller-paid residual return shipping loss (-14,24)
        {
            "N.º de venda": "DEC-CANC-LOSS",
            "Data de venda": "16 de dezembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Cancelada",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C2",
            "# de anúncio": "MLB2",
            "Título do anúncio": "Calça Legging Azul M",
            "Variação": "Azul M",
            "Receita por produtos (BRL)": 60.00,
            "Tarifas de envio (BRL)": -14.24,
            "Cancelamentos e reembolsos (BRL)": -60.00,
            "Total (BRL)": -14.24,
            "Mês de faturamento das suas tarifas": "Janeiro 2027",
            "Forma de entrega": "Correios e pontos de envio",
        },
    ])

    report = parse_xlsx_bytes(xlsx_bytes, filename="dez_real.xlsx")
    res = imp.confirm_parsed_report(report)
    assert res.pendencias_abertas == 1  # DEC-UNLINKED

    with closing(connect_sqlite(db_path)) as conn:
        # Package children received exact unit-price share in itens_pedido!
        child_revs = {
            r["chave_item_externa"].split("::")[0]: (r["receita_produtos_centavos"], r["receita_fonte"])
            for r in conn.execute("SELECT chave_item_externa, receita_produtos_centavos, receita_fonte FROM itens_pedido").fetchall()
        }
        assert child_revs["2000019994695162"] == (6809, "VENDAS_BR_PACOTE")
        assert child_revs["2000019994695160"] == (7016, "VENDAS_BR_PACOTE")

        nov = balance(conn, "2026-11")
        assert nov["revenue"] == 0
        assert nov["fees"] == 847 + 825
        assert nov["ml_net_payout"] == 0
        assert nov["cancelled_count"] == 1
        assert nov["cancelled_revenue"] == 6776
        assert not any("NOV-CANC" in p for p in nov["pending"])

        dec = balance(conn, "2026-12")
        # Legacy Dec 9999 fee was cleaned, Aluguel 170000 preserved!
        assert dec["operating_expenses"] == 170000
        # Revenue = 13825 (pkg) + 6940 (noise float) + 5000 (unlinked pending) = 25765
        assert dec["revenue"] == 25765
        # Fees = (1728 + 1630) + (868 + 825 net shipping) + (600 + 1000) + 1424 (cancel loss) = 8075
        assert dec["fees"] == 8075
        # Credits = 413 (pkg bonus) + 222 (order bonus) = 635
        assert dec["credits"] == 635
        assert dec["refunds"] == 0
        # ml_net_payout == 10880 + 5469 + 3400 - 1424 == 18325 exact!
        assert dec["ml_net_payout"] == 10880 + 5469 + 3400 - 1424 == 18325
        assert dec["cancelled_count"] == 1
        assert dec["cancelled_revenue"] == 6000
        assert dec["by_channel"]["CASA"]["units"] == 4  # 2 (pkg) + 1 (69.40) + 1 (unlinked)
        # Only COGS incomplete (pending cost + unlinked item), NOT revenue!
        assert "revenue" not in dec["incomplete"]
        assert "cogs" in dec["incomplete"]
        assert not any("informe a receita" in p for p in dec["pending"])

    # /financeiro renders Repasse líquido without external URLs
    with TestClient(create_app(db_path, run_startup_tasks=False), base_url="http://127.0.0.1:8765") as client:
        page_resp = client.get("/financeiro?month=2026-12")
        assert page_resp.status_code == 200
        assert "Repasse líquido" in page_resp.text
        assert "183,25" in page_resp.text
        assert "http://" not in page_resp.text and "https://" not in page_resp.text


def test_exchange_parent_row_and_closed_month_protection(tmp_path: Path) -> None:
    db_path = tmp_path / "closed_and_exchange.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    imp = ImportService(db_path)

    calca = inv.register_product(codigo_interno="C1", nome="Calça P", cor="PRETO", tamanho="P")
    inv.add_external_link(tipo_identificador=TipoIdentificadorExterno.ANUNCIO_VARIACAO, produto_id=calca.id, anuncio_id="MLB1", variacao="Preto P")
    inv.record_opening(abertura_em="2026-11-01T08:00:00-03:00", physical_counts=[(calca.id, 10)])

    # Initial Dec sale + close 2026-12
    xlsx_nov = _build_full_vendas_xlsx([
        {
            "N.º de venda": "EX-PARENT",
            "Data de venda": "20 de dezembro de 2026 10:00 hs.",
            "Depósito": "Full",
            "Estado": "Venda com solicitação de alteração",
            "Unidades": "",
            "Receita por produtos (BRL)": 68.76,
            "Tarifa de venda e impostos (BRL)": -8.60,
            "Receita por envio (BRL)": 12.99,
            "Tarifas de envio (BRL)": -21.24,
            "Custo de envio por troca de produto": -7.85,
            "Cancelamentos e reembolsos (BRL)": 21.24,
            "Total (BRL)": 65.30,
            "Forma de entrega": "Mercado Envios Full",
        },
        {
            "N.º de venda": "EX-NEW",
            "Data de venda": "20 de dezembro de 2026 10:00 hs.",
            "Estado": "Troca entregue. Devolução a caminho",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Preço unitário de venda do anúncio (BRL)": 68.76,
        },
        {
            "N.º de venda": "EX-ORIG",
            "Data de venda": "20 de dezembro de 2026 10:00 hs.",
            "Estado": "Devolução a caminho",
            "Pacote de diversos produtos": "Sim",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Preço unitário de venda do anúncio (BRL)": 68.76,
        },
    ])
    report1 = parse_xlsx_bytes(xlsx_nov, filename="dec1.xlsx")
    # Exchange package children must stay receita_produtos_centavos=None (for exchange review)
    assert all(it.receita_produtos_centavos is None for it in report1.items)
    imp.confirm_parsed_report(report1)

    with closing(connect_sqlite(db_path)) as conn:
        finance.ensure_initial_cefml_defaults(conn)
        finance.save_cost(conn, [calca.id], "2026-11-01", "30,00")
        dec = balance(conn, "2026-12")
        # 68.76 - 8.60 + (12.99 - 21.24 - 7.85 = -16.10) + 21.24 (positive shipping reimb credit) = 65.30!
        assert dec["revenue"] == 6876
        assert dec["fees"] == 860 + 1610
        assert dec["credits"] == 2124
        assert dec["ml_net_payout"] == 6530
        finance.record(conn, "2026-12", "close", "Fechado dez")
        conn.commit()

    # Subsequent import covering 2026-12 (modified numbers) MUST NOT mutate closed 2026-12 or mark it stale!
    xlsx_nov2 = _build_full_vendas_xlsx([
        {
            "N.º de venda": "NEW-DEC",
            "Data de venda": "21 de dezembro de 2026 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Receita por produtos (BRL)": 99.00,
            "Tarifa de venda e impostos (BRL)": -10.00,
            "Total (BRL)": 89.00,
            "Forma de entrega": "Correios e pontos de envio",
        },
        {
            "N.º de venda": "JAN-1",
            "Data de venda": "02 de janeiro de 2027 10:00 hs.",
            "Depósito": "Loja",
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Não",
            "Pertence a um kit": "Não",
            "Unidades": 1,
            "SKU": "C1",
            "# de anúncio": "MLB1",
            "Variação": "Preto P",
            "Receita por produtos (BRL)": 75.00,
            "Tarifa de venda e impostos (BRL)": -9.00,
            "Total (BRL)": 66.00,
            "Forma de entrega": "Correios e pontos de envio",
        },
    ])
    report2 = parse_xlsx_bytes(xlsx_nov2, filename="dec_jan.xlsx")
    imp.confirm_parsed_report(report2)

    with closing(connect_sqlite(db_path)) as conn:
        fvb_dec = conn.execute(
            "SELECT * FROM finance_vendas_br WHERE competencia = '2026-12'"
        ).fetchall()
        assert len(fvb_dec) == 1
        assert fvb_dec[0]["chave_financeira"] == "pkg:EX-PARENT"
        assert balance(conn, "2027-01")["ml_net_payout"] == 6600
        # Attempting targeted /financeiro/tarifas import on closed month raises ValueError
        try:
            finance.import_fees(conn, report2, "2026-12")
            raised = False
        except ValueError:
            raised = True
        assert raised


def test_reimport_reconciles_package_total_and_preserves_other_legacy_charges(tmp_path: Path) -> None:
    db_path = tmp_path / "recovery.db"
    migrate_database(db_path)
    inv = InventoryService(db_path)
    inv.record_opening(abertura_em="2026-11-01T08:00:00-03:00", physical_counts=[])
    imp = ImportService(db_path)
    sale_date = "5 de dezembro de 2026 14:00 hs."
    rows = [
        {
            "N.º de venda": "PKG",
            "Data de venda": sale_date,
            "Estado": "Pacote de 2 produtos",
            "Tarifas de envio (BRL)": -10,
            "Total (BRL)": 65,
        },
        {
            "N.º de venda": "CHILD-1",
            "Data de venda": sale_date,
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Unidades": 1,
            "# de anúncio": "MLB1",
            "Receita por produtos (BRL)": 50,
            "Tarifa de venda e impostos (BRL)": -5,
            "Total (BRL)": 45,
        },
        {
            "N.º de venda": "CHILD-2",
            "Data de venda": sale_date,
            "Estado": "Entregue",
            "Pacote de diversos produtos": "Sim",
            "Unidades": 1,
            "# de anúncio": "MLB2",
            "Receita por produtos (BRL)": 30,
            "Tarifa de venda e impostos (BRL)": -3,
        },
        {
            "N.º de venda": "UNKNOWN",
            "Data de venda": sale_date,
            "Estado": "Entregue",
            "Unidades": 1,
            "# de anúncio": "MLB3",
            "Tarifa de venda e impostos (BRL)": -5,
            "Total (BRL)": 20,
        },
    ]
    report = parse_xlsx_bytes(_build_full_vendas_xlsx(rows), filename="vendas.xlsx")
    imp.confirm_parsed_report(report)
    with closing(connect_sqlite(db_path)) as conn:
        conn.execute("DELETE FROM finance_vendas_br")
        conn.executemany(
            """
            INSERT INTO finance_entry(day,kind,description,category,cents,origin)
            VALUES (?, 'fee', 'Tarifa', 'Vendas BR', ?, ?)
            """,
            [
                ("2027-01-01", 1000, "ML:pkg:PKG:envio"),
                ("2026-12-01", 200, "ML:pkg:OUTRO:envio"),
                ("2026-12-01", 300, "complemento-manual"),
            ],
        )
        conn.commit()

    assert not imp.preview_parsed_report(report).ja_importado_identico
    imp.recover_confirmed_vendas_finance(report)
    assert imp.preview_parsed_report(report).ja_importado_identico
    with closing(connect_sqlite(db_path)) as conn:
        dec = balance(conn, "2026-12")
        assert dec["revenue"] == 8000
        assert "revenue" in dec["incomplete"]
        assert dec["fees"] == 2800
        assert dec["credits"] == 0
        assert dec["report_adjustment"] == 2800
        assert dec["ml_net_payout"] == 6500 + 2000 - 200 - 300
        assert balance(conn, "2027-01")["fees"] == 0

    rows[0]["Total (BRL)"] = 61
    corrected = parse_xlsx_bytes(_build_full_vendas_xlsx(rows), filename="corrigida.xlsx")
    imp.confirm_parsed_report(corrected)
    assert imp.preview_parsed_report(report).ja_importado_identico
    imp.recover_confirmed_vendas_finance(report)
    with closing(connect_sqlite(db_path)) as conn:
        assert balance(conn, "2026-12")["ml_net_payout"] == 6100 + 2000 - 200 - 300


def test_partially_priced_package_uses_only_verified_residual(tmp_path):
    path = tmp_path / "partial.db"
    migrate_database(path)
    day = "5 de dezembro de 2026 14:00 hs."
    rows = [
        {"N.º de venda": "PACK", "Data de venda": day, "Estado": "Pacote de 2 produtos",
         "Receita por produtos (BRL)": 90, "Tarifas de envio (BRL)": -10, "Total (BRL)": 80},
        {"N.º de venda": "A", "Data de venda": day, "Estado": "Entregue",
         "Pacote de diversos produtos": "Sim", "Unidades": 1, "# de anúncio": "MLB1",
         "Receita por produtos (BRL)": 50},
        {"N.º de venda": "B", "Data de venda": day, "Estado": "Entregue",
         "Pacote de diversos produtos": "Sim", "Unidades": 2, "# de anúncio": "MLB2"},
    ]
    with closing(connect_sqlite(path)) as conn:
        report = parse_xlsx_bytes(_build_full_vendas_xlsx(rows), filename="parcial.xlsx")
        finance.sync_vendas_br_finance(conn, report)
        b = balance(conn, "2026-12")
        assert b["revenue"] == 9000
        assert b["ml_net_payout"] == 8000
        assert b["report_adjustment"] == 0
        assert sum(ch["units"] for ch in b["by_channel"].values()) == 3


def test_order_sync_cannot_erase_spreadsheet_charges_and_reimport_can_repair(tmp_path):
    from dataclasses import replace

    path = tmp_path / "api.db"
    migrate_database(path)
    report = parse_xlsx_bytes(_build_full_vendas_xlsx([{
        "N.º de venda": "ABC", "Data de venda": "5 de dezembro de 2026 14:00 hs.",
        "Estado": "Entregue", "Unidades": 1, "# de anúncio": "MLB1",
        "Receita por produtos (BRL)": 60, "Tarifa de venda e impostos (BRL)": -10,
        "Total (BRL)": 50,
    }]), filename="vendas.xlsx")
    api = replace(report, nome_arquivo="API_ML_VENDAS_20261224", arquivo_hash="api",
                  data_referencia="2026-12-24T12:00:00-03:00",
                  items=(replace(report.items[0], receita_fonte="API_ML",
                                 tarifa_venda_centavos=None, total_centavos=None),))
    with closing(connect_sqlite(path)) as conn:
        finance.sync_vendas_br_finance(conn, report)
        result = finance.sync_vendas_br_finance(conn, api)
        assert result["rows_changed"] == 0
        assert balance(conn, "2026-12")["ml_net_payout"] == 5000
        # Simulate an older build overwriting the report with an order-only response.
        row_id = conn.execute("""INSERT INTO importacoes
            (tipo, nome_arquivo, arquivo_hash, status, data_referencia, created_at)
            VALUES ('VENDAS_BR', ?, 'api', 'CONFIRMADA', ?, ?)""",
            (api.nome_arquivo, api.data_referencia, api.data_referencia)).lastrowid
        conn.execute("""UPDATE finance_vendas_br SET tarifa_venda_centavos=0,
                      total_centavos=NULL, importacao_id=?""", (row_id,))
        finance.sync_vendas_br_finance(conn, report)
        assert balance(conn, "2026-12")["ml_net_payout"] == 5000


def test_listing_metrics_separate_returned_package_processing_and_exchange(tmp_path):
    from datetime import date
    path = tmp_path / "listings.db"
    migrate_database(path, target_version=12)
    assert migrate_database(path).backup_path.is_file()
    day = "6 de dezembro de 2026 10:00 hs."
    def line(sale, status, **extra):
        return {"N.º de venda": sale, "Data de venda": day, "Estado": status, **extra}

    def child(sale, status, price):
        return line(sale, status, **{"Pacote de diversos produtos": "Sim", "Unidades": 1,
                                     "# de anúncio": "MLB1", "Preço unitário de venda do anúncio (BRL)": price})

    rows = [
        line("P", "Pacote de 2 produtos", **{"Receita por produtos (BRL)": 100,
            "Cancelamentos e reembolsos (BRL)": -80, "Tarifas de envio (BRL)": -20, "Total (BRL)": 0}),
        child("A", "Devolução a caminho", 50), child("B", "Devolução a caminho", 50),
        line("C", "Processando no centro de distribuição", **{"Unidades": 1, "# de anúncio": "MLB2",
            "Preço unitário de venda do anúncio (BRL)": 40, "Receita por produtos (BRL)": 40, "Total (BRL)": 35}),
        line("EX", "Venda com solicitação de alteração", **{"Receita por produtos (BRL)": 60, "Total (BRL)": 50}),
        child("D", "Troca entregue. Devolução finalizada.", 60),
        child("E", "Troca entregue. Devolução finalizada.", 60),
    ]
    report = parse_xlsx_bytes(_build_full_vendas_xlsx(rows), filename="linhas.xlsx")
    with closing(connect_sqlite(path)) as conn:
        finance.sync_vendas_br_finance(conn, report)
        assert finance.sync_vendas_br_finance(conn, report)["rows_changed"] == 0
        ctx = finance.period_page(conn, date(2026,12,6), date(2026,12,6))
        metrics = ctx["listing_metrics"]
        assert (metrics["sales"], metrics["units"], metrics["gross"], metrics["average"]) == (5, 5, 26000, 5200)
        assert ctx["b"]["gross_revenue"] == 20000
        assert ctx["b"]["revenue"] == 10000
        assert ctx["b"]["ml_net_payout"] == 8500
        assert ctx["cost_comparison"] == dict(revenue=6000, units=1, processing=4000, processing_units=1)
