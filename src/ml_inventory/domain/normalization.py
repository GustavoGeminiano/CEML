"""Normalization and timezone utilities for the inventory domain."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from ml_inventory.domain.enums import TipoIdentificadorExterno
from ml_inventory.domain.errors import ValidationError

SAO_PAULO_TZ = ZoneInfo("America/Sao_Paulo")

_WHITESPACE_RE = re.compile(r"\s+")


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
