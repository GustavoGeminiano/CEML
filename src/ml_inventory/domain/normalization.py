"""Normalization and timezone utilities for the inventory domain."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ml_inventory.domain.enums import TipoIdentificadorExterno
from ml_inventory.domain.errors import ValidationError

SAO_PAULO_TZ = ZoneInfo("America/Sao_Paulo")

_WHITESPACE_RE = re.compile(r"\s+")

_PT_MONTHS: dict[str, int] = {
    "jan": 1,
    "janeiro": 1,
    "fev": 2,
    "fevereiro": 2,
    "mar": 3,
    "marco": 3,
    "abr": 4,
    "abril": 4,
    "mai": 5,
    "maio": 5,
    "jun": 6,
    "junho": 6,
    "jul": 7,
    "julho": 7,
    "ago": 8,
    "agosto": 8,
    "set": 9,
    "setembro": 9,
    "out": 10,
    "outubro": 10,
    "nov": 11,
    "novembro": 11,
    "dez": 12,
    "dezembro": 12,
}

_PT_FULL_DT_RE = re.compile(
    r"(?P<day>\d{1,2})\s+de\s+(?P<month>[a-z]+)"
    r"(?:\s+de\s+(?P<year>\d{4}))?"
    r"(?:\s*[,|]?\s*(?:as\s+)?(?P<hour>\d{1,2})\s*(?:h|:)\s*(?P<minute>\d{2})(?:\s*(?:h|hs)\.?)?)?",
    re.IGNORECASE,
)

_SLASH_DT_RE = re.compile(
    r"^(?P<day>\d{1,2})[/-](?P<month>\d{1,2})[/-](?P<year>\d{4})"
    r"(?:\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?)?$"
)


def ensure_aware_sao_paulo(value: datetime | str, field_name: str = "timestamp") -> datetime:
    """Parse or validate a timezone-aware datetime and convert it to America/Sao_Paulo."""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValidationError(f"{field_name} must not be empty.")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValidationError(f"Invalid ISO-8601 {field_name}: {value!r}") from exc
    elif isinstance(value, datetime):
        dt = value
    else:
        raise ValidationError(f"{field_name} must be a datetime or ISO-8601 string.")

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValidationError(
            f"{field_name} must be timezone-aware (naive datetimes are rejected)."
        )
    return dt.astimezone(SAO_PAULO_TZ)


def format_iso_sao_paulo(dt: datetime | str, field_name: str = "timestamp") -> str:
    """Validate and serialize a datetime as an ISO-8601 string in America/Sao_Paulo."""
    return ensure_aware_sao_paulo(dt, field_name=field_name).isoformat()


def normalize_whitespace(value: str | None) -> str:
    """Collapse internal whitespace and strip surrounding spaces."""
    if value is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value)).strip()


def normalize_code(value: str | None) -> str:
    """Normalize an identifier such as SKU, listing ID, or ML code."""
    return normalize_whitespace(value).upper()


def normalize_variation(value: str | None) -> str:
    """Normalize a Mercado Livre listing variation string deterministically."""
    cleaned = normalize_whitespace(value)
    if not cleaned:
        return ""
    parts = [normalize_whitespace(part).casefold() for part in cleaned.split("|")]
    parts = [p for p in parts if p]
    return " | ".join(parts)


def strip_accents(value: str) -> str:
    """Fold Unicode diacritics into plain ASCII characters."""
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def parse_portuguese_datetime_sao_paulo(
    value: datetime | date | str,
    *,
    default_year: int | None = None,
    reference_now: datetime | None = None,
    field_name: str = "timestamp",
) -> datetime:
    """Parse Portuguese ML report dates/timestamps and return aware America/Sao_Paulo datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=SAO_PAULO_TZ)
        return value.astimezone(SAO_PAULO_TZ)

    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, 0, 0, 0, tzinfo=SAO_PAULO_TZ)

    if not isinstance(value, str):
        raise ValidationError(f"Unsupported type for {field_name}.")

    cleaned = normalize_whitespace(value)
    if not cleaned:
        raise ValidationError(f"{field_name} must not be empty.")

    # Try ISO-8601 first
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return dt.replace(tzinfo=SAO_PAULO_TZ)
        return dt.astimezone(SAO_PAULO_TZ)
    except ValueError:
        pass

    ascii_text = strip_accents(cleaned).casefold()

    m_pt = _PT_FULL_DT_RE.search(ascii_text)
    if m_pt:
        day = int(m_pt.group("day"))
        month_token = m_pt.group("month")
        month = _PT_MONTHS.get(month_token)
        if month is None:
            raise ValidationError(f"Invalid Portuguese month in {field_name}.")

        hour = int(m_pt.group("hour")) if m_pt.group("hour") is not None else 0
        minute = int(m_pt.group("minute")) if m_pt.group("minute") is not None else 0

        year_raw = m_pt.group("year")
        if year_raw is not None:
            year = int(year_raw)
        else:
            ref = (
                ensure_aware_sao_paulo(reference_now, field_name="reference_now")
                if reference_now is not None
                else datetime.now(SAO_PAULO_TZ)
            )
            year = default_year if default_year is not None else ref.year
            try:
                candidate = datetime(year, month, day, hour, minute, 0, tzinfo=SAO_PAULO_TZ)
            except ValueError as exc:
                raise ValidationError(f"Invalid date components in {field_name}.") from exc
            if default_year is None and candidate > (ref + timedelta(days=1)):
                year -= 1

        try:
            return datetime(year, month, day, hour, minute, 0, tzinfo=SAO_PAULO_TZ)
        except ValueError as exc:
            raise ValidationError(f"Invalid date components in {field_name}.") from exc

    m_slash = _SLASH_DT_RE.match(ascii_text)
    if m_slash:
        day = int(m_slash.group("day"))
        month = int(m_slash.group("month"))
        year = int(m_slash.group("year"))
        hour = int(m_slash.group("hour")) if m_slash.group("hour") is not None else 0
        minute = int(m_slash.group("minute")) if m_slash.group("minute") is not None else 0
        second = int(m_slash.group("second")) if m_slash.group("second") is not None else 0
        try:
            return datetime(year, month, day, hour, minute, second, tzinfo=SAO_PAULO_TZ)
        except ValueError as exc:
            raise ValidationError(f"Invalid date components in {field_name}.") from exc

    raise ValidationError(f"Unrecognized date format for {field_name}.")


def format_portuguese_datetime_sao_paulo(
    value: datetime | date | str,
    *,
    default_year: int | None = None,
    reference_now: datetime | None = None,
    field_name: str = "timestamp",
) -> str:
    """Parse a Portuguese date/timestamp and format as ISO-8601 in America/Sao_Paulo."""
    return parse_portuguese_datetime_sao_paulo(
        value,
        default_year=default_year,
        reference_now=reference_now,
        field_name=field_name,
    ).isoformat()


def parse_portuguese_sale_event(
    value: datetime | date | str,
    *,
    sale_at: datetime,
    observed_at: datetime | None,
    field_name: str,
) -> datetime | None:
    """Resolve a yearless logistics date only when the sale and export bound it to one year."""
    match = None
    if isinstance(value, str):
        match = _PT_FULL_DT_RE.search(strip_accents(normalize_whitespace(value)).casefold())
    if match is None or match.group("year") is not None:
        return parse_portuguese_datetime_sao_paulo(value, field_name=field_name)

    sale_day = sale_at.date()
    observed_day = (observed_at or datetime.now(SAO_PAULO_TZ)).date()
    month = _PT_MONTHS.get(match.group("month"), 0)
    day = int(match.group("day"))
    hour = int(match.group("hour") or "0")
    minute = int(match.group("minute") or "0")
    try:
        datetime(2000, month, day, hour, minute)
    except ValueError as exc:
        raise ValidationError(f"Invalid date components in {field_name}.") from exc

    candidates = []
    for year in range(sale_day.year, observed_day.year + 1):
        try:
            event = datetime(year, month, day, hour, minute, tzinfo=SAO_PAULO_TZ)
        except ValueError:
            continue  # February 29 in a non-leap year
        if sale_day <= event.date() <= observed_day:
            candidates.append(event)
    return candidates[0] if len(candidates) == 1 else None


def build_external_identifier_value(
    tipo: TipoIdentificadorExterno,
    *,
    anuncio_id: str | None = None,
    variacao: str | None = None,
    valor: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Return `(valor_identificador, anuncio_id_norm, variacao_normalizada)`."""
    if tipo == TipoIdentificadorExterno.ANUNCIO_VARIACAO:
        anuncio_norm = normalize_code(anuncio_id)
        if not anuncio_norm:
            raise ValidationError("anuncio_id is required for tipo_identificador='anuncio_variacao'.")
        var_norm = normalize_variation(variacao)
        return f"{anuncio_norm}::{var_norm}", anuncio_norm, var_norm

    cleaned = normalize_code(valor)
    if not cleaned:
        raise ValidationError(f"Identifier value is required for tipo_identificador={tipo.value!r}.")
    return cleaned, None, None


SIZE_ORDER = ("PP", "P", "M", "G", "GG", "XG", "XGG")
_SIZE_RANK = {size: idx for idx, size in enumerate(SIZE_ORDER)}
_COLOR_PREPOSITIONS = frozenset({"de", "da", "do", "das", "dos", "e", "em"})


def size_sort_key(size: str | None) -> tuple[int, str]:
    """Sort standard apparel sizes in garment order before alphabetical fallback."""
    cleaned = normalize_whitespace(size).upper()
    if cleaned in _SIZE_RANK:
        return (0, f"{_SIZE_RANK[cleaned]:02d}_{cleaned}")
    return (1, strip_accents(cleaned).casefold())


def format_color_label(color: str | None) -> str:
    """Format a normalized color string in readable Portuguese title case."""
    cleaned = normalize_whitespace(color)
    if not cleaned:
        return ""
    words = []
    for idx, word in enumerate(cleaned.casefold().split(" ")):
        if idx > 0 and word in _COLOR_PREPOSITIONS:
            words.append(word)
        elif "-" in word:
            words.append("-".join(part.capitalize() for part in word.split("-")))
        else:
            words.append(word.capitalize())
    return " ".join(words)
