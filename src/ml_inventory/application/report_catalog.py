"""Conservative catalog registration from the two inventory report formats."""

import hashlib
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import TipoIdentificadorExterno as Identifier
from ml_inventory.domain.models import ParsedEstoqueFullReport, ParsedVendasBrReport
from ml_inventory.domain.normalization import (
    build_external_identifier_value,
    normalize_code,
    normalize_whitespace,
    strip_accents,
)

REPORT_CATALOG_SOURCE = "Cadastro automático por relatório do Mercado Livre"
_COLORS = (
    "verde militar", "verde petróleo", "verde-escuro", "azul marinho",
    "preto", "marrom", "azul", "verde", "fúcsia", "marsala", "cinza", "rosa", "bordô",
)


def _fold(text: str | None) -> str:
    return strip_accents(normalize_whitespace(text)).casefold()


@dataclass(frozen=True)
class _Candidate:
    sku: str
    title: str
    color: str
    size: str
    kind: Identifier
    value: str
    listing: str | None = None
    variation: str | None = None
    full_listings: tuple[str, ...] = ()

    @property
    def variant(self) -> tuple[str, str]:
        return _fold(self.color), _fold(self.size)


def is_composite_title(title: str | None) -> bool:
    return bool(re.search(
        r"\b(?:kit|conjunto|combo|lote|pack|unidades)\b|\+|\b\d+\s*(?:calcas|leggings)\b",
        _fold(title),
    ))


def extract_single_calca_variant(
    title: str | None, variation: str | None = None
) -> tuple[str, str] | None:
    """Extract `(color, size)` for a single non-composite Calça/Legging listing."""
    label = _fold(title)
    if (
        not title
        or not re.match(r"^(?:calca\b|legging\b)", label)
        or is_composite_title(title)
    ):
        return None
    attrs = {}
    for part in (variation or "").split("|"):
        key, sep, attr = part.partition(":")
        if sep:
            attrs[_fold(key)] = normalize_whitespace(attr)

    size_match = re.search(r"\b(P|M|G|GG|XG|XGG|PP)\s*$", label, re.IGNORECASE)
    size = attrs.get("tamanho") or (size_match[1] if size_match else "")
    if not re.fullmatch(r"PP|P|M|G|GG|XG|XGG", size.upper()):
        return None
    color = attrs.get("cor")
    if not color:
        tail = label[:size_match.start()].strip() if size_match else label
        tail = re.sub(r"\bpreta\b", "preto", tail)
        for option in _COLORS:
            match = re.search(rf"\b{re.escape(_fold(option))}\b", tail)
            if match:
                color = option
                break
    if not color:
        return None
    return normalize_whitespace(color), size.upper()


def _candidate(
    sku: str | None, title: str | None, kind: Identifier, value: str | None, *,
    listing: str | None = None, variation: str | None = None,
    full_listings: tuple[str, ...] = (),
) -> _Candidate | None:
    sku = normalize_code(sku)
    if not sku or sku in {"N/A", "-", "SEM SKU"} or not value or not title:
        return None
    variant = extract_single_calca_variant(title, variation)
    if variant is None:
        return None
    color, size = variant
    return _Candidate(sku, title, color, size, kind, value, listing, variation, full_listings)


def register_report_products(
    conn: sqlite3.Connection,
    inventory: InventoryService,
    report: ParsedVendasBrReport | ParsedEstoqueFullReport,
    *,
    auto_group: bool = True,
) -> int:
    """Register single physical pieces with a consistent seller SKU and variant."""
    groups: dict[str, list[_Candidate]] = defaultdict(list)
    ambiguous_skus = set()
    if isinstance(report, ParsedVendasBrReport):
        for row in report.items:
            kind = Identifier.VARIATION_ID if row.variation_id_bruto else Identifier.ANUNCIO_VARIACAO
            listing = row.anuncio_id_bruto
            value = row.variation_id_bruto or listing
            if row.pertence_a_kit:
                ambiguous_skus.add(normalize_code(row.sku_bruto))
                continue
            candidate = _candidate(
                row.sku_bruto, row.titulo_anuncio_bruto, kind, value,
                listing=listing, variation=row.variacao_bruta,
            )
            if candidate:
                groups[candidate.sku].append(candidate)
            elif row.titulo_anuncio_bruto:
                ambiguous_skus.add(normalize_code(row.sku_bruto))
    else:
        for entry in report.entries:
            candidate = _candidate(
                entry.sku_bruto, entry.titulo_produto, Identifier.CODIGO_ML, entry.codigo_ml,
                full_listings=entry.anuncios,
            )
            if candidate:
                groups[candidate.sku].append(candidate)
            elif entry.titulo_produto:
                ambiguous_skus.add(normalize_code(entry.sku_bruto))

    links = {
        (r["tipo_identificador"], r["valor_identificador"]): r
        for r in conn.execute("SELECT * FROM vinculos_externos")
    }
    listing_links = defaultdict(list)
    for link in links.values():
        if link["anuncio_id"]:
            listing_links[_listing_number(link["anuncio_id"])].append(link)
    identity_skus: dict[tuple[str, str], set[str]] = defaultdict(set)
    for sku, candidates in groups.items():
        for candidate in candidates:
            key, _ = _identity(candidate)
            identity_skus[key].add(sku)
    created = 0
    created_ids: set[int] = set()
    for sku, candidates in sorted(groups.items()):
        if sku in ambiguous_skus or len({c.variant for c in candidates}) != 1:
            continue
        sample = candidates[0]
        by_key = {}
        evidence = {}
        for candidate in candidates:
            key, kwargs = _identity(candidate)
            if len(identity_skus[key]) > 1:
                continue
            by_key[key] = (candidate.kind, kwargs)
            if key in links:
                evidence[key] = links[key]
            for listing in candidate.full_listings:
                for link in listing_links[_listing_number(listing)]:
                    evidence[(link["tipo_identificador"], link["valor_identificador"])] = link
        sku_key = (Identifier.SKU_LOJA.value, sku)
        if sku_key in links:
            evidence[sku_key] = links[sku_key]
        if any(
            not link["confirmado"] or link["fora_de_escopo"] or link["fator_quantidade"] != 1
            for link in evidence.values()
        ):
            continue
        if all(key in links for key in by_key):
            continue
        code = normalize_code("REL-" + hashlib.sha256(sku.encode()).hexdigest()[:24])
        existing = conn.execute(
            "SELECT * FROM produtos WHERE codigo_interno = ?;", (code,)
        ).fetchone()
        targets = {link["produto_id"] for link in evidence.values()}
        if existing:
            targets.add(existing["id"])
        if len(targets) > 1 or None in targets:
            continue
        if targets:
            product = inventory._fetch_product(conn, next(iter(targets)))
            if (
                product.eh_kit or not product.ativo or product.fora_de_escopo
                or not product.controla_estoque
                or (_fold(product.cor), _fold(product.tamanho)) != sample.variant
            ):
                continue
        else:
            product = inventory._register_product_in_conn(
                conn, codigo_interno=code, nome=sample.title,
                modelo="Legging" if "legging" in _fold(sample.title) else "Calça",
                cor=sample.color, tamanho=sample.size, observacoes=f"{REPORT_CATALOG_SOURCE} · SKU {sku}",
            )
            created += 1
            created_ids.add(product.id)

        for key, (kind, kwargs) in by_key.items():
            if key not in links:
                link = inventory._add_external_link_in_conn(
                    conn, tipo_identificador=kind, produto_id=product.id,
                    confirmado=True, observacoes=REPORT_CATALOG_SOURCE, **kwargs,
                )
                links[key] = conn.execute("SELECT * FROM vinculos_externos WHERE id = ?", (link.id,)).fetchone()
    if auto_group and created_ids:
        inventory._auto_group_report_products_in_conn(conn, target_produto_ids=created_ids)
    return created


def _identity(candidate: _Candidate) -> tuple[tuple[str, str], dict[str, str | None]]:
    kwargs = (
        dict(anuncio_id=candidate.listing, variacao=candidate.variation)
        if candidate.kind == Identifier.ANUNCIO_VARIACAO else dict(valor=candidate.value)
    )
    value, _, _ = build_external_identifier_value(candidate.kind, **kwargs)
    return (candidate.kind.value, value), kwargs


def _listing_number(value: str) -> str:
    return normalize_code(value).removeprefix("MLB").lstrip("-")
