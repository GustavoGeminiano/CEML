"""python-calamine readers and header auto-detection for Mercado Livre XLSX reports."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
from typing import Any

from python_calamine import CalamineWorkbook

from ml_inventory.domain.enums import CanalLogistico, EstadoEstoqueItem, TipoImportacao
from ml_inventory.domain.errors import DuplicateError, SpreadsheetParseError, ValidationError
from ml_inventory.domain.models import (
    FullPositionEntry,
    ParsedEstoqueFullReport,
    ParsedVendasBrPackageFinance,
    ParsedVendasBrReport,
    ParsedVendasBrRow,
)
from ml_inventory.domain.normalization import (
    format_iso_sao_paulo,
    format_portuguese_datetime_sao_paulo,
    normalize_code,
    normalize_variation,
    normalize_whitespace,
    parse_portuguese_sale_event,
    strip_accents,
)
from ml_inventory.domain.rules import (
    classify_vendas_br_channel,
    classify_vendas_br_status,
)

VENDAS_BR_REQUIRED_HEADERS: tuple[str, ...] = (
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

FULL_RESUMO_REQUIRED_HEADERS: tuple[str, ...] = (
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

_PACKAGE_HEADER_RE = re.compile(
    r"^pacote\s+de\s+(\d+)\s+produtos?(?:\s+com\s+(\d+)\s+altera(?:cao|coes))?$"
)
_EXCHANGE_HEADER = "venda com solicitacao de alteracao"
_INCOMPLETE_EXPORT_MARKER = "nao foi possivel exibir alguns dados"
_INCOMPLETE_EXPORT_WARNING = (
    "O Mercado Livre informou que alguns dados não foram exibidos. "
    "Gere novamente a planilha de vendas para conferir a cobertura do período."
)
_EXCHANGE_REVIEW_REASON = (
    "Troca requer conferência no Mercado Livre. Confira a venda original, "
    "o envio da substituição e o destino da devolução antes de registrar as unidades."
)
_VENDAS_REPORT_DATE_RE = re.compile(r"status\s+das\s+suas\s+vendas\s+em\s+(.+)$", re.IGNORECASE)
_FULL_UPDATED_DATE_RE = re.compile(r"atualizado\s+em\s+(.+)$", re.IGNORECASE)

_PII_SECTION_NAMES = {"faturamento ao comprador", "compradores"}
_PII_COLUMN_NAMES = {
    "nf-e em anexo",
    "dados pessoais ou da empresa",
    "tipo e numero do documento",
    "endereco",
    "tipo de contribuinte",
    "inscricao estadual",
    "comprador",
    "negocio",
    "cpf",
    "cidade",
    "cep",
    "pais",
    "numero de rastreamento",
    "url de acompanhamento",
    "identificador do envio",
}


@dataclass(frozen=True)
class XlsxHeaderInspection:
    """Structural header validation result for XLSX reports (no data rows read)."""

    report_kind: str
    sheet_name: str
    total_rows: int
    matched_headers: tuple[str, ...]
    missing_headers: tuple[str, ...]
    is_valid: bool


@dataclass
class _PackageContext:
    pacote_id: str
    data_venda: str
    canal: CanalLogistico | None
    shipped_iso: str | None
    delivered_iso: str | None
    remaining: int
    exchange_rows_remaining: int = 0
    has_exchanges: bool = False
    original_sale_date: str | None = None

    def accepts(
        self, *, flag: bool | None, sale_date: str, status: str, has_own_logistics: bool
    ) -> bool:
        if flag is False:
            return False
        if self.exchange_rows_remaining:
            if flag is not True:
                return False
            if self.exchange_rows_remaining % 2 == 0:
                return status.startswith("troca") and (
                    sale_date == self.data_venda or (self.original_sale_date is not None and not has_own_logistics)
                )
            return sale_date <= self.data_venda and (
                status.startswith("troca") or (not has_own_logistics and status.startswith(("devol", "venda entregue")))
            )

        anchor = self.original_sale_date or self.data_venda
        # Sales inside a package can straddle a minute in the export.
        distance = abs(datetime.fromisoformat(sale_date) - datetime.fromisoformat(anchor))
        return distance.total_seconds() <= 60 and (flag is True or not has_own_logistics)


def _header_token(cell: Any) -> str:
    if not isinstance(cell, str):
        return ""
    stripped = cell.strip()
    if not stripped:
        return ""
    return normalize_whitespace(stripped.splitlines()[0])


def _clean_text(cell: Any) -> str:
    if cell is None:
        return ""
    if isinstance(cell, bool):
        return str(cell)
    if isinstance(cell, int):
        return str(cell)
    if isinstance(cell, float):
        if cell.is_integer():
            return str(int(cell))
        return str(cell)
    return normalize_whitespace(str(cell))


def _parse_int_cell(cell: Any, *, allow_blank_as_zero: bool = False, field_name: str, row_num: int) -> int:
    if cell is None or (isinstance(cell, str) and not normalize_whitespace(cell)):
        if allow_blank_as_zero:
            return 0
        raise SpreadsheetParseError(f"Linha {row_num}: campo numérico obrigatório ausente ({field_name}).")
    if isinstance(cell, bool):
        raise SpreadsheetParseError(f"Linha {row_num}: valor numérico inválido ({field_name}).")
    if isinstance(cell, int):
        val = cell
    elif isinstance(cell, float):
        if not cell.is_integer():
            raise SpreadsheetParseError(f"Linha {row_num}: valor decimal não inteiro ({field_name}).")
        val = int(cell)
    elif isinstance(cell, str):
        text = normalize_whitespace(cell)
        if text in {"-", "N/A"} and allow_blank_as_zero:
            return 0
        try:
            num = float(text.replace(",", "."))
        except ValueError as exc:
            raise SpreadsheetParseError(f"Linha {row_num}: valor numérico inválido ({field_name}).") from exc
        if not num.is_integer():
            raise SpreadsheetParseError(f"Linha {row_num}: valor decimal não inteiro ({field_name}).")
        val = int(num)
    else:
        raise SpreadsheetParseError(f"Linha {row_num}: tipo numérico não suportado ({field_name}).")

    if val < 0:
        raise SpreadsheetParseError(f"Linha {row_num}: valor negativo não permitido ({field_name}).")
    return val


def _parse_sim_nao(value: str) -> bool | None:
    fold = strip_accents(normalize_whitespace(value)).casefold()
    if not fold:
        return None
    if fold in {"sim", "yes", "true", "1"}:
        return True
    if fold in {"nao", "no", "false", "0"}:
        return False
    return None


def _collect_header_tokens(rows: list[list[Any]], limit: int) -> set[str]:
    tokens: set[str] = set()
    for row in rows[:limit]:
        for cell in row:
            tok = _header_token(cell)
            if tok:
                tokens.add(tok)
    return tokens


def _match_headers(
    tokens: set[str], required: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    matched = tuple(h for h in required if h in tokens)
    missing = tuple(h for h in required if h not in tokens)
    return matched, missing


def _open_calamine_bytes(content: bytes) -> tuple[CalamineWorkbook, str]:
    if not content:
        raise SpreadsheetParseError("Arquivo XLSX vazio.")
    try:
        wb = CalamineWorkbook.from_filelike(BytesIO(content))
    except Exception as exc:
        raise SpreadsheetParseError("Falha ao abrir arquivo XLSX.") from exc
    if not wb.sheet_names:
        raise SpreadsheetParseError("Arquivo XLSX sem abas.")
    return wb, hashlib.sha256(content).hexdigest()


def _open_calamine(xlsx_path: str | Path) -> tuple[Path, CalamineWorkbook, str]:
    path = Path(xlsx_path)
    try:
        content = path.read_bytes()
    except FileNotFoundError as exc:
        raise SpreadsheetParseError("Arquivo XLSX não encontrado.") from exc
    except OSError as exc:
        raise SpreadsheetParseError("Falha ao ler arquivo XLSX.") from exc
    wb, digest = _open_calamine_bytes(content)
    return path, wb, digest


def inspect_xlsx_bytes(content: bytes) -> XlsxHeaderInspection:
    """Inspect an uploaded workbook without requiring a stock reference date."""
    wb, _ = _open_calamine_bytes(content)
    return _inspect_workbook(wb)


def inspect_xlsx_headers(xlsx_path: str | Path) -> XlsxHeaderInspection:
    """Auto-detect and validate XLSX header structure via `python-calamine` without reading data."""
    _, wb, _ = _open_calamine(xlsx_path)
    return _inspect_workbook(wb)


def _inspect_workbook(wb: CalamineWorkbook) -> XlsxHeaderInspection:
    # Prioritized sheet order for fast detection, falling back to scanning all sheets by header
    ordered_sheets = sorted(
        wb.sheet_names,
        key=lambda s: (0 if s == "Vendas BR" else 1 if s == "Resumo" else 2),
    )

    best_partial: XlsxHeaderInspection | None = None
    for sheet in ordered_sheets:
        rows = wb.get_sheet_by_name(sheet).to_python()

        v_tokens = _collect_header_tokens(rows, 10)
        v_matched, v_missing = _match_headers(v_tokens, VENDAS_BR_REQUIRED_HEADERS)
        if not v_missing:
            return XlsxHeaderInspection(
                report_kind=TipoImportacao.VENDAS_BR.value,
                sheet_name=sheet,
                total_rows=len(rows),
                matched_headers=v_matched,
                missing_headers=(),
                is_valid=True,
            )

        f_tokens = _collect_header_tokens(rows, 14)
        f_matched, f_missing = _match_headers(f_tokens, FULL_RESUMO_REQUIRED_HEADERS)
        if not f_missing:
            return XlsxHeaderInspection(
                report_kind=TipoImportacao.ESTOQUE_FULL.value,
                sheet_name=sheet,
                total_rows=len(rows),
                matched_headers=f_matched,
                missing_headers=(),
                is_valid=True,
            )

        if sheet == "Vendas BR" or len(v_matched) >= 4:
            best_partial = XlsxHeaderInspection(
                report_kind=TipoImportacao.VENDAS_BR.value,
                sheet_name=sheet,
                total_rows=len(rows),
                matched_headers=v_matched,
                missing_headers=v_missing,
                is_valid=False,
            )
        elif (sheet == "Resumo" and ("Código ML" in f_tokens or "Aptas para venda" in f_tokens)) or len(f_matched) >= 4:
            if best_partial is None:
                best_partial = XlsxHeaderInspection(
                    report_kind=TipoImportacao.ESTOQUE_FULL.value,
                    sheet_name=sheet,
                    total_rows=len(rows),
                    matched_headers=f_matched,
                    missing_headers=f_missing,
                    is_valid=False,
                )

    if best_partial is not None:
        return best_partial

    first_sheet = wb.sheet_names[0]
    return XlsxHeaderInspection(
        report_kind="UNKNOWN",
        sheet_name=first_sheet,
        total_rows=len(wb.get_sheet_by_name(first_sheet).to_python()),
        matched_headers=(),
        missing_headers=(),
        is_valid=False,
    )


def detect_xlsx_report_kind(xlsx_path: str | Path) -> tuple[TipoImportacao, str]:
    """Return `(TipoImportacao, sheet_name)` or raise `SpreadsheetParseError` on invalid headers."""
    _, wb, _ = _open_calamine(xlsx_path)
    return _detect_report_kind(wb)


def _detect_report_kind(wb: CalamineWorkbook) -> tuple[TipoImportacao, str]:
    info = _inspect_workbook(wb)
    if not info.is_valid or info.report_kind not in (
        TipoImportacao.VENDAS_BR.value,
        TipoImportacao.ESTOQUE_FULL.value,
    ):
        missing_desc = f" Cabeçalhos ausentes: {', '.join(info.missing_headers)}." if info.missing_headers else ""
        raise SpreadsheetParseError(
            f"Planilha XLSX não reconhecida como Vendas BR ou Estoque Geral Full.{missing_desc}"
        )
    return TipoImportacao(info.report_kind), info.sheet_name


def _find_vendas_br_header_row(rows: list[list[Any]]) -> int:
    for idx, row in enumerate(rows[:15]):
        tokens = {_header_token(cell) for cell in row if _header_token(cell)}
        if all(req in tokens for req in VENDAS_BR_REQUIRED_HEADERS):
            return idx
    raise SpreadsheetParseError("Cabeçalho obrigatório do relatório Vendas BR não encontrado.")


def parse_brl_cents(value: Any, *, quantity: int = 1) -> int | None:
    """Convert a BRL amount to exact cents, tolerating binary float noise from Excel."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        try:
            scaled = Decimal(str(value)) * quantity * 100
            if not scaled.is_finite():
                return None
            rounded = scaled.to_integral_value(rounding=ROUND_HALF_UP)
            if abs(scaled - rounded) < Decimal("1e-4") and 0 <= rounded <= 2**63 - 1:
                return int(rounded)
        except InvalidOperation:
            pass
        return None
    raw = str(value).replace("R$", "").strip()
    if not raw:
        return None
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        cents = Decimal(raw) * quantity * 100
        if cents.is_finite() and 0 <= cents <= 2**63 - 1 and cents == cents.to_integral_value():
            return int(cents)
    except InvalidOperation:
        pass
    return None


def _signed_brl_cents(value: Any) -> int | None:
    """Parse a signed BRL amount (negative debit, zero, or positive credit) into exact cents."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        try:
            scaled = Decimal(str(value)) * 100
            if not scaled.is_finite():
                return None
            rounded = scaled.to_integral_value(rounding=ROUND_HALF_UP)
            if abs(scaled - rounded) < Decimal("1e-4") and abs(rounded) <= 2**63 - 1:
                return int(rounded)
        except InvalidOperation:
            pass
        return None
    if isinstance(value, int):
        cents = Decimal(value) * 100
        return int(cents) if abs(cents) <= 2**63 - 1 else None
    raw = str(value).replace("R$", "").strip()
    if not raw:
        return None
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        cents = Decimal(raw) * 100
        if cents.is_finite() and abs(cents) <= 2**63 - 1 and cents == cents.to_integral_value():
            return int(cents)
    except InvalidOperation:
        pass
    return None


def _sum_optional_signed_cents(*vals: int | None) -> int | None:
    present = [v for v in vals if v is not None]
    return sum(present) if present else None


def _extract_vendas_br_money(row: list[Any], col_map: dict[str, int]) -> dict[str, int | None]:
    """Extract all monetary columns from a `Vendas BR` row as signed cents."""
    raw_rec_prod = _signed_brl_cents(_cell_at(row, col_map.get("receita_produtos")))
    receita_produtos = raw_rec_prod if raw_rec_prod is not None and raw_rec_prod >= 0 else None
    acrescimo_liquido = _sum_optional_signed_cents(
        _signed_brl_cents(_cell_at(row, col_map.get("receita_acrescimo"))),
        _signed_brl_cents(_cell_at(row, col_map.get("taxa_parcelamento"))),
    )
    tarifa_venda = _signed_brl_cents(_cell_at(row, col_map.get("tarifa de venda e impostos (brl)")))
    receita_envio = _signed_brl_cents(_cell_at(row, col_map.get("receita_envio")))
    tarifa_envio = _sum_optional_signed_cents(
        _signed_brl_cents(_cell_at(row, col_map.get("tarifas de envio (brl)"))),
        _signed_brl_cents(_cell_at(row, col_map.get("custo_envio_troca"))),
        _signed_brl_cents(_cell_at(row, col_map.get("custo_envio_medidas_decl"))),
        _signed_brl_cents(_cell_at(row, col_map.get("custo_envio_medidas_dif"))),
    )
    descontos_bonus = _signed_brl_cents(_cell_at(row, col_map.get("descontos_bonus")))
    reembolso = _signed_brl_cents(_cell_at(row, col_map.get("cancelamentos_reembolsos")))
    total_brl = _signed_brl_cents(_cell_at(row, col_map.get("total_brl")))
    preco_unitario = parse_brl_cents(_cell_at(row, col_map.get("preco_unitario")))
    return {
        "receita_produtos": receita_produtos,
        "acrescimo_liquido": acrescimo_liquido,
        "tarifa_venda": tarifa_venda,
        "receita_envio": receita_envio,
        "tarifa_envio": tarifa_envio,
        "descontos_bonus": descontos_bonus,
        "reembolso": reembolso,
        "total_brl": total_brl,
        "preco_unitario": preco_unitario,
    }


def _billing_month(value):
    months = "janeiro fevereiro marco abril maio junho julho agosto setembro outubro novembro dezembro".split()
    parts = strip_accents(str(value)).lower().split()
    if len(parts) == 2 and parts[0] in months and len(parts[1]) == 4 and parts[1].isdigit():
        return f"{parts[1]}-{months.index(parts[0]) + 1:02d}"
    return None


def _map_vendas_br_columns(rows: list[list[Any]], header_idx: int) -> dict[str, int]:
    header_row = rows[header_idx]
    group_row = rows[header_idx - 1] if header_idx > 0 else []

    sections_present = any(_header_token(c) for c in group_row)
    col_section: dict[int, str] = {}
    if sections_present:
        current_section = "vendas"
        for col_idx in range(len(header_row)):
            grp = _header_token(group_row[col_idx]) if col_idx < len(group_row) else ""
            if grp:
                current_section = strip_accents(grp).casefold()
            col_section[col_idx] = current_section

    col_map: dict[str, int] = {}
    seen_counts: dict[str, int] = {}

    for col_idx, raw_header in enumerate(header_row):
        tok = _header_token(raw_header)
        if not tok:
            continue
        tok_fold = strip_accents(tok).casefold()
        section = col_section.get(col_idx, "")

        # Strictly skip PII & tracking columns so they are never read into payloads or errors
        if section in _PII_SECTION_NAMES or tok_fold in _PII_COLUMN_NAMES:
            continue

        occ = seen_counts.get(tok_fold, 0) + 1
        seen_counts[tok_fold] = occ

        if tok_fold == "n.º de venda" or tok_fold == "n.o de venda":
            col_map["numero_venda"] = col_idx
        elif tok_fold == "data de venda":
            col_map["data_venda"] = col_idx
        elif tok_fold == "deposito":
            col_map["deposito"] = col_idx
        elif tok_fold == "estado" and (not sections_present or section == "vendas"):
            col_map.setdefault("estado", col_idx)
        elif tok_fold == "descricao do status":
            col_map["descricao_status"] = col_idx
        elif tok_fold == "receita por produtos (brl)":
            col_map["receita_produtos"] = col_idx
        elif tok_fold.startswith("receita por acrescimo no preco"):
            col_map["receita_acrescimo"] = col_idx
        elif tok_fold.startswith("taxa de parcelamento equivalente ao acrescimo"):
            col_map["taxa_parcelamento"] = col_idx
        elif tok_fold in ("tarifa de venda e impostos (brl)", "tarifas de envio (brl)", "mes de faturamento das suas tarifas"):
            col_map[tok_fold] = col_idx
        elif tok_fold == "receita por envio (brl)":
            col_map["receita_envio"] = col_idx
        elif tok_fold == "custo de envio por troca de produto":
            col_map["custo_envio_troca"] = col_idx
        elif tok_fold == "custo de envio com base nas medidas e peso declarados":
            col_map["custo_envio_medidas_decl"] = col_idx
        elif tok_fold == "custo por diferencas nas medidas e no peso do pacote":
            col_map["custo_envio_medidas_dif"] = col_idx
        elif tok_fold.startswith("descontos e bonus"):
            col_map["descontos_bonus"] = col_idx
        elif tok_fold == "cancelamentos e reembolsos (brl)":
            col_map["cancelamentos_reembolsos"] = col_idx
        elif tok_fold == "total (brl)":
            col_map["total_brl"] = col_idx
        elif tok_fold == "preco unitario de venda do anuncio (brl)":
            col_map["preco_unitario"] = col_idx
        elif tok_fold == "pacote de diversos produtos":
            col_map["pacote_diversos"] = col_idx
        elif tok_fold == "pertence a um kit":
            col_map["pertence_kit"] = col_idx
        elif tok_fold == "unidades":
            if (sections_present and section == "vendas") or (not sections_present and occ == 1):
                col_map.setdefault("unidades", col_idx)
            elif (sections_present and section == "devolucoes") or (not sections_present and occ == 2):
                col_map.setdefault("dev_unidades", col_idx)
        elif tok_fold == "sku":
            col_map["sku"] = col_idx
        elif tok_fold == "# de anuncio":
            col_map["anuncio_id"] = col_idx
        elif tok_fold == "titulo do anuncio":
            col_map["titulo_anuncio"] = col_idx
        elif tok_fold == "variacao":
            col_map["variacao"] = col_idx
        elif tok_fold == "forma de entrega":
            if (sections_present and section == "envios") or (not sections_present and occ == 1):
                col_map.setdefault("envio_forma_entrega", col_idx)
            elif (sections_present and section == "devolucoes") or (not sections_present and occ == 2):
                col_map.setdefault("dev_forma_entrega", col_idx)
        elif tok_fold == "data a caminho":
            if (sections_present and section == "envios") or (not sections_present and occ == 1):
                col_map.setdefault("envio_data_a_caminho", col_idx)
            elif (sections_present and section == "devolucoes") or (not sections_present and occ == 2):
                col_map.setdefault("dev_data_a_caminho", col_idx)
        elif tok_fold == "data de entrega":
            if (sections_present and section == "envios") or (not sections_present and occ == 1):
                col_map.setdefault("envio_data_entrega", col_idx)
            elif (sections_present and section == "devolucoes") or (not sections_present and occ == 2):
                col_map.setdefault("dev_data_entrega", col_idx)
        elif tok_fold == "revisado pelo mercado livre":
            col_map["dev_revisado"] = col_idx
        elif tok_fold == "data de revisao":
            col_map["dev_data_revisao"] = col_idx
        elif tok_fold == "resultado":
            col_map["dev_resultado"] = col_idx
        elif tok_fold == "destino":
            col_map["dev_destino"] = col_idx

    return col_map


def _extract_vendas_report_timestamp(
    rows: list[list[Any]], header_idx: int, reference_now: datetime | None
) -> str | None:
    for row in rows[:header_idx]:
        for cell in row:
            text = _clean_text(cell)
            if not text:
                continue
            m = _VENDAS_REPORT_DATE_RE.search(strip_accents(text))
            if m:
                try:
                    return format_portuguese_datetime_sao_paulo(
                        m.group(1),
                        reference_now=reference_now,
                        field_name="data_referencia",
                    )
                except ValidationError:
                    continue
    return None


def _cell_at(row: list[Any], col_idx: int | None) -> Any:
    if col_idx is None or col_idx >= len(row):
        return None
    return row[col_idx]


def _optional_date_iso(
    cell: Any,
    *,
    default_year: int | None,
    reference_now: datetime | None,
    field_name: str,
    row_num: int,
    sale_at: datetime | None = None,
    observed_at: datetime | None = None,
) -> str | None:
    if cell is None:
        return None
    if isinstance(cell, str) and not normalize_whitespace(cell):
        return None
    try:
        if sale_at is not None:
            event = parse_portuguese_sale_event(
                cell, sale_at=sale_at, observed_at=observed_at or reference_now, field_name=field_name
            )
            return event.isoformat() if event is not None else None
        return format_portuguese_datetime_sao_paulo(
            cell,
            default_year=default_year,
            reference_now=reference_now,
            field_name=field_name,
        )
    except ValidationError as exc:
        raise SpreadsheetParseError(f"Linha {row_num}: data inválida em {field_name}.") from exc


def parse_vendas_br_xlsx(
    xlsx_path: str | Path,
    *,
    sheet_name: str | None = None,
    reference_now: datetime | None = None,
) -> ParsedVendasBrReport:
    """Parse a `Vendas BR` `.xlsx` file into sanitized `ParsedVendasBrRow` entries."""
    path, wb, digest = _open_calamine(xlsx_path)
    if sheet_name is None:
        kind, detected_sheet = _detect_report_kind(wb)
        if kind != TipoImportacao.VENDAS_BR:
            raise SpreadsheetParseError("O arquivo informado não é um relatório Vendas BR.")
        sheet_name = detected_sheet

    return _parse_vendas_br_sheet(path.name, digest, wb, sheet_name, reference_now=reference_now)


def _parse_vendas_br_sheet(
    name: str,
    digest: str,
    wb: CalamineWorkbook,
    sheet_name: str,
    *,
    reference_now: datetime | None,
) -> ParsedVendasBrReport:
    rows = wb.get_sheet_by_name(sheet_name).to_python()
    header_idx = _find_vendas_br_header_row(rows)
    col_map = _map_vendas_br_columns(rows, header_idx)
    data_referencia = _extract_vendas_report_timestamp(rows, header_idx, reference_now)
    avisos = (
        (_INCOMPLETE_EXPORT_WARNING,)
        if any(
            _INCOMPLETE_EXPORT_MARKER in strip_accents(_clean_text(cell)).casefold()
            for row in rows[:header_idx]
            for cell in row
        )
        else ()
    )

    default_year: int | None = None
    observed_at = None
    if data_referencia is not None:
        observed_at = datetime.fromisoformat(data_referencia)
        default_year = observed_at.year

    items: list[ParsedVendasBrRow] = []
    pacotes_financeiro: list[ParsedVendasBrPackageFinance] = []
    active_package: _PackageContext | None = None
    pacotes_pai_ignorados = 0
    total_linhas_lidas = 0
    seen_item_keys: dict[str, int] = {}
    periodo_inicio: str | None = None
    periodo_fim: str | None = None

    for idx, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if not row or all(_clean_text(c) == "" for c in row):
            continue
        total_linhas_lidas += 1

        numero_venda = normalize_code(_clean_text(_cell_at(row, col_map.get("numero_venda"))))
        estado_raw = _clean_text(_cell_at(row, col_map.get("estado")))
        desc_raw = _clean_text(_cell_at(row, col_map.get("descricao_status")))
        deposito_raw = _clean_text(_cell_at(row, col_map.get("deposito")))
        forma_raw = _clean_text(_cell_at(row, col_map.get("envio_forma_entrega")))
        sku_raw = _clean_text(_cell_at(row, col_map.get("sku")))
        anuncio_raw = _clean_text(_cell_at(row, col_map.get("anuncio_id")))
        titulo_raw = _clean_text(_cell_at(row, col_map.get("titulo_anuncio")))
        variacao_raw = _clean_text(_cell_at(row, col_map.get("variacao")))
        pkg_flag = _parse_sim_nao(_clean_text(_cell_at(row, col_map.get("pacote_diversos"))))
        kit_flag = _parse_sim_nao(_clean_text(_cell_at(row, col_map.get("pertence_kit")))) is True
        unidades_cell = _cell_at(row, col_map.get("unidades"))

        if not numero_venda:
            raise SpreadsheetParseError(f"Linha {idx}: 'N.º de venda' ausente.")

        data_venda_cell = _cell_at(row, col_map.get("data_venda"))
        data_venda_iso = _optional_date_iso(
            data_venda_cell,
            default_year=default_year,
            reference_now=reference_now,
            field_name="Data de venda",
            row_num=idx,
        )
        if data_venda_iso is None:
            raise SpreadsheetParseError(f"Linha {idx}: 'Data de venda' ausente.")
        sale_at = datetime.fromisoformat(data_venda_iso)

        shipped_iso = _optional_date_iso(
            _cell_at(row, col_map.get("envio_data_a_caminho")),
            default_year=default_year,
            reference_now=reference_now,
            field_name="Envios.Data a caminho",
            row_num=idx,
            sale_at=sale_at,
            observed_at=observed_at,
        )
        delivered_iso = _optional_date_iso(
            _cell_at(row, col_map.get("envio_data_entrega")),
            default_year=default_year,
            reference_now=reference_now,
            field_name="Envios.Data de entrega",
            row_num=idx,
            sale_at=sale_at,
            observed_at=observed_at,
        )

        estado_fold = strip_accents(estado_raw).casefold()
        pkg_match = _PACKAGE_HEADER_RE.match(estado_fold)
        is_parent_pkg = (
            not (sku_raw or anuncio_raw)
            and not _clean_text(unidades_cell)
            and (pkg_match is not None or estado_fold == _EXCHANGE_HEADER)
        )
        if is_parent_pkg:
            if pkg_match is None:
                products, exchanges = 1, 1
            else:
                products, exchanges = int(pkg_match[1]), int(pkg_match[2] or "0")
            parent_canal = classify_vendas_br_channel(
                deposito=deposito_raw,
                forma_entrega=forma_raw,
                inherited_channel=None,
            )
            pkg_money = _extract_vendas_br_money(row, col_map)
            pkg_mes_tarifas = _billing_month(_cell_at(row, col_map.get("mes de faturamento das suas tarifas")))
            if any(
                pkg_money[k] is not None
                for k in (
                    "receita_produtos",
                    "acrescimo_liquido",
                    "tarifa_venda",
                    "receita_envio",
                    "tarifa_envio",
                    "descontos_bonus",
                    "reembolso",
                    "total_brl",
                )
            ):
                pkg_te = pkg_money["tarifa_envio"]
                pacotes_financeiro.append(
                    ParsedVendasBrPackageFinance(
                        pacote_id=numero_venda,
                        data_venda=data_venda_iso,
                        mes_tarifas=pkg_mes_tarifas,
                        canal=parent_canal,
                        estado_ml_bruto=estado_raw or None,
                        unidades=products,
                        has_exchanges=(exchanges > 0),
                        receita_produtos_centavos=pkg_money["receita_produtos"],
                        acrescimo_liquido_centavos=pkg_money["acrescimo_liquido"],
                        tarifa_venda_centavos=pkg_money["tarifa_venda"],
                        receita_envio_centavos=pkg_money["receita_envio"],
                        tarifa_envio_centavos=pkg_te,
                        descontos_bonus_centavos=pkg_money["descontos_bonus"],
                        reembolso_centavos=pkg_money["reembolso"],
                        total_centavos=pkg_money["total_brl"],
                        bonificacao_envio_centavos=(pkg_te if pkg_te is not None and pkg_te > 0 else None),
                    )
                )
            active_package = _PackageContext(
                pacote_id=numero_venda,
                data_venda=data_venda_iso,
                canal=parent_canal,
                shipped_iso=shipped_iso,
                delivered_iso=delivered_iso,
                remaining=products + exchanges,
                exchange_rows_remaining=2 * exchanges,
                has_exchanges=exchanges > 0,
            )
            pacotes_pai_ignorados += 1
            continue

        inherited_channel: CanalLogistico | None = None
        pacote_id: str | None = None
        eh_pacote = pkg_flag is True
        review_exchange = estado_fold.startswith("troca") or estado_fold == _EXCHANGE_HEADER

        if active_package is not None:
            has_own_logistics = bool(deposito_raw or forma_raw)
            matches_pkg = active_package.accepts(
                flag=pkg_flag,
                sale_date=data_venda_iso,
                status=estado_fold,
                has_own_logistics=has_own_logistics,
            )
            if matches_pkg:
                pacote_id = active_package.pacote_id
                eh_pacote = True
                inherited_channel = active_package.canal
                if active_package.exchange_rows_remaining:
                    review_exchange = True
                    active_package.exchange_rows_remaining -= 1
                    if active_package.exchange_rows_remaining % 2 == 0:
                        active_package.original_sale_date = data_venda_iso
                if (
                    not active_package.has_exchanges
                    and not has_own_logistics
                    and "cancelad" not in estado_fold
                ):
                    shipped_iso = shipped_iso or active_package.shipped_iso
                    delivered_iso = delivered_iso or active_package.delivered_iso
                active_package.remaining -= 1
                if active_package.remaining <= 0:
                    active_package = None
            else:
                active_package = None

        unidades = _parse_int_cell(
            unidades_cell,
            allow_blank_as_zero=False,
            field_name="Unidades",
            row_num=idx,
        )
        if unidades <= 0:
            raise SpreadsheetParseError(f"Linha {idx}: 'Unidades' deve ser maior que zero.")

        canal = classify_vendas_br_channel(
            deposito=deposito_raw,
            forma_entrega=forma_raw,
            inherited_channel=inherited_channel,
        )

        dev_unidades_raw = _cell_at(row, col_map.get("dev_unidades"))
        dev_unidades = _parse_int_cell(
            dev_unidades_raw,
            allow_blank_as_zero=True,
            field_name="Devoluções.Unidades",
            row_num=idx,
        )
        dev_cam_iso = _optional_date_iso(
            _cell_at(row, col_map.get("dev_data_a_caminho")),
            default_year=default_year,
            reference_now=reference_now,
            field_name="Devoluções.Data a caminho",
            row_num=idx,
            sale_at=sale_at,
            observed_at=observed_at,
        )
        dev_ent_iso = _optional_date_iso(
            _cell_at(row, col_map.get("dev_data_entrega")),
            default_year=default_year,
            reference_now=reference_now,
            field_name="Devoluções.Data de entrega",
            row_num=idx,
            sale_at=sale_at,
            observed_at=observed_at,
        )
        dev_rev_iso = _optional_date_iso(
            _cell_at(row, col_map.get("dev_data_revisao")),
            default_year=default_year,
            reference_now=reference_now,
            field_name="Devoluções.Data de revisão",
            row_num=idx,
            sale_at=sale_at,
            observed_at=observed_at,
        )
        dev_revisado = _clean_text(_cell_at(row, col_map.get("dev_revisado")))
        dev_resultado = _clean_text(_cell_at(row, col_map.get("dev_resultado")))
        dev_destino = _clean_text(_cell_at(row, col_map.get("dev_destino")))

        has_return_activity = bool(
            dev_unidades > 0
            or dev_cam_iso
            or dev_ent_iso
            or dev_rev_iso
            or _parse_sim_nao(dev_revisado) is True
            or dev_resultado
            or dev_destino
        )

        status_cls = classify_vendas_br_status(
            estado_ml=estado_raw,
            descricao_status=desc_raw,
            has_shipped_date=shipped_iso is not None,
            has_delivered_date=delivered_iso is not None,
            has_return_activity=has_return_activity,
        )

        data_evento_efetivo: str | None = None
        if status_cls.target_state == EstadoEstoqueItem.DEVOLUCAO_ABERTA:
            data_evento_efetivo = (
                dev_rev_iso or dev_ent_iso or dev_cam_iso or delivered_iso or shipped_iso
            )
        elif status_cls.target_state == EstadoEstoqueItem.ENTREGUE:
            data_evento_efetivo = delivered_iso or shipped_iso
        elif status_cls.target_state == EstadoEstoqueItem.DESPACHADO:
            data_evento_efetivo = shipped_iso

        anuncio_norm = normalize_code(anuncio_raw) or None
        sku_norm = normalize_code(sku_raw) or None
        var_norm = normalize_variation(variacao_raw)

        base_key = f"{numero_venda}::{anuncio_norm or '-'}::{var_norm or '-'}::{sku_norm or '-'}"
        occ = seen_item_keys.get(base_key, 0) + 1
        seen_item_keys[base_key] = occ
        chave_item_externa = base_key if occ == 1 else f"{base_key}#{occ}"

        if periodo_inicio is None or data_venda_iso < periodo_inicio:
            periodo_inicio = data_venda_iso
        if periodo_fim is None or data_venda_iso > periodo_fim:
            periodo_fim = data_venda_iso

        row_money = _extract_vendas_br_money(row, col_map)
        row_te = row_money["tarifa_envio"]

        items.append(
            ParsedVendasBrRow(
                row_number=idx,
                numero_venda=numero_venda,
                chave_item_externa=chave_item_externa,
                data_venda=data_venda_iso,
                canal=canal,
                quantidade_pedida=unidades,
                estado_alvo=status_cls.target_state if not review_exchange else None,
                is_ambiguous_status=status_cls.is_ambiguous or review_exchange,
                ambiguity_reason=_EXCHANGE_REVIEW_REASON if review_exchange else status_cls.ambiguity_reason,
                dispatch_evidence=status_cls.dispatch_evidence,
                return_evidence=status_cls.return_evidence,
                pacote_id=pacote_id,
                eh_pacote=eh_pacote,
                pertence_a_kit=kit_flag,
                anuncio_id_bruto=anuncio_norm,
                titulo_anuncio_bruto=titulo_raw or None,
                variacao_bruta=variacao_raw or None,
                sku_bruto=sku_norm,
                variation_id_bruto=None,
                status_ml_bruto=estado_raw or None,
                descricao_status_bruto=desc_raw or None,
                data_evento_efetivo=data_evento_efetivo,
                despachado_em=shipped_iso,
                observado_em=data_referencia,
                receita_produtos_centavos=row_money["receita_produtos"],
                acrescimo_liquido_centavos=row_money["acrescimo_liquido"],
                tarifa_venda_centavos=row_money["tarifa_venda"],
                tarifa_envio_centavos=row_te,
                mes_tarifas=_billing_month(_cell_at(row, col_map.get("mes de faturamento das suas tarifas"))),
                receita_fonte="VENDAS_BR",
                requer_revisao_troca=review_exchange,
                bonificacao_envio_centavos=(row_te if row_te is not None and row_te > 0 else None),
                receita_envio_centavos=row_money["receita_envio"],
                descontos_bonus_centavos=row_money["descontos_bonus"],
                reembolso_centavos=row_money["reembolso"],
                total_centavos=row_money["total_brl"],
                preco_unitario_centavos=row_money["preco_unitario"],
            )
        )

    child_idxs_by_pkg: dict[str, list[int]] = defaultdict(list)
    for idx_pos, item in enumerate(items):
        if item.pacote_id:
            child_idxs_by_pkg[item.pacote_id].append(idx_pos)

    for pkg_pos, pkg in enumerate(pacotes_financeiro):
        idxs = child_idxs_by_pkg.get(pkg.pacote_id, [])
        if not idxs:
            continue
        pkg_canal = pkg.canal
        if pkg_canal is None:
            for i in idxs:
                if items[i].canal is not None:
                    pkg_canal = items[i].canal
                    break
        if pkg.has_exchanges:
            updated_unidades = pkg.unidades
        else:
            updated_unidades = sum(
                items[i].quantidade_pedida
                for i in idxs
                if items[i].estado_alvo != EstadoEstoqueItem.CANCELADO
            )
        pacotes_financeiro[pkg_pos] = replace(
            pkg,
            canal=pkg_canal,
            unidades=updated_unidades,
        )
        if (
            not pkg.has_exchanges
            and pkg.receita_produtos_centavos is not None
            and pkg.receita_produtos_centavos >= 0
            and all(items[i].receita_produtos_centavos is None for i in idxs)
            and not any(items[i].requer_revisao_troca for i in idxs)
        ):
            has_unit_prices = all(
                items[i].preco_unitario_centavos is not None and items[i].preco_unitario_centavos > 0
                for i in idxs
            )
            weights = [
                (items[i].quantidade_pedida * int(items[i].preco_unitario_centavos or 0))
                if has_unit_prices
                else items[i].quantidade_pedida
                for i in idxs
            ]
            total_w = sum(weights)
            if total_w > 0:
                acc_w = 0
                total_rev = int(pkg.receita_produtos_centavos)
                for i, w in zip(idxs, weights):
                    share = total_rev * (acc_w + w) // total_w - total_rev * acc_w // total_w
                    acc_w += w
                    items[i] = replace(
                        items[i],
                        receita_produtos_centavos=share,
                        receita_fonte="VENDAS_BR_PACOTE",
                    )

    return ParsedVendasBrReport(
        nome_arquivo=name,
        arquivo_hash=digest,
        data_referencia=data_referencia,
        periodo_inicio=periodo_inicio,
        periodo_fim=periodo_fim,
        total_linhas_lidas=total_linhas_lidas,
        pacotes_pai_ignorados=pacotes_pai_ignorados,
        items=tuple(items),
        avisos=avisos,
        pacotes_financeiro=tuple(pacotes_financeiro),
    )


def _find_full_header_layout(
    rows: list[list[Any]],
) -> tuple[int, dict[str, int], list[int]]:
    """Locate header rows and sub-columns for `Estoque Geral Full`."""
    code_row_idx: int | None = None
    metrics_row_idx: int | None = None

    for idx, row in enumerate(rows[:15]):
        tokens = {_header_token(c) for c in row if _header_token(c)}
        if "Código ML" in tokens and "SKU" in tokens and code_row_idx is None:
            code_row_idx = idx
        if "Entrada pendente" in tokens and "Aptas para venda" in tokens and metrics_row_idx is None:
            metrics_row_idx = idx

    if code_row_idx is None or metrics_row_idx is None:
        raise SpreadsheetParseError("Cabeçalhos do relatório Estoque Geral Full não encontrados.")

    col_map: dict[str, int] = {}
    for row_idx in range(code_row_idx, metrics_row_idx + 1):
        for col_idx, cell in enumerate(rows[row_idx]):
            tok = _header_token(cell)
            if not tok:
                continue
            tok_fold = strip_accents(tok).casefold()
            if tok_fold == "codigo ml":
                col_map.setdefault("codigo_ml", col_idx)
            elif tok_fold == "sku":
                col_map.setdefault("sku", col_idx)
            elif tok_fold == "produto":
                col_map.setdefault("produto", col_idx)
            elif tok_fold == "anuncios com este produto":
                col_map.setdefault("anuncios", col_idx)
            elif tok_fold == "entrada pendente":
                # First "Entrada pendente" is under "Unidades a caminho do Full"
                col_map.setdefault("entrada_pendente", col_idx)
            elif tok_fold == "em transferencia":
                col_map.setdefault("em_transferencia", col_idx)
            elif tok_fold == "devolvidas pelo comprador":
                col_map.setdefault("devolvidas_comprador", col_idx)
            elif tok_fold == "aptas para venda":
                col_map.setdefault("aptas_venda", col_idx)
            elif tok_fold == "nao aptas para venda":
                col_map.setdefault("nao_aptas_venda", col_idx)
            elif tok_fold.startswith("temporariamente nao aptas para venda"):
                col_map.setdefault("temporariamente_nao_aptas", col_idx)

    required_keys = (
        "codigo_ml",
        "sku",
        "entrada_pendente",
        "em_transferencia",
        "devolvidas_comprador",
        "aptas_venda",
        "nao_aptas_venda",
        "temporariamente_nao_aptas",
    )
    missing = [k for k in required_keys if k not in col_map]
    if missing:
        raise SpreadsheetParseError(
            f"Colunas obrigatórias ausentes no Estoque Geral Full: {', '.join(missing)}."
        )

    temp_col = col_map["temporariamente_nao_aptas"]
    temp_sub_cols = [temp_col]
    data_start_idx = metrics_row_idx + 1

    if data_start_idx < len(rows):
        next_row = rows[data_start_idx]
        sub_tokens = {
            col_idx: strip_accents(_header_token(cell)).casefold()
            for col_idx, cell in enumerate(next_row)
            if _header_token(cell)
        }
        if any(
            any(marker in tok for marker in ("extraviadas", "em revisao", "vendas canceladas"))
            for tok in sub_tokens.values()
        ):
            matched_subs = [
                col_idx
                for col_idx in sorted(sub_tokens)
                if col_idx >= temp_col
                and any(
                    marker in sub_tokens[col_idx]
                    for marker in ("extraviadas", "em revisao", "vendas canceladas")
                )
            ]
            if matched_subs:
                temp_sub_cols = matched_subs
            data_start_idx += 1

    return data_start_idx, col_map, temp_sub_cols


def _extract_full_updated_at(
    rows: list[list[Any]], limit: int, reference_now: datetime | None
) -> str | None:
    for row in rows[:limit]:
        for cell in row:
            text = _clean_text(cell)
            if not text:
                continue
            m = _FULL_UPDATED_DATE_RE.search(strip_accents(text))
            if m:
                return format_portuguese_datetime_sao_paulo(
                    m.group(1),
                    reference_now=reference_now,
                    field_name="referencia_em",
                )
    return None


def parse_estoque_full_xlsx(
    xlsx_path: str | Path,
    *,
    sheet_name: str | None = None,
    referencia_em: datetime | str | None = None,
    reference_now: datetime | None = None,
) -> ParsedEstoqueFullReport:
    """Parse an `Estoque Geral Full` `.xlsx` snapshot grouped by unique `codigo_ml`."""
    path, wb, digest = _open_calamine(xlsx_path)
    if sheet_name is None:
        kind, detected_sheet = _detect_report_kind(wb)
        if kind != TipoImportacao.ESTOQUE_FULL:
            raise SpreadsheetParseError("O arquivo informado não é um relatório Estoque Geral Full.")
        sheet_name = detected_sheet

    return _parse_estoque_full_sheet(
        path.name, digest, wb, sheet_name, referencia_em=referencia_em, reference_now=reference_now
    )


def _parse_estoque_full_sheet(
    name: str,
    digest: str,
    wb: CalamineWorkbook,
    sheet_name: str,
    *,
    referencia_em: datetime | str | None,
    reference_now: datetime | None,
) -> ParsedEstoqueFullReport:
    rows = wb.get_sheet_by_name(sheet_name).to_python()
    data_start_idx, col_map, temp_sub_cols = _find_full_header_layout(rows)

    if referencia_em is not None:
        ref_iso = format_iso_sao_paulo(referencia_em, field_name="referencia_em")
    else:
        ref_iso = _extract_full_updated_at(rows, data_start_idx, reference_now)
        if ref_iso is None:
            raise SpreadsheetParseError(
                "Relatório Full sem data de atualização. Informe a data de referência do lote."
            )

    by_code: dict[str, FullPositionEntry] = {}
    total_linhas_lidas = 0

    for idx, row in enumerate(rows[data_start_idx:], start=data_start_idx + 1):
        if not row or all(_clean_text(c) == "" for c in row):
            continue
        code_ml = normalize_code(_clean_text(_cell_at(row, col_map["codigo_ml"])))
        if not code_ml:
            # Skip summary/footer total rows without a Código ML
            continue
        total_linhas_lidas += 1

        sku_bruto = normalize_code(_clean_text(_cell_at(row, col_map["sku"]))) or None
        entrada_pendente = _parse_int_cell(
            _cell_at(row, col_map["entrada_pendente"]),
            allow_blank_as_zero=True,
            field_name="Entrada pendente",
            row_num=idx,
        )
        em_transferencia = _parse_int_cell(
            _cell_at(row, col_map["em_transferencia"]),
            allow_blank_as_zero=True,
            field_name="Em transferência",
            row_num=idx,
        )
        devolvidas_comprador = _parse_int_cell(
            _cell_at(row, col_map["devolvidas_comprador"]),
            allow_blank_as_zero=True,
            field_name="Devolvidas pelo comprador",
            row_num=idx,
        )
        aptas_venda = _parse_int_cell(
            _cell_at(row, col_map["aptas_venda"]),
            allow_blank_as_zero=True,
            field_name="Aptas para venda",
            row_num=idx,
        )
        nao_aptas_venda = _parse_int_cell(
            _cell_at(row, col_map["nao_aptas_venda"]),
            allow_blank_as_zero=True,
            field_name="Não aptas para venda",
            row_num=idx,
        )
        temporariamente_nao_aptas = sum(
            _parse_int_cell(
                _cell_at(row, c_idx),
                allow_blank_as_zero=True,
                field_name="Temporariamente não aptas para venda",
                row_num=idx,
            )
            for c_idx in temp_sub_cols
        )

        entry = FullPositionEntry(
            codigo_ml=code_ml,
            aptas_venda=aptas_venda,
            nao_aptas_venda=nao_aptas_venda,
            temporariamente_nao_aptas=temporariamente_nao_aptas,
            entrada_pendente=entrada_pendente,
            em_transferencia=em_transferencia,
            devolvidas_comprador=devolvidas_comprador,
            produto_id=None,
            sku_bruto=sku_bruto,
            titulo_produto=_clean_text(_cell_at(row, col_map.get("produto"))) or None,
            anuncios=tuple(re.findall(r"(?:MLB-?)?\d+", _clean_text(_cell_at(row, col_map.get("anuncios"))))),
        )
        if code_ml in by_code:
            existing = by_code[code_ml]
            same_counts = (
                existing.aptas_venda == entry.aptas_venda
                and existing.nao_aptas_venda == entry.nao_aptas_venda
                and existing.temporariamente_nao_aptas == entry.temporariamente_nao_aptas
                and existing.entrada_pendente == entry.entrada_pendente
                and existing.em_transferencia == entry.em_transferencia
                and existing.devolvidas_comprador == entry.devolvidas_comprador
            )
            if not same_counts:
                raise DuplicateError(
                    f"Linha {idx}: Código ML {code_ml!r} duplicado com saldos conflitantes."
                )
            if (existing.sku_bruto, existing.titulo_produto, existing.anuncios) != (
                entry.sku_bruto, entry.titulo_produto, entry.anuncios
            ):
                by_code[code_ml] = FullPositionEntry(
                    codigo_ml=code_ml, aptas_venda=aptas_venda, nao_aptas_venda=nao_aptas_venda,
                    temporariamente_nao_aptas=temporariamente_nao_aptas, entrada_pendente=entrada_pendente,
                    em_transferencia=em_transferencia, devolvidas_comprador=devolvidas_comprador,
                )
            continue
        by_code[code_ml] = entry

    ordered_entries = tuple(by_code[code] for code in sorted(by_code))
    return ParsedEstoqueFullReport(
        nome_arquivo=name,
        arquivo_hash=digest,
        referencia_em=ref_iso,
        total_linhas_lidas=total_linhas_lidas,
        entries=ordered_entries,
    )


def parse_xlsx_bytes(
    content: bytes,
    *,
    filename: str = "planilha.xlsx",
    referencia_em: datetime | str | None = None,
    reference_now: datetime | None = None,
) -> ParsedVendasBrReport | ParsedEstoqueFullReport:
    """Auto-detect and parse `.xlsx` bytes in memory without persisting PII files."""
    wb, digest = _open_calamine_bytes(content)
    return _parse_detected_workbook(
        Path(filename).name or "planilha.xlsx",
        digest,
        wb,
        referencia_em=referencia_em,
        reference_now=reference_now,
    )


def _parse_detected_workbook(
    name: str,
    digest: str,
    wb: CalamineWorkbook,
    *,
    referencia_em: datetime | str | None = None,
    reference_now: datetime | None = None,
) -> ParsedVendasBrReport | ParsedEstoqueFullReport:
    kind, sheet_name = _detect_report_kind(wb)
    if kind == TipoImportacao.VENDAS_BR:
        return _parse_vendas_br_sheet(name, digest, wb, sheet_name, reference_now=reference_now)
    return _parse_estoque_full_sheet(
        name, digest, wb, sheet_name, referencia_em=referencia_em, reference_now=reference_now
    )


def parse_xlsx_report(
    xlsx_path: str | Path,
    *,
    referencia_em: datetime | str | None = None,
    reference_now: datetime | None = None,
) -> ParsedVendasBrReport | ParsedEstoqueFullReport:
    """Auto-detect a Mercado Livre `.xlsx` report by headers and parse it cleanly."""
    path, wb, digest = _open_calamine(xlsx_path)
    return _parse_detected_workbook(
        path.name,
        digest,
        wb,
        referencia_em=referencia_em,
        reference_now=reference_now,
    )
