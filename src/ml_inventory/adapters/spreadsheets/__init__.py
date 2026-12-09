"""Spreadsheet inspection and parsing via python-calamine."""

from ml_inventory.adapters.spreadsheets.ods_estoque import (
    OdsEstoqueRow,
    OdsEstoqueStructure,
    parse_ods_estoque,
)
from ml_inventory.adapters.spreadsheets.xlsx_reports import (
    XlsxHeaderInspection,
    detect_xlsx_report_kind,
    inspect_xlsx_headers,
    parse_estoque_full_xlsx,
    parse_vendas_br_xlsx,
    parse_xlsx_report,
)

__all__ = [
    "OdsEstoqueRow",
    "OdsEstoqueStructure",
    "XlsxHeaderInspection",
    "detect_xlsx_report_kind",
    "inspect_xlsx_headers",
    "parse_estoque_full_xlsx",
    "parse_ods_estoque",
    "parse_vendas_br_xlsx",
    "parse_xlsx_report",
]
