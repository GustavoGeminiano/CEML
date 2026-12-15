"""Consistent, rotated, automatic, and secondary-copy SQLite backup & safe restore service."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from ml_inventory.adapters.sqlite.connection import (
    backup_database,
    restore_database,
    verify_sqlite_integrity,
)
from ml_inventory.adapters.sqlite.migrations import (
    DEFAULT_MIGRATIONS,
    LATEST_SCHEMA_VERSION,
    get_user_version,
    migrate_database,
)
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import ModoBase
from ml_inventory.domain.errors import MigrationError, ValidationError
from ml_inventory.domain.normalization import SAO_PAULO_TZ


@dataclass(frozen=True)
class BackupFileInfo:
    """Metadata for a single SQLite backup file."""

    name: str
    path: Path
    kind: str
    size_bytes: int
    modified_at: str


@dataclass(frozen=True)
class SkuRestoreComparison:
    """Per-SKU confrontation between active DB and an isolated restored backup."""

    codigo_interno: str
    nome: str
    present_in_active: bool
    present_in_restored: bool
    active_fisico: int | None
    restored_fisico: int | None
    active_reservado: int | None
    restored_reservado: int | None
    active_indisponivel: int | None
    restored_indisponivel: int | None
    active_em_transito: int | None
    restored_em_transito: int | None
    active_full_aptas: int | None
    restored_full_aptas: int | None
    active_full_referencia: str | None
    restored_full_referencia: str | None
    matches: bool
    diff_fields: tuple[str, ...]
    active_devolucoes_em_transito: int | None = None
    restored_devolucoes_em_transito: int | None = None


@dataclass(frozen=True)
class RestoreValidationResult:
    """Result of validating a backup via isolated temporary restore without altering active DB."""

    backup_path: Path
    integrity_ok: bool
    foreign_keys_ok: bool
    migrated_to_version: int
    abertura_em_matches: bool
    modo_base_matches: bool
    skus_checked: int
    full_codes_checked: int
    matches_active_db: bool
    sku_comparisons: tuple[SkuRestoreComparison, ...]
    divergences: tuple[str, ...]
    checked_at: str


@dataclass(frozen=True)
class BackupRunResult:
    """Result of executing a primary + optional secondary backup."""

    kind: str
    primary_path: Path
    secondary_path: Path | None
    secondary_error: str | None
    removed_primary: tuple[Path, ...]
    removed_secondary: tuple[Path, ...]
    created_at: str
    restore_validation: RestoreValidationResult | None = None


@dataclass(frozen=True)
class RestoreResult:
    """Result of safely restoring a SQLite database from a verified backup."""

    restored_from: Path
    target_db_path: Path
    pre_restore_backup: Path | None
    migrated_to_version: int


def _classify_backup_kind(filename: str, stem: str) -> str:
    if f"{stem}_auto_" in filename:
        return "auto"
    if f"{stem}_manual_" in filename:
        return "manual"
    if f"{stem}_pre_restore_" in filename:
        return "pre_restore"
    if "_pre_v" in filename:
        return "pre_migracao"
    return "outro"


def _validate_inventory_backup(backup_path: Path) -> None:
    """Verify SQLite integrity and ensure the file is a valid inventory database backup."""
    verify_sqlite_integrity(backup_path)
    conn = sqlite3.connect(str(backup_path), isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        version = get_user_version(conn)
        if not 1 <= version <= LATEST_SCHEMA_VERSION:
            raise MigrationError("A versão desse backup não é compatível com este aplicativo.")
        expected = sqlite3.connect(":memory:")
        try:
            for migration in DEFAULT_MIGRATIONS[:version]:
                migration.apply(expected)
            tables = expected.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
            )
            for (table,) in tables:
                sql = "SELECT name FROM pragma_table_info(?);"
                expected_columns = set(expected.execute(sql, (table,)))
                actual_columns = set(conn.execute(sql, (table,)))
                if not expected_columns <= actual_columns:
                    raise MigrationError("O backup está incompleto e não pode ser restaurado.")
        finally:
            expected.close()
        if conn.execute("PRAGMA foreign_key_check;").fetchone() is not None:
            raise MigrationError("O backup contém registros inconsistentes.")
    except sqlite3.Error as exc:
        raise MigrationError(f"Arquivo de backup inválido ou corrompido: {exc}") from exc
    finally:
        conn.close()


def _copy_sqlite_verified(source_db: Path, dest_dir: Path, filename: str) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filename
    with TemporaryDirectory(prefix=".tmp_backup_", dir=dest_dir) as temp_dir:
        staged = restore_database(source_db, Path(temp_dir) / filename)
        staged.replace(dest_path)
    return dest_path


class BackupService:
    """Manages local rotated SQLite backups, secondary cloud copies, and safe restore."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        primary_backup_dir: str | Path | None = None,
        max_backups: int = 20,
        max_safety_backups: int = 10,
    ) -> None:
        self.db_path = Path(db_path)
        self.primary_backup_dir = (
            Path(primary_backup_dir)
            if primary_backup_dir is not None
            else self.db_path.parent / "backups"
        )
        self.max_backups = max(1, int(max_backups))
        self.max_safety_backups = max(1, int(max_safety_backups))
        self.inventory = InventoryService(self.db_path)

    @staticmethod
    def detect_cloud_backup_suggestions() -> list[dict[str, str]]:
        """Detect existing local cloud-sync folders (OneDrive/Google Drive/Dropbox) for 1-click setup."""
        candidates: list[tuple[str, Path]] = []
        home = Path.home()

        for env_key, label in (
            ("OneDrive", "OneDrive"),
            ("OneDriveConsumer", "OneDrive Pessoal"),
            ("OneDriveCommercial", "OneDrive Corporativo"),
        ):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                candidates.append((label, Path(raw).expanduser()))

        candidates.append(("OneDrive", home / "OneDrive"))
        try:
            for extra in sorted(home.glob("OneDrive - *")):
                candidates.append((extra.name, extra))
        except OSError:
            pass

        for folder_name, label in (
            ("Google Drive", "Google Drive"),
            ("Meu Drive", "Google Drive"),
            ("My Drive", "Google Drive"),
            ("Dropbox", "Dropbox"),
            ("Nextcloud", "Nextcloud"),
        ):
            candidates.append((label, home / folder_name))

        suggestions: list[dict[str, str]] = []
        seen_roots: set[str] = set()
        for label, root in candidates:
            try:
                if not root.exists() or not root.is_dir():
                    continue
                resolved = str(root.resolve())
            except OSError:
                continue
            if resolved in seen_roots:
                continue
            seen_roots.add(resolved)
            suggestions.append({"label": label, "path": str(root / "Backups-CEML")})
        return suggestions

    def get_secondary_backup_dir(self) -> Path | None:
        """Return configured secondary backup folder (`configuracoes.pasta_backup`) if set."""
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return None
        cfg = self.inventory.get_config()
        raw = cfg.get("pasta_backup")
        if not raw or not str(raw).strip():
            return None
        return Path(str(raw).strip())

    def check_secondary_folder_health(self) -> dict[str, object]:
        """Verify whether the configured secondary folder exists and is writable."""
        sec_dir = self.get_secondary_backup_dir()
        if sec_dir is None:
            return {"configured": False, "ok": False, "path": None, "error": None}
        try:
            if sec_dir.exists() and not sec_dir.is_dir():
                return {
                    "configured": True,
                    "ok": False,
                    "path": str(sec_dir),
                    "error": "O caminho configurado não é uma pasta válida.",
                }
            with NamedTemporaryFile(dir=sec_dir, prefix=".controle_estoque_") as probe:
                probe.write(b"ok")
                probe.flush()
            return {"configured": True, "ok": True, "path": str(sec_dir), "error": None}
        except OSError as exc:
            return {
                "configured": True,
                "ok": False,
                "path": str(sec_dir),
                "error": f"Pasta secundária inacessível ({exc}).",
            }

    def run_backup(
        self,
        *,
        kind: str = "manual",
        rotate: bool = True,
        verify_restore: bool = True,
    ) -> BackupRunResult:
        """Create a verified primary SQLite backup, rotate old files, copy to secondary, and test isolated restore."""
        if kind not in {"manual", "auto", "pre_restore"}:
            raise ValidationError(f"Tipo de backup inválido: {kind!r}")

        primary_path = backup_database(
            self.db_path,
            self.primary_backup_dir,
            prefix=kind,
        )
        restore_validation = (
            self.verify_backup_restore_isolated(primary_path) if verify_restore else None
        )
        removed_primary = self.rotate_folder(self.primary_backup_dir) if rotate else ()

        secondary_dir = self.get_secondary_backup_dir()
        secondary_path: Path | None = None
        secondary_error: str | None = None
        removed_secondary: tuple[Path, ...] = ()

        if secondary_dir is not None:
            same_dir = False
            try:
                same_dir = secondary_dir.resolve() == self.primary_backup_dir.resolve()
            except OSError:
                same_dir = False

            if not same_dir:
                try:
                    secondary_path = _copy_sqlite_verified(
                        primary_path,
                        secondary_dir,
                        primary_path.name,
                    )
                    if rotate:
                        removed_secondary = self.rotate_folder(secondary_dir)
                except Exception as exc:
                    secondary_error = f"Falha na cópia secundária em {secondary_dir}: {exc}"

        return BackupRunResult(
            kind=kind,
            primary_path=primary_path,
            secondary_path=secondary_path,
            secondary_error=secondary_error,
            removed_primary=removed_primary,
            removed_secondary=removed_secondary,
            created_at=datetime.now(SAO_PAULO_TZ).isoformat(),
            restore_validation=restore_validation,
        )

    def run_automatic_backup_if_due(
        self, *, min_interval_hours: float = 12.0
    ) -> BackupRunResult | None:
        """Create an automatic backup if the DB exists and no recent auto backup was taken."""
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return None

        # Only backup initialized databases
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            uv = conn.execute("PRAGMA user_version;").fetchone()
            if uv is None or int(uv[0]) < 1:
                return None
        finally:
            conn.close()

        latest_auto = self._latest_backup_mtime(self.primary_backup_dir, kind="auto")
        if latest_auto is not None and min_interval_hours > 0:
            age = datetime.now(SAO_PAULO_TZ) - latest_auto
            if age < timedelta(hours=min_interval_hours):
                return None

        return self.run_backup(kind="auto", rotate=True)

    def rotate_folder(self, folder: str | Path) -> tuple[Path, ...]:
        """Keep the newest `max_backups` regular backups and `max_safety_backups` safety backups."""
        target_dir = Path(folder)
        if not target_dir.exists():
            return ()

        stem = self.db_path.stem
        regular: list[Path] = []
        safety: list[Path] = []
        for path in target_dir.glob(f"{stem}_*.db"):
            if not path.is_file():
                continue
            kind = _classify_backup_kind(path.name, stem)
            if kind in ("auto", "manual"):
                regular.append(path)
            elif kind == "pre_restore":
                safety.append(path)

        removed: list[Path] = []
        regular.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for old in regular[self.max_backups :]:
            old.unlink(missing_ok=True)
            removed.append(old)

        safety.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for old in safety[self.max_safety_backups :]:
            old.unlink(missing_ok=True)
            removed.append(old)

        return tuple(removed)

    def list_backups(self) -> dict[str, list[BackupFileInfo]]:
        """List available backups in primary and configured secondary folders, newest first."""
        primary = self._scan_folder(self.primary_backup_dir)
        sec_dir = self.get_secondary_backup_dir()
        secondary: list[BackupFileInfo] = []
        if sec_dir is not None:
            try:
                is_same = sec_dir.resolve() == self.primary_backup_dir.resolve()
            except OSError:
                is_same = False
            if not is_same:
                secondary = self._scan_folder(sec_dir)
        return {"primary": primary, "secondary": secondary}

    def resolve_allowed_backup_path(self, candidate_path: str | Path) -> Path:
        """Resolve a backup path only if it sits inside primary or configured secondary backup dir."""
        raw = Path(candidate_path)
        if raw.suffix.lower() != ".db" or not raw.is_file():
            raise ValidationError("Arquivo de backup não encontrado.")
        resolved = raw.resolve()

        allowed_roots = [self.primary_backup_dir.resolve()]
        sec_dir = self.get_secondary_backup_dir()
        if sec_dir is not None:
            try:
                allowed_roots.append(sec_dir.resolve())
            except OSError:
                pass

        if resolved.parent not in allowed_roots or resolved.name.startswith(".tmp_"):
            raise ValidationError("Caminho de backup fora das pastas autorizadas.")
        if self.db_path.exists() and resolved.samefile(self.db_path):
            raise ValidationError("Selecione um backup, não o arquivo em uso.")
        return resolved

    def verify_backup_restore_isolated(
        self, backup_path: str | Path
    ) -> RestoreValidationResult:
        """Restore `backup_path` into an isolated temporary DB and confront all SKUs & Full positions against active DB."""
        src_path = Path(backup_path)
        if not src_path.exists() or not src_path.is_file():
            raise ValidationError("Arquivo de backup não encontrado.")
        if src_path.resolve() == self.db_path.resolve() or (
            self.db_path.exists() and os.path.samefile(src_path, self.db_path)
        ):
            raise MigrationError("Selecione um arquivo de backup, não o banco ativo em uso.")

        _validate_inventory_backup(src_path)
        with TemporaryDirectory(prefix=".tmp_verify_restore_") as temp_dir:
            isolated_db = Path(temp_dir) / "isolated_restore.db"
            restore_database(src_path, isolated_db)
            mig = migrate_database(isolated_db, backup_dir=Path(temp_dir))
            _validate_inventory_backup(isolated_db)

            active_inv = self.inventory
            restored_inv = InventoryService(isolated_db)

            active_cfg = active_inv.get_config() if self.db_path.exists() else {}
            restored_cfg = restored_inv.get_config()
            abertura_match = active_cfg.get("abertura_em") == restored_cfg.get("abertura_em")
            modo_match = (active_cfg.get("modo_base") or ModoBase.REAL.value) == (
                restored_cfg.get("modo_base") or ModoBase.REAL.value
            )

            active_rows = (
                {entry["product"].codigo_interno: entry for entry in active_inv.list_stock_overview(include_inactive=True)}
                if self.db_path.exists() and self.db_path.stat().st_size > 0
                else {}
            )
            restored_rows = {
                entry["product"].codigo_interno: entry for entry in restored_inv.list_stock_overview(include_inactive=True)
            }

            divergences: list[str] = []
            if not abertura_match:
                divergences.append(
                    f"abertura_em divergente: ativo={active_cfg.get('abertura_em')!r}, backup={restored_cfg.get('abertura_em')!r}"
                )
            if not modo_match:
                divergences.append(
                    f"modo_base divergente: ativo={active_cfg.get('modo_base')!r}, backup={restored_cfg.get('modo_base')!r}"
                )

            all_skus = sorted(set(active_rows) | set(restored_rows))
            comparisons: list[SkuRestoreComparison] = []
            for sku in all_skus:
                act = active_rows.get(sku)
                res = restored_rows.get(sku)
                act_bal = act["balance"] if act is not None else None
                res_bal = res["balance"] if res is not None else None
                act_full_aptas = act["full_aptas_venda"] if act is not None else None
                res_full_aptas = res["full_aptas_venda"] if res is not None else None
                act_full_nao = act["full_nao_aptas"] if act is not None else None
                res_full_nao = res["full_nao_aptas"] if res is not None else None
                act_full_ac = act["full_a_caminho"] if act is not None else None
                res_full_ac = res["full_a_caminho"] if res is not None else None
                act_full_ref = (
                    " / ".join(act["full_reference_dates"])
                    if act is not None and act["full_reference_dates"]
                    else None
                )
                res_full_ref = (
                    " / ".join(res["full_reference_dates"])
                    if res is not None and res["full_reference_dates"]
                    else None
                )

                diffs: list[str] = []
                if act is None:
                    diffs.append("ausente na base ativa")
                elif res is None:
                    diffs.append("ausente no backup")
                else:
                    if act_bal.fisico != res_bal.fisico:
                        diffs.append(f"fisico ({act_bal.fisico} vs {res_bal.fisico})")
                    if act_bal.reservado != res_bal.reservado:
                        diffs.append(f"reservado ({act_bal.reservado} vs {res_bal.reservado})")
                    if act_bal.indisponivel != res_bal.indisponivel:
                        diffs.append(f"avariado ({act_bal.indisponivel} vs {res_bal.indisponivel})")
                    if act_bal.em_transito_full != res_bal.em_transito_full:
                        diffs.append(f"transito ({act_bal.em_transito_full} vs {res_bal.em_transito_full})")
                    if act_bal.devolucoes_em_transito != res_bal.devolucoes_em_transito:
                        diffs.append(
                            f"devolucoes_em_transito ({act_bal.devolucoes_em_transito} vs {res_bal.devolucoes_em_transito})"
                        )
                    if (act_full_aptas, act_full_nao, act_full_ac, act_full_ref) != (
                        res_full_aptas,
                        res_full_nao,
                        res_full_ac,
                        res_full_ref,
                    ):
                        diffs.append(
                            f"posicao_full ({act_full_aptas}@{act_full_ref} vs {res_full_aptas}@{res_full_ref})"
                        )

                if diffs:
                    divergences.append(f"{sku}: {', '.join(diffs)}")

                nome = (act["product"].nome if act is not None else res["product"].nome)  # type: ignore[union-attr]
                comparisons.append(
                    SkuRestoreComparison(
                        codigo_interno=sku,
                        nome=nome,
                        present_in_active=act is not None,
                        present_in_restored=res is not None,
                        active_fisico=act_bal.fisico if act_bal else None,
                        restored_fisico=res_bal.fisico if res_bal else None,
                        active_reservado=act_bal.reservado if act_bal else None,
                        restored_reservado=res_bal.reservado if res_bal else None,
                        active_indisponivel=act_bal.indisponivel if act_bal else None,
                        restored_indisponivel=res_bal.indisponivel if res_bal else None,
                        active_em_transito=act_bal.em_transito_full if act_bal else None,
                        restored_em_transito=res_bal.em_transito_full if res_bal else None,
                        active_full_aptas=act_full_aptas,
                        restored_full_aptas=res_full_aptas,
                        active_full_referencia=act_full_ref,
                        restored_full_referencia=res_full_ref,
                        matches=(len(diffs) == 0),
                        diff_fields=tuple(diffs),
                        active_devolucoes_em_transito=act_bal.devolucoes_em_transito if act_bal else None,
                        restored_devolucoes_em_transito=res_bal.devolucoes_em_transito if res_bal else None,
                    )
                )

            active_full_codes = (
                {s.codigo_ml: s for s in active_inv.get_latest_full_positions()}
                if self.db_path.exists() and self.db_path.stat().st_size > 0
                else {}
            )
            restored_full_codes = {
                s.codigo_ml: s for s in restored_inv.get_latest_full_positions()
            }
            all_codes_ml = sorted(set(active_full_codes) | set(restored_full_codes))
            for code_ml in all_codes_ml:
                a_snap = active_full_codes.get(code_ml)
                r_snap = restored_full_codes.get(code_ml)
                if a_snap is None or r_snap is None:
                    divergences.append(
                        f"Código ML {code_ml}: presente apenas em {'backup' if a_snap is None else 'base ativa'}"
                    )
                    continue
                a_sig = (
                    a_snap.referencia_em,
                    a_snap.abrangencia.value,
                    a_snap.aptas_venda,
                    a_snap.nao_aptas_venda,
                    a_snap.temporariamente_nao_aptas,
                    a_snap.entrada_pendente,
                    a_snap.em_transferencia,
                    a_snap.devolvidas_comprador,
                )
                r_sig = (
                    r_snap.referencia_em,
                    r_snap.abrangencia.value,
                    r_snap.aptas_venda,
                    r_snap.nao_aptas_venda,
                    r_snap.temporariamente_nao_aptas,
                    r_snap.entrada_pendente,
                    r_snap.em_transferencia,
                    r_snap.devolvidas_comprador,
                )
                if a_sig != r_sig:
                    divergences.append(f"Código ML {code_ml}: posição oficial Full divergente ({a_sig} vs {r_sig})")

            return RestoreValidationResult(
                backup_path=src_path,
                integrity_ok=True,
                foreign_keys_ok=True,
                migrated_to_version=mig.current_version,
                abertura_em_matches=abertura_match,
                modo_base_matches=modo_match,
                skus_checked=len(all_skus),
                full_codes_checked=len(all_codes_ml),
                matches_active_db=not divergences,
                sku_comparisons=tuple(comparisons),
                divergences=tuple(divergences),
                checked_at=datetime.now(SAO_PAULO_TZ).isoformat(),
            )

    def restore_from_backup(
        self,
        backup_path: str | Path,
    ) -> RestoreResult:
        """Validate backup integrity/schema, snapshot current DB, and restore safely."""
        src_path = Path(backup_path)
        if src_path.resolve() == self.db_path.resolve() or (
            self.db_path.exists() and os.path.samefile(src_path, self.db_path)
        ):
            raise MigrationError("O arquivo de backup não pode ser o mesmo arquivo do banco ativo.")

        _validate_inventory_backup(src_path)
        self.primary_backup_dir.mkdir(parents=True, exist_ok=True)
        pre_restore: Path | None = None
        with TemporaryDirectory(prefix=".tmp_restore_", dir=self.primary_backup_dir) as temp_dir:
            staged = restore_database(src_path, Path(temp_dir) / self.db_path.name)
            _validate_inventory_backup(staged)
            mig = migrate_database(staged, backup_dir=Path(temp_dir))

            if self.db_path.exists() and self.db_path.stat().st_size > 0:
                active_cfg = self.inventory.get_config()
                staged_cfg = InventoryService(staged).get_config()
                active_mode = active_cfg.get("modo_base") or ModoBase.REAL.value
                staged_mode = staged_cfg.get("modo_base") or ModoBase.REAL.value
                if active_mode != staged_mode:
                    raise MigrationError(
                        f"Este backup pertence ao modo {staged_mode} e não pode sobrescrever uma base {active_mode}."
                    )

            if self.db_path.exists() and self.db_path.stat().st_size > 0:
                pre_restore = backup_database(
                    self.db_path,
                    self.primary_backup_dir,
                    prefix="pre_restore",
                )
                self.rotate_folder(self.primary_backup_dir)
            restore_database(staged, self.db_path)
        return RestoreResult(
            restored_from=src_path,
            target_db_path=self.db_path,
            pre_restore_backup=pre_restore,
            migrated_to_version=mig.current_version,
        )

    def restore_from_uploaded_bytes(self, content: bytes) -> RestoreResult:
        """Stage uploaded SQLite backup bytes to a temporary file, validate, and restore safely."""
        if not content:
            raise ValidationError("Arquivo de backup enviado está vazio.")
        self.primary_backup_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".tmp_upload_", dir=self.primary_backup_dir) as temp_dir:
            tmp_path = Path(temp_dir) / "backup.db"
            tmp_path.write_bytes(content)
            return self.restore_from_backup(tmp_path)

    def _scan_folder(self, folder: Path) -> list[BackupFileInfo]:
        if not folder.exists() or not folder.is_dir():
            return []
        stem = self.db_path.stem
        items: list[BackupFileInfo] = []
        for path in folder.glob("*.db"):
            if not path.is_file() or path.name.startswith(".tmp_"):
                continue
            stat = path.stat()
            mod_dt = datetime.fromtimestamp(stat.st_mtime, tz=SAO_PAULO_TZ).isoformat()
            items.append(
                BackupFileInfo(
                    name=path.name,
                    path=path,
                    kind=_classify_backup_kind(path.name, stem),
                    size_bytes=stat.st_size,
                    modified_at=mod_dt,
                )
            )
        items.sort(key=lambda item: (item.modified_at, item.name), reverse=True)
        return items

    def _latest_backup_mtime(self, folder: Path, *, kind: str) -> datetime | None:
        if not folder.exists():
            return None
        stem = self.db_path.stem
        matches = [
            p
            for p in folder.glob(f"{stem}_{kind}_*.db")
            if p.is_file()
        ]
        if not matches:
            return None
        newest = max(matches, key=lambda p: p.stat().st_mtime)
        return datetime.fromtimestamp(newest.stat().st_mtime, tz=SAO_PAULO_TZ)
