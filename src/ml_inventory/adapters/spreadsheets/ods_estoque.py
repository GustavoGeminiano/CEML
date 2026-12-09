"""python-calamine readers for ODS ESTOQUE structure and XLSX header readiness."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from python_calamine import CalamineWorkbook

from ml_inventory.domain.errors import BootstrapError
from ml_inventory.domain.normalization import normalize_whitespace

_HEADER_FIRST_CELLS = {"SKU", "PRODUTO", "ITEM", "PECA", "PEÇA"}
_SUBTOTAL_MARKERS = {"TOTAL", "TT ESTQ", "SUBTOTAL", "VALOR", "RESUMO"}


@dataclass(frozen=True)
class OdsEstoqueRow:
    """Structural catalog row extracted from an ODS `ESTOQUE` sheet (no balances)."""

    row_number: int  # 1-based spreadsheet row number
    block_id: str
    label: str
    is_duplicate_label: bool
    occurrence: int


@dataclass(frozen=True)
class OdsEstoqueStructure:
    """Structural parse result for an ODS `ESTOQUE` sheet (no numeric balances)."""

    sheet_name: str
    total_raw_rows: int
    blocks: tuple[str, ...]
    rows: tuple[OdsEstoqueRow, ...]
    skipped_header_rows: tuple[int, ...]
    skipped_subtotal_rows: tuple[int, ...]
    duplicate_labels: tuple[str, ...]


@dataclass(frozen=True)
class XlsxHeaderInspection:
    """Structural header validation result for XLSX reports (no data rows read)."""

    report_kind: str
    sheet_name: str
    total_rows: int
    matched_headers: tuple[str, ...]
    missing_headers: tuple[str, ...]
    is_valid: bool


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return ""
    return normalize_whitespace(str(value))


def _row_has_subtotal_marker(row: list[Any]) -> bool:
    for cell in row:
        text = _cell_str(cell).upper()
        if not text:
            continue
        if text in _SUBTOTAL_MARKERS or text.startswith("TOTAL ") or text.startswith("SUBTOTAL"):
            return True
    return False


def _is_header_row(row: list[Any]) -> bool:
    first = _cell_str(row[0]).upper() if row else ""
    if first in _HEADER_FIRST_CELLS:
        # Confirm by checking common header neighbor cells or standalone SKU header
        neighbors = {_cell_str(c).upper() for c in row[1:7] if _cell_str(c)}
        if first == "SKU" or bool(neighbors & {"LOJA", "FULL", "TRANS FULL", "TOTAL", "COMPRAR"}):
            return True
    return False


def parse_ods_estoque(
    ods_path: str | Path,
    *,
    sheet_name: str = "ESTOQUE",
) -> OdsEstoqueStructure:
    """Parse structural blocks and labels from an ODS `ESTOQUE` sheet via `python-calamine`.

    Handles repeated blocks, repeated header rows, subtotal/summary rows, and duplicate
    labels while strictly ignoring all numeric stock balance columns.
    """
    path = Path(ods_path)
    if not path.exists():
        raise BootstrapError(f"ODS file not found: {path}")

    wb = CalamineWorkbook.from_path(str(path))
    if sheet_name not in wb.sheet_names:
        raise BootstrapError(
            f"Sheet {sheet_name!r} not found in {path.name}. Available sheets: {wb.sheet_names}"
        )

    raw_rows = wb.get_sheet_by_name(sheet_name).to_python()
    skipped_headers: list[int] = []
    skipped_subtotals: list[int] = []
    blocks: list[str] = []
    parsed: list[tuple[int, str, str]] = []

    current_block_num = 0
    in_block = False

    for idx, row in enumerate(raw_rows):
        row_num = idx + 1
        if not row or all(c in ("", None) for c in row):
            in_block = False
            continue

        if _is_header_row(row):
            skipped_headers.append(row_num)
            in_block = False
            continue

        first_str = _cell_str(row[0])
        if not first_str or _row_has_subtotal_marker(row):
            skipped_subtotals.append(row_num)
            in_block = False
            continue

        if not in_block:
            current_block_num += 1
            block_id = f"block_{current_block_num}"
            blocks.append(block_id)
            in_block = True
        else:
            block_id = f"block_{current_block_num}"

        parsed.append((row_num, block_id, first_str))

    label_counts: dict[str, int] = {}
    for _, _, label in parsed:
        label_counts[label] = label_counts.get(label, 0) + 1

    seen_occurrence: dict[str, int] = {}
    final_rows: list[OdsEstoqueRow] = []
    for row_num, block_id, label in parsed:
        occ = seen_occurrence.get(label, 0) + 1
        seen_occurrence[label] = occ
        final_rows.append(
            OdsEstoqueRow(
                row_number=row_num,
                block_id=block_id,
                label=label,
                is_duplicate_label=label_counts[label] > 1,
                occurrence=occ,
            )
        )

    dups = tuple(sorted(lbl for lbl, count in label_counts.items() if count > 1))
    return OdsEstoqueStructure(
        sheet_name=sheet_name,
        total_raw_rows=len(raw_rows),
        blocks=tuple(blocks),
        rows=tuple(final_rows),
        skipped_header_rows=tuple(skipped_headers),
        skipped_subtotal_rows=tuple(skipped_subtotals),
        duplicate_labels=dups,
    )


_VENDAS_BR_REQUIRED_HEADERS = (
    "N.º de venda",
    "Data de venda",
    "Depósito",
    "Estado",
    "Pacote de diversos produtos",
    "Pertence a um kit",
    "Unidades",
    "SKU",
    "# de anúncio",
    "Variação",
)

_FULL_RESUMO_REQUIRED_HEADERS = (
    "Código ML",
    "SKU",
    "Anúncios com este produto",
    "Entrada pendente",
    "Em transferência",
    "Devolvidas pelo comprador",
    "Aptas para venda",
    "Não aptas para venda",
    "Temporariamente não aptas para venda",
)


def inspect_xlsx_headers(xlsx_path: str | Path) -> XlsxHeaderInspection:
    """Inspect only sheet names and header rows of a `Vendas BR` or `Estoque Geral Full` XLSX.

    Does not extract, print, or persist any data rows.
    """
    path = Path(xlsx_path)
    if not path.exists():
        raise BootstrapError(f"XLSX file not found: {path}")

    wb = CalamineWorkbook.from_path(str(path))
    if "Vendas BR" in wb.sheet_names:
        sheet = "Vendas BR"
        required = _VENDAS_BR_REQUIRED_HEADERS
        kind = "VENDAS_BR"
        header_limit = 8
    elif "Resumo" in wb.sheet_names:
        sheet = "Resumo"
        required = _FULL_RESUMO_REQUIRED_HEADERS
        kind = "ESTOQUE_FULL"
        header_limit = 12
    else:
        return XlsxHeaderInspection(
            report_kind="UNKNOWN",
            sheet_name=wb.sheet_names[0] if wb.sheet_names else "",
            total_rows=0,
            matched_headers=(),
            missing_headers=(),
            is_valid=False,
        )

    rows = wb.get_sheet_by_name(sheet).to_python()
    header_tokens: set[str] = set()
    for row in rows[:header_limit]:
        for cell in row:
            if isinstance(cell, str) and cell.strip():
                first_line = normalize_whitespace(cell.strip().splitlines()[0])
                if first_line:
                    header_tokens.add(first_line)

    matched = tuple(h for h in required if h in header_tokens)
    missing = tuple(h for h in required if h not in header_tokens)
    return XlsxHeaderInspection(
        report_kind=kind,
        sheet_name=sheet,
        total_rows=len(rows),
        matched_headers=matched,
        missing_headers=missing,
        is_valid=len(missing) == 0,
    )
