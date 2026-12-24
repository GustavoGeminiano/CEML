"""In-app update checker and Windows self-updater via GitHub Releases."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from ml_inventory.domain.normalization import SAO_PAULO_TZ

logger = logging.getLogger("ml_inventory.updater")

DEFAULT_UPDATE_REPO = "GustavoGeminiano/CEML"
GITHUB_WEB_HOST = "github.com"
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        GITHUB_WEB_HOST,
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
ALLOWED_API_HOSTS = frozenset({"api.github.com"})
WINDOWS_EXE_ASSET = "ControleEstoqueML.exe"
WINDOWS_SHA256_ASSET = "ControleEstoqueML.exe.sha256"

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_SHA256_RE = re.compile(r"^([a-fA-F0-9]{64})(?:[ \t]+\*?(.+))?$")


class UpdateError(RuntimeError):
    """Raised when checking, verifying, or scheduling an update fails."""


@dataclass(frozen=True, slots=True)
class UpdateCheckResult:
    """Result of querying GitHub Releases for the latest published CEML version."""

    current_version: str
    latest_version: str
    tag_name: str
    release_name: str
    release_notes: str
    published_at: str | None
    html_url: str
    update_available: bool
    can_apply_automatically: bool
    cannot_apply_reason: str | None
    exe_download_url: str | None
    exe_size_bytes: int | None
    sha256_download_url: str | None
    checked_at: str
    repo: str = DEFAULT_UPDATE_REPO

    @property
    def has_windows_assets(self) -> bool:
        return bool(self.exe_download_url and self.sha256_download_url)

    def to_status_dict(self) -> dict[str, Any]:
        """Serialize update metadata for JSON status endpoints."""
        return {
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "tag_name": self.tag_name,
            "release_name": self.release_name,
            "release_notes": self.release_notes,
            "published_at": self.published_at,
            "update_available": self.update_available,
            "can_apply_automatically": self.can_apply_automatically,
            "cannot_apply_reason": self.cannot_apply_reason,
            "has_windows_assets": self.has_windows_assets,
            "exe_size_bytes": self.exe_size_bytes,
            "checked_at": self.checked_at,
            "repo": self.repo,
        }


def parse_version(raw: str) -> tuple[int, ...]:
    """Parse a semantic version or git tag like 'v1.0.1' into integer parts."""
    cleaned = raw.strip().lstrip("vV")
    if not cleaned:
        raise ValueError(f"Versão inválida: {raw!r}")
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    parts = core.split(".")
    if not parts or any(not p.isdigit() for p in parts):
        raise ValueError(f"Versão inválida: {raw!r}")
    return tuple(int(p) for p in parts)


def _has_prerelease_suffix(raw: str) -> bool:
    cleaned = raw.strip().lstrip("vV")
    core_and_plus = cleaned.split("+", 1)[0]
    return "-" in core_and_plus


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` represents a strictly newer stable version than ``current``."""
    if _has_prerelease_suffix(latest):
        return False
    latest_parts = parse_version(latest)
    current_parts = parse_version(current)
    width = max(len(latest_parts), len(current_parts))
    l_norm = latest_parts + (0,) * (width - len(latest_parts))
    c_norm = current_parts + (0,) * (width - len(current_parts))
    return l_norm > c_norm


def _has_unsafe_url_chars(url: str) -> bool:
    return not url or "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url)


def _validate_repo(repo: str) -> str:
    clean_repo = repo.strip()
    if not _REPO_RE.fullmatch(clean_repo):
        raise UpdateError(f"Repositório de atualização inválido: {repo!r}")
    owner, name = clean_repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise UpdateError(f"Repositório de atualização inválido: {repo!r}")
    return clean_repo


def _validate_release_tag(tag_name: str) -> str:
    if (
        not isinstance(tag_name, str)
        or not tag_name
        or tag_name != tag_name.strip()
        or not _TAG_RE.fullmatch(tag_name)
        or ".." in tag_name
    ):
        raise UpdateError(f"Tag de release inválida para atualização: {tag_name!r}")
    return tag_name


def _parse_and_validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
) -> urllib.parse.SplitResult:
    if _has_unsafe_url_chars(url):
        raise UpdateError(f"Host não permitido para atualização: {url}")
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UpdateError(f"Credenciais não permitidas na URL de atualização: {parsed.netloc or url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UpdateError(f"Porta inválida na URL de atualização: {parsed.netloc or url}") from exc
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise UpdateError(f"Host não permitido para atualização: {parsed.netloc or url}")
    if port not in (None, 443) or parsed.netloc.lower() not in (host, f"{host}:443"):
        raise UpdateError(f"Porta não permitida na URL de atualização: {parsed.netloc or url}")
    return parsed


def _validate_https_host(url: str, *, allowed_hosts: frozenset[str]) -> str:
    _parse_and_validate_https_url(url, allowed_hosts=allowed_hosts)
    return url


def _validate_release_asset_url(
    url: str,
    *,
    repo: str,
    tag_name: str,
    asset_name: str,
) -> str:
    clean_repo = _validate_repo(repo)
    clean_tag = _validate_release_tag(tag_name)
    if asset_name not in (WINDOWS_EXE_ASSET, WINDOWS_SHA256_ASSET):
        raise UpdateError(f"Asset de atualização inesperado: {asset_name!r}")

    parsed = _parse_and_validate_https_url(url, allowed_hosts=frozenset({GITHUB_WEB_HOST}))
    if parsed.query or parsed.fragment:
        raise UpdateError(f"Caminho ambíguo na URL do asset '{asset_name}': query ou fragmento não permitido.")

    segments = parsed.path.split("/")
    owner, repo_name = clean_repo.split("/", 1)
    if len(segments) != 7 or segments[0] != "":
        raise UpdateError(
            f"Caminho inválido na URL do asset '{asset_name}': esperado /{clean_repo}/releases/download/{clean_tag}/{asset_name}."
        )
    _, seg_owner, seg_repo, seg_releases, seg_download, seg_tag, seg_asset = segments
    for segment in (seg_owner, seg_repo, seg_releases, seg_download, seg_asset):
        if "%" in segment:
            raise UpdateError(f"Caminho ambíguo na URL do asset '{asset_name}': codificação não permitida.")

    allowed_tags = (clean_tag, urllib.parse.quote(clean_tag, safe="A-Za-z0-9._-"))
    if (
        seg_owner.lower() != owner.lower()
        or seg_repo.lower() != repo_name.lower()
        or seg_releases != "releases"
        or seg_download != "download"
        or seg_tag not in allowed_tags
        or seg_asset != asset_name
    ):
        raise UpdateError(
            f"URL do asset '{asset_name}' não corresponde ao repositório/tag esperado ({clean_repo} @ {clean_tag})."
        )
    return url


class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ensure every redirect during download stays on HTTPS and allowed GitHub hosts."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if _has_unsafe_url_chars(newurl):
            raise UpdateError(f"Redirecionamento inválido para atualização: {newurl}")
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_host(absolute, allowed_hosts=self._allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _default_opener(allowed_hosts: frozenset[str]) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RestrictedRedirectHandler(allowed_hosts))


def _probe_dir_writable(directory: Path) -> bool:
    probe: Path | None = None
    try:
        fd, probe_str = tempfile.mkstemp(prefix=".ceml_write_", dir=str(directory))
        probe = Path(probe_str)
        os.close(fd)
        return True
    except OSError:
        return False
    finally:
        if probe is not None:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass


def _is_windows() -> bool:
    return os.name == "nt"


def can_self_update() -> tuple[bool, str | None]:
    """Return whether in-place Windows executable replacement is supported right now."""
    if not getattr(sys, "frozen", False) or not _is_windows():
        return (
            False,
            "Auto-atualização automática disponível apenas no aplicativo empacotado (.exe) no Windows.",
        )
    exe_path = Path(sys.executable)
    if exe_path.suffix.lower() != ".exe":
        return (
            False,
            "Auto-atualização automática disponível apenas quando executado a partir do ControleEstoqueML.exe.",
        )
    if not exe_path.parent.exists() or not _probe_dir_writable(exe_path.parent):
        return (
            False,
            f"Sem permissão de escrita na pasta do aplicativo ({exe_path.parent}). Mova o executável para Documentos ou Área de Trabalho.",
        )
    return True, None


def _open_url(
    url: str,
    *,
    headers: dict[str, str],
    allowed_hosts: frozenset[str],
    timeout_seconds: float,
    opener: Any | None = None,
):
    _validate_https_host(url, allowed_hosts=allowed_hosts)
    req = urllib.request.Request(url, headers=headers, method="GET")
    active_opener = opener if opener is not None else _default_opener(allowed_hosts)
    return active_opener.open(req, timeout=timeout_seconds)


def check_for_update(
    current_version: str,
    *,
    repo: str = DEFAULT_UPDATE_REPO,
    timeout_seconds: float = 15.0,
    opener: Any | None = None,
) -> UpdateCheckResult:
    """Query GitHub Releases latest endpoint for ``repo`` and compare against ``current_version``."""
    clean_repo = _validate_repo(repo)

    api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"CEML-Updater/{current_version}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        with _open_url(
            api_url,
            headers=headers,
            allowed_hosts=ALLOWED_API_HOSTS,
            timeout_seconds=timeout_seconds,
            opener=opener,
        ) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("Nenhuma versão publicada (release) encontrada no GitHub.") from exc
        if exc.code in (403, 429):
            raise UpdateError(
                "Limite de consultas do GitHub atingido temporariamente. Tente novamente em alguns minutos."
            ) from exc
        raise UpdateError(f"Falha ao consultar atualizações no GitHub (HTTP {exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError("Sem conexão com o GitHub para verificar atualizações.") from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("Resposta inválida do GitHub ao verificar atualizações.") from exc

    if not isinstance(payload, dict) or not payload.get("tag_name"):
        raise UpdateError("Metadados da última versão incompletos no GitHub.")

    tag_name = str(payload["tag_name"]).strip()
    latest_version = tag_name.lstrip("vV")
    release_name = str(payload.get("name") or tag_name).strip()
    release_notes = str(payload.get("body") or "").strip()
    published_at = str(payload["published_at"]) if payload.get("published_at") else None
    html_url = str(payload.get("html_url") or "")
    is_draft = bool(payload.get("draft"))
    is_prerelease = bool(payload.get("prerelease"))

    exe_url: str | None = None
    exe_size: int | None = None
    sha_url: str | None = None
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        raw_name = asset.get("name")
        if not isinstance(raw_name, str) or raw_name not in (WINDOWS_EXE_ASSET, WINDOWS_SHA256_ASSET):
            continue
        raw_url = asset.get("browser_download_url")
        if not isinstance(raw_url, str) or not raw_url:
            continue
        _validate_release_asset_url(
            raw_url,
            repo=clean_repo,
            tag_name=tag_name,
            asset_name=raw_name,
        )
        if raw_name == WINDOWS_EXE_ASSET:
            if exe_url is not None:
                raise UpdateError(f"Release contém asset '{WINDOWS_EXE_ASSET}' duplicado.")
            exe_url = raw_url
            raw_size = asset.get("size")
            exe_size = int(raw_size) if raw_size is not None else None
        elif raw_name == WINDOWS_SHA256_ASSET:
            if sha_url is not None:
                raise UpdateError(f"Release contém asset '{WINDOWS_SHA256_ASSET}' duplicado.")
            sha_url = raw_url

    try:
        newer = (not is_draft) and (not is_prerelease) and is_newer_version(latest_version, current_version)
    except ValueError as exc:
        raise UpdateError(f"Versão publicada inválida ({tag_name}): {exc}") from exc

    can_apply, cannot_reason = can_self_update()
    return UpdateCheckResult(
        current_version=current_version,
        latest_version=latest_version,
        tag_name=tag_name,
        release_name=release_name,
        release_notes=release_notes,
        published_at=published_at,
        html_url=html_url,
        update_available=newer,
        can_apply_automatically=can_apply,
        cannot_apply_reason=cannot_reason,
        exe_download_url=exe_url,
        exe_size_bytes=exe_size,
        sha256_download_url=sha_url,
        checked_at=datetime.now(SAO_PAULO_TZ).isoformat(timespec="seconds"),
        repo=clean_repo,
    )


def _parse_sha256_manifest(raw_text: str, *, expected_filename: str = WINDOWS_EXE_ASSET) -> str:
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _SHA256_RE.match(stripped)
        if not match:
            continue
        digest = match.group(1).lower()
        listed_name = (match.group(2) or "").strip()
        if listed_name and Path(listed_name).name != expected_filename:
            raise UpdateError(
                f"Arquivo de verificação SHA-256 aponta para '{listed_name}' em vez de '{expected_filename}'."
            )
        return digest
    raise UpdateError("Arquivo .sha256 da release não contém um hash SHA-256 válido.")


def download_and_verify_exe(
    check: UpdateCheckResult,
    *,
    target_exe: Path | None = None,
    min_size_bytes: int = 10_000_000,
    timeout_seconds: float = 120.0,
    opener: Any | None = None,
) -> Path:
    """Download the new Windows executable beside ``target_exe`` and verify size, MZ header, and SHA-256."""
    if not check.exe_download_url or not check.sha256_download_url:
        raise UpdateError(
            "Os arquivos desta versão ainda não terminaram de ser publicados no GitHub. Aguarde alguns minutos e tente novamente."
        )

    _validate_release_asset_url(
        check.sha256_download_url,
        repo=check.repo,
        tag_name=check.tag_name,
        asset_name=WINDOWS_SHA256_ASSET,
    )
    _validate_release_asset_url(
        check.exe_download_url,
        repo=check.repo,
        tag_name=check.tag_name,
        asset_name=WINDOWS_EXE_ASSET,
    )

    resolved_target = Path(target_exe) if target_exe is not None else Path(sys.executable)
    if not resolved_target.parent.exists() or not _probe_dir_writable(resolved_target.parent):
        raise UpdateError(f"Sem permissão de escrita na pasta {resolved_target.parent}.")

    headers = {"User-Agent": f"CEML-Updater/{check.current_version}"}
    try:
        with _open_url(
            check.sha256_download_url,
            headers=headers,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            timeout_seconds=min(timeout_seconds, 30.0),
            opener=opener,
        ) as sha_resp:
            sha_text = sha_resp.read(8192).decode("utf-8")
    except UpdateError:
        raise
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, UnicodeDecodeError, OSError) as exc:
        raise UpdateError("Falha ao baixar o arquivo de verificação SHA-256 da nova versão.") from exc

    expected_sha256 = _parse_sha256_manifest(sha_text, expected_filename=WINDOWS_EXE_ASSET)
    new_path = resolved_target.with_name(f"{resolved_target.name}.new")
    new_path.unlink(missing_ok=True)

    hasher = hashlib.sha256()
    total_bytes = 0
    first_chunk_header = b""

    try:
        with _open_url(
            check.exe_download_url,
            headers=headers,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            timeout_seconds=timeout_seconds,
            opener=opener,
        ) as exe_resp, new_path.open("wb") as fh:
            while True:
                chunk = exe_resp.read(65536)
                if not chunk:
                    break
                if len(first_chunk_header) < 2:
                    needed = 2 - len(first_chunk_header)
                    first_chunk_header += chunk[:needed]
                hasher.update(chunk)
                fh.write(chunk)
                total_bytes += len(chunk)
            fh.flush()
            os.fsync(fh.fileno())

        if total_bytes < min_size_bytes:
            raise UpdateError(
                f"Arquivo baixado menor que o esperado ({total_bytes} bytes). Download incompleto ou inválido."
            )
        if check.exe_size_bytes is not None and check.exe_size_bytes > 0 and total_bytes != check.exe_size_bytes:
            raise UpdateError(
                f"Tamanho do arquivo baixado ({total_bytes} bytes) difere do anunciado pela release ({check.exe_size_bytes} bytes)."
            )
        if first_chunk_header[:2] != b"MZ":
            raise UpdateError("Arquivo baixado não é um executável Windows válido (cabeçalho MZ ausente).")

        actual_sha256 = hasher.hexdigest().lower()
        if actual_sha256 != expected_sha256:
            raise UpdateError(
                "Falha na verificação de integridade (SHA-256 divergente). Atualização cancelada por segurança."
            )
        return new_path
    except Exception:
        new_path.unlink(missing_ok=True)
        raise


def _normalize_relaunch_args(launch_args: Sequence[str] | None) -> list[str]:
    args: list[str] = ["--no-browser"]
    for raw in launch_args or ():
        arg = str(raw)
        if not arg or arg == "--no-browser":
            continue
        args.append(arg)
    return args


def _quote_cmd_arg(arg: str) -> str:
    # Wrap arguments cleanly for cmd.exe / Windows CreateProcess; strip unsafe metacharacters.
    safe = arg.replace('"', "").replace("\r", "").replace("\n", "").replace("%", "%%")
    return f'"{safe}"'


def _escape_batch_value(value: str) -> str:
    return value.replace('"', "").replace("\r", "").replace("\n", "").replace("%", "%%")


def _detect_pyinstaller_parent_pid() -> int | None:
    if not getattr(sys, "frozen", False) or not _is_windows():
        return None
    level_raw = os.environ.get("_PYI_PARENT_PROCESS_LEVEL", "0").strip()
    try:
        level = int(level_raw) if level_raw else 0
    except ValueError:
        level = 0
    if level > 0:
        ppid = os.getppid()
        if ppid and ppid > 0 and ppid != os.getpid():
            return ppid
    return None


def _build_clean_relaunch_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("_PYI_") and k != "_MEIPASS2"
    }
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def build_windows_swap_script(
    pid: int,
    target_exe: Path,
    new_exe: Path,
    launch_args: Sequence[str] | None = None,
    *,
    parent_pid: int | None = None,
    log_path: Path | None = None,
) -> str:
    """Build a self-deleting Windows batch script to swap ``new_exe`` onto ``target_exe`` and relaunch."""
    old_exe = target_exe.with_name(f"{target_exe.name}.old")
    relaunch_args_str = " ".join(_quote_cmd_arg(a) for a in _normalize_relaunch_args(launch_args))
    lines = [
        "@echo off",
        "chcp 65001 >nul 2>&1",
        "setlocal EnableExtensions DisableDelayedExpansion",
        'set "PYINSTALLER_RESET_ENVIRONMENT=1"',
        'set "_MEIPASS2="',
        'set "_PYI_ARCHIVE_FILE="',
        'set "_PYI_APPLICATION_HOME_DIR="',
        'set "_PYI_PARENT_PROCESS_LEVEL="',
        f"set \"PID={int(pid)}\"",
        f"set \"TARGET={_escape_batch_value(str(target_exe))}\"",
        f"set \"NEW={_escape_batch_value(str(new_exe))}\"",
        f"set \"OLD={_escape_batch_value(str(old_exe))}\"",
    ]
    if log_path is not None:
        lines.append(f"set \"LOG={_escape_batch_value(str(log_path))}\"")
        lines.append('(echo [%date% %time%] Iniciando atualizacao PID=%PID% TARGET="%TARGET%" > "%LOG%") 2>nul')

    lines.extend(
        [
            "set /a WAIT_TRIES=0",
            ":wait_pid",
            'tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul',
            "if not errorlevel 1 (",
            "  set /a WAIT_TRIES+=1",
            "  if %WAIT_TRIES% GEQ 60 goto wait_parent",
            "  ping -n 2 127.0.0.1 >nul",
            "  goto wait_pid",
            ")",
            ":wait_parent",
        ]
    )
    if parent_pid is not None and int(parent_pid) > 0:
        lines.extend(
            [
                f"set \"PPID={int(parent_pid)}\"",
                "set /a WAIT_PPID=0",
                ":wait_ppid_loop",
                'tasklist /FI "PID eq %PPID%" /NH 2>nul | find "%PPID%" >nul',
                "if not errorlevel 1 (",
                "  set /a WAIT_PPID+=1",
                "  if %WAIT_PPID% GEQ 30 goto swap_ready",
                "  ping -n 2 127.0.0.1 >nul",
                "  goto wait_ppid_loop",
                ")",
            ]
        )

    lines.extend(
        [
            ":swap_ready",
            "ping -n 2 127.0.0.1 >nul",
            'if exist "%OLD%" del /f /q "%OLD%" >nul 2>&1',
            "set /a MOVE_TRIES=0",
            ":backup_current",
            'if exist "%TARGET%" (',
            '  move /y "%TARGET%" "%OLD%" >nul 2>&1',
            "  if errorlevel 1 (",
            "    set /a MOVE_TRIES+=1",
            "    if %MOVE_TRIES% GEQ 20 (",
        ]
    )
    if log_path is not None:
        lines.append('      echo ERROR: Nao foi possivel mover o executavel atual apos 20 tentativas. >> "%LOG%"')
    lines.extend(
        [
            "      goto abort_keep_current",
            "    )",
            "    ping -n 2 127.0.0.1 >nul",
            "    goto backup_current",
            "  )",
            ")",
            "set /a MOVE_NEW_TRIES=0",
            ":install_new",
            'move /y "%NEW%" "%TARGET%" >nul 2>&1',
            "if errorlevel 1 (",
            "  set /a MOVE_NEW_TRIES+=1",
            "  if %MOVE_NEW_TRIES% GEQ 20 goto fallback_copy_new",
            "  ping -n 2 127.0.0.1 >nul",
            "  goto install_new",
            ")",
            "goto launch_new",
            ":fallback_copy_new",
            'copy /y "%NEW%" "%TARGET%" >nul 2>&1',
            "if not errorlevel 1 (",
            '  del /f /q "%NEW%" >nul 2>&1',
            "  goto launch_new",
            ")",
        ]
    )
    if log_path is not None:
        lines.append('echo ERROR: Falha ao instalar o novo executavel. Antivirus ou permissao bloqueou a gravacao. >> "%LOG%"')
    lines.extend(
        [
            'if exist "%OLD%" move /y "%OLD%" "%TARGET%" >nul 2>&1',
            "goto abort_keep_current",
            ":launch_new",
        ]
    )
    if log_path is not None:
        lines.append('echo OK: Novo executavel instalado e reiniciando. >> "%LOG%"')
    lines.extend(
        [
            f'start "" "%TARGET%" {relaunch_args_str}',
            '(goto) 2>nul & del /f /q "%~f0"',
            "exit /b 0",
            ":abort_keep_current",
            'if exist "%NEW%" del /f /q "%NEW%" >nul 2>&1',
            f'if exist "%TARGET%" start "" "%TARGET%" {relaunch_args_str}',
            '(goto) 2>nul & del /f /q "%~f0"',
            "exit /b 1",
        ]
    )
    return "\r\n".join(lines) + "\r\n"


def schedule_windows_self_update(
    new_exe: Path,
    *,
    target_exe: Path | None = None,
    pid: int | None = None,
    parent_pid: int | None = None,
    log_path: Path | None = None,
    launch_args: Sequence[str] | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    delay_seconds: float = 0.6,
) -> Path:
    """Spawn a detached batch helper that swaps ``new_exe`` onto ``target_exe`` after this process exits."""
    resolved_target = Path(target_exe) if target_exe is not None else Path(sys.executable)
    resolved_pid = os.getpid() if pid is None else int(pid)
    resolved_ppid = parent_pid if parent_pid is not None else _detect_pyinstaller_parent_pid()
    if log_path is not None:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    script_text = build_windows_swap_script(
        pid=resolved_pid,
        target_exe=resolved_target,
        new_exe=new_exe,
        launch_args=launch_args,
        parent_pid=resolved_ppid,
        log_path=log_path,
    )
    script_path = Path(tempfile.gettempdir()) / f"ceml_update_{resolved_pid}.cmd"
    script_path.write_text(script_text, encoding="utf-8", newline="")

    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    subprocess.Popen(
        ["cmd.exe", "/d", "/c", str(script_path)],
        creationflags=creationflags,
        env=_build_clean_relaunch_env(),
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    if shutdown_callback is not None:
        timer = threading.Timer(max(0.05, float(delay_seconds)), shutdown_callback)
        timer.daemon = True
        timer.start()

    return script_path


def read_last_update_log(log_path: Path | None) -> str | None:
    """Return the last recorded error line from the Windows self-updater helper log, if any."""
    if log_path is None or not Path(log_path).is_file():
        return None
    try:
        lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        stripped = line.strip()
        if "ERROR:" in stripped:
            return stripped.split("ERROR:", 1)[1].strip()
    return None


def cleanup_old_executable(target_exe: Path | None = None) -> None:
    """Remove leftover ``.old`` and ``.new`` sidecar executables after a Windows self-update."""
    if target_exe is None:
        if not getattr(sys, "frozen", False) or not _is_windows():
            return
        target = Path(sys.executable)
    else:
        target = Path(target_exe)

    for suffix in (".old", ".new"):
        sidecar = target.with_name(f"{target.name}{suffix}")
        try:
            if sidecar.exists():
                sidecar.unlink(missing_ok=True)
        except OSError:
            logger.debug("Não foi possível remover arquivo temporário %s", sidecar, exc_info=True)
