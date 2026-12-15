"""Shared presentation helpers for web views, filters, and Color x Size matrices."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from ml_inventory.domain.normalization import (
    SIZE_ORDER,
    format_color_label,
    normalize_whitespace,
    size_sort_key,
    strip_accents,
)

_SIZE_RANK = {size: idx for idx, size in enumerate(SIZE_ORDER)}


def _fold(value: str | None) -> str:
    return strip_accents(normalize_whitespace(value)).casefold()


def is_auto_internal_code(code: str | None) -> bool:
    """Return True when the internal code was auto-generated with the `REL-` prefix."""
    return normalize_whitespace(code).upper().startswith("REL-")


def visible_code(code: str | None) -> str:
    """Hide machine-generated `REL-...` codes in everyday views while preserving manual codes."""
    cleaned = normalize_whitespace(code)
    if not cleaned or is_auto_internal_code(cleaned):
        return ""
    return cleaned


def _preferred_color_label(current: str | None, candidate: str) -> str:
    formatted = format_color_label(candidate)
    if current is None:
        return formatted
    # Prefer accented labels (e.g. "Fúcsia", "Verde Petróleo") over unaccented duplicates.
    if current.isascii() and not formatted.isascii():
        return formatted
    return current


def _canonical_size_label(size: str | None) -> str:
    cleaned = normalize_whitespace(size)
    if not cleaned:
        return ""
    upper = cleaned.upper()
    if upper in _SIZE_RANK or len(cleaned) <= 4:
        return upper
    return format_color_label(cleaned)


def extract_stock_facets(rows: Sequence[dict[str, Any]]) -> dict[str, list[str]]:
    """Collect unique, sorted color and size facet labels across stock overview entries."""
    colors_by_key: dict[str, str] = {}
    sizes_by_key: dict[str, str] = {}
    for entry in rows:
        prod = entry["product"]
        raw_color = normalize_whitespace(getattr(prod, "cor", None))
        if raw_color:
            ck = _fold(raw_color)
            colors_by_key[ck] = _preferred_color_label(colors_by_key.get(ck), raw_color)
        raw_size = normalize_whitespace(getattr(prod, "tamanho", None))
        if raw_size:
            sk = _fold(raw_size)
            sizes_by_key.setdefault(sk, _canonical_size_label(raw_size))

    colors = [colors_by_key[k] for k in sorted(colors_by_key)]
    sizes = sorted(sizes_by_key.values(), key=size_sort_key)
    return {"colors": colors, "sizes": sizes}


def filter_stock_rows(
    rows: Sequence[dict[str, Any]], *, cor: str = "", tamanho: str = ""
) -> list[dict[str, Any]]:
    """Filter stock overview entries by normalized color and/or size."""
    color_key = _fold(cor)
    size_key = _fold(tamanho)
    if not color_key and not size_key:
        return list(rows)
    filtered: list[dict[str, Any]] = []
    for entry in rows:
        prod = entry["product"]
        if color_key and _fold(getattr(prod, "cor", None)) != color_key:
            continue
        if size_key and _fold(getattr(prod, "tamanho", None)) != size_key:
            continue
        filtered.append(entry)
    return filtered


def build_color_size_matrix(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Group stock overview entries into a `Color x Size` matrix plus unclassified fallback."""
    color_labels: dict[str, str] = {}
    size_labels: dict[str, str] = {}
    cells_by_key: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    unclassified: list[dict[str, Any]] = []

    for entry in rows:
        prod = entry["product"]
        raw_color = normalize_whitespace(getattr(prod, "cor", None))
        raw_size = normalize_whitespace(getattr(prod, "tamanho", None))
        if not raw_color or not raw_size:
            unclassified.append(entry)
            continue
        ck = _fold(raw_color)
        color_labels[ck] = _preferred_color_label(color_labels.get(ck), raw_color)
        size_label = _canonical_size_label(raw_size)
        size_labels.setdefault(size_label, size_label)
        cells_by_key[ck][size_label].append(entry)

    sizes = sorted(size_labels.values(), key=size_sort_key)
    color_rows = []
    for ck in sorted(color_labels):
        row_cells: dict[str, list[dict[str, Any]]] = {}
        for size in sizes:
            entries = list(cells_by_key[ck].get(size, ()))
            entries.sort(key=lambda item: (_fold(item["product"].nome), item["product"].id))
            row_cells[size] = entries
        color_rows.append(
            {
                "color": color_labels[ck],
                "color_key": ck,
                "cells": row_cells,
            }
        )

    return {
        "sizes": sizes,
        "color_rows": color_rows,
        "unclassified": unclassified,
    }
