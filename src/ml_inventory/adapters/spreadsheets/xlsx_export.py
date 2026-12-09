"""OpenPyXL `.xlsx` export for current home stock, active reservations, and open Full shipments."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from ml_inventory.application.replenishment import (
    ReplenishmentPlanResult,
    split_replenishment_lists,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import NivelSeguranca
from ml_inventory.domain.normalization import SAO_PAULO_TZ


def export_stock_workbook_bytes(inv: InventoryService) -> bytes:
    """Build a multi-sheet `.xlsx` report keeping home, transit, and official Full columns separate."""
    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="1F3A5F", end_color="1F3A5F", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    alert_fill = PatternFill(start_color="FDE8E8", end_color="FDE8E8", fill_type="solid")

    # Sheet 1: Estoque Atual
    ws = wb.active
    ws.title = "Estoque Atual"
    generated_at = datetime.now(SAO_PAULO_TZ).strftime("%d/%m/%Y %H:%M")
    dates = inv.get_last_report_dates()
    vendas_info = dates.get("vendas_br")
    full_info = dates.get("estoque_full")
    vendas_txt = vendas_info["data_referencia"] or vendas_info["confirmed_at"] if vendas_info else "Sem importação"
    full_txt = (
        f"{full_info['referencia_em']} ({full_info['abrangencia']})"
        if full_info
        else "Sem importação"
    )

    ws.append([f"Controle de Estoque — Gerado em {generated_at}"])
    ws.append([f"Última importação Vendas BR: {vendas_txt} | Última posição oficial Full: {full_txt}"])
    ws.append([])

    headers = [
        "Código Interno",
        "Nome",
        "Modelo",
        "Cor",
        "Tamanho",
        "Físico em Casa",
        "Reservado (Pedidos)",
        "Avariado (Indisponível)",
        "Disponível em Casa",
        "Em Trânsito (Remessas App)",
        "Full Oficial (Aptas Venda)",
        "Full Não Aptas / Revisão",
        "Full A Caminho (Relatório)",
        "Data Posição Full",
        "Alerta Estoque Negativo",
        "Devoluções em Trânsito",
    ]
    ws.append(headers)
    header_row_idx = ws.max_row
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row_idx, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    overview = inv.list_stock_overview()
    reservations_rows: list[tuple[str, str, str, str, int, str]] = []

    for entry in overview:
        prod = entry["product"]
        bal = entry["balance"]
        full_aptas = entry["full_aptas_venda"]
        full_nao = entry["full_nao_aptas"]
        full_ac = entry["full_a_caminho"]
        full_ref = " / ".join(entry["full_reference_dates"])

        ws.append(
            [
                prod.codigo_interno,
                prod.nome,
                prod.modelo or "",
                prod.cor or "",
                prod.tamanho or "",
                bal.fisico,
                bal.reservado,
                bal.indisponivel,
                bal.disponivel,
                bal.em_transito_full,
                full_aptas if full_aptas is not None else "",
                full_nao if full_nao is not None else "",
                full_ac if full_ac is not None else "",
                full_ref,
                "SIM" if bal.alerta_estoque_negativo else "Não",
                bal.devolucoes_em_transito,
            ]
        )
        if bal.alerta_estoque_negativo:
            for col_idx in range(1, len(headers) + 1):
                ws.cell(row=ws.max_row, column=col_idx).fill = alert_fill

        if bal.reservado > 0:
            for res in inv.list_reserving_orders(prod.id):
                reservations_rows.append(
                    (
                        prod.codigo_interno,
                        prod.nome,
                        str(res["numero_venda"]),
                        str(res["data_venda"]),
                        int(res["quantidade_reservada"]),
                        "Sim" if res["pertence_a_kit"] else "Não",
                    )
                )

    _autosize_columns(ws)

    # Sheet 2: Pedidos Reservando
    ws_res = wb.create_sheet("Pedidos Reservando")
    res_headers = ["Código Produto", "Produto", "N.º da Venda", "Data da Venda", "Qtd. Reservada", "Kit"]
    ws_res.append(res_headers)
    for col_idx in range(1, len(res_headers) + 1):
        cell = ws_res.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
    for row_data in reservations_rows:
        ws_res.append(list(row_data))
    _autosize_columns(ws_res)

    # Sheet 3: Remessas em Aberto
    ws_rem = wb.create_sheet("Remessas em Aberto")
    rem_headers = [
        "Código Remessa",
        "Status",
        "Enviada em",
        "Código Produto",
        "Produto",
        "Código ML",
        "Enviada",
        "Recebida Full",
        "Retornada Loja",
        "Perdida",
        "Pendente Trânsito",
    ]
    ws_rem.append(rem_headers)
    for col_idx in range(1, len(rem_headers) + 1):
        cell = ws_rem.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font

    for rem in inv.list_shipments(status_filter="ABERTAS"):
        detail = inv.get_shipment_detail(rem.id)
        for item in detail["items"]:
            ws_rem.append(
                [
                    rem.codigo,
                    rem.status.value,
                    rem.enviada_em,
                    item["codigo_interno"],
                    item["produto_nome"],
                    item["codigo_ml"] or "",
                    int(item["quantidade_enviada"]),
                    int(item["quantidade_recebida"]),
                    int(item["quantidade_retornada"]),
                    int(item["quantidade_perdida"]),
                    int(item["quantidade_pendente"]),
                ]
            )
    _autosize_columns(ws_rem)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_replenishment_workbook_bytes(plan: ReplenishmentPlanResult) -> bytes:
    """Build a 2-sheet `.xlsx` report with the exact `Enviar ao Full` and `Comprar para Casa` lists."""
    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="1F3A5F", end_color="1F3A5F", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    alert_fill = PatternFill(start_color="FDE8E8", end_color="FDE8E8", fill_type="solid")

    generated_at = datetime.now(SAO_PAULO_TZ).strftime("%d/%m/%Y %H:%M")
    nivel_label = (
        "Mais seguro"
        if plan.nivel_seguranca == NivelSeguranca.CONSERVADOR
        else "Normal"
    )
    enviar_full, comprar_casa = split_replenishment_lists(plan)

    # Sheet 1: Enviar ao Full
    ws_full = wb.active
    ws_full.title = "Enviar ao Full"
    ws_full.append([f"Planejar Reposição — Enviar ao Full — Gerado em {generated_at}"])
    ws_full.append(
        [
            f"Cobertura: {plan.horizonte_semanas} semana(s) ({plan.horizonte_dias} dias) | "
            f"Proteção: {nivel_label} | Data referência: {plan.data_referencia.strftime('%d/%m/%Y')}"
        ]
    )
    ws_full.append([])

    full_headers = [
        "Código Interno",
        "Peça",
        "Modelo",
        "Cor",
        "Tamanho",
        "Full + Trânsito",
        "Full Aptas",
        "Trânsito Full",
        "Precisa",
        "Enviar Hoje (limitado à Casa)",
        "Casa Livre",
        "Falta",
        "Risco de Faltar Antes da Chegada",
        "Divergência de Trânsito",
        "Por quê?",
    ]
    ws_full.append(full_headers)
    full_header_row = ws_full.max_row
    for col_idx in range(1, len(full_headers) + 1):
        cell = ws_full.cell(row=full_header_row, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for item in enviar_full:
        ws_full.append(
            [
                item.codigo_interno,
                item.nome,
                item.modelo or "",
                item.cor or "",
                item.tamanho or "",
                item.full_aptas + item.transito_full_reconciliado,
                item.full_aptas,
                item.transito_full_reconciliado,
                item.necessidade_full,
                item.enviar_hoje,
                item.casa_disponivel_livre,
                item.falta_para_completar_full,
                "Risco de faltar antes da chegada" if item.risco_ruptura_antes_chegada else "Não",
                "SIM" if item.divergencia_transito_full else "Não",
                item.frase_envio,
            ]
        )
        ws_full.cell(row=ws_full.max_row, column=len(full_headers)).alignment = Alignment(wrap_text=True)
        ws_full.row_dimensions[ws_full.max_row].height = 42
        if item.risco_ruptura_antes_chegada:
            for col_idx in range(1, len(full_headers) + 1):
                ws_full.cell(row=ws_full.max_row, column=col_idx).fill = alert_fill

    ws_full.freeze_panes = f"A{full_header_row + 1}"
    ws_full.auto_filter.ref = f"A{full_header_row}:{ws_full.cell(ws_full.max_row, ws_full.max_column).coordinate}"
    _autosize_columns(ws_full)

    # Sheet 2: Comprar para Casa
    ws_buy = wb.create_sheet("Comprar para Casa")
    ws_buy.append([f"Planejar Reposição — Comprar para Casa — Gerado em {generated_at}"])
    ws_buy.append(
        [
            f"Cobertura: {plan.horizonte_semanas} semana(s) ({plan.horizonte_dias} dias) | "
            f"Proteção: {nivel_label} | Data referência: {plan.data_referencia.strftime('%d/%m/%Y')}"
        ]
    )
    ws_buy.append([])

    buy_headers = [
        "Código Interno",
        "Peça",
        "Modelo",
        "Cor",
        "Tamanho",
        "Estoque da Rede",
        "Casa Disponível",
        "Full Aptas",
        "Trânsito Full",
        "Compras a Caminho Abatidas",
        "Alvo da Rede",
        "Sugestão",
        "Por quê?",
    ]
    ws_buy.append(buy_headers)
    buy_header_row = ws_buy.max_row
    for col_idx in range(1, len(buy_headers) + 1):
        cell = ws_buy.cell(row=buy_header_row, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for item in comprar_casa:
        ws_buy.append(
            [
                item.codigo_interno,
                item.nome,
                item.modelo or "",
                item.cor or "",
                item.tamanho or "",
                item.estoque_da_rede,
                item.casa_disponivel,
                item.full_aptas,
                item.transito_full_reconciliado,
                item.compras_em_caminho,
                item.alvo_echelon_compra,
                item.sugestao_compra,
                item.frase_compra,
            ]
        )

        ws_buy.cell(row=ws_buy.max_row, column=len(buy_headers)).alignment = Alignment(wrap_text=True)
        ws_buy.row_dimensions[ws_buy.max_row].height = 42

    ws_buy.freeze_panes = f"A{buy_header_row + 1}"
    ws_buy.auto_filter.ref = f"A{buy_header_row}:{ws_buy.cell(ws_buy.max_row, ws_buy.max_column).coordinate}"
    _autosize_columns(ws_buy)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _autosize_columns(ws: openpyxl.worksheet.worksheet.Worksheet) -> None:
    for col in ws.columns:
        col_letter = openpyxl.utils.get_column_letter(col[0].column)
        max_len = 0
        for cell in col:
            if cell.data_type == "f":
                cell.data_type = "s"
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 45)
