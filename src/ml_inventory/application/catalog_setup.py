"""Confirm the seller's catalog choices and optional home-stock opening together."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime

from ml_inventory.adapters.mercadolivre.catalog import CatalogResult, CatalogRow
from ml_inventory.adapters.sqlite.connection import transaction
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import CATALOG_API_LINK_SOURCE, InventoryService
from ml_inventory.domain.enums import TipoIdentificadorExterno as Identifier
from ml_inventory.domain.errors import ValidationError
from ml_inventory.domain.models import ExternalLink, Product
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    build_external_identifier_value,
    normalize_code,
    normalize_whitespace,
)


@dataclass(frozen=True)
class CatalogGroup:
    code: str
    name: str
    product_id: int | None
    home_quantity: int | None


@dataclass(frozen=True)
class CatalogSetupResult:
    linked: int
    excluded: int
    opening_counts: int
    aliases_in_review: int


@dataclass(frozen=True)
class _Key:
    kind: Identifier
    value: str
    item_id: str | None = field(default=None, compare=False)
    variation_name: str | None = field(default=None, compare=False)

    @property
    def identity(self) -> tuple[str, str]:
        return self.kind.value, self.value


@dataclass(frozen=True)
class _Target:
    product_id: int | None
    factor: int = 1

    @property
    def excluded(self) -> bool:
        return self.product_id is None


def _listing_key(row: CatalogRow) -> _Key:
    variation = row.variation_name or None
    value, _, _ = build_external_identifier_value(
        Identifier.ANUNCIO_VARIACAO, anuncio_id=row.item_id, variacao=variation
    )
    return _Key(Identifier.ANUNCIO_VARIACAO, value, row.item_id, variation)


def _primary_key(row: CatalogRow) -> _Key:
    if row.variation_id:
        return _Key(Identifier.VARIATION_ID, normalize_code(row.variation_id))
    return _listing_key(row)


def _alias_keys(row: CatalogRow) -> list[_Key]:
    keys = []
    if row.variation_id and row.variation_name:
        keys.append(_listing_key(row))
    if row.sku:
        keys.append(_Key(Identifier.SKU_LOJA, normalize_code(row.sku)))
    full_code = row.codigo_ml or row.full_fallback_id
    if full_code:
        keys.append(_Key(Identifier.CODIGO_ML, normalize_code(full_code)))
    return keys


class CatalogSetupService:
    def __init__(self, inventory: InventoryService) -> None:
        self.inventory = inventory

    def _links(self, conn: sqlite3.Connection) -> dict[tuple[str, str], ExternalLink]:
        return {
            (row["tipo_identificador"], row["valor_identificador"]):
                self.inventory._row_to_external_link(row)
            for row in conn.execute("SELECT * FROM vinculos_externos")
        }

    def existing_assignments(self, catalog: CatalogResult) -> dict[int, ExternalLink]:
        with closing(self.inventory._connect()) as conn:
            links = self._links(conn)
        return {
            index: link
            for index, row in enumerate(catalog.rows)
            if (link := links.get(_primary_key(row).identity)) and link.confirmado
        }

    def save(
        self,
        catalog: CatalogResult,
        *,
        groups: list[CatalogGroup],
        assignments: dict[int, int | None],
        opening_at: datetime | None,
        refresh_aliases: bool = False,
    ) -> CatalogSetupResult:
        """Omit rows for review, send None to exclude, or assign a row to a group index."""
        if not assignments and not refresh_aliases:
            raise ValidationError("Selecione pelo menos um anúncio ou variação para salvar.")
        if refresh_aliases and assignments:
            raise ValidationError("Salve a seleção antes de atualizar os identificadores existentes.")
        if any(not 0 <= index < len(catalog.rows) for index in assignments):
            raise ValidationError("Uma seleção não faz parte do catálogo consultado.")
        occurrences = Counter(_primary_key(row) for row in catalog.rows)
        if any(occurrences[_primary_key(catalog.rows[index])] != 1 for index in assignments):
            raise ValidationError("Há identificadores repetidos na seleção. Deixe esses anúncios para revisão.")
        grouped: dict[int, list[CatalogRow]] = defaultdict(list)
        for index, group_index in assignments.items():
            if group_index is not None:
                grouped[group_index].append(catalog.rows[index])
        if set(grouped) != set(range(len(groups))):
            raise ValidationError("Associe ao menos um anúncio ou variação a cada grupo.")

        with closing(self.inventory._connect()) as conn, transaction(conn):
            config = conn.execute("SELECT abertura_em FROM configuracoes WHERE id = 1").fetchone()
            is_open = bool(config and config["abertura_em"])
            links = self._links(conn)
            products: list[Product] = []
            used_products: set[int] = set()
            opening_counts: list[tuple[int, int]] = []
            for index, group in enumerate(groups):
                product = self._group_product(conn, group, grouped[index], links)
                if product.id in used_products:
                    raise ValidationError(f"Reúna os anúncios de {product.codigo_interno} em um só grupo.")
                used_products.add(product.id)
                products.append(product)
                if product.eh_kit:
                    continue
                if any(row.kit_hint for row in grouped[index]):
                    raise ValidationError(
                        f"Há um possível kit em {product.codigo_interno}. Selecione um kit com composição "
                        "cadastrada ou deixe o anúncio para revisão."
                    )
                if not is_open:
                    if group.home_quantity is None or group.home_quantity < 0:
                        raise ValidationError(f"Informe a quantidade em casa de {product.codigo_interno}.")
                    opening_counts.append((product.id, group.home_quantity))

            targets: dict[int, _Target] = {}
            for index, group_index in assignments.items():
                key = _primary_key(catalog.rows[index])
                product_id = products[group_index].id if group_index is not None else None
                existing = links.get(key.identity)
                if existing and (existing.produto_id, existing.fora_de_escopo) != (
                    product_id, product_id is None
                ):
                    raise ValidationError(
                        f"{catalog.rows[index].item_id} já possui um vínculo diferente. "
                        "Atualize o catálogo e confira o vínculo."
                    )
                target = _Target(product_id, existing.fator_quantidade if existing else 1)
                targets[index] = target
                self._insert_link(conn, key, target)

            known_targets = {
                index: _Target(link.produto_id, link.fator_quantidade)
                for index, row in enumerate(catalog.rows)
                if (link := links.get(_primary_key(row).identity))
                and link.confirmado and (link.produto_id is not None or link.fora_de_escopo)
            }
            if refresh_aliases and not known_targets:
                raise ValidationError("Nenhum vínculo confirmado neste catálogo para atualizar.")
            unresolved = self._save_aliases(
                conn, catalog, targets, known_targets, links, refresh_aliases=refresh_aliases,
            )
            if opening_counts:
                if opening_at is None or opening_at.astimezone(SAO_PAULO_TZ) > datetime.now(SAO_PAULO_TZ):
                    raise ValidationError("Informe a data e hora em que a contagem de abertura foi feita.")
                if conn.execute("SELECT 1 FROM movimentacoes LIMIT 1").fetchone():
                    raise ValidationError(
                        "A base já tem movimentações. Confira os saldos e configure a abertura em Conferir estoque."
                    )
                self.inventory._record_opening_in_conn(
                    conn, abertura_em=opening_at, physical_counts=opening_counts,
                    motivo="Contagem física inicial pelo catálogo Mercado Livre",
                )
            excluded = sum(target.excluded for target in targets.values())
            if excluded or refresh_aliases:
                ImportService(self.inventory.db_path)._reapply_open_pendencias_in_conn(
                    conn, exclusions_only=True
                )
            return CatalogSetupResult(
                linked=len(targets) - excluded, excluded=excluded,
                opening_counts=len(opening_counts), aliases_in_review=unresolved,
            )

    def _group_product(
        self, conn: sqlite3.Connection, group: CatalogGroup, rows: list[CatalogRow],
        links: dict[tuple[str, str], ExternalLink],
    ) -> Product:
        if group.product_id is not None:
            product = self.inventory._fetch_product(conn, group.product_id)
        else:
            code, name = normalize_code(group.code), normalize_whitespace(group.name)
            if not code or not name:
                raise ValidationError("Informe o código interno e o nome de cada nova peça.")
            existing = conn.execute("SELECT id FROM produtos WHERE codigo_interno = ?", (code,)).fetchone()
            if existing is None:
                return self.inventory._register_product_in_conn(conn, codigo_interno=code, nome=name)
            product = self.inventory._fetch_product(conn, existing["id"])
            # A repeated POST may present the originally new group a second time.
            if product.nome != name or product.eh_kit or not all(
                (link := links.get(_primary_key(row).identity)) and link.produto_id == product.id
                and not link.fora_de_escopo for row in rows
            ):
                raise ValidationError(f"O código {code} já existe. Selecione a peça cadastrada no grupo.")

        if not product.ativo or product.fora_de_escopo or not product.controla_estoque:
            raise ValidationError(f"{product.codigo_interno} não é uma peça ou kit ativo de estoque.")
        if product.eh_kit and not self.inventory._fetch_kit_components(conn, product.id):
            raise ValidationError(f"Cadastre os componentes de {product.codigo_interno} antes de vincular.")
        return product

    def _save_aliases(
        self, conn: sqlite3.Connection, catalog: CatalogResult, selected: dict[int, _Target],
        known: dict[int, _Target], links: dict[tuple[str, str], ExternalLink],
        *, refresh_aliases: bool,
    ) -> int:
        occurrences: dict[_Key, list[int]] = defaultdict(list)
        for index, row in enumerate(catalog.rows):
            for key in _alias_keys(row):
                occurrences[key].append(index)
        unresolved = 0
        all_targets = known | selected
        touched = all_targets if refresh_aliases else selected
        for key, indices in occurrences.items():
            if not any(index in touched for index in indices):
                continue
            targets = {all_targets.get(index) for index in indices}
            # SKU and Full aliases depend on complete discovery. The listing key is local to its item.
            complete = not catalog.failed_item_ids or key.kind == Identifier.ANUNCIO_VARIACAO
            target = next(iter(targets)) if len(targets) == 1 else None
            existing = links.get(key.identity)
            if not complete or target is None or (
                existing and (
                    existing.produto_id, existing.fora_de_escopo, existing.fator_quantidade
                ) != (target.product_id, target.excluded, target.factor)
            ):
                unresolved += 1
                continue
            self._insert_link(conn, key, target)
        return unresolved

    def _insert_link(self, conn: sqlite3.Connection, key: _Key, target: _Target) -> None:
        self.inventory._add_external_link_in_conn(
            conn, tipo_identificador=key.kind,
            produto_id=target.product_id, anuncio_id=key.item_id, variacao=key.variation_name,
            valor=key.value, fator_quantidade=target.factor, fora_de_escopo=target.excluded,
            observacoes=CATALOG_API_LINK_SOURCE, allow_identical_reuse=True,
        )
