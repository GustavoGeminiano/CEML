"""Tests for GitHub Releases update checking and Windows self-updater."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.client
import io
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ml_inventory import __version__
from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.application import updater


class _FakeHttpResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, routes: dict[str, bytes | Exception]) -> None:
        self._routes = routes
        self.requested_urls: list[str] = []

    def open(self, req, timeout: float = 15.0):  # noqa: ANN001
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.requested_urls.append(url)
        target = self._routes.get(url)
        if isinstance(target, Exception):
            raise target
        if target is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return _FakeHttpResponse(target)


def _sample_check(
    *,
    current_version: str = __version__,
    latest_version: str = "9.9.9",
    update_available: bool = True,
    can_apply: bool = True,
    has_assets: bool = True,
) -> updater.UpdateCheckResult:
    exe_url = (
        f"https://github.com/GustavoGeminiano/CEML/releases/download/v{latest_version}/ControleEstoqueML.exe"
        if has_assets
        else None
    )
    sha_url = (
        f"https://github.com/GustavoGeminiano/CEML/releases/download/v{latest_version}/ControleEstoqueML.exe.sha256"
        if has_assets
        else None
    )
    return updater.UpdateCheckResult(
        current_version=current_version,
        latest_version=latest_version,
        tag_name=f"v{latest_version}",
        release_name=f"CEML v{latest_version}",
        release_notes="Correções e melhorias.",
        published_at="2026-12-15T15:00:00Z",
        html_url="",
        update_available=update_available,
        can_apply_automatically=can_apply,
        cannot_apply_reason=None if can_apply else "Somente .exe Windows",
        exe_download_url=exe_url,
        exe_size_bytes=12_000_000 if has_assets else None,
        sha256_download_url=sha_url,
        checked_at="2026-12-15T12:00:00-03:00",
        repo=updater.DEFAULT_UPDATE_REPO,
    )


def test_parse_version_and_is_newer_version() -> None:
    assert updater.parse_version("v1.0.1") == (1, 0, 1)
    assert updater.parse_version("1.2") == (1, 2)
    assert updater.is_newer_version("v1.0.1", "1.0.0") is True
    assert updater.is_newer_version("1.1", "1.0.9") is True
    assert updater.is_newer_version("v1.0.1", "1.0.1") is False
    assert updater.is_newer_version("v1.0.0", "1.0.1") is False
    assert updater.is_newer_version("v1.0.2-beta.1", "1.0.1") is False
    with pytest.raises(ValueError):
        updater.parse_version("abc")


def test_can_self_update_checks_frozen_windows_and_writability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-frozen mode
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    ok, reason = updater.can_self_update()
    assert ok is False
    assert reason

    # Frozen simulated Windows .exe inside writable dir
    fake_exe = tmp_path / "ControleEstoqueML.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(updater, "_is_windows", lambda: True)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    ok, reason = updater.can_self_update()
    assert ok is True
    assert reason is None

    # Non-writable parent directory
    monkeypatch.setattr(updater, "_probe_dir_writable", lambda _d: False)
    ok, reason = updater.can_self_update()
    assert ok is False
    assert "Sem permissão" in (reason or "")


def test_check_for_update_variants() -> None:
    api_url = "https://api.github.com/repos/GustavoGeminiano/CEML/releases/latest"
    exe_url = "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe"
    sha_url = "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256"

    release_payload = {
        "tag_name": "v1.2.0",
        "name": "CEML v1.2.0",
        "body": "Notas da versão",
        "published_at": "2026-12-15T16:00:00Z",
        "draft": False,
        "prerelease": False,
        "assets": [
            {"name": "ControleEstoqueML.exe", "browser_download_url": exe_url, "size": 15_000_000},
            {"name": "ControleEstoqueML.exe.sha256", "browser_download_url": sha_url, "size": 90},
        ],
    }

    opener = _FakeOpener({api_url: json.dumps(release_payload).encode("utf-8")})
    res = updater.check_for_update("1.0.1", opener=opener)
    assert res.update_available is True
    assert res.tag_name == "v1.2.0"
    assert res.has_windows_assets is True
    assert res.exe_size_bytes == 15_000_000

    # Same version -> not newer
    same = updater.check_for_update("1.2.0", opener=opener)
    assert same.update_available is False

    # Prerelease / draft -> update_available is False
    pre_payload = {**release_payload, "prerelease": True}
    pre = updater.check_for_update(
        "1.0.0", opener=_FakeOpener({api_url: json.dumps(pre_payload).encode("utf-8")})
    )
    assert pre.update_available is False

    # Missing Windows assets
    no_assets = {**release_payload, "assets": []}
    missing = updater.check_for_update(
        "1.0.0", opener=_FakeOpener({api_url: json.dumps(no_assets).encode("utf-8")})
    )
    assert missing.update_available is True
    assert missing.has_windows_assets is False

    # Disallowed asset host
    bad_host_payload = {
        **release_payload,
        "assets": [
            {
                "name": "ControleEstoqueML.exe",
                "browser_download_url": "https://evil.example.com/ControleEstoqueML.exe",
                "size": 123,
            }
        ],
    }
    with pytest.raises(updater.UpdateError):
        updater.check_for_update(
            "1.0.0", opener=_FakeOpener({api_url: json.dumps(bad_host_payload).encode("utf-8")})
        )

    # HTTP 404 / 403 / URLError -> UpdateError
    with pytest.raises(updater.UpdateError):
        updater.check_for_update(
            "1.0.0",
            opener=_FakeOpener({api_url: urllib.error.HTTPError(api_url, 404, "Not Found", {}, None)}),  # type: ignore[arg-type]
        )
    with pytest.raises(updater.UpdateError):
        updater.check_for_update(
            "1.0.0",
            opener=_FakeOpener({api_url: urllib.error.HTTPError(api_url, 403, "Forbidden", {}, None)}),  # type: ignore[arg-type]
        )
    with pytest.raises(updater.UpdateError):
        updater.check_for_update(
            "1.0.0", opener=_FakeOpener({api_url: urllib.error.URLError("offline")})
        )


def test_download_and_verify_exe_validation_and_cleanup(tmp_path: Path) -> None:
    target = tmp_path / "ControleEstoqueML.exe"
    target.write_bytes(b"MZold")

    valid_bytes = b"MZ" + (b"\x90" * 510)
    valid_sha = hashlib.sha256(valid_bytes).hexdigest()
    check = updater.UpdateCheckResult(
        current_version="1.0.0",
        latest_version="1.0.1",
        tag_name="v1.0.1",
        release_name="v1.0.1",
        release_notes="",
        published_at=None,
        html_url="",
        update_available=True,
        can_apply_automatically=True,
        cannot_apply_reason=None,
        exe_download_url="https://github.com/GustavoGeminiano/CEML/releases/download/v1.0.1/ControleEstoqueML.exe",
        exe_size_bytes=len(valid_bytes),
        sha256_download_url="https://github.com/GustavoGeminiano/CEML/releases/download/v1.0.1/ControleEstoqueML.exe.sha256",
        checked_at="2026-12-15T12:00:00-03:00",
    )

    opener = _FakeOpener(
        {
            check.exe_download_url: valid_bytes,  # type: ignore[dict-item]
            check.sha256_download_url: f"{valid_sha}  ControleEstoqueML.exe\n".encode("utf-8"),  # type: ignore[dict-item]
        }
    )
    new_path = updater.download_and_verify_exe(
        check, target_exe=target, min_size_bytes=128, opener=opener
    )
    assert new_path == tmp_path / "ControleEstoqueML.exe.new"
    assert new_path.read_bytes() == valid_bytes
    new_path.unlink()

    # SHA-256 mismatch deletes .new
    bad_sha_opener = _FakeOpener(
        {
            check.exe_download_url: valid_bytes,  # type: ignore[dict-item]
            check.sha256_download_url: f"{'0' * 64}  ControleEstoqueML.exe\n".encode("utf-8"),  # type: ignore[dict-item]
        }
    )
    with pytest.raises(updater.UpdateError, match="SHA-256"):
        updater.download_and_verify_exe(
            check, target_exe=target, min_size_bytes=128, opener=bad_sha_opener
        )
    assert not new_path.exists()

    # Missing MZ header deletes .new
    not_pe_bytes = b"PK" + (b"\x00" * 510)
    not_pe_sha = hashlib.sha256(not_pe_bytes).hexdigest()
    not_pe_opener = _FakeOpener(
        {
            check.exe_download_url: not_pe_bytes,  # type: ignore[dict-item]
            check.sha256_download_url: f"{not_pe_sha}  ControleEstoqueML.exe\n".encode("utf-8"),  # type: ignore[dict-item]
        }
    )
    with pytest.raises(updater.UpdateError, match="MZ"):
        updater.download_and_verify_exe(
            check, target_exe=target, min_size_bytes=128, opener=not_pe_opener
        )
    assert not new_path.exists()

    # Too small deletes .new
    with pytest.raises(updater.UpdateError, match="menor"):
        updater.download_and_verify_exe(
            check, target_exe=target, min_size_bytes=10_000, opener=opener
        )
    assert not new_path.exists()

    # Disallowed host rejected
    bad_host_check = replace(check, exe_download_url="https://not-github.example.com/a.exe")
    with pytest.raises(updater.UpdateError, match="Host"):
        updater.download_and_verify_exe(
            bad_host_check, target_exe=target, min_size_bytes=128, opener=opener
        )


def test_build_windows_swap_script_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "Área de Trabalho" / "Minha 100% Pasta" / "ControleEstoqueML.exe"
    target.parent.mkdir(parents=True)
    new_exe = target.with_name("ControleEstoqueML.exe.new")
    old_exe = target.with_name("ControleEstoqueML.exe.old")
    log_path = tmp_path / "logs" / "updater.log"
    new_exe.write_bytes(b"MZ")
    old_exe.write_bytes(b"MZ")

    script = updater.build_windows_swap_script(
        4242,
        target,
        new_exe,
        parent_pid=3131,
        log_path=log_path,
        launch_args=["--no-browser", "--piloto", "--port", "8766", "--data-dir", "8766", "--no-browser"],
    )
    assert "chcp 65001 >nul 2>&1" in script
    assert 'set "PYINSTALLER_RESET_ENVIRONMENT=1"' in script
    assert 'set "_MEIPASS2="' in script
    assert 'set "_PYI_ARCHIVE_FILE="' in script
    assert 'tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul' in script
    assert 'set "PPID=3131"' in script
    assert 'tasklist /FI "PID eq %PPID%" /NH 2>nul | find "%PPID%" >nul' in script
    assert "ping -n 2 127.0.0.1 >nul" in script
    assert "Minha 100%% Pasta" in script
    assert 'move /y "%TARGET%" "%OLD%"' in script
    assert ":install_new" in script
    assert "MOVE_NEW_TRIES" in script
    assert 'move /y "%NEW%" "%TARGET%"' in script
    assert 'copy /y "%NEW%" "%TARGET%"' in script
    assert 'if exist "%OLD%" move /y "%OLD%" "%TARGET%"' in script
    assert 'start "" "%TARGET%" "--no-browser" "--piloto" "--port" "8766" "--data-dir" "8766"' in script
    assert script.count('"--no-browser"') == 2  # once in happy path, once in abort_keep_current
    assert 'del /f /q "%~f0"' in script

    # Schedule spawns cmd.exe with clean PyInstaller env and CREATE_NO_WINDOW (without DETACHED_PROCESS)
    popen_calls: list[tuple[list[str], dict]] = []
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "stale.exe")
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.setenv("_MEIPASS2", "C:\\Temp\\_MEI123")
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(updater.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(updater.subprocess, "DETACHED_PROCESS", 0x8, raising=False)
    monkeypatch.setattr(updater.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda cmd, **kw: popen_calls.append((list(cmd), dict(kw))) or object(),
    )
    cmd_path = updater.schedule_windows_self_update(
        new_exe,
        target_exe=target,
        pid=4242,
        parent_pid=3131,
        log_path=log_path,
    )
    assert cmd_path.exists()
    assert len(popen_calls) == 1
    cmd_argv, popen_kw = popen_calls[0]
    assert cmd_argv == ["cmd.exe", "/d", "/c", str(cmd_path)]
    assert (popen_kw["creationflags"] & 0x8) == 0  # NO DETACHED_PROCESS
    assert popen_kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert "_PYI_ARCHIVE_FILE" not in popen_kw["env"]
    assert "_MEIPASS2" not in popen_kw["env"]

    # Error log reader surfaces actionable failure if batch wrote ERROR line
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("[10:00] ERROR: Antivirus bloqueou.\n", encoding="utf-8")
    assert updater.read_last_update_log(log_path) == "Antivirus bloqueou."

    updater.cleanup_old_executable(target_exe=target)
    assert not old_exe.exists()
    assert not new_exe.exists()


def test_atualizacoes_web_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "updater_web.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    events: list[str] = []
    shutdown_called = False

    def _shutdown() -> None:
        nonlocal shutdown_called
        shutdown_called = True

    app = create_app(
        db_path,
        primary_backup_dir=backup_dir,
        run_startup_tasks=False,
        shutdown_callback=_shutdown,
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        page = client.get("/atualizacoes")
        assert page.status_code == 200
        assert f"v{__version__}" in page.text
        assert "GustavoGeminiano/CEML" in page.text
        assert "http://" not in page.text and "https://" not in page.text

        status = client.get("/atualizacoes/status")
        assert status.status_code == 200
        status_data = status.json()
        assert status_data["status"] == "ok"
        assert status_data["app_version"] == __version__
        assert status_data["repo"] == "GustavoGeminiano/CEML"

        # Verify check updates state and redirects
        sample_new = _sample_check(latest_version="9.9.9", update_available=True, can_apply=False)
        monkeypatch.setattr(updater, "check_for_update", lambda *_a, **_kw: sample_new)
        resp_check = client.post("/atualizacoes/verificar", follow_redirects=False)
        assert resp_check.status_code == 303
        assert app.state.last_update_check == sample_new

        page_after = client.get("/atualizacoes")
        assert page_after.status_code == 200
        assert "v9.9.9" in page_after.text
        assert "http://" not in page_after.text and "https://" not in page_after.text

        # Applying when can_self_update is False redirects with error
        monkeypatch.setattr(updater, "can_self_update", lambda: (False, "Somente Windows .exe"))
        resp_blocked = client.post("/atualizacoes/aplicar", follow_redirects=False)
        assert resp_blocked.status_code == 303
        assert "Somente" in resp_blocked.headers["location"]

        # Handle UpdateError on check cleanly
        def _raise_err(*_a, **_kw):
            raise updater.UpdateError("Sem internet")

        monkeypatch.setattr(updater, "check_for_update", _raise_err)
        resp_err = client.post("/atualizacoes/verificar", follow_redirects=False)
        assert resp_err.status_code == 303
        assert "Sem+internet" in resp_err.headers["location"]

        # Hash error on download aborts without scheduling swap
        sample_apply = _sample_check(latest_version="9.9.9", update_available=True, can_apply=True)
        monkeypatch.setattr(updater, "can_self_update", lambda: (True, None))
        monkeypatch.setattr(updater, "check_for_update", lambda *_a, **_kw: sample_apply)
        scheduled_calls: list[tuple[Path, object]] = []
        monkeypatch.setattr(
            updater,
            "schedule_windows_self_update",
            lambda p, **kw: scheduled_calls.append((Path(p), kw.get("shutdown_callback"))) or Path("x.cmd"),
        )
        monkeypatch.setattr(
            updater,
            "download_and_verify_exe",
            lambda _c: (_ for _ in ()).throw(updater.UpdateError("Hash errado")),
        )
        resp_bad_hash = client.post("/atualizacoes/aplicar", follow_redirects=False)
        assert resp_bad_hash.status_code == 303
        assert "Hash+errado" in resp_bad_hash.headers["location"]
        assert scheduled_calls == []

        # Full successful /atualizacoes/aplicar creates manual backup BEFORE download, schedules swap, renders polling JS
        fake_new = tmp_path / "ControleEstoqueML.exe.new"
        fake_new.write_bytes(b"MZ")
        before_backups = set(p.name for p in backup_dir.glob("*.db")) if backup_dir.exists() else set()

        def _fake_download(_check):
            current_backups = set(p.name for p in backup_dir.glob("*.db"))
            assert len(current_backups - before_backups) >= 1, "Manual backup must run BEFORE download"
            events.append("downloaded")
            return fake_new

        monkeypatch.setattr(updater, "download_and_verify_exe", _fake_download)
        resp_ok = client.post("/atualizacoes/aplicar")
        assert resp_ok.status_code == 200
        assert events == ["downloaded"]
        assert len(scheduled_calls) == 1
        assert scheduled_calls[0][0] == fake_new
        assert scheduled_calls[0][1] is _shutdown
        assert "/atualizacoes/status" in resp_ok.text
        assert "Atualizando o CEFML" in resp_ok.text
        assert "http://" not in resp_ok.text and "https://" not in resp_ok.text
        assert shutdown_called is False  # only scheduled via detached timer

        # Fallback verified .exe download endpoint returns verified attachment & cleans up temp file
        dl_bytes = b"MZ" + (b"\x01" * 1024)

        def _fake_download_to(check_arg, *, target_exe=None, **_kw):  # noqa: ANN001
            out = Path(target_exe)
            out.write_bytes(dl_bytes)
            return out

        monkeypatch.setattr(updater, "download_and_verify_exe", _fake_download_to)
        resp_dl = client.post("/atualizacoes/baixar")
        assert resp_dl.status_code == 200
        assert resp_dl.content == dl_bytes
        assert "ControleEstoqueML.exe" in resp_dl.headers.get("content-disposition", "")


def test_encerrar_route_and_spec_hardening(tmp_path: Path) -> None:
    db_path = tmp_path / "shutdown_web.db"
    backup_dir = tmp_path / "backups"
    migrate_database(db_path, backup_dir=backup_dir)

    # Without shutdown_callback (manual terminal run), redirects cleanly with warning
    app_dev = create_app(db_path, primary_backup_dir=backup_dir, run_startup_tasks=False)
    with TestClient(app_dev, base_url="http://127.0.0.1:8765") as client:
        resp = client.post("/encerrar", follow_redirects=False)
        assert resp.status_code == 303
        assert "/estoque" in resp.headers["location"]

    # With shutdown_callback (launcher / .exe run), renders encerrado page and fires callback
    done_ev = threading.Event()
    app_exe = create_app(
        db_path,
        primary_backup_dir=backup_dir,
        run_startup_tasks=False,
        shutdown_callback=done_ev.set,
    )
    with TestClient(app_exe, base_url="http://127.0.0.1:8765") as client:
        resp = client.post("/encerrar")
        assert resp.status_code == 200
        assert "Programa encerrado" in resp.text
        assert "http://" not in resp.text and "https://" not in resp.text
    assert done_ev.wait(timeout=2.0)

    spec_text = (Path(__file__).resolve().parents[1] / "ControleEstoqueML.spec").read_text(
        encoding="utf-8"
    )
    assert "upx=False" in spec_text
    assert "VSVersionInfo" in spec_text


class _OfflineRedirectMockHandler(urllib.request.BaseHandler):
    """Serve scripted HTTP responses and 302 redirects completely offline."""

    handler_order = 100

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self._routes = routes
        self.requested_urls: list[str] = []

    def https_open(self, req: urllib.request.Request):  # noqa: ANN201
        url = req.full_url
        self.requested_urls.append(url)
        entry = self._routes.get(url)
        if entry is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", http.client.HTTPMessage(), None)
        status, raw_headers, body = entry
        msg = http.client.HTTPMessage()
        for key, value in raw_headers.items():
            msg[key] = value
        resp = urllib.response.addinfourl(io.BytesIO(body), msg, url, code=status)
        if 300 <= status < 400:
            # Delegate redirect handling to OpenerDirector -> _RestrictedRedirectHandler
            return self.parent.error("https", req, resp, status, "Found", msg)
        return resp

    def http_open(self, req: urllib.request.Request):  # noqa: ANN201
        raise AssertionError(f"Unexpected plain HTTP request in offline test: {req.full_url}")


def _build_offline_opener(mock_handler: _OfflineRedirectMockHandler) -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    opener.add_handler(mock_handler)
    opener.add_handler(updater._RestrictedRedirectHandler(updater.ALLOWED_DOWNLOAD_HOSTS))
    return opener


def test_asset_provenance_validation_in_check_and_download(tmp_path: Path) -> None:
    api_url = "https://api.github.com/repos/GustavoGeminiano/CEML/releases/latest"
    valid_exe_url = (
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe"
    )
    valid_sha_url = (
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256"
    )

    def _release_payload(assets: list[dict[str, object]], *, tag_name: str = "v1.2.0") -> bytes:
        return json.dumps(
            {
                "tag_name": tag_name,
                "name": f"CEML {tag_name}",
                "body": "Notas",
                "draft": False,
                "prerelease": False,
                "assets": assets,
            }
        ).encode("utf-8")

    # Repo case-insensitivity and explicit :443 stay compatible with official GitHub URLs
    compat_payload = _release_payload(
        [
            {
                "name": "ControleEstoqueML.exe",
                "browser_download_url": (
                    "https://github.com:443/gustavogeminiano/ceml/releases/download/v1.2.0/ControleEstoqueML.exe"
                ),
                "size": 128,
            },
            {
                "name": "ControleEstoqueML.exe.sha256",
                "browser_download_url": valid_sha_url,
                "size": 90,
            },
        ]
    )
    compat_res = updater.check_for_update("1.0.0", opener=_FakeOpener({api_url: compat_payload}))
    assert compat_res.has_windows_assets is True

    # Build-metadata tag with '+' accepts literal '+' or RFC 3986 '%2B'
    for encoded_tag in ("v1.2.0+build.1", "v1.2.0%2Bbuild.1"):
        plus_payload = _release_payload(
            [
                {
                    "name": "ControleEstoqueML.exe",
                    "browser_download_url": (
                        f"https://github.com/GustavoGeminiano/CEML/releases/download/{encoded_tag}/ControleEstoqueML.exe"
                    ),
                    "size": 128,
                },
                {
                    "name": "ControleEstoqueML.exe.sha256",
                    "browser_download_url": (
                        f"https://github.com/GustavoGeminiano/CEML/releases/download/{encoded_tag}/ControleEstoqueML.exe.sha256"
                    ),
                    "size": 90,
                },
            ],
            tag_name="v1.2.0+build.1",
        )
        plus_res = updater.check_for_update("1.0.0", opener=_FakeOpener({api_url: plus_payload}))
        assert plus_res.has_windows_assets is True

    # Invalid initial URLs rejected for both assets
    bad_exe_urls = [
        "http://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://objects.githubusercontent.com/abc/ControleEstoqueML.exe",
        "https://release-assets.githubusercontent.com/abc/ControleEstoqueML.exe",
        "https://evil.githubusercontent.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://raw.githubusercontent.com/GustavoGeminiano/CEML/main/ControleEstoqueML.exe",
        "https://github.com/OtherOwner/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/OtherRepo/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.1.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/Other.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256",
        "https://user:pass@github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://user@github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://@github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com:8443/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com:80/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com:/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com:0443/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com:abc/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com./GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases//download/v1.2.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe/",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/../v1.1.0/ControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/..%2FControleEstoqueML.exe",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe;v=2",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe?raw=1",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe#frag",
        "https://evil.com\\@github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        " https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
    ]

    target = tmp_path / "ControleEstoqueML.exe"
    target.write_bytes(b"MZold")
    base_check = updater.UpdateCheckResult(
        current_version="1.0.0",
        latest_version="1.2.0",
        tag_name="v1.2.0",
        release_name="v1.2.0",
        release_notes="",
        published_at=None,
        html_url="",
        update_available=True,
        can_apply_automatically=True,
        cannot_apply_reason=None,
        exe_download_url=valid_exe_url,
        exe_size_bytes=512,
        sha256_download_url=valid_sha_url,
        checked_at="2026-12-15T12:00:00-03:00",
    )

    for bad_url in bad_exe_urls:
        # Rejected by check_for_update
        payload = _release_payload(
            [
                {"name": "ControleEstoqueML.exe", "browser_download_url": bad_url, "size": 512},
                {"name": "ControleEstoqueML.exe.sha256", "browser_download_url": valid_sha_url, "size": 90},
            ]
        )
        with pytest.raises(updater.UpdateError):
            updater.check_for_update("1.0.0", opener=_FakeOpener({api_url: payload}))

        # Rejected by download_and_verify_exe before ANY HTTP request
        opener = _FakeOpener({})
        with pytest.raises(updater.UpdateError):
            updater.download_and_verify_exe(
                replace(base_check, exe_download_url=bad_url),
                target_exe=target,
                min_size_bytes=128,
                opener=opener,
            )
        assert opener.requested_urls == [], f"Unexpected request for {bad_url}"

    # Invalid sha256 URL rejected before fetching either asset
    for bad_sha_url in (
        "https://objects.githubusercontent.com/abc/ControleEstoqueML.exe.sha256",
        "https://release-assets.githubusercontent.com/abc/ControleEstoqueML.exe.sha256",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.1.0/ControleEstoqueML.exe.sha256",
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "https://user:pass@github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256",
    ):
        opener = _FakeOpener({})
        with pytest.raises(updater.UpdateError):
            updater.download_and_verify_exe(
                replace(base_check, sha256_download_url=bad_sha_url),
                target_exe=target,
                min_size_bytes=128,
                opener=opener,
            )
        assert opener.requested_urls == []

    # Duplicate matching asset names rejected
    dup_payload = _release_payload(
        [
            {"name": "ControleEstoqueML.exe", "browser_download_url": valid_exe_url, "size": 512},
            {"name": "ControleEstoqueML.exe", "browser_download_url": valid_exe_url, "size": 512},
            {"name": "ControleEstoqueML.exe.sha256", "browser_download_url": valid_sha_url, "size": 90},
        ]
    )
    with pytest.raises(updater.UpdateError, match="duplicado"):
        updater.check_for_update("1.0.0", opener=_FakeOpener({api_url: dup_payload}))

    # Asset name with surrounding whitespace is NOT treated as exact match
    padded_payload = _release_payload(
        [
            {"name": " ControleEstoqueML.exe ", "browser_download_url": valid_exe_url, "size": 512},
            {"name": "ControleEstoqueML.exe.sha256", "browser_download_url": valid_sha_url, "size": 90},
        ]
    )
    padded_res = updater.check_for_update("1.0.0", opener=_FakeOpener({api_url: padded_payload}))
    assert padded_res.exe_download_url is None
    assert padded_res.has_windows_assets is False

    # Ambiguous repo names and malformed tags rejected
    for bad_repo in ("../evil", "owner/..", "owner/.", "owner/repo\n"):
        with pytest.raises(updater.UpdateError):
            updater.check_for_update("1.0.0", repo=bad_repo, opener=_FakeOpener({}))

    for bad_tag in (" v1.2.0 ", "v1.2.0/../v1.0.0", "v1.2.0?x=1", "v1.2.0\nv1"):
        opener = _FakeOpener({})
        with pytest.raises(updater.UpdateError):
            updater.download_and_verify_exe(
                replace(base_check, tag_name=bad_tag),
                target_exe=target,
                min_size_bytes=128,
                opener=opener,
            )
        assert opener.requested_urls == []


def test_redirect_handler_exact_github_hosts_and_offline_flow(tmp_path: Path) -> None:
    handler = updater._RestrictedRedirectHandler(updater.ALLOWED_DOWNLOAD_HOSTS)
    origin_url = (
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe"
    )
    req = urllib.request.Request(origin_url)

    # Allowed official GitHub hosts over HTTPS (with presigned query strings)
    allowed_targets = [
        "https://objects.githubusercontent.com/github-production-release-asset-1/2?sp=r&sig=abc",
        "https://release-assets.githubusercontent.com/github-production-release-asset-1/2?jwt=xyz",
        "https://github.com:443/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
        "/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe",
    ]
    for target_url in allowed_targets:
        redirected = handler.redirect_request(
            req, io.BytesIO(b""), 302, "Found", http.client.HTTPMessage(), target_url
        )
        assert redirected is not None
        assert redirected.full_url.startswith("https://")

    # Rejected redirects (including removed *.githubusercontent.com wildcard)
    blocked_targets = [
        "https://evil.githubusercontent.com/payload.exe",
        "https://raw.githubusercontent.com/GustavoGeminiano/CEML/main/ControleEstoqueML.exe",
        "https://gist.githubusercontent.com/user/id/raw/ControleEstoqueML.exe",
        "http://objects.githubusercontent.com/github-production-release-asset-1/2",
        "https://objects.githubusercontent.com:8443/github-production-release-asset-1/2",
        "https://objects.githubusercontent.com:/github-production-release-asset-1/2",
        "https://user:pass@objects.githubusercontent.com/github-production-release-asset-1/2",
        "https://@release-assets.githubusercontent.com/github-production-release-asset-1/2",
        "https://evil.example.com/ControleEstoqueML.exe",
        "//evil.githubusercontent.com/payload.exe",
        "https://objects.githubusercontent.com\\@evil.example.com/payload.exe",
        "https://objects.githubusercontent.com/a\r\nX-Injected: 1",
    ]
    for bad_target in blocked_targets:
        with pytest.raises(updater.UpdateError):
            handler.redirect_request(
                req, io.BytesIO(b""), 302, "Found", http.client.HTTPMessage(), bad_target
            )

    # Full offline download_and_verify_exe through 302 redirects to both official CDN hosts
    exe_bytes = b"MZ" + (b"\x90" * 510)
    exe_sha = hashlib.sha256(exe_bytes).hexdigest()
    sha_bytes = f"{exe_sha}  ControleEstoqueML.exe\n".encode("utf-8")

    sha_initial = (
        "https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256"
    )
    sha_cdn = "https://objects.githubusercontent.com/github-production-release-asset-99/1?sp=r&sig=ok"
    exe_cdn = "https://release-assets.githubusercontent.com/github-production-release-asset-99/2?jwt=ok"

    mock_handler = _OfflineRedirectMockHandler(
        {
            sha_initial: (302, {"Location": sha_cdn}, b""),
            sha_cdn: (200, {}, sha_bytes),
            origin_url: (302, {"Location": exe_cdn}, b""),
            exe_cdn: (200, {}, exe_bytes),
        }
    )
    offline_opener = _build_offline_opener(mock_handler)

    target_exe = tmp_path / "ControleEstoqueML.exe"
    target_exe.write_bytes(b"MZold")
    check = updater.UpdateCheckResult(
        current_version="1.0.0",
        latest_version="1.2.0",
        tag_name="v1.2.0",
        release_name="v1.2.0",
        release_notes="",
        published_at=None,
        html_url="",
        update_available=True,
        can_apply_automatically=True,
        cannot_apply_reason=None,
        exe_download_url=origin_url,
        exe_size_bytes=len(exe_bytes),
        sha256_download_url=sha_initial,
        checked_at="2026-12-15T12:00:00-03:00",
    )

    downloaded = updater.download_and_verify_exe(
        check, target_exe=target_exe, min_size_bytes=128, opener=offline_opener
    )
    assert downloaded.read_bytes() == exe_bytes
    assert mock_handler.requested_urls == [sha_initial, sha_cdn, origin_url, exe_cdn]
    downloaded.unlink()

    # Offline redirect to disallowed wildcard subdomain fails cleanly and leaves no .new file
    blocked_handler = _OfflineRedirectMockHandler(
        {
            sha_initial: (302, {"Location": sha_cdn}, b""),
            sha_cdn: (200, {}, sha_bytes),
            origin_url: (302, {"Location": "https://raw.githubusercontent.com/attacker/repo/main/x.exe"}, b""),
        }
    )
    blocked_opener = _build_offline_opener(blocked_handler)
    with pytest.raises(updater.UpdateError, match="Host"):
        updater.download_and_verify_exe(
            check, target_exe=target_exe, min_size_bytes=128, opener=blocked_opener
        )
    assert not target_exe.with_name("ControleEstoqueML.exe.new").exists()
    assert blocked_handler.requested_urls == [sha_initial, sha_cdn, origin_url]
