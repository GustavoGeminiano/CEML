"""Spreadsheet inspection and ODS structure parsing via python-calamine."""

from ml_inventory.adapters.spreadsheets.ods_estoque import (
    OdsEstoqueRow,
    OdsEstoqueStructure,
    XlsxHeaderInspection,
    inspect_xlsx_headers,
    parse_ods_estoque,
)

__all__ = [
    "OdsEstoqueRow",
    "OdsEstoqueStructure",
    "XlsxHeaderInspection",
    "inspect_xlsx_headers",
    "parse_ods_estoque",
]
