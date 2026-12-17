"""Single-instance local launcher for FastAPI + Uvicorn + browser startup."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Sequence

import uvicorn

from ml_inventory.adapters.web.app import create_app
from ml_inventory.application.updater import cleanup_old_executable
from ml_inventory.adapters.web.paths import normalize_modo_base, resolve_data_dir, resolve_db_path
from ml_inventory.application.report_batch import run_report_batch
from ml_inventory.domain.enums import AbrangenciaLoteFull, ModoBase

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PILOT_PORT = 8766
INSTANCE_HEADER = "x-controle-estoque-instance"


@dataclass(frozen=True)
class LaunchResult:
    """Outcome returned by `launch_app` (useful for tests and diagnostics)."""

    role: str  # "primary" | "secondary"
    url: str
    port: int
    db_path: Path
    data_dir: Path
    browser_opened: bool
    modo_base: str = ModoBase.REAL.value


class SingleInstanceFileLock:
    """Non-blocking OS-level advisory file lock (`fcntl` on POSIX, `msvcrt` on Windows)."""

    def __init__(self, lock_path: str | Path) -> None:
        self.lock_path = Path(lock_path)
        self._fh = None

    def acquire(self) -> bool:
        """Attempt non-blocking exclusive lock acquisition. Returns True if acquired."""
        if self._fh is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()

            if sys.platform == "win32" or os.name == "nt":
                import msvcrt  # pragma: no cover - Windows only

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            self._fh = fh
            return True
        except OSError:
            fh.close()
            return False

    def release(self) -> None:
        """Release the OS lock if held."""
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            if sys.platform == "win32" or os.name == "nt":
                import msvcrt  # pragma: no cover - Windows only

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


def _configure_file_logging(data_dir: Path) -> logging.Logger:
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "controle_estoque.log"
    logger = logging.getLogger("ml_inventory.launcher")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(
            log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logger.addHandler(handler)
    return logger


def is_server_healthy(
    host: str, port: int, *, timeout: float = 0.8, instance_id: str | None = None
) -> bool:
    """Return True iff `http://<host>:<port>/health` answers HTTP 200 with status ok."""
    if port <= 0:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://{host}:{port}/health"
    try:
        with opener.open(url, timeout=timeout) as resp:
            if resp.status != 200 or (
                instance_id is not None and resp.headers.get(INSTANCE_HEADER) != instance_id
            ):
                return False
            payload = json.loads(resp.read().decode("utf-8"))
            return payload == {"status": "ok", "app": "controle-estoque-ml"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def wait_for_server_ready(
    host: str, port: int, *, timeout: float = 15.0, interval: float = 0.1
) -> bool:
    """Poll `/health` until the server responds 200 OK or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_server_healthy(host, port, timeout=0.6):
            return True
        time.sleep(interval)
    return False


def _bind_local_socket(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        option = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        sock.setsockopt(socket.SOL_SOCKET, option, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def launch_app(
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    modo: str | ModoBase | None = None,
    open_browser: bool = True,
    browser_opener: Callable[[str], object] | None = None,
    wait_timeout: float = 15.0,
    block: bool = True,
    stop_event: threading.Event | None = None,
) -> LaunchResult:
    """Start the local web server with single-instance locking and open the browser once ready.

    Safe under simultaneous double-clicks: the primary instance binds the port, starts Uvicorn,
    waits for `/health`, and opens the browser; simultaneous secondary launches wait for `/health`
    of the primary instance, open/focus the browser URL, and exit without starting a second server.
    """
    if host != DEFAULT_HOST:
        raise ValueError("O Controle de Estoque só pode iniciar em 127.0.0.1.")
    effective_modo = normalize_modo_base(
        modo if modo is not None else os.environ.get("CONTROLE_ESTOQUE_MODO")
    )
    if port is None:
        port = PILOT_PORT if effective_modo == ModoBase.PILOTO_TESTE else DEFAULT_PORT

    resolved_data_dir = resolve_data_dir(data_dir, modo=effective_modo)
    resolved_data_dir.mkdir(parents=True, exist_ok=True)
    resolved_db = resolve_db_path(
        db_path, explicit_data_dir=resolved_data_dir, modo=effective_modo
    )
    canonical_db = os.path.normcase(str(resolved_db.resolve()))
    instance_id = hashlib.sha256(f"{effective_modo.value}:{canonical_db}".encode()).hexdigest()
    primary_backup_dir = resolved_data_dir / "backups"

    logger = _configure_file_logging(resolved_data_dir)
    opener_fn = browser_opener or webbrowser.open

    lock = SingleInstanceFileLock(resolved_data_dir / "app.lock")
    acquired = lock.acquire()

    if not acquired:
        # Another instance owns the lock (either booting right now or already serving).
        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            if is_server_healthy(host, port, timeout=0.5, instance_id=instance_id):
                url = f"http://{host}:{port}/"
                opened = False
                if open_browser:
                    opener_fn(url)
                    opened = True
                logger.info("Secondary click attached to existing instance at %s", url)
                return LaunchResult(
                    role="secondary",
                    url=url,
                    port=port,
                    db_path=resolved_db,
                    data_dir=resolved_data_dir,
                    browser_opened=opened,
                    modo_base=effective_modo.value,
                )
            if lock.acquire():
                acquired = True
                break
            time.sleep(0.1)

        if not acquired:
            raise RuntimeError(
                f"Outra instância está ativa, mas o servidor em {host}:{port} não respondeu a tempo."
            )

    release_in_watcher = False
    sock = None
    server = None
    server_thread = None
    previous_handlers = {}
    try:
        if is_server_healthy(host, port, timeout=0.5, instance_id=instance_id):
            url = f"http://{host}:{port}/"
            opened = False
            if open_browser:
                opener_fn(url)
                opened = True
            return LaunchResult(
                role="secondary",
                url=url,
                port=port,
                db_path=resolved_db,
                data_dir=resolved_data_dir,
                browser_opened=opened,
                modo_base=effective_modo.value,
            )

        try:
            sock = _bind_local_socket(host, port)
        except OSError as exc:
            raise RuntimeError(f"Não foi possível abrir a porta local {port} para esta base.") from exc
        actual_port = int(sock.getsockname()[1])
        url = f"http://{host}:{actual_port}/"

        shutdown = stop_event if stop_event is not None else threading.Event()
        server_ref: list[uvicorn.Server] = []

        def _force_exit_watchdog() -> None:
            for srv in server_ref:
                srv.force_exit = True
            shutdown.set()

        def _request_shutdown() -> None:
            for srv in server_ref:
                srv.should_exit = True
            shutdown.set()
            watchdog = threading.Timer(5.0, _force_exit_watchdog)
            watchdog.daemon = True
            watchdog.start()

        app = create_app(
            resolved_db,
            primary_backup_dir=primary_backup_dir,
            run_startup_tasks=True,
            modo_base=effective_modo,
            shutdown_callback=_request_shutdown,
        )
        config = uvicorn.Config(
            app=app,
            host=host,
            port=actual_port,
            log_config=None,  # Required for PyInstaller --noconsole where sys.stderr is None
            access_log=False,
            timeout_graceful_shutdown=3,
            headers=[(INSTANCE_HEADER, instance_id)],
        )
        server = uvicorn.Server(config)
        server_ref.append(server)
        server_errors: list[BaseException] = []

        def _run_server() -> None:
            try:
                server.run(sockets=[sock])
            except BaseException as exc:  # pragma: no cover - surfaced below
                server_errors.append(exc)

        server_thread = threading.Thread(
            target=_run_server,
            name="controle-estoque-uvicorn",
            daemon=not block,
        )
        server_thread.start()

        ready = wait_for_server_ready(host, actual_port, timeout=wait_timeout)
        if not ready:
            server.should_exit = True
            server_thread.join(timeout=3.0)
            if server_errors:
                raise RuntimeError(f"Falha ao iniciar servidor local: {server_errors[0]}") from server_errors[0]
            raise RuntimeError(f"Servidor local não ficou pronto em {url}.")

        opened = False
        if open_browser:
            opener_fn(url)
            opened = True
        logger.info("Servidor Controle de Estoque pronto em %s (db=%s)", url, resolved_db)

        if block:
            if threading.current_thread() is threading.main_thread():
                def request_shutdown(_signum, _frame):
                    shutdown.set()

                for signum in (signal.SIGINT, signal.SIGTERM):
                    previous_handlers[signum] = signal.signal(signum, request_shutdown)
            try:
                while server_thread.is_alive() and not shutdown.is_set():
                    server_thread.join(timeout=0.3)
            except KeyboardInterrupt:
                pass
            if server_errors:
                raise RuntimeError("O servidor local foi encerrado com erro.") from server_errors[0]
        elif stop_event is not None:
            def _watcher() -> None:
                try:
                    while server_thread.is_alive():
                        if stop_event.wait(0.3):
                            server.should_exit = True
                            server_thread.join()
                            break
                finally:
                    sock.close()
                    lock.release()

            threading.Thread(target=_watcher, daemon=True).start()
            release_in_watcher = True
        elif not block:
            raise ValueError("Ao iniciar em segundo plano, informe como encerrar o servidor.")

        return LaunchResult(
            role="primary",
            url=url,
            port=actual_port,
            db_path=resolved_db,
            data_dir=resolved_data_dir,
            browser_opened=opened,
            modo_base=effective_modo.value,
        )
    finally:
        if not release_in_watcher:
            try:
                if server_thread is not None and server_thread.is_alive():
                    server.should_exit = True
                    server_thread.join(timeout=6.0)
                    if server_thread.is_alive():
                        server.force_exit = True
                        server_thread.join(timeout=2.0)
                if sock is not None:
                    sock.close()
            finally:
                lock.release()
                for signum, handler in previous_handlers.items():
                    signal.signal(signum, handler)


def _show_fatal_error(message: str) -> None:
    if sys.platform == "win32" or os.name == "nt":  # pragma: no cover
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "Controle de Estoque ML", 0x10)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        print(f"Erro: {message}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    cleanup_old_executable()
    parser = argparse.ArgumentParser(
        prog="controle-estoque",
        description="Inicia a interface local do Controle de Estoque (127.0.0.1:8765).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="Host local (padrão: 127.0.0.1).")
    parser.add_argument("--port", type=int, help="Porta local (padrão: 8765 real, 8766 piloto).")
    parser.add_argument("--data-dir", help="Pasta de dados (substitui padrão do sistema/env).")
    parser.add_argument("--db", help="Caminho explícito do banco SQLite.")
    parser.add_argument(
        "--modo",
        choices=["real", "piloto"],
        help="Separação entre base real ('real') e piloto/teste ('piloto').",
    )
    parser.add_argument(
        "--piloto",
        action="store_true",
        help="Atalho para --modo piloto (pasta e banco isolados da operação real).",
    )
    parser.add_argument("--no-browser", action="store_true", help="Não abrir navegador automaticamente.")
    parser.add_argument(
        "--importar-lote", nargs="+", metavar="XLSX",
        help="Importar relatórios Vendas BR e Estoque Geral Full e encerrar.",
    )
    parser.add_argument(
        "--abrangencia-full", choices=["completo", "parcial"],
        help="Abrangência dos snapshots Full do lote (padrão: completo).",
    )
    parser.add_argument(
        "--referencia-full",
        help="Data/hora ISO de referência quando o lote contém um único relatório Full.",
    )
    parser.add_argument(
        "--triagem-full", metavar="ARQUIVO",
        help="Aplicar a triagem Full na mesma transação do lote.",
    )
    raw_args = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        if exc.code and "--importar-lote" in raw_args:
            return 1
        raise

    chosen_mode = "piloto" if args.piloto else args.modo

    if args.importar_lote is not None:
        try:
            mode = normalize_modo_base(chosen_mode or os.environ.get("CONTROLE_ESTOQUE_MODO"))
            data_dir = resolve_data_dir(args.data_dir, modo=mode)
            result = run_report_batch(
                resolve_db_path(args.db, explicit_data_dir=data_dir, modo=mode),
                args.importar_lote,
                abrangencia=AbrangenciaLoteFull(args.abrangencia_full or "completo"),
                referencia_em=args.referencia_full,
                triagem_path=args.triagem_full,
            )
        except Exception as exc:
            if sys.stderr is not None:
                print(f"Falha na execução do lote: {exc}", file=sys.stderr)
            return 1
        if sys.stdout is not None:
            print(f"{result.status} ({result.execucao}) — {result.log_path}")
        return result.exit_code

    if any((args.abrangencia_full, args.referencia_full, args.triagem_full)):
        if sys.stderr is not None:
            print("As opções Full exigem --importar-lote.", file=sys.stderr)
        return 1

    try:
        launch_app(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            db_path=args.db,
            modo=chosen_mode,
            open_browser=not args.no_browser,
            block=True,
        )
        return 0
    except Exception as exc:
        _show_fatal_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
