"""Tests for cross-platform paths, single-instance launcher (including simultaneous clicks), and .spec."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from ml_inventory.adapters.web.paths import APP_DIR_NAME, resolve_data_dir, resolve_db_path
from ml_inventory.launcher import LaunchResult, is_server_healthy, launch_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_data_dir_resolution_env_xdg_and_windows_localappdata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Explicit env override takes precedence
    custom = tmp_path / "custom_env_data"
    monkeypatch.setenv("CONTROLE_ESTOQUE_DATA_DIR", str(custom))
    assert resolve_data_dir() == custom
    assert resolve_db_path() == custom / "inventory.db"

    monkeypatch.delenv("CONTROLE_ESTOQUE_DATA_DIR", raising=False)
    monkeypatch.delenv("ML_INVENTORY_DATA_DIR", raising=False)
    monkeypatch.delenv("CONTROLE_ESTOQUE_DB_PATH", raising=False)

    # 2. Linux XDG_DATA_HOME
    monkeypatch.setattr("ml_inventory.adapters.web.paths.sys.platform", "linux")
    xdg = tmp_path / "xdg_data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    assert resolve_data_dir() == xdg / APP_DIR_NAME

    # 3. Windows %LOCALAPPDATA%\ControleEstoqueML
    monkeypatch.setattr("ml_inventory.adapters.web.paths.sys.platform", "win32")
    local_app = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert resolve_data_dir() == local_app / APP_DIR_NAME


def test_launcher_single_instance_simultaneous_clicks_and_browser_after_ready(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "launcher_data"
    port = _find_free_port()
    stop_event = threading.Event()
    barrier = threading.Barrier(2)

    browser_events: list[tuple[str, bool]] = []
    events_lock = threading.Lock()
    results: list[LaunchResult] = []
    errors: list[BaseException] = []

    def fake_browser(url: str) -> None:
        # Must only be called AFTER /health answers 200 OK
        healthy_at_open = is_server_healthy("127.0.0.1", port, timeout=1.0)
        with events_lock:
            browser_events.append((url, healthy_at_open))

    def worker() -> None:
        try:
            barrier.wait(timeout=3.0)
            res = launch_app(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                open_browser=True,
                browser_opener=fake_browser,
                wait_timeout=10.0,
                block=False,
                stop_event=stop_event,
            )
            with events_lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with events_lock:
                errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=12.0)
    t2.join(timeout=12.0)

    try:
        assert not errors
        assert len(results) == 2
        roles = sorted(r.role for r in results)
        assert roles == ["primary", "secondary"]
        assert all(r.url == f"http://127.0.0.1:{port}/" for r in results)
        assert all(r.browser_opened for r in results)

        # Both browser opens happened only when /health was already 200 OK
        assert len(browser_events) == 2
        assert all(url == f"http://127.0.0.1:{port}/" and healthy for url, healthy in browser_events)
    finally:
        stop_event.set()


def test_launcher_refuses_to_attach_to_a_different_profile_on_same_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CONTROLE_ESTOQUE_DB_PATH", raising=False)
    real_port = _find_free_port()
    stop_event = threading.Event()
    try:
        real = launch_app(
            modo="real", port=real_port, data_dir=tmp_path / "real",
            open_browser=False, block=False, stop_event=stop_event,
        )
        with pytest.raises(RuntimeError, match="porta local"):
            launch_app(
                modo="piloto", port=real_port, data_dir=tmp_path / "piloto",
                browser_opener=lambda url: pytest.fail(f"Opened the real base: {url}"),
                block=False, stop_event=stop_event,
            )
        pilot = launch_app(
            modo="piloto", port=0, data_dir=tmp_path / "piloto",
            open_browser=False, block=False, stop_event=stop_event,
        )
        assert real.db_path != pilot.db_path
        assert real.url != pilot.url
        assert pilot.modo_base == "PILOTO_TESTE"
    finally:
        stop_event.set()


def test_pyinstaller_spec_contains_noconsole_assets_and_tzdata() -> None:
    spec_path = Path(__file__).resolve().parents[1] / "ControleEstoqueML.spec"
    assert spec_path.exists()
    content = spec_path.read_text(encoding="utf-8")
    assert "console=False" in content
    assert "static" in content
    assert "templates" in content
    assert "tzdata" in content
