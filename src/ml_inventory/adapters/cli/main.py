"""CLI entrypoint for database initialization, backups, ODS inspection, and catalog bootstrap."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Sequence

from ml_inventory.adapters.spreadsheets.ods_estoque import (
    inspect_xlsx_headers,
    parse_ods_estoque,
)
from ml_inventory.adapters.sqlite.connection import backup_database, restore_database
from ml_inventory.adapters.sqlite.migrations import migrate_database
from ml_inventory.application.backups import BackupService
from ml_inventory.application.bootstrap import (
    apply_bootstrap_manifest,
    generate_bootstrap_manifest,
)
from ml_inventory.application.imports import ImportService
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoRetorno,
)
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

    p_vr = sub.add_parser(
        "verify-restore",
        help="Validate backup restore in an isolated temporary DB against active DB by SKU and Full positions.",
    )
    p_vr.add_argument("--backup", required=True, help="Backup .db file path.")
    p_vr.add_argument("--db", required=True, help="Active SQLite database path to confront against.")
    p_vr.add_argument(
        "--strict-match",
        action="store_true",
        help="Exit with non-zero status if restored balances diverge from active DB.",
    )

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

    p_prev = sub.add_parser(
        "preview-xlsx",
        help="Read-only preview of a Vendas BR or Estoque Geral Full XLSX file.",
    )
    p_prev.add_argument("--db", required=True, help="Path to SQLite database.")
    p_prev.add_argument("--xlsx", required=True, help="Path to .xlsx file.")
    p_prev.add_argument(
        "--abrangencia",
        choices=["completo", "parcial"],
        default="completo",
        help="Coverage for Estoque Geral Full snapshots (default: completo).",
    )
    p_prev.add_argument("--referencia-em", help="Optional ISO-8601 override timestamp.")

    p_imp = sub.add_parser(
        "import-xlsx",
        help="Transactionally import a Vendas BR or Estoque Geral Full XLSX file.",
    )
    p_imp.add_argument("--db", required=True, help="Path to SQLite database.")
    p_imp.add_argument("--xlsx", required=True, help="Path to .xlsx file.")
    p_imp.add_argument(
        "--abrangencia",
        choices=["completo", "parcial"],
        default="completo",
        help="Coverage for Estoque Geral Full snapshots (default: completo).",
    )
    p_imp.add_argument("--referencia-em", help="Optional ISO-8601 override timestamp.")

    p_lp = sub.add_parser("list-pendencias", help="List sanitized pending resolution items.")
    p_lp.add_argument("--db", required=True, help="Path to SQLite database.")
    p_lp.add_argument(
        "--status",
        choices=["ABERTA", "RESOLVIDA", "IGNORADA"],
        help="Filter by pending status.",
    )

    p_rl = sub.add_parser(
        "resolve-link",
        help="Link or exclude an unmapped identifier from a pending item and replay queue.",
    )
    p_rl.add_argument("--db", required=True, help="Path to SQLite database.")
    p_rl.add_argument("--pendencia-id", type=int, required=True, help="Pending item ID.")
    p_rl_target = p_rl.add_mutually_exclusive_group(required=True)
    p_rl_target.add_argument("--produto-id", type=int, help="Target physical product or kit ID.")
    p_rl_target.add_argument(
        "--fora-de-escopo",
        action="store_true",
        help="Mark this external identifier as out of scope.",
    )
    p_rl.add_argument(
        "--tipo-identificador",
        choices=[t.value for t in TipoIdentificadorExterno],
        help="Optional explicit identifier type to register.",
    )
    p_rl.add_argument("--fator", type=int, default=1, help="Quantity factor (default: 1).")
    p_rl.add_argument("--no-reapply", action="store_true", help="Do not replay open queue immediately.")

    p_re = sub.add_parser(
        "reapply-pendencias",
        help="Reapply open VINCULO_PRODUTO pendencias from sanitized payloads without files.",
    )
    p_re.add_argument("--db", required=True, help="Path to SQLite database.")

    p_rd = sub.add_parser(
        "resolve-dispatch",
        help="Resolve a CONFIRMACAO_DESPACHO pendencia.",
    )
    p_rd.add_argument("--db", required=True, help="Path to SQLite database.")
    p_rd.add_argument("--pendencia-id", type=int, required=True, help="Pending item ID.")
    p_rd_flag = p_rd.add_mutually_exclusive_group(required=True)
    p_rd_flag.add_argument("--dispatched", action="store_true", help="Confirm physical dispatch.")
    p_rd_flag.add_argument("--not-dispatched", action="store_true", help="Keep without dispatch.")
    p_rd.add_argument("--ocorrido-em", required=True, help="Aware ISO-8601 timestamp.")

    p_rr = sub.add_parser(
        "resolve-return",
        help="Resolve a DEVOLUCAO_AMBIGUA pendencia.",
    )
    p_rr.add_argument("--db", required=True, help="Path to SQLite database.")
    p_rr.add_argument("--pendencia-id", type=int, required=True, help="Pending item ID.")
    p_rr_disp = p_rr.add_mutually_exclusive_group(required=True)
    p_rr_disp.add_argument("--had-dispatch", action="store_true", help="Confirm prior dispatch occurred.")
    p_rr_disp.add_argument("--no-dispatch", action="store_true", help="Cancelled before dispatch.")
    p_rr.add_argument(
        "--tipo-retorno",
        choices=[t.value for t in TipoRetorno],
        help="Physical return classification (VENDA_OK or AVARIADA).",
    )
    p_rr.add_argument("--ocorrido-em", required=True, help="Aware ISO-8601 timestamp.")
    p_rr.add_argument("--motivo", help="Optional reason/notes.")

    p_fp = sub.add_parser("full-positions", help="Show latest official Full stock positions.")
    p_fp.add_argument("--db", required=True, help="Path to SQLite database.")

    p_backtest = sub.add_parser(
        "validar-previsao", help="Compara previsões de reposição no histórico local e imprime JSON."
    )
    p_backtest.add_argument("--db", required=True, help="Caminho para o banco SQLite existente.")
    p_backtest.add_argument("--inicio", required=True, type=date.fromisoformat, help="Início do período (AAAA-MM-DD).")
    p_backtest.add_argument("--fim", required=True, type=date.fromisoformat, help="Fim do período (AAAA-MM-DD).")
    p_backtest.add_argument("--janelas", type=int, default=8, help="Máximo de janelas de avaliação (padrão: 8).")

    p_srv = sub.add_parser("serve", help="Start the local web UI on 127.0.0.1:8765.")
    p_srv.add_argument("--db", help="Optional explicit path to SQLite database.")
    p_srv.add_argument("--data-dir", help="Optional explicit data directory.")
    p_srv.add_argument("--host", default="127.0.0.1", help="Local bind host (default: 127.0.0.1).")
    p_srv.add_argument("--port", type=int, help="Local port (default: 8765 real, 8766 pilot).")
    p_srv.add_argument(
        "--modo",
        choices=["real", "piloto"],
        help="Separação entre base real ('real') e piloto/teste ('piloto').",
    )
    p_srv.add_argument(
        "--piloto",
        action="store_true",
        help="Atalho para --modo piloto.",
    )
    p_srv.add_argument("--no-browser", action="store_true", help="Do not auto-open browser.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "validar-previsao":
        from ml_inventory.application.replenishment import ReplenishmentService
        from ml_inventory.domain.forecast_validation import run_backtest

        if args.janelas < 1:
            parser.error("--janelas deve ser maior que zero.")
        try:
            series = ReplenishmentService(args.db).load_backtest_series(
                start_date=args.inicio, end_date=args.fim
            )
            report = run_backtest(series, max_folds=args.janelas)
        except (InventoryError, sqlite3.Error, ValueError) as exc:
            print(f"Falha ao validar previsão: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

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

        if args.command == "verify-restore":
            res = BackupService(args.db).verify_backup_restore_isolated(args.backup)
            print(
                json.dumps(
                    {
                        "backup_path": str(res.backup_path),
                        "integrity_ok": res.integrity_ok,
                        "foreign_keys_ok": res.foreign_keys_ok,
                        "migrated_to_version": res.migrated_to_version,
                        "abertura_em_matches": res.abertura_em_matches,
                        "modo_base_matches": res.modo_base_matches,
                        "skus_checked": res.skus_checked,
                        "full_codes_checked": res.full_codes_checked,
                        "matches_active_db": res.matches_active_db,
                        "divergences": list(res.divergences),
                        "checked_at": res.checked_at,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            if not res.integrity_ok or not res.foreign_keys_ok:
                return 2
            if args.strict_match and not res.matches_active_db:
                return 3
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

        if args.command == "preview-xlsx":
            res = ImportService(args.db).preview_xlsx_import(
                args.xlsx,
                abrangencia=AbrangenciaLoteFull(args.abrangencia),
                referencia_em=args.referencia_em,
            )
            print(
                json.dumps(
                    {
                        "tipo": res.tipo.value,
                        "nome_arquivo": res.nome_arquivo,
                        "arquivo_hash": res.arquivo_hash,
                        "ja_importado_identico": res.ja_importado_identico,
                        "data_referencia": res.data_referencia,
                        "periodo_inicio": res.periodo_inicio,
                        "periodo_fim": res.periodo_fim,
                        "abrangencia": res.abrangencia.value if res.abrangencia else None,
                        "total_itens": res.total_itens,
                        "novos": res.novos,
                        "atualizados": res.atualizados,
                        "ja_importados": res.ja_importados,
                        "fora_escopo": res.fora_escopo,
                        "pendentes": res.pendentes,
                        "pacotes_pai_ignorados": res.pacotes_pai_ignorados,
                        "detalhes_pendentes": list(res.detalhes_pendentes),
                        "avisos": res.avisos,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command == "import-xlsx":
            migrate_database(args.db)
            res = ImportService(args.db).confirm_xlsx_import(
                args.xlsx,
                abrangencia=AbrangenciaLoteFull(args.abrangencia),
                referencia_em=args.referencia_em,
            )
            print(
                json.dumps(
                    {
                        "importacao_id": res.importacao_id,
                        "tipo": res.tipo.value,
                        "nome_arquivo": res.nome_arquivo,
                        "arquivo_hash": res.arquivo_hash,
                        "data_referencia": res.data_referencia,
                        "periodo_inicio": res.periodo_inicio,
                        "periodo_fim": res.periodo_fim,
                        "abrangencia": res.abrangencia.value if res.abrangencia else None,
                        "lote_full_id": res.lote_full_id,
                        "novos_aplicados": res.novos_aplicados,
                        "atualizados_aplicados": res.atualizados_aplicados,
                        "ja_importados_ignorados": res.ja_importados_ignorados,
                        "fora_escopo_registrados": res.fora_escopo_registrados,
                        "pendencias_abertas": res.pendencias_abertas,
                        "pacotes_pai_ignorados": res.pacotes_pai_ignorados,
                        "sugestoes_recebimento_full": list(res.sugestoes_recebimento_full),
                        "avisos": res.avisos,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command == "list-pendencias":
            status_filter = StatusPendencia(args.status) if args.status else None
            rows = InventoryService(args.db).list_pendencias(status_filter)
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return 0

        if args.command == "resolve-link":
            migrate_database(args.db)
            tipo_id = (
                TipoIdentificadorExterno(args.tipo_identificador)
                if args.tipo_identificador
                else None
            )
            res = ImportService(args.db).resolve_pending_link(
                args.pendencia_id,
                produto_id=args.produto_id,
                fora_de_escopo=bool(args.fora_de_escopo),
                tipo_identificador=tipo_id,
                fator_quantidade=args.fator,
                reapply=not args.no_reapply,
            )
            print(
                json.dumps(
                    {
                        "resolvidas": res.resolvidas,
                        "ainda_abertas": res.ainda_abertas,
                        "itens_aplicados": res.itens_aplicados,
                        "lotes_full_vinculados": res.lotes_full_vinculados,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "reapply-pendencias":
            migrate_database(args.db)
            res = ImportService(args.db).reapply_open_pendencias()
            print(
                json.dumps(
                    {
                        "resolvidas": res.resolvidas,
                        "ainda_abertas": res.ainda_abertas,
                        "itens_aplicados": res.itens_aplicados,
                        "lotes_full_vinculados": res.lotes_full_vinculados,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "resolve-dispatch":
            migrate_database(args.db)
            item = ImportService(args.db).resolve_pending_dispatch(
                args.pendencia_id,
                dispatched=bool(args.dispatched),
                ocorrido_em=args.ocorrido_em,
            )
            print(
                json.dumps(
                    {
                        "chave_item_externa": item.chave_item_externa if item else None,
                        "estado_estoque": item.estado_estoque.value if item else None,
                        "baixa_despacho_aplicada": item.baixa_despacho_aplicada if item else None,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "resolve-return":
            migrate_database(args.db)
            tipo_ret = TipoRetorno(args.tipo_retorno) if args.tipo_retorno else None
            item = ImportService(args.db).resolve_pending_return(
                args.pendencia_id,
                had_dispatch=bool(args.had_dispatch),
                tipo_retorno=tipo_ret,
                ocorrido_em=args.ocorrido_em,
                motivo=args.motivo,
            )
            print(
                json.dumps(
                    {
                        "chave_item_externa": item.chave_item_externa,
                        "estado_estoque": item.estado_estoque.value,
                        "tipo_retorno": item.tipo_retorno.value if item.tipo_retorno else None,
                        "baixa_despacho_aplicada": item.baixa_despacho_aplicada,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "full-positions":
            snaps = InventoryService(args.db).get_latest_full_positions()
            print(
                json.dumps(
                    [
                        {
                            "codigo_ml": s.codigo_ml,
                            "produto_id": s.produto_id,
                            "lote_id": s.lote_id,
                            "referencia_em": s.referencia_em,
                            "abrangencia": s.abrangencia.value,
                            "aptas_venda": s.aptas_venda,
                            "nao_aptas_venda": s.nao_aptas_venda,
                            "temporariamente_nao_aptas": s.temporariamente_nao_aptas,
                            "entrada_pendente": s.entrada_pendente,
                            "em_transferencia": s.em_transferencia,
                            "devolvidas_comprador": s.devolvidas_comprador,
                        }
                        for s in snaps
                    ],
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command == "serve":
            from ml_inventory.launcher import launch_app

            launch_app(
                host=args.host,
                port=args.port,
                data_dir=args.data_dir,
                db_path=args.db,
                modo="piloto" if args.piloto else args.modo,
                open_browser=not args.no_browser,
                block=True,
            )
            return 0

        parser.print_help()
        return 1
    except InventoryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
