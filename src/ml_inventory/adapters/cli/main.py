"""CLI entrypoint for database initialization, backups, ODS inspection, and catalog bootstrap."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from ml_inventory.adapters.spreadsheets.ods_estoque import (
    inspect_xlsx_headers,
    parse_ods_estoque,
)
from ml_inventory.adapters.sqlite.connection import backup_database, restore_database
from ml_inventory.adapters.sqlite.migrations import migrate_database
from ml_inventory.application.bootstrap import (
    apply_bootstrap_manifest,
    generate_bootstrap_manifest,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.errors import InventoryError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ml-inventory",
        description="Local Mercado Livre inventory database and catalog bootstrap CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-db", help="Initialize or migrate SQLite database.")
    p_init.add_argument("--db", required=True, help="Path to SQLite database file.")
    p_init.add_argument("--backup-dir", help="Optional backup folder path.")

    p_bak = sub.add_parser("backup", help="Create a consistent native SQLite backup.")
    p_bak.add_argument("--db", required=True, help="Source SQLite database path.")
    p_bak.add_argument("--backup-dir", required=True, help="Destination backup directory.")

    p_res = sub.add_parser("restore", help="Restore SQLite database from backup.")
    p_res.add_argument("--backup", required=True, help="Backup .db file path.")
    p_res.add_argument("--db", required=True, help="Target SQLite database path.")

    p_ods = sub.add_parser(
        "inspect-ods",
        help="Inspect ODS ESTOQUE structure without reading balances.",
    )
    p_ods.add_argument("--ods", required=True, help="Path to .ods file.")
    p_ods.add_argument("--sheet", default="ESTOQUE", help="Sheet name (default: ESTOQUE).")

    p_xlsx = sub.add_parser(
        "inspect-xlsx-headers",
        help="Validate XLSX header structure without reading data rows.",
    )
    p_xlsx.add_argument("--xlsx", required=True, help="Path to .xlsx file.")

    p_gen = sub.add_parser(
        "generate-manifest",
        help="Generate an UNVERIFIED catalog bootstrap manifest from ODS ESTOQUE.",
    )
    p_gen.add_argument("--ods", required=True, help="Path to .ods file.")
    p_gen.add_argument(
        "--output",
        default="data/manifest.json",
        help="Output manifest JSON path (default: data/manifest.json).",
    )
    p_gen.add_argument("--sheet", default="ESTOQUE", help="Sheet name (default: ESTOQUE).")

    p_boot = sub.add_parser(
        "bootstrap",
        help="Enroll verified active products, out-of-scope items, kits, and external links.",
    )
    p_boot.add_argument("--db", required=True, help="Path to SQLite database.")
    p_boot.add_argument("--ods", required=True, help="Path to .ods file.")
    p_boot.add_argument(
        "--manifest",
        help="Path to explicitly verified manifest JSON (required for enrollment).",
    )
    p_boot.add_argument("--sheet", default="ESTOQUE", help="Sheet name (default: ESTOQUE).")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init-db":
            res = migrate_database(args.db, backup_dir=args.backup_dir)
            if args.backup_dir:
                InventoryService(args.db).configure_backup_folder(args.backup_dir)
            print(
                json.dumps(
                    {
                        "previous_version": res.previous_version,
                        "current_version": res.current_version,
                        "applied_versions": list(res.applied_versions),
                        "backup_path": str(res.backup_path) if res.backup_path else None,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "backup":
            dest = backup_database(args.db, args.backup_dir)
            print(json.dumps({"backup_path": str(dest)}, indent=2))
            return 0

        if args.command == "restore":
            target = restore_database(args.backup, args.db)
            print(json.dumps({"restored_db": str(target)}, indent=2))
            return 0

        if args.command == "inspect-ods":
            structure = parse_ods_estoque(args.ods, sheet_name=args.sheet)
            print(
                json.dumps(
                    {
                        "sheet_name": structure.sheet_name,
                        "total_raw_rows": structure.total_raw_rows,
                        "blocks_count": len(structure.blocks),
                        "blocks": list(structure.blocks),
                        "candidate_rows_count": len(structure.rows),
                        "skipped_header_rows": list(structure.skipped_header_rows),
                        "skipped_subtotal_rows": list(structure.skipped_subtotal_rows),
                        "duplicate_labels_count": len(structure.duplicate_labels),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "inspect-xlsx-headers":
            info = inspect_xlsx_headers(args.xlsx)
            print(
                json.dumps(
                    {
                        "report_kind": info.report_kind,
                        "sheet_name": info.sheet_name,
                        "total_rows": info.total_rows,
                        "is_valid": info.is_valid,
                        "matched_headers": list(info.matched_headers),
                        "missing_headers": list(info.missing_headers),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "generate-manifest":
            manifest = generate_bootstrap_manifest(args.ods, sheet_name=args.sheet)
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
            print(
                json.dumps(
                    {
                        "manifest_path": str(out_path),
                        "items_count": len(manifest["items"]),
                        "blocks_count": len(manifest["blocks"]),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "bootstrap":
            if not args.manifest:
                print(
                    "Error: --manifest is required. Generate a template with "
                    "'ml-inventory generate-manifest', explicitly mark ACTIVE/OUT_OF_SCOPE/IGNORE "
                    "decisions and verified external mappings, then re-run bootstrap.",
                    file=sys.stderr,
                )
                return 2

            migrate_database(args.db)
            manifest_data = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            result = apply_bootstrap_manifest(
                args.db,
                args.ods,
                manifest_data,
                sheet_name=args.sheet,
            )
            print(
                json.dumps(
                    {
                        "active_products": result.active_products,
                        "out_of_scope_products": result.out_of_scope_products,
                        "kits_enrolled": result.kits_enrolled,
                        "external_links_enrolled": result.external_links_enrolled,
                        "ignored_rows": result.ignored_rows,
                        "skipped_headers": result.skipped_headers,
                        "skipped_subtotals": result.skipped_subtotals,
                    },
                    indent=2,
                )
            )
            return 0

        parser.print_help()
        return 1
    except InventoryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
