"""Read-only seller catalog from the Mercado Livre API."""

import re
from dataclasses import dataclass
from typing import Any

from ml_inventory.adapters.mercadolivre.client import MercadoLivreAPIError, MercadoLivreClient


@dataclass(frozen=True)
class CatalogRow:
    item_id: str
    variation_id: str | None
    title: str
    sku: str | None
    codigo_ml: str | None
    description: str
    status: str
    variation_name: str = ""
    kit_hint: bool = False
    full_fallback_id: str | None = None


@dataclass(frozen=True)
class CatalogResult:
    rows: list[CatalogRow]
    failed_item_ids: list[str]
    seller_id: str | None = None


def _text(value: Any) -> str | None:
    return str(value).strip() if value is not None and str(value).strip() else None


def _attributes(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    values = payload.get(key)
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _sku(payload: dict[str, Any]) -> str | None:
    for attr in _attributes(payload, "attributes"):
        if attr.get("id") == "SELLER_SKU":
            value = _text(attr.get("value_name"))
            if value:
                return value
    return _text(payload.get("seller_sku")) or _text(payload.get("seller_custom_field"))


def _description(payload: dict[str, Any]) -> str:
    parts = []
    for attr in _attributes(payload, "attribute_combinations") + _attributes(payload, "attributes"):
        name, value = _text(attr.get("name")), _text(attr.get("value_name"))
        if name and value and attr.get("id") != "SELLER_SKU":
            parts.append(f"{name}: {value}")
    return " · ".join(parts)


def fetch_item_details(
    client: MercadoLivreClient, item_ids: list[str],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Keep successful detail batches and identify failed or omitted listings."""
    items: dict[str, dict[str, Any]] = {}
    failed: list[str] = []
    for start in range(0, len(item_ids), 20):
        batch = item_ids[start:start + 20]
        try:
            details = client.get_items_details(batch)
        except MercadoLivreAPIError:
            failed.extend(batch)
            continue
        by_id = {
            str(item["id"]): item for item in details
            if isinstance(item, dict) and item.get("id") is not None
        }
        for item_id in batch:
            if item_id not in by_id:
                failed.append(item_id)
            else:
                items[item_id] = by_id[item_id]
    return items, failed


def fetch_catalog(client: MercadoLivreClient) -> CatalogResult:
    """Fetch active and paused listings, including the combinations each one sells."""
    seller_id = _text(client.get_me().get("id"))
    if not seller_id:
        raise MercadoLivreAPIError("Não foi possível obter seller_id da conta Mercado Livre.")
    item_ids = client.list_seller_item_ids(seller_id)
    items, failed = fetch_item_details(client, item_ids)
    rows: list[CatalogRow] = []
    for item_id, item in items.items():
        variants = item.get("variations")
        if variants is None:
            variants = []
        if not isinstance(variants, list) or any(
            not isinstance(v, dict) or not _text(v.get("id")) for v in variants
        ):
            failed.append(item_id)
            continue
        variation_ids = {_text(v["id"]) for v in variants}
        if len(variation_ids) != len(variants):
            failed.append(item_id)
            continue
        title = _text(item.get("title")) or ""
        kit_hint = bool(re.search(r"\b(?:kits?|combos?|conjuntos?|packs?)\b", title, re.I))
        shipping = item.get("shipping")
        is_full = isinstance(shipping, dict) and str(shipping.get("logistic_type")).lower() == "fulfillment"
        for variant in variants or [None]:
            source = variant if variant is not None else item
            inventory_id = _text(source.get("inventory_id"))
            rows.append(CatalogRow(
                item_id=item_id,
                variation_id=_text(variant.get("id")) if variant is not None else None,
                title=title,
                sku=_sku(source),
                codigo_ml=inventory_id,
                description=_description(source),
                status=_text(item.get("status")) or "",
                variation_name=" | ".join(
                    value for attr in _attributes(source, "attribute_combinations")
                    if (value := _text(attr.get("value_name")))
                ),
                kit_hint=kit_hint,
                full_fallback_id=_text(source.get("user_product_id")) if is_full and not inventory_id else None,
            ))
    return CatalogResult(rows, failed, seller_id)
