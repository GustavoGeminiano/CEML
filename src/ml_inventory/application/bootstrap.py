"""Catalog bootstrap service for ODS `ESTOQUE` sheets with explicit verification."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ml_inventory.adapters.spreadsheets.ods_estoque import (
    OdsEstoqueRow,
    OdsEstoqueStructure,
    parse_ods_estoque,
)
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    StatusImportacao,
    TipoIdentificadorExterno,
    TipoImportacao,
)
from ml_inventory.domain.errors import BootstrapError, ValidationError
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    build_external_identifier_value,
    normalize_code,
    normalize_whitespace,
)


@dataclass(frozen=True)
class BootstrapResult:
    """Summary of an applied catalog bootstrap transaction."""

    active_products: int
    out_of_scope_products: int
    kits_enrolled: int
    external_links_enrolled: int
    ignored_rows: int
    skipped_headers: int
    skipped_subtotals: int


@dataclass(frozen=True)
class _ParsedMapping:
    tipo: TipoIdentificadorExterno
    valor_identificador: str
    anuncio_norm: str | None
    var_norm: str | None
    variacao_original: str | None
    fator_quantidade: int
    confirmado: bool
    observacoes: str | None


def _now_iso() -> str:
    return datetime.now(SAO_PAULO_TZ).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _require_literal_bool(value: Any, *, field_name: str, context: str) -> bool:
    if not isinstance(value, bool):
        raise BootstrapError(
            f"{context} must provide a literal JSON boolean for {field_name!r} (got {value!r})."
        )
    return value


def _require_positive_int(value: Any, *, field_name: str, context: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BootstrapError(
            f"{context} must provide a strictly positive integer for {field_name!r} (got {value!r})."
        )
    return value


def _parse_mapping(mapping: Any, *, context: str) -> _ParsedMapping:
    if not isinstance(mapping, dict):
        raise BootstrapError(f"{context} external mapping must be an object.")
    try:
        tipo = TipoIdentificadorExterno(mapping["tipo_identificador"])
    except (KeyError, ValueError, TypeError) as exc:
        raise BootstrapError(f"Invalid external mapping tipo_identificador in {context}: {mapping!r}") from exc

    if "confirmado" not in mapping:
        raise BootstrapError(
            f"External mapping in {context} is missing explicit boolean 'confirmado'."
        )
    confirmado = _require_literal_bool(
        mapping["confirmado"], field_name="confirmado", context=f"External mapping in {context}"
    )

    if "fator_quantidade" in mapping and mapping["fator_quantidade"] is not None:
        fator = _require_positive_int(
            mapping["fator_quantidade"],
            field_name="fator_quantidade",
            context=f"External mapping in {context}",
        )
    else:
        fator = 1

    variacao = mapping.get("variacao")
    try:
        valor_identificador, anuncio_norm, var_norm = build_external_identifier_value(
            tipo,
            anuncio_id=mapping.get("anuncio_id"),
            variacao=variacao,
            valor=mapping.get("valor"),
        )
    except ValidationError as exc:
        raise BootstrapError(str(exc)) from exc

    return _ParsedMapping(
        tipo=tipo,
        valor_identificador=valor_identificador,
        anuncio_norm=anuncio_norm,
        var_norm=var_norm,
        variacao_original=normalize_whitespace(variacao) or None,
        fator_quantidade=fator,
        confirmado=confirmado,
        observacoes=normalize_whitespace(mapping.get("observacoes")) or None,
    )


def generate_bootstrap_manifest(
    ods_path: str | Path,
    *,
    sheet_name: str = "ESTOQUE",
) -> dict[str, Any]:
    """Build an unverified bootstrap manifest template from an ODS `ESTOQUE` sheet.

    No numeric balances are extracted, and no cross-sheet IDs are guessed.
    """
    structure = parse_ods_estoque(ods_path, sheet_name=sheet_name)
    items: list[dict[str, Any]] = []
    for row in structure.rows:
        items.append(
            {
                "row_number": row.row_number,
                "block_id": row.block_id,
                "ods_label": row.label,
                "is_duplicate_label": row.is_duplicate_label,
                "occurrence": row.occurrence,
                "decision": "UNVERIFIED",
                "identity_verified": False,
                "product": {
                    "codigo_interno": "",
                    "nome": "",
                    "modelo": "",
                    "cor": "",
                    "tamanho": "",
                    "categoria": "CALCA",
                },
                "external_mappings": [],
            }
        )

    return {
        "schema_version": 1,
        "source_sheet": structure.sheet_name,
        "blocks": list(structure.blocks),
        "skipped_header_rows": list(structure.skipped_header_rows),
        "skipped_subtotal_rows": list(structure.skipped_subtotal_rows),
        "duplicate_labels": list(structure.duplicate_labels),
        "items": items,
        "kits": [],
    }


def _match_ods_row(
    entry: dict[str, Any],
    structure: OdsEstoqueStructure,
) -> OdsEstoqueRow:
    label = normalize_whitespace(entry.get("ods_label"))
    row_number = entry.get("row_number")
    if not label:
        raise BootstrapError("Manifest item is missing 'ods_label'.")

    matched: OdsEstoqueRow | None = None
    if row_number is not None:
        if isinstance(row_number, bool) or not isinstance(row_number, int):
            raise BootstrapError(f"Manifest item row_number must be an integer (got {row_number!r}).")
        for r in structure.rows:
            if r.row_number == row_number and r.label == label:
                matched = r
                break
        if matched is None:
            raise BootstrapError(
                f"ODS row ({row_number}, {label!r}) not found in sheet {structure.sheet_name!r}."
            )
    else:
        matches = [r for r in structure.rows if r.label == label]
        if not matches:
            raise BootstrapError(f"ODS label {label!r} not found in sheet {structure.sheet_name!r}.")
        if len(matches) > 1:
            raise BootstrapError(
                f"ODS label {label!r} appears multiple times; specify 'row_number' to disambiguate."
            )
        matched = matches[0]

    if "block_id" in entry and entry["block_id"] is not None:
        if not isinstance(entry["block_id"], str):
            raise BootstrapError(
                f"Manifest item {label!r} block_id must be a string (got {entry['block_id']!r})."
            )
        provided_block = normalize_whitespace(entry["block_id"])
        if provided_block != matched.block_id:
            raise BootstrapError(
                f"Manifest item {label!r} (row {matched.row_number}) declares block_id "
                f"{provided_block!r}, expected {matched.block_id!r}."
            )

    return matched


def _product_has_history(conn: sqlite3.Connection, produto_id: int) -> bool:
    for table, col in (
        ("movimentacoes", "produto_id"),
        ("itens_pedido", "produto_id"),
        ("itens_pedido_componentes", "produto_id"),
        ("recebimentos_devolucao", "produto_id"),
        ("itens_remessa", "produto_id"),
        ("kits_componentes", "componente_produto_id"),
    ):
        row = conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ? LIMIT 1;", (produto_id,)).fetchone()
        if row is not None:
            return True
    return False


def _upsert_product(
    conn: sqlite3.Connection,
    *,
    codigo_interno: str,
    nome: str,
    modelo: str | None,
    cor: str | None,
    tamanho: str | None,
    categoria: str,
    eh_kit: bool,
    controla_estoque: bool,
    fora_de_escopo: bool,
    ativo: bool,
    origem_ods_aba: str | None,
    origem_ods_bloco: str | None,
    origem_ods_rotulo: str | None,
    now: str,
) -> tuple[int, bool]:
    """Insert or validate an existing product without mutating role or stock-backed identity."""
    code = normalize_code(codigo_interno)
    clean_name = normalize_whitespace(nome)
    if not code or not clean_name:
        raise BootstrapError("Product 'codigo_interno' and 'nome' must not be empty.")

    existing = conn.execute(
        "SELECT * FROM produtos WHERE codigo_interno = ?;", (code,)
    ).fetchone()
    if existing is not None:
        existing_role = (
            bool(existing["eh_kit"]),
            bool(existing["controla_estoque"]),
            bool(existing["fora_de_escopo"]),
            bool(existing["ativo"]),
        )
        desired_role = (eh_kit, controla_estoque, fora_de_escopo, ativo)
        if existing_role != desired_role:
            raise BootstrapError(
                f"Product {code!r} already exists with conflicting role "
                f"(existing eh_kit={existing_role[0]}, controla_estoque={existing_role[1]}, "
                f"fora_de_escopo={existing_role[2]}, ativo={existing_role[3]}; "
                f"requested {desired_role})."
            )
        pid = int(existing["id"])
        if _product_has_history(conn, pid):
            raise BootstrapError(
                f"Product {code!r} already has stock, order, shipment, or kit history and cannot be altered by bootstrap."
            )
        return pid, True

    cur = conn.execute(
        """
        INSERT INTO produtos (
            codigo_interno, nome, modelo, cor, tamanho, categoria,
            eh_kit, controla_estoque, fora_de_escopo, ativo,
            origem_ods_aba, origem_ods_bloco, origem_ods_rotulo,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            code,
            clean_name,
            normalize_whitespace(modelo) or None,
            normalize_code(cor) or None,
            normalize_code(tamanho) or None,
            normalize_code(categoria) or "CALCA",
            int(eh_kit),
            int(controla_estoque),
            int(fora_de_escopo),
            int(ativo),
            origem_ods_aba,
            origem_ods_bloco,
            origem_ods_rotulo,
            now,
            now,
        ),
    )
    return int(cur.lastrowid), False


def _insert_external_link_checked(
    conn: sqlite3.Connection,
    *,
    produto_id: int | None,
    parsed: _ParsedMapping,
    fora_de_escopo: bool,
    now: str,
) -> None:
    existing = conn.execute(
        """
        SELECT * FROM vinculos_externos
        WHERE tipo_identificador = ? AND valor_identificador = ?;
        """,
        (parsed.tipo.value, parsed.valor_identificador),
    ).fetchone()
    if existing is not None:
        same_target = (
            (int(existing["produto_id"]) if existing["produto_id"] is not None else None) == produto_id
            and bool(existing["fora_de_escopo"]) == fora_de_escopo
            and int(existing["fator_quantidade"]) == parsed.fator_quantidade
            and bool(existing["confirmado"]) == parsed.confirmado
        )
        if not same_target:
            raise BootstrapError(
                f"Conflicting external identifier ({parsed.tipo.value}, {parsed.valor_identificador!r}) "
                "is already mapped to another product or configuration."
            )
        return

    conn.execute(
        """
        INSERT INTO vinculos_externos (
            produto_id, tipo_identificador, valor_identificador,
            anuncio_id, variacao_normalizada, variacao_original,
            fator_quantidade, fora_de_escopo, confirmado,
            observacoes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            produto_id,
            parsed.tipo.value,
            parsed.valor_identificador,
            parsed.anuncio_norm,
            parsed.var_norm,
            parsed.variacao_original,
            parsed.fator_quantidade,
            int(fora_de_escopo),
            int(parsed.confirmado),
            parsed.observacoes,
            now,
            now,
        ),
    )


def apply_bootstrap_manifest(
    db_path: str | Path,
    ods_path: str | Path,
    manifest: dict[str, Any],
    *,
    sheet_name: str = "ESTOQUE",
) -> BootstrapResult:
    """Validate and apply an explicitly verified catalog bootstrap manifest atomically."""
    if not isinstance(manifest, dict):
        raise BootstrapError("Bootstrap manifest must be a JSON object.")

    ods_file = Path(ods_path)
    structure = parse_ods_estoque(ods_file, sheet_name=sheet_name)

    if "source_sheet" in manifest and manifest["source_sheet"] is not None:
        if manifest["source_sheet"] != structure.sheet_name:
            raise BootstrapError(
                f"Manifest source_sheet {manifest['source_sheet']!r} does not match {structure.sheet_name!r}."
            )
    if "blocks" in manifest and manifest["blocks"] is not None:
        if manifest["blocks"] != list(structure.blocks):
            raise BootstrapError(
                f"Manifest blocks {manifest['blocks']!r} do not match ODS structure blocks {list(structure.blocks)!r}."
            )

    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise BootstrapError(
            "Manifest must provide explicit 'items' decisions; raw ODS rows cannot be auto-enrolled."
        )

    kits_raw = manifest.get("kits")
    if kits_raw is None:
        kits_list: list[dict[str, Any]] = []
    elif isinstance(kits_raw, list):
        kits_list = kits_raw
    else:
        raise BootstrapError("Manifest 'kits' field must be a list when provided.")

    now = _now_iso()
    payload_hash = hashlib.sha256(
        f"{_sha256_file(ods_file)}:{json.dumps(manifest, sort_keys=True)}".encode("utf-8")
    ).hexdigest()

    # Validate manifest structure, literal confirmations, and intra-manifest uniqueness up front.
    seen_row_numbers: set[int] = set()
    seen_codes: set[str] = set()
    seen_external_keys: set[tuple[str, str]] = set()
    active_physical_codes_declared: set[str] = set()

    prepared_active: list[tuple[OdsEstoqueRow, dict[str, Any], str, str, list[_ParsedMapping]]] = []
    prepared_oos: list[tuple[OdsEstoqueRow, dict[str, Any], str, str, list[_ParsedMapping]]] = []
    ignored_count = 0

    for entry in items:
        if not isinstance(entry, dict):
            raise BootstrapError("Each manifest item must be an object.")
        ods_row = _match_ods_row(entry, structure)
        if ods_row.row_number in seen_row_numbers:
            raise BootstrapError(
                f"Duplicate ODS row reference {ods_row.row_number} ({ods_row.label!r}) in manifest."
            )
        seen_row_numbers.add(ods_row.row_number)

        raw_decision = entry.get("decision")
        if not isinstance(raw_decision, str):
            raise BootstrapError(
                f"Item {ods_row.label!r} (row {ods_row.row_number}) must declare a string 'decision'."
            )
        decision = normalize_whitespace(raw_decision).upper()
        if decision == "UNVERIFIED":
            raise BootstrapError(
                f"Item {ods_row.label!r} (row {ods_row.row_number}) has UNVERIFIED decision. "
                "Explicit selection ('ACTIVE', 'OUT_OF_SCOPE', or 'IGNORE') is required."
            )
        if decision == "IGNORE":
            ignored_count += 1
            continue

        if decision not in ("ACTIVE", "OUT_OF_SCOPE"):
            raise BootstrapError(
                f"Unsupported decision {decision!r} for {ods_row.label!r}."
            )

        prod_info = entry.get("product")
        if prod_info is None:
            prod_info = {}
        elif not isinstance(prod_info, dict):
            raise BootstrapError(f"Item {ods_row.label!r} 'product' must be an object.")

        raw_mappings = entry.get("external_mappings")
        if raw_mappings is None:
            raw_mappings = []
        elif not isinstance(raw_mappings, list):
            raise BootstrapError(f"Item {ods_row.label!r} 'external_mappings' must be a list.")

        if decision == "OUT_OF_SCOPE":
            codigo = normalize_code(
                prod_info.get("codigo_interno")
                or f"OOS-{ods_row.block_id}-{ods_row.row_number}-{ods_row.label}"
            )
            nome = normalize_whitespace(prod_info.get("nome")) or ods_row.label
            if not codigo or not nome:
                raise BootstrapError(f"Out-of-scope item {ods_row.label!r} requires valid code and name.")
            if codigo in seen_codes:
                raise BootstrapError(
                    f"Duplicate codigo_interno {codigo!r} in bootstrap manifest."
                )
            seen_codes.add(codigo)
            parsed_mappings = [
                _parse_mapping(m, context=f"OUT_OF_SCOPE {codigo}") for m in raw_mappings
            ]
            for pm in parsed_mappings:
                key = (pm.tipo.value, pm.valor_identificador)
                if key in seen_external_keys:
                    raise BootstrapError(
                        f"Duplicate external identifier {key!r} across manifest items/kits."
                    )
                seen_external_keys.add(key)
            prepared_oos.append((ods_row, prod_info, codigo, nome, parsed_mappings))
            continue

        # ACTIVE item
        if entry.get("identity_verified") is not True:
            raise BootstrapError(
                f"Active item {ods_row.label!r} has unverified identity (`identity_verified != true`)."
            )

        codigo = normalize_code(prod_info.get("codigo_interno"))
        nome = normalize_whitespace(prod_info.get("nome")) or ods_row.label
        if not codigo:
            raise BootstrapError(
                f"Active item {ods_row.label!r} must define 'product.codigo_interno'."
            )
        if codigo in seen_codes:
            raise BootstrapError(
                f"Duplicate codigo_interno {codigo!r} in bootstrap manifest."
            )
        seen_codes.add(codigo)

        parsed_mappings = [_parse_mapping(m, context=f"ACTIVE {codigo}") for m in raw_mappings]
        if not parsed_mappings or not any(pm.confirmado is True for pm in parsed_mappings):
            raise BootstrapError(
                f"Active item {ods_row.label!r} requires at least one confirmed external mapping."
            )
        for pm in parsed_mappings:
            key = (pm.tipo.value, pm.valor_identificador)
            if key in seen_external_keys:
                raise BootstrapError(
                    f"Duplicate external identifier {key!r} across manifest items/kits."
                )
            seen_external_keys.add(key)

        active_physical_codes_declared.add(codigo)
        prepared_active.append((ods_row, prod_info, codigo, nome, parsed_mappings))

    if not prepared_active:
        raise BootstrapError(
            "No ACTIVE products were selected; explicit active selection is required."
        )

    prepared_kits: list[tuple[dict[str, Any], str, str, list[dict[str, Any]], list[_ParsedMapping]]] = []
    for kit in kits_list:
        if not isinstance(kit, dict):
            raise BootstrapError("Each kit entry in manifest must be an object.")
        kit_code = normalize_code(kit.get("codigo_interno"))
        kit_name = normalize_whitespace(kit.get("nome"))
        if not kit_code or not kit_name:
            raise BootstrapError("Kit must define non-empty 'codigo_interno' and 'nome'.")
        if kit.get("identity_verified") is not True:
            raise BootstrapError(f"Kit {kit_code!r} has unverified identity (`identity_verified != true`).")
        if kit_code in seen_codes:
            raise BootstrapError(
                f"Kit codigo_interno {kit_code!r} conflicts with an existing product/kit code in manifest."
            )
        seen_codes.add(kit_code)

        raw_kit_mappings = kit.get("external_mappings")
        if not isinstance(raw_kit_mappings, list) or not raw_kit_mappings:
            raise BootstrapError(
                f"Kit {kit_code!r} requires at least one confirmed external mapping."
            )
        parsed_kit_mappings = [_parse_mapping(m, context=f"KIT {kit_code}") for m in raw_kit_mappings]
        if not any(pm.confirmado is True for pm in parsed_kit_mappings):
            raise BootstrapError(
                f"Kit {kit_code!r} requires at least one confirmed external mapping."
            )
        for pm in parsed_kit_mappings:
            key = (pm.tipo.value, pm.valor_identificador)
            if key in seen_external_keys:
                raise BootstrapError(
                    f"Duplicate external identifier {key!r} across manifest items/kits."
                )
            seen_external_keys.add(key)

        components = kit.get("components")
        if not isinstance(components, list) or not components:
            raise BootstrapError(f"Kit {kit_code!r} must declare at least one component.")

        seen_comp_codes: set[str] = set()
        seen_acc_names: set[str] = set()
        for comp in components:
            if not isinstance(comp, dict):
                raise BootstrapError(f"Kit {kit_code!r} component must be an object.")
            _require_positive_int(
                comp.get("quantidade"),
                field_name="quantidade",
                context=f"Kit {kit_code} component",
            )
            if "controla_estoque" not in comp:
                raise BootstrapError(
                    f"Kit {kit_code} component must declare explicit boolean 'controla_estoque'."
                )
            tracked = _require_literal_bool(
                comp["controla_estoque"],
                field_name="controla_estoque",
                context=f"Kit {kit_code} component",
            )
            if tracked:
                comp_code = normalize_code(comp.get("componente_codigo_interno"))
                if not comp_code:
                    raise BootstrapError(
                        f"Tracked component in kit {kit_code!r} requires 'componente_codigo_interno'."
                    )
                if comp_code == kit_code:
                    raise BootstrapError(f"Kit {kit_code!r} cannot reference itself as a component.")
                if comp_code in seen_comp_codes:
                    raise BootstrapError(
                        f"Kit {kit_code!r} lists duplicate tracked component {comp_code!r}."
                    )
                seen_comp_codes.add(comp_code)
            else:
                acc_name = normalize_whitespace(comp.get("nome_acessorio"))
                if not acc_name:
                    raise BootstrapError(
                        f"Untracked accessory in kit {kit_code!r} requires 'nome_acessorio'."
                    )
                acc_key = acc_name.casefold()
                if acc_key in seen_acc_names:
                    raise BootstrapError(
                        f"Kit {kit_code!r} lists duplicate untracked accessory {acc_name!r}."
                    )
                seen_acc_names.add(acc_key)

        prepared_kits.append((kit, kit_code, kit_name, components, parsed_kit_mappings))

    active_count = 0
    oos_count = 0
    kit_count = 0
    link_count = 0
    active_physical_codes: dict[str, int] = {}

    conn = connect_sqlite(db_path)
    try:
        with transaction(conn):
            existing_bootstrap = conn.execute(
                """
                SELECT arquivo_hash, resumo_json FROM importacoes
                WHERE tipo = ? AND status = ?
                ORDER BY id DESC LIMIT 1;
                """,
                (TipoImportacao.BOOTSTRAP_ODS.value, StatusImportacao.CONFIRMADA.value),
            ).fetchone()
            if existing_bootstrap is not None:
                if existing_bootstrap["arquivo_hash"] != payload_hash:
                    raise BootstrapError(
                        "Catalog bootstrap has already been applied with a different manifest or ODS; "
                        "reapplication with changes is not allowed."
                    )
                if existing_bootstrap["resumo_json"]:
                    return BootstrapResult(**json.loads(existing_bootstrap["resumo_json"]))

            for ods_row, prod_info, codigo, nome, parsed_mappings in prepared_oos:
                pid, _ = _upsert_product(
                    conn,
                    codigo_interno=codigo,
                    nome=nome,
                    modelo=prod_info.get("modelo"),
                    cor=prod_info.get("cor"),
                    tamanho=prod_info.get("tamanho"),
                    categoria=prod_info.get("categoria") or "FORA_DE_ESCOPO",
                    eh_kit=False,
                    controla_estoque=False,
                    fora_de_escopo=True,
                    ativo=False,
                    origem_ods_aba=structure.sheet_name,
                    origem_ods_bloco=ods_row.block_id,
                    origem_ods_rotulo=ods_row.label,
                    now=now,
                )
                oos_count += 1
                for pm in parsed_mappings:
                    _insert_external_link_checked(
                        conn,
                        produto_id=pid,
                        parsed=pm,
                        fora_de_escopo=True,
                        now=now,
                    )
                    link_count += 1

            for ods_row, prod_info, codigo, nome, parsed_mappings in prepared_active:
                pid, _ = _upsert_product(
                    conn,
                    codigo_interno=codigo,
                    nome=nome,
                    modelo=prod_info.get("modelo"),
                    cor=prod_info.get("cor"),
                    tamanho=prod_info.get("tamanho"),
                    categoria=prod_info.get("categoria") or "CALCA",
                    eh_kit=False,
                    controla_estoque=True,
                    fora_de_escopo=False,
                    ativo=True,
                    origem_ods_aba=structure.sheet_name,
                    origem_ods_bloco=ods_row.block_id,
                    origem_ods_rotulo=ods_row.label,
                    now=now,
                )
                active_physical_codes[codigo] = pid
                active_count += 1
                for pm in parsed_mappings:
                    _insert_external_link_checked(
                        conn,
                        produto_id=pid,
                        parsed=pm,
                        fora_de_escopo=False,
                        now=now,
                    )
                    link_count += 1

            for kit, kit_code, kit_name, components, parsed_kit_mappings in prepared_kits:
                kit_id, kit_existed = _upsert_product(
                    conn,
                    codigo_interno=kit_code,
                    nome=kit_name,
                    modelo=kit.get("modelo"),
                    cor=kit.get("cor"),
                    tamanho=kit.get("tamanho"),
                    categoria="KIT",
                    eh_kit=True,
                    controla_estoque=True,
                    fora_de_escopo=False,
                    ativo=True,
                    origem_ods_aba=structure.sheet_name,
                    origem_ods_bloco=kit.get("block_id"),
                    origem_ods_rotulo=kit.get("ods_label"),
                    now=now,
                )

                desired_comp_rows: list[tuple[int | None, str | None, int, bool]] = []
                for comp in components:
                    qty = int(comp["quantidade"])
                    tracked = bool(comp["controla_estoque"])
                    if tracked:
                        comp_code = normalize_code(comp.get("componente_codigo_interno"))
                        comp_id = active_physical_codes.get(comp_code)
                        if comp_id is None:
                            row = conn.execute(
                                """
                                SELECT id FROM produtos
                                WHERE codigo_interno = ?
                                  AND eh_kit = 0
                                  AND fora_de_escopo = 0
                                  AND controla_estoque = 1
                                  AND ativo = 1;
                                """,
                                (comp_code,),
                            ).fetchone()
                            if row is None:
                                raise BootstrapError(
                                    f"Kit {kit_code} references unknown, inactive, out-of-scope, "
                                    f"or non-physical component {comp_code!r}."
                                )
                            comp_id = int(row["id"])
                        desired_comp_rows.append((comp_id, None, qty, True))
                    else:
                        acc_name = normalize_whitespace(comp.get("nome_acessorio"))
                        desired_comp_rows.append((None, acc_name, qty, False))

                if kit_existed:
                    existing_comps = conn.execute(
                        """
                        SELECT componente_produto_id, nome_acessorio, quantidade, controla_estoque
                        FROM kits_componentes
                        WHERE kit_produto_id = ?;
                        """,
                        (kit_id,),
                    ).fetchall()
                    existing_set = {
                        (
                            int(r["componente_produto_id"])
                            if r["componente_produto_id"] is not None
                            else None,
                            r["nome_acessorio"],
                            int(r["quantidade"]),
                            bool(r["controla_estoque"]),
                        )
                        for r in existing_comps
                    }
                    if existing_set != set(desired_comp_rows):
                        raise BootstrapError(
                            f"Kit {kit_code!r} already exists with different component composition; "
                            "bootstrap cannot mutate existing kit composition."
                        )
                else:
                    for comp_id, acc_name, qty, tracked in desired_comp_rows:
                        conn.execute(
                            """
                            INSERT INTO kits_componentes (
                                kit_produto_id, componente_produto_id, nome_acessorio,
                                quantidade, controla_estoque, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?);
                            """,
                            (kit_id, comp_id, acc_name, qty, int(tracked), now),
                        )

                for pm in parsed_kit_mappings:
                    _insert_external_link_checked(
                        conn,
                        produto_id=kit_id,
                        parsed=pm,
                        fora_de_escopo=False,
                        now=now,
                    )
                    link_count += 1
                kit_count += 1

            summary = {
                "active_products": active_count,
                "out_of_scope_products": oos_count,
                "kits_enrolled": kit_count,
                "external_links_enrolled": link_count,
                "ignored_rows": ignored_count,
                "skipped_headers": len(structure.skipped_header_rows),
                "skipped_subtotals": len(structure.skipped_subtotal_rows),
            }
            conn.execute(
                """
                INSERT INTO importacoes (
                    tipo, nome_arquivo, arquivo_hash, status,
                    resumo_json, created_at, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    TipoImportacao.BOOTSTRAP_ODS.value,
                    ods_file.name,
                    payload_hash,
                    StatusImportacao.CONFIRMADA.value,
                    json.dumps(summary, ensure_ascii=False),
                    now,
                    now,
                ),
            )

            InventoryService(db_path)._record_daily_snapshots_in_conn(
                conn,
                snapshot_date=datetime.fromisoformat(now).date(),
                produto_ids=None,
                fonte="IMPORTACAO_BOOTSTRAP_ODS",
            )
            return BootstrapResult(**summary)
    finally:
        conn.close()
