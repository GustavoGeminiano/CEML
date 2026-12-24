"""Local FastAPI + Jinja2 + vendored HTMX web application."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import replace
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Generic, TypeVar
from urllib.parse import quote, urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError as PayloadError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ml_inventory.adapters.mercadolivre import (
    MercadoLivreAPIError,
    MercadoLivreClient,
    MercadoLivreConfigStore,
    MercadoLivreSyncService,
    validate_redirect_uri,
)
from ml_inventory.adapters.mercadolivre.client import HttpTransport
from ml_inventory.adapters.mercadolivre.catalog import CatalogResult, fetch_catalog
from ml_inventory.adapters.spreadsheets.xlsx_export import (
    export_replenishment_workbook_bytes,
    export_stock_workbook_bytes,
)
from ml_inventory.adapters.spreadsheets.xlsx_reports import parse_xlsx_bytes
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.adapters.sqlite.migrations import migrate_database
from ml_inventory.adapters.web.help_content import get_page_help
from ml_inventory.adapters.web.paths import resolve_web_resource_dir
from ml_inventory.adapters.web.report_files import ReportFiles, MAX_FILE_BYTES
from ml_inventory.adapters.web.view_helpers import (
    build_color_size_matrix,
    extract_stock_facets,
    filter_stock_rows,
    visible_code,
)
from ml_inventory.application.batch_status import latest_batch_status
from ml_inventory.application.backups import BackupService
from ml_inventory.application.catalog_setup import CatalogGroup, CatalogSetupService
from ml_inventory.application import finance, ml_finance, personal_finance
from ml_inventory.application.finance_balance import balance as finance_balance_calc
from ml_inventory.application.imports import IdenticalReportError, ImportService
from ml_inventory.application.replenishment import (
    ReplenishmentService,
    split_replenishment_lists,
)
from ml_inventory import __version__
from ml_inventory.application import updater as updater_svc
from ml_inventory.application.services import InventoryService
from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    ModoBase,
    NivelSeguranca,
    StatusCompraFornecedor,
    StatusPendencia,
    TipoIdentificadorExterno,
    TipoMovimentacao,
    TipoPendencia,
    TipoRecebimento,
    TipoRetorno,
)
from ml_inventory.domain.errors import InventoryError, NotFoundError, ValidationError
from ml_inventory.domain.models import (
    KitComponentSpec,
    ParsedEstoqueFullReport,
    ParsedVendasBrReport,
    ReplenishmentConfig,
    ShipmentItemInput,
)
from ml_inventory.domain.normalization import (
    SAO_PAULO_TZ,
    ensure_aware_sao_paulo,
    format_color_label,
    parse_portuguese_datetime_sao_paulo,
)

MAX_BACKUP_UPLOAD_BYTES = 100 * 1024 * 1024


def _format_upload_limit(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024 and num_bytes % (1024 * 1024) == 0:
        return f"{num_bytes // (1024 * 1024)} MB"
    if num_bytes >= 1024 and num_bytes % 1024 == 0:
        return f"{num_bytes // 1024} KB"
    return f"{num_bytes} bytes"


_MOV_LABELS = {
    TipoMovimentacao.ABERTURA.value: "Abertura",
    TipoMovimentacao.ENTRADA_COMPRA.value: "Entrada de compra",
    TipoMovimentacao.VENDA_LOJA_DESPACHO.value: "Venda em casa (despacho)",
    TipoMovimentacao.REMESSA_FULL_SAIDA.value: "Envio ao Full",
    TipoMovimentacao.REMESSA_FULL_RETORNO.value: "Retorno de remessa",
    TipoMovimentacao.DEVOLUCAO_CASA_OK.value: "Devolução vendável",
    TipoMovimentacao.DEVOLUCAO_AVARIADA.value: "Devolução avariada",
    TipoMovimentacao.RETIRADA_FULL_CASA.value: "Retirada do Full",
    TipoMovimentacao.AJUSTE_CONTAGEM.value: "Ajuste de contagem",
    TipoMovimentacao.ESTORNO.value: "Estorno",
}

_PEND_LABELS = {
    TipoPendencia.VINCULO_PRODUTO.value: "Vincular anúncio / Código ML",
    TipoPendencia.CONFIRMACAO_DESPACHO.value: "Confirmar despacho",
    TipoPendencia.DEVOLUCAO_AMBIGUA.value: "Devolução / cancelamento ambíguo",
    TipoPendencia.ESTOQUE_NEGATIVO.value: "Alerta de estoque negativo",
    TipoPendencia.OUTRO.value: "Outra pendência",
}


_Preview = TypeVar("_Preview")


class _StagedPreviewStore(Generic[_Preview]):
    """Short-lived in-memory store for previews."""

    def __init__(self, *, ttl_seconds: float = 1800.0, max_items: int = 20) -> None:
        self._ttl = ttl_seconds
        self._max_items = max_items
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, _Preview]] = {}

    def put(self, preview: _Preview) -> str:
        now = time.monotonic()
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked(now)
            if len(self._entries) >= self._max_items:
                oldest_key = min(self._entries, key=lambda k: self._entries[k][0])
                self._entries.pop(oldest_key, None)
            self._entries[token] = (now, preview)
        return token

    def pop(self, token: str) -> _Preview | None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            item = self._entries.pop(token, None)
        return item[1] if item is not None else None

    def get(self, token: str) -> _Preview | None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            item = self._entries.get(token)
        return item[1] if item is not None else None

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (ts, _) in self._entries.items() if (now - ts) > self._ttl]
        for k in expired:
            self._entries.pop(k, None)


class _CatalogGroupForm(BaseModel):
    code: str = Field(default="", max_length=100)
    name: str = Field(default="", max_length=250)
    product_id: int | None = Field(default=None, gt=0, strict=True)
    home_quantity: int | None = Field(default=None, ge=0, le=2_147_483_647, strict=True)


class _CatalogForm(BaseModel):
    groups: list[_CatalogGroupForm]
    assignments: dict[int, int | None]
    opening_at: str = Field(default="", max_length=32)
    refresh_aliases: bool = False


def _now_local_input() -> str:
    return datetime.now(SAO_PAULO_TZ).strftime("%Y-%m-%dT%H:%M")


def _fmt_dt(value: Any) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SAO_PAULO_TZ)
        else:
            dt = dt.astimezone(SAO_PAULO_TZ)
        return dt.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return str(value)


def _fmt_date(value: Any) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SAO_PAULO_TZ)
        else:
            dt = dt.astimezone(SAO_PAULO_TZ)
        return dt.strftime("%d/%m/%Y")
    except ValueError:
        return str(value)


def _fmt_mov_tipo(value: Any) -> str:
    return _MOV_LABELS.get(str(value), str(value))


def _fmt_pendencia_tipo(value: Any) -> str:
    return _PEND_LABELS.get(str(value), str(value))


def _parse_form_datetime(raw: str | None, *, field_label: str) -> datetime:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValidationError(f"Informe a data/hora em '{field_label}'.")
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return dt.replace(tzinfo=SAO_PAULO_TZ)
        return dt.astimezone(SAO_PAULO_TZ)
    except ValueError:
        return parse_portuguese_datetime_sao_paulo(cleaned, field_name=field_label)


def _parse_positive_int(raw: str | None, *, field_label: str) -> int:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValidationError(f"Informe um número inteiro em '{field_label}'.")
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Valor inválido em '{field_label}': {cleaned!r}.") from exc
    if val <= 0:
        raise ValidationError(f"'{field_label}' deve ser maior que zero.")
    return val


def _parse_non_negative_int(raw: str | None, *, field_label: str) -> int:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValidationError(f"Informe um número inteiro em '{field_label}'.")
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Valor inválido em '{field_label}': {cleaned!r}.") from exc
    if val < 0:
        raise ValidationError(f"'{field_label}' não pode ser negativo.")
    return val


def _redirect_with_msg(
    path: str,
    *,
    ok: str | None = None,
    warn: str | None = None,
    err: str | None = None,
    extra_params: dict[str, str] | None = None,
) -> RedirectResponse:
    params: dict[str, str] = {}
    if extra_params:
        params.update(extra_params)
    if ok:
        params["ok"] = ok
    if warn:
        params["warn"] = warn
    if err:
        params["err"] = err
    url = f"{path}?{urlencode(params)}" if params else path
    return RedirectResponse(url=url, status_code=303)


def _parse_replenishment_filters(
    inv: InventoryService,
    semanas: str | None,
    nivel: str | None,
) -> tuple[int, NivelSeguranca, ReplenishmentConfig]:
    """Validate and resolve `(semanas, nivel)` against saved replenishment defaults."""
    cfg = inv.get_replenishment_config()
    if semanas is None or not str(semanas).strip():
        chosen_weeks = cfg.horizonte_padrao_semanas
    else:
        chosen_weeks = _parse_positive_int(semanas, field_label="Cobertura (semanas)")
        if chosen_weeks not in (1, 2, 3, 4):
            raise ValidationError("A cobertura desejada deve ser de 1, 2, 3 ou 4 semanas.")

    if nivel is None or not str(nivel).strip():
        chosen_nivel = cfg.nivel_seguranca_padrao
    else:
        raw_nivel = str(nivel).strip().upper()
        try:
            chosen_nivel = NivelSeguranca(raw_nivel)
        except ValueError as exc:
            raise ValidationError("O nível de proteção deve ser Normal ou Mais seguro.") from exc

    return chosen_weeks, chosen_nivel, cfg


def create_app(
    db_path: str | Path,
    *,
    primary_backup_dir: str | Path | None = None,
    run_startup_tasks: bool = True,
    modo_base: str | ModoBase | None = None,
    ml_http_transport: HttpTransport | None = None,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """Create and configure the local FastAPI application for a SQLite database."""
    db_path_obj = Path(db_path)
    backup_dir_obj = (
        Path(primary_backup_dir)
        if primary_backup_dir is not None
        else db_path_obj.parent / "backups"
    )
    ml_config_path = db_path_obj.parent / "ml_integration.json"
    resource_dir = resolve_web_resource_dir()
    write_lock = asyncio.Lock()

    def _ml_services() -> tuple[MercadoLivreConfigStore, MercadoLivreClient, MercadoLivreSyncService]:
        store = MercadoLivreConfigStore(ml_config_path)
        client = MercadoLivreClient(store, http_request=ml_http_transport)
        sync = MercadoLivreSyncService(db_path_obj, client, store)
        return store, client, sync

    async def automatic_backups() -> None:
        backup = BackupService(db_path_obj, primary_backup_dir=backup_dir_obj)
        while True:
            async with write_lock:
                try:
                    result = await run_in_threadpool(backup.run_automatic_backup_if_due)
                    if result and result.secondary_error:
                        logging.getLogger("ml_inventory.launcher").warning(result.secondary_error)
                    if result and result.restore_validation and not result.restore_validation.matches_active_db:
                        logging.getLogger("ml_inventory.launcher").warning(
                            "Backup automático difere da base atual: %s", result.primary_path
                        )
                except (InventoryError, OSError):
                    logging.getLogger("ml_inventory.launcher").exception("Falha no backup automático")
            await asyncio.sleep(3600)

    async def automatic_ml_sync() -> None:
        await asyncio.sleep(5)
        while True:
            sleep_seconds = 1800
            try:
                store, _, sync_svc = _ml_services()
                ml_state = await run_in_threadpool(store.load)
                interval_mins = max(5, int(ml_state.sync_interval_minutes or 30))
                sleep_seconds = interval_mins * 60
                if ml_state.connected and ml_state.auto_sync_enabled:
                    is_due = True
                    if ml_state.last_sync_at:
                        try:
                            last_dt = ensure_aware_sao_paulo(ml_state.last_sync_at)
                            elapsed = (datetime.now(SAO_PAULO_TZ) - last_dt).total_seconds()
                            is_due = elapsed >= (interval_mins * 60)
                        except ValueError:
                            is_due = True
                    if is_due:
                        async with write_lock:
                            try:
                                await run_in_threadpool(sync_svc.sync_all)
                            except OSError:
                                logging.getLogger("ml_inventory.launcher").warning(
                                    "Credenciais do Mercado Livre indisponíveis durante a sincronização automática."
                                )
                            except (InventoryError, ValueError) as exc:
                                logging.getLogger("ml_inventory.launcher").warning(
                                    "Falha na sincronização automática do Mercado Livre: %s", exc
                                )
                                try:
                                    await run_in_threadpool(
                                        store.update,
                                        last_sync_status="erro",
                                        last_sync_error=str(exc),
                                    )
                                except OSError:
                                    pass
            except (InventoryError, OSError, ValueError):
                logging.getLogger("ml_inventory.launcher").exception("Erro no ciclo de sincronização ML")
            await asyncio.sleep(sleep_seconds)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not run_startup_tasks:
            yield
            return
        await run_in_threadpool(migrate_database, db_path_obj, backup_dir=backup_dir_obj)
        if modo_base is not None:
            await run_in_threadpool(InventoryService(db_path_obj).ensure_initial_modo_base, modo_base)
        auto_grp = await run_in_threadpool(InventoryService(db_path_obj).auto_group_report_products)
        if auto_grp["grupos_criados"] or auto_grp["pecas_adicionadas"]:
            logging.getLogger("ml_inventory.launcher").info(
                "Agrupamento automático inicial: %s grupo(s) criado(s), %s peça(s) adicionada(s).",
                auto_grp["grupos_criados"],
                auto_grp["pecas_adicionadas"],
            )

        def _init_cefml_defaults() -> None:
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                finance.ensure_initial_cefml_defaults(conn)

        def _recover_sales_finance() -> None:
            try:
                if report_files.read("vendas") is None:
                    return
                filename, data = report_files.content("vendas")
                report = parse_xlsx_bytes(data, filename=filename)
                if isinstance(report, ParsedVendasBrReport):
                    ImportService(db_path_obj).recover_confirmed_vendas_finance(report)
            except (InventoryError, OSError, ValueError, KeyError):
                logging.getLogger(__name__).warning("Reimporte a Vendas BR para recuperar a projeção financeira.")

        await run_in_threadpool(_init_cefml_defaults)
        await run_in_threadpool(_recover_sales_finance)
        worker = asyncio.create_task(automatic_backups())
        ml_worker = asyncio.create_task(automatic_ml_sync())
        try:
            yield
        finally:
            worker.cancel()
            ml_worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            with suppress(asyncio.CancelledError):
                await ml_worker

    app = FastAPI(
        title="CEFML — Controle de Estoque e Finanças Mercado Livre", lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_writes(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or (
                origin and origin != str(request.base_url).rstrip("/")
            ):
                response = HTMLResponse("Abra o CEFML e tente novamente.", status_code=403)
            else:
                async with write_lock:
                    response = await call_next(request)
        else:
            response = await call_next(request)
            if request.url.path.startswith("/static/"):
                response.headers["Cache-Control"] = "no-cache"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    static_dir = resource_dir / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    report_files = ReportFiles(db_path_obj.parent / (db_path_obj.stem + "-planilhas"))

    templates = Jinja2Templates(directory=str(resource_dir / "templates"))
    templates.env.filters["fmt_dt"] = _fmt_dt
    templates.env.filters["fmt_date"] = _fmt_date
    templates.env.filters["fmt_mov_tipo"] = _fmt_mov_tipo
    templates.env.filters["fmt_pendencia_tipo"] = _fmt_pendencia_tipo
    templates.env.filters["visible_code"] = visible_code
    templates.env.filters["fmt_color"] = format_color_label
    templates.env.filters["urlencode"] = lambda v: quote(str(v), safe="")

    static_version_cache: dict[str, tuple[int, int, str]] = {}

    def _static_url(filename: str) -> str:
        clean = filename.lstrip("/")
        file_path = static_dir / clean
        try:
            stat = file_path.stat()
        except OSError:
            return f"/static/{clean}"
        cached = static_version_cache.get(clean)
        if cached is None or cached[0] != stat.st_mtime_ns or cached[1] != stat.st_size:
            digest = hashlib.sha256(file_path.read_bytes()).hexdigest()[:10]
            cached = (stat.st_mtime_ns, stat.st_size, digest)
            static_version_cache[clean] = cached
        return f"/static/{clean}?v={cached[2]}"

    templates.env.globals["static_url"] = _static_url

    app.state.db_path = db_path_obj
    app.state.primary_backup_dir = backup_dir_obj
    app.state.ml_config_path = ml_config_path
    app.state.shutdown_callback = shutdown_callback
    app.state.last_update_check = None
    app.state.update_applying = False
    app.state.preview_store = _StagedPreviewStore[
        tuple[ParsedVendasBrReport | ParsedEstoqueFullReport, AbrangenciaLoteFull, bool]
    ]()
    catalog_previews = _StagedPreviewStore[CatalogResult]()

    def _services() -> tuple[InventoryService, ImportService, BackupService]:
        return (
            InventoryService(db_path_obj),
            ImportService(db_path_obj),
            BackupService(db_path_obj, primary_backup_dir=backup_dir_obj),
        )

    def _pending_group_suggestions(inv: InventoryService) -> dict[str, Any]:
        suggestions = inv.suggest_product_groups()
        pending = [s for s in suggestions if not s.get("all_manually_ungrouped")]
        return {
            "suggestions": pending,
            "total_members": sum(len(s["members"]) for s in pending),  # type: ignore[arg-type]
            "has_multiple_counts": any(bool(s.get("has_multiple_counts")) for s in pending),
        }

    _ml_credentials_unavailable_msg = (
        "Não foi possível acessar as credenciais do Mercado Livre neste ambiente "
        "(arquivo indisponível ou falha na proteção DPAPI). "
        "As funções locais continuam disponíveis e o arquivo de configuração não foi alterado."
    )

    def _safe_ml_public_status(store: MercadoLivreConfigStore) -> tuple[dict[str, Any], str | None]:
        try:
            return store.get_public_status(), None
        except (OSError, ValueError):
            logging.getLogger(__name__).warning(
                "Credenciais do Mercado Livre indisponíveis ao montar contexto web."
            )
            return (
                {
                    "configured": False,
                    "connected": False,
                    "has_client_secret": False,
                    "client_id_masked": None,
                    "client_id": "",
                    "redirect_uri": "",
                    "seller_id": None,
                    "seller_nickname": None,
                    "auto_sync_enabled": False,
                    "sync_interval_minutes": 30,
                    "sync_lookback_days": 14,
                    "last_sync_at": None,
                    "last_sync_status": None,
                    "last_sync_summary": None,
                    "last_sync_error": None,
                    "credentials_unavailable": True,
                },
                _ml_credentials_unavailable_msg,
            )

    def _base_ctx(
        request: Request,
        inv: InventoryService,
        *,
        active_nav: str,
        page_title: str,
        ok_msg: str | None = None,
        warn_msg: str | None = None,
        error_msg: str | None = None,
    ) -> dict[str, Any]:
        cfg = inv.get_config()
        pend_summary = ImportService(db_path_obj).get_open_pendencias_summary()
        open_count = int(pend_summary["actionable_badge_count"])
        ml_store, _, _ = _ml_services()
        ml_status, ml_warn = _safe_ml_public_status(ml_store)
        resolved_error = error_msg or request.query_params.get("err")
        resolved_warn = warn_msg or request.query_params.get("warn")
        if ml_warn and ml_warn != resolved_error:
            resolved_warn = f"{resolved_warn} {ml_warn}" if resolved_warn else ml_warn
        return {
            "request": request,
            "active_nav": active_nav,
            "app_version": __version__,
            "report_slots": report_files.list_slots() if active_nav == "importar" else [],
            "page_title": page_title,
            "page_help": get_page_help(active_nav),
            "open_pendencias_count": open_count,
            "open_pendencias_summary": pend_summary,
            "abertura_em": cfg.get("abertura_em"),
            "modo_base": cfg.get("modo_base") or ModoBase.REAL.value,
            "ml_status": ml_status,
            "ml_connected": bool(ml_status.get("connected")),
            "now_local": _now_local_input(),
            "ok_msg": ok_msg or request.query_params.get("ok"),
            "warn_msg": resolved_warn,
            "error_msg": resolved_error,
        }

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, _exc: RequestValidationError) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "erro.html",
            {
                "error_title": "Confira os dados informados",
                "error_message": "Algum campo obrigatório ficou vazio ou contém um valor inválido.",
                "back_url": "/estoque",
                "page_help": get_page_help(""),
            },
            status_code=400,
        )

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "app": "controle-estoque-ml"}

    # ------------------------------------------------------------------
    # Resumo Geral (3 Pilares: Estoque, Financeiro PJ e Finanças PF)
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    @app.get("/resumo", response_class=HTMLResponse)
    def resumo_page(request: Request, month: str | None = None) -> HTMLResponse:
        today = datetime.now(SAO_PAULO_TZ).date()
        month = month or today.strftime("%Y-%m")
        inv, _, _ = _services()
        ctx = _base_ctx(request, inv, active_nav="resumo", page_title="Resumo Geral")
        try:
            finance.first(month)
            all_rows = inv.list_stock_overview()
            stock = {
                "casa_disponivel": sum(max(0, int(r["balance"].disponivel)) for r in all_rows),
                "casa_fisico": sum(max(0, int(r["balance"].fisico)) for r in all_rows),
                "full_aptas": sum(max(0, int(r["full_aptas_venda"] or 0)) for r in all_rows),
                "em_transito": sum(max(0, int(r["balance"].em_transito_full)) for r in all_rows),
                "devolucoes_transito": sum(max(0, int(r["balance"].devolucoes_em_transito)) for r in all_rows),
            }
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                fin = finance_balance_calc(conn, month)
                checklist = finance.checklist_for_month(conn, month)
                patrimony = finance.patrimony_summary(conn, month)
                pf = personal_finance.month_summary(conn, month)
        except (ValueError, OverflowError):
            ctx.update(error_title="Competência inválida", error_message="Escolha um mês válido.", back_url="/resumo")
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)
        ctx.update(
            month=month,
            stock=stock,
            fin=fin,
            checklist=checklist,
            patrimony=patrimony,
            pf=pf,
        )
        return templates.TemplateResponse(request, "resumo.html", ctx)

    # ------------------------------------------------------------------
    # Estoque (Dashboard, HTMX Search, Reservas & Detalhe da Peça)
    # ------------------------------------------------------------------

    @app.get("/estoque", response_class=HTMLResponse)
    def estoque_page(
        request: Request,
        q: str = "",
        cor: str = "",
        tamanho: str = "",
        visao: str = "lista",
    ) -> HTMLResponse:
        inv, imp, _ = _services()
        chosen_view = "grade" if visao == "grade" else "lista"
        all_rows = inv.list_stock_overview(include_count_state=True)
        base_rows = inv.list_stock_overview(query=q or None, include_count_state=True) if q else all_rows
        rows = filter_stock_rows(base_rows, cor=cor, tamanho=tamanho)
        facets = extract_stock_facets(all_rows)
        matrix = build_color_size_matrix(rows)
        negative_products = [r for r in all_rows if r["balance"].alerta_estoque_negativo]
        ctx = _base_ctx(request, inv, active_nav="estoque", page_title="Estoque Atual")

        today_summary: dict[str, Any] | None = None
        if all_rows:
            devolucoes_transito = sum(int(r["balance"].devolucoes_em_transito) for r in all_rows)
            enviar_full_units = 0
            enviar_full_skus = 0
            risco_full_count = 0
            comprar_units = 0
            comprar_skus = 0
            if ctx["abertura_em"]:
                try:
                    plan = ReplenishmentService(db_path_obj).generate_plan()
                    enviar_list, comprar_list = split_replenishment_lists(plan)
                    enviar_full_units = sum(item.enviar_hoje for item in enviar_list)
                    enviar_full_skus = len(enviar_list)
                    risco_full_count = sum(
                        1
                        for item in enviar_list
                        if item.risco_ruptura_antes_chegada and item.necessidade_full > 0
                    )
                    comprar_units = sum(item.sugestao_compra for item in comprar_list)
                    comprar_skus = len(comprar_list)
                except InventoryError:
                    pass
            today_summary = {
                "enviar_full_units": enviar_full_units,
                "enviar_full_skus": enviar_full_skus,
                "risco_full_count": risco_full_count,
                "comprar_units": comprar_units,
                "comprar_skus": comprar_skus,
                "devolucoes_transito": devolucoes_transito,
                "actionable_pendencias": ctx["open_pendencias_count"],
                "uncounted_count": sum(1 for r in all_rows if r["count_state"]["quantity"] is None),
            }

        ctx.update(
            {
                "query": q,
                "cor": cor,
                "tamanho": tamanho,
                "visao": chosen_view,
                "facets": facets,
                "matrix": matrix,
                "rows": rows,
                "report_dates": inv.get_last_report_dates(),
                "batch_status": latest_batch_status(db_path_obj),
                "overview": all_rows,
                "unrouted_returns": inv.list_unrouted_full_returns(),
                "negative_products": negative_products,
                "full_suggestions": imp.suggest_full_shipment_receipts(),
                "today_summary": today_summary,
                "pending_group_suggestions": _pending_group_suggestions(inv),
            }
        )
        return templates.TemplateResponse(request, "estoque.html", ctx)

    @app.post("/devolucoes/full/{item_id}/destino")
    def destino_devolucao_full(item_id: int, destino: str = Form(...)):
        inv, _, _ = _services()
        try:
            inv.route_full_return(item_id, destino)
        except InventoryError as exc:
            return _redirect_with_msg("/estoque", err=str(exc))
        return _redirect_with_msg("/estoque", ok="Destino da devolução registrado.")

    _PT_MONTH_NAMES = (
        "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
        "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
    )
    _ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    _MAX_FINANCE_PERIOD_DAYS = 366

    def _parse_finance_iso_date(raw: str, label: str) -> date:
        if not _ISO_DATE_RE.fullmatch(raw):
            raise ValueError(f"Informe a data {label} no formato AAAA-MM-DD.")
        try:
            return date.fromisoformat(raw)
        except ValueError:
            raise ValueError(f"Informe uma data {label} válida.") from None

    @app.get("/financeiro", response_class=HTMLResponse)
    def financeiro(
        request: Request,
        month: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ):
        today = datetime.now(SAO_PAULO_TZ).date()
        start_raw = (start or "").strip()
        end_raw = (end or "").strip()
        period_mode = bool(start_raw or end_raw)
        ctx = _base_ctx(request, InventoryService(db_path_obj), active_nav="financeiro", page_title="Financeiro")

        if period_mode:
            try:
                if not start_raw or not end_raw:
                    raise ValueError("Informe as datas inicial (De) e final (Até).")
                start_date = _parse_finance_iso_date(start_raw, "inicial")
                end_date = _parse_finance_iso_date(end_raw, "final")
                if start_date > end_date:
                    raise ValueError("A data inicial deve ser igual ou anterior à data final.")
                period_days = (end_date - start_date).days + 1
                if period_days > _MAX_FINANCE_PERIOD_DAYS:
                    raise ValueError("O período máximo permitido é de 366 dias.")
                with closing(connect_sqlite(db_path_obj)) as conn:
                    period_data = finance.period_page(conn, start_date, end_date)
            except (ValueError, OverflowError) as exc:
                ctx.update(
                    error_title="Período inválido",
                    error_message=str(exc) or "Escolha um intervalo de datas válido.",
                    back_url="/financeiro",
                )
                return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)

            ctx.update(period_data)
            ctx.setdefault("kinds", finance.KINDS)
            raw_anchor_month = str(ctx.get("month") or "")
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}", raw_anchor_month):
                anchor_month = raw_anchor_month
                selected_year = int(anchor_month[:4])
                selected_month = int(anchor_month[5:7])
            else:
                selected_year = end_date.year
                selected_month = end_date.month
                anchor_month = f"{selected_year:04d}-{selected_month:02d}"
            if not 1 <= selected_month <= 12:
                selected_year = end_date.year
                selected_month = end_date.month
                anchor_month = f"{selected_year:04d}-{selected_month:02d}"

            period_label = (
                start_date.strftime("%d/%m/%Y")
                if start_date == end_date
                else f"{start_date.strftime('%d/%m/%Y')} a {end_date.strftime('%d/%m/%Y')}"
            )
            prev_start = start_date - timedelta(days=period_days)
            prev_end = start_date - timedelta(days=1)
            prev_fallback_label = (
                prev_start.strftime("%d/%m/%Y")
                if prev_start == prev_end
                else f"{prev_start.strftime('%d/%m/%Y')} a {prev_end.strftime('%d/%m/%Y')}"
            )
            ctx.setdefault("previous_month", prev_fallback_label)
            ctx.update(
                period_mode=True,
                month=anchor_month,
                period_start=start_date.isoformat(),
                period_end=end_date.isoformat(),
                period_days=period_days,
                period_label=period_label,
                prev_period_start=prev_start.isoformat(),
                prev_period_end=prev_end.isoformat(),
                today=today.isoformat(),
                token=secrets.token_hex(12),
                selected_year=selected_year,
                selected_month=selected_month,
                selected_month_name=_PT_MONTH_NAMES[selected_month - 1],
            )
            return templates.TemplateResponse(request, "financeiro.html", ctx)

        month = month or today.strftime("%Y-%m")
        try:
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                ctx.update(finance.page(conn, month))
                if ml_finance.api_finance_available(conn):
                    charges = ml_finance.charges_summary(conn, month)
                    ctx["ml_charges"] = charges
                    ctx["ml_charges_total"] = sum(
                        c["centavos"] for c in charges if c["categoria"] not in ("parcelamento", "juros")
                    )
        except (ValueError, OverflowError):
            ctx.update(error_title="Competência inválida", error_message="Escolha um mês válido.", back_url="/financeiro")
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)
        selected_year = int(month[:4])
        selected_month = int(month[5:7])
        default_start = date(selected_year, selected_month, 1)
        last_of_month = (
            date(selected_year, 12, 31)
            if selected_month == 12
            else date(selected_year, selected_month + 1, 1) - timedelta(days=1)
        )
        default_end = (
            min(today, last_of_month)
            if (selected_year, selected_month) == (today.year, today.month)
            else last_of_month
        )
        ctx.update(
            period_mode=False,
            period_start=default_start.isoformat(),
            period_end=default_end.isoformat(),
            period_days=None,
            period_label="",
            today=today.isoformat(),
            token=secrets.token_hex(12),
            selected_year=selected_year,
            selected_month=selected_month,
            selected_month_name=_PT_MONTH_NAMES[selected_month - 1],
        )
        return templates.TemplateResponse(request, "financeiro.html", ctx)

    @app.post("/financeiro/{action}")
    async def financeiro_save(request: Request, action: str):
        form = await request.form()
        month = str(form.get("month", "")).strip()
        try:
            finance.first(month)
            month_valid = True
        except (ValueError, OverflowError):
            month_valid = False

        def apply_finance():
            finance.first(month)
            if action == "tarifas":
                filename, data = report_files.content("vendas")
                report = parse_xlsx_bytes(data, filename=filename)
                if not isinstance(report, ParsedVendasBrReport):
                    raise ValueError("Selecione um relatório Vendas BR.")
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                if action == "tarifas":
                    count = finance.import_fees(conn, report, month)
                    return f"{count} tarifas identificadas na competência. Confira a cobertura do extrato."
                if action == "custos":
                    finance.save_cost(conn, form.getlist("product"), form["start"], form.get("amount", ""))
                elif action == "regras-custo":
                    finance.save_cost_rules(conn, form["valid_from"], form["casa_extra"], form["full_extra"])
                    return "Adicionais de frete e embalagem atualizados por vigência."
                elif action == "custo-externo":
                    finance.save_external_cost(
                        conn,
                        form["anuncio_id"],
                        form["start"],
                        form.get("amount", ""),
                        usa_extras_globais=bool(form.get("usa_extras_globais")),
                        label=form.get("label"),
                    )
                    return "Custo do anúncio externo salvo."
                elif action == "conta-modelo":
                    finance.save_bill_template(conn, form)
                    return "Conta mensal adicionada ao checklist."
                elif action == "checklist-salvar":
                    finance.save_checklist_item(
                        conn,
                        month,
                        form["template_origin"],
                        form["amount"],
                        form.get("paid_on"),
                    )
                    return "Conta do checklist salva."
                elif action == "excluir-lancamento":
                    finance.delete_entry(conn, _parse_positive_int(str(form.get("entry_id", "")), field_label="Lançamento"))
                    return "Lançamento excluído."
                elif action == "conta":
                    finance.save_account(conn, str(form.get("name", "")), str(form.get("kind", "CONTA")))
                    return "Conta adicionada ao quadro de saldos."
                elif action == "conta-status":
                    acc_id = _parse_positive_int(str(form.get("account_id", "")), field_label="Conta")
                    finance.toggle_account(conn, acc_id, str(form.get("active")) == "1")
                    return "Situação da conta atualizada."
                elif action == "saldos":
                    balances_map: dict[int, str] = {}
                    for k, v in form.items():
                        if k.startswith("account_") and k[8:].isdigit():
                            balances_map[int(k[8:])] = str(v)
                    finance.save_month_balances(
                        conn,
                        month,
                        balances_map,
                        extra_stock=str(form.get("extra_stock", "")),
                        notes=str(form.get("notes", "")),
                    )
                    return "Saldos e patrimônio do mês salvos."
                elif action == "encerrar-serie":
                    finance.end_series(conn, form["origin"], form["end_month"])
                elif action == "lancamento":
                    finance.save_entry(conn, form)
                elif action in ("close", "reopen"):
                    finance.record(conn, month, action, form.get("reason", ""))
                else:
                    raise ValueError("Operação inválida.")
        try:
            message = await run_in_threadpool(apply_finance)
        except (KeyError, ValueError, OverflowError, InventoryError) as exc:
            params: dict[str, str] = {"err": str(exc)}
            if month_valid:
                params["month"] = month
            return RedirectResponse("/financeiro?" + urlencode(params), status_code=303)
        return RedirectResponse("/financeiro?" + urlencode({"month": month, "ok": message or "Registro salvo."}), status_code=303)

    # ------------------------------------------------------------------
    # Finanças Pessoais (PF)
    # ------------------------------------------------------------------

    @app.get("/pessoal", response_class=HTMLResponse)
    def pessoal_page(request: Request, month: str | None = None, categoria: str = "") -> HTMLResponse:
        today = datetime.now(SAO_PAULO_TZ).date()
        month = month or today.strftime("%Y-%m")
        ctx = _base_ctx(request, InventoryService(db_path_obj), active_nav="pessoal", page_title="Finanças Pessoais")
        try:
            finance.first(month)
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                pf = personal_finance.month_summary(conn, month, category_filter=categoria)
        except (ValueError, OverflowError):
            ctx.update(error_title="Competência inválida", error_message="Escolha um mês válido.", back_url="/pessoal")
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)
        selected_year = int(month[:4])
        selected_month = int(month[5:7])
        default_day = today.isoformat() if today.strftime("%Y-%m") == month else f"{month}-01"
        ctx.update(
            month=month,
            pf=pf,
            today=today.isoformat(),
            default_day=default_day,
            selected_year=selected_year,
            selected_month=selected_month,
            selected_month_name=_PT_MONTH_NAMES[selected_month - 1],
        )
        return templates.TemplateResponse(request, "pessoal.html", ctx)

    @app.post("/pessoal/novo")
    async def pessoal_novo(request: Request) -> RedirectResponse:
        form = await request.form()
        month = str(form.get("month", "")).strip()

        def apply_create() -> str:
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                personal_finance.create_entry(conn, form)
            return str(form.get("day", ""))[:7] or month

        try:
            target_month = await run_in_threadpool(apply_create)
        except (KeyError, ValueError, OverflowError, InventoryError) as exc:
            params: dict[str, str] = {"err": str(exc)}
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
                params["month"] = month
            return RedirectResponse("/pessoal?" + urlencode(params), status_code=303)
        return RedirectResponse("/pessoal?" + urlencode({"month": target_month, "ok": "Lançamento pessoal adicionado."}), status_code=303)

    @app.post("/pessoal/{entry_id}/editar")
    async def pessoal_editar(request: Request, entry_id: int) -> RedirectResponse:
        form = await request.form()
        month = str(form.get("month", "")).strip()

        def apply_edit() -> str:
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                personal_finance.update_entry(conn, entry_id, form)
            return str(form.get("day", ""))[:7] or month

        try:
            target_month = await run_in_threadpool(apply_edit)
        except (KeyError, ValueError, OverflowError, InventoryError) as exc:
            params: dict[str, str] = {"err": str(exc)}
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
                params["month"] = month
            return RedirectResponse("/pessoal?" + urlencode(params), status_code=303)
        return RedirectResponse("/pessoal?" + urlencode({"month": target_month, "ok": "Lançamento pessoal atualizado."}), status_code=303)

    @app.post("/pessoal/{entry_id}/excluir")
    async def pessoal_excluir(request: Request, entry_id: int) -> RedirectResponse:
        form = await request.form()
        month = str(form.get("month", "")).strip()

        def apply_delete() -> None:
            with closing(connect_sqlite(db_path_obj)) as conn, transaction(conn):
                personal_finance.delete_entry(conn, entry_id)

        try:
            await run_in_threadpool(apply_delete)
        except (KeyError, ValueError, OverflowError, InventoryError) as exc:
            params: dict[str, str] = {"err": str(exc)}
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
                params["month"] = month
            return RedirectResponse("/pessoal?" + urlencode(params), status_code=303)
        params_ok: dict[str, str] = {"ok": "Lançamento pessoal excluído."}
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
            params_ok["month"] = month
        return RedirectResponse("/pessoal?" + urlencode(params_ok), status_code=303)

    @app.get("/graficos", response_class=HTMLResponse)
    def graficos_page(request: Request) -> HTMLResponse:
        from ml_inventory.application.sales_charts import SalesChartService

        today = datetime.now(SAO_PAULO_TZ).date()
        try:
            start = date.fromisoformat(request.query_params.get("start") or (today - timedelta(days=29)).isoformat())
            end = date.fromisoformat(request.query_params.get("end") or today.isoformat())
            product_ids = tuple(int(value) for value in request.query_params.getlist("product_ids"))
            if start > end or any(value <= 0 for value in product_ids):
                raise ValueError
        except ValueError:
            inv, _, _ = _services()
            ctx = _base_ctx(request, inv, active_nav="graficos", page_title="Gráficos")
            ctx.update(error_title="Confira os filtros", error_message="Informe datas válidas e uma data inicial anterior à final.", back_url="/graficos")
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)
        data = SalesChartService(db_path_obj).build(start, end, product_ids)
        inv, _, _ = _services()
        ctx = _base_ctx(request, inv, active_nav="graficos", page_title="Gráficos")
        ctx.update(chart_data=data, start=start.isoformat(), end=end.isoformat(), selected_ids=product_ids, today=today.isoformat())
        return templates.TemplateResponse(request, "graficos.html", ctx)

    @app.get("/estoque/tabela", response_class=HTMLResponse)
    def estoque_tabela_partial(
        request: Request,
        q: str = "",
        cor: str = "",
        tamanho: str = "",
        visao: str = "lista",
    ) -> HTMLResponse:
        inv, _, _ = _services()
        chosen_view = "grade" if visao == "grade" else "lista"
        base_rows = inv.list_stock_overview(query=q or None, include_count_state=True)
        rows = filter_stock_rows(base_rows, cor=cor, tamanho=tamanho)
        matrix = build_color_size_matrix(rows)
        return templates.TemplateResponse(
            request,
            "partials/estoque_table.html",
            {
                "request": request,
                "rows": rows,
                "query": q,
                "cor": cor,
                "tamanho": tamanho,
                "visao": chosen_view,
                "matrix": matrix,
            },
        )

    @app.get("/estoque/{produto_id}/reservas", response_class=HTMLResponse)
    def estoque_reservas_partial(request: Request, produto_id: int) -> HTMLResponse:
        inv, _, _ = _services()
        try:
            product = inv.get_product(produto_id)
            if product.grupo_nome:
                product = replace(product, nome=product.grupo_nome)
            orders = inv.list_reserving_orders(produto_id)
        except InventoryError:
            return HTMLResponse("Peça não encontrada.", status_code=404)
        return templates.TemplateResponse(
            request,
            "partials/reservas_modal.html",
            {"request": request, "product": product, "orders": orders},
        )

    def _devolucoes_panel_ctx(
        request: Request,
        inv: InventoryService,
        *,
        produto_id: int,
        query: str = "",
        panel_ok_msg: str | None = None,
        panel_error_msg: str | None = None,
        include_table_oob: bool = False,
    ) -> dict[str, Any]:
        product = inv.get_product(produto_id)
        if product.grupo_nome:
            product = replace(product, nome=product.grupo_nome)
        balance = inv.get_stock_balance(produto_id)
        orders = inv.list_open_return_orders(produto_id)
        recent_receipts = inv.list_return_receipts(produto_id=produto_id, limit=10)
        ctx: dict[str, Any] = {
            "request": request,
            "product": product,
            "balance": balance,
            "orders": orders,
            "recent_receipts": recent_receipts,
            "query": query,
            "now_local": _now_local_input(),
            "panel_ok_msg": panel_ok_msg,
            "panel_error_msg": panel_error_msg,
            "include_table_oob": include_table_oob,
        }
        if include_table_oob:
            ctx["rows"] = inv.list_stock_overview(query=query or None, include_count_state=True)
            ctx["overview"] = inv.list_stock_overview(include_count_state=True) if query else ctx["rows"]
        return ctx

    @app.get("/estoque/{produto_id}/devolucoes", response_class=HTMLResponse)
    def estoque_devolucoes_partial(
        request: Request, produto_id: int, q: str = ""
    ) -> HTMLResponse:
        inv, _, _ = _services()
        try:
            ctx = _devolucoes_panel_ctx(request, inv, produto_id=produto_id, query=q)
        except InventoryError:
            return HTMLResponse("Peça não encontrada.", status_code=404)
        return templates.TemplateResponse(request, "partials/devolucoes_modal.html", ctx)

    @app.post("/estoque/{produto_id}/devolucoes/{item_pedido_id}/receber")
    def estoque_devolucoes_receber(
        request: Request,
        produto_id: int,
        item_pedido_id: int,
        tipo_retorno: str = Form(""),
        quantidade: str = Form("1"),
        ocorrido_em: str = Form(""),
        motivo: str = Form(""),
        q: str = Form(""),
        redirect_to: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        is_htmx = request.headers.get("HX-Request", "").lower() == "true"
        safe_redirect = (
            redirect_to
            if redirect_to.startswith("/") and not redirect_to.startswith("//")
            else "/estoque"
        )
        try:
            qty = _parse_positive_int(quantidade, field_label="Quantidade")
            if not tipo_retorno.strip():
                raise ValidationError("Escolha se a peça chegou certa ou chegou com avaria.")
            ret_enum = TipoRetorno(tipo_retorno.strip())
            dt = (
                _parse_form_datetime(ocorrido_em, field_label="Data/hora do recebimento")
                if ocorrido_em.strip()
                else datetime.now(SAO_PAULO_TZ)
            )
            item_rec = inv.record_return_receipt(
                item_pedido_id=item_pedido_id,
                produto_id=produto_id,
                tipo_retorno=ret_enum,
                quantidade=qty,
                ocorrido_em=dt,
                motivo=motivo or None,
            )
            if ret_enum == TipoRetorno.VENDA_OK:
                ok_text = (
                    f"Confirmado: {qty}x chegou certo (+{qty} disponível em casa) — "
                    f"venda {item_rec.numero_venda}."
                )
            else:
                ok_text = (
                    f"Confirmado: {qty}x chegou com avaria (registrada em avariado, sem somar no disponível) — "
                    f"venda {item_rec.numero_venda}."
                )
            if not is_htmx:
                return _redirect_with_msg(safe_redirect, ok=ok_text)
            ctx = _devolucoes_panel_ctx(
                request,
                inv,
                produto_id=produto_id,
                query=q,
                panel_ok_msg=ok_text,
                include_table_oob=True,
            )
            return templates.TemplateResponse(request, "partials/devolucoes_modal.html", ctx)
        except (InventoryError, ValueError) as exc:
            if is_htmx:
                try:
                    ctx = _devolucoes_panel_ctx(
                        request,
                        inv,
                        produto_id=produto_id,
                        query=q,
                        panel_error_msg=str(exc),
                        include_table_oob=False,
                    )
                    return templates.TemplateResponse(
                        request, "partials/devolucoes_modal.html", ctx, status_code=400
                    )
                except InventoryError:
                    return HTMLResponse(str(exc), status_code=404)
            ctx = _base_ctx(
                request,
                inv,
                active_nav="estoque",
                page_title="Erro no recebimento de devolução",
            )
            ctx.update(
                {
                    "error_title": "Não foi possível registrar o recebimento",
                    "error_message": str(exc),
                    "back_url": safe_redirect,
                }
            )
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)

    @app.get("/estoque/exportar.xlsx")
    def estoque_exportar_xlsx() -> Response:
        inv, _, _ = _services()
        content = export_stock_workbook_bytes(inv)
        stamp = datetime.now(SAO_PAULO_TZ).strftime("%Y%m%d_%H%M%S")
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="estoque_atual_{stamp}.xlsx"'
            },
        )

    @app.get("/produtos/{produto_id}", response_class=HTMLResponse)
    def produto_detalhe_page(request: Request, produto_id: int) -> Response:
        inv, _, _ = _services()
        try:
            product = inv.get_product(produto_id)
        except InventoryError as exc:
            ctx = _base_ctx(request, inv, active_nav="estoque", page_title="Peça não encontrada")
            ctx.update({"error_title": "Peça não encontrada", "error_message": str(exc), "back_url": "/estoque"})
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=404)

        group_members = []
        if product.grupo_id is not None:
            groups_by_id = {g.id: g for g in inv.list_product_groups()}
            group = groups_by_id.get(product.grupo_id)
            if group is not None:
                if group.produto_principal_id != product.id:
                    return RedirectResponse(url=f"/produtos/{group.produto_principal_id}", status_code=303)
                product = replace(product, nome=group.nome, ativo=group.ativo, grupo_nome=group.nome)
                group_members = list(group.members)

        explanation = inv.explain_stock(produto_id)
        balance = inv.get_stock_balance(produto_id)
        links = inv.list_external_links_for_product(produto_id)
        full_positions = inv.get_product_full_positions(produto_id)

        ctx = _base_ctx(request, inv, active_nav="estoque", page_title=product.nome)
        ctx.update(
            {
                "product": product,
                "group_members": group_members,
                "balance": balance,
                "explanation": explanation,
                "explanation_text": inv.format_stock_explanation_text(explanation),
                "reserving_orders": inv.list_reserving_orders(produto_id),
                "open_return_orders": inv.list_open_return_orders(produto_id),
                "full_positions": full_positions,
                "links": links,
                "movements": inv.list_movements_enriched(produto_id=produto_id, limit=200),
            }
        )
        return templates.TemplateResponse(request, "produto_detalhe.html", ctx)

    # ------------------------------------------------------------------
    # Importação de Planilhas (.xlsx) & Prévia Protegida
    # ------------------------------------------------------------------

    @app.get("/importacao", response_class=HTMLResponse)
    @app.get("/importar", response_class=HTMLResponse)
    def importar_page(request: Request) -> HTMLResponse:
        inv, imp, _ = _services()
        ctx = _base_ctx(request, inv, active_nav="importar", page_title="Importação")
        ctx.update(
            {
                "imports_history": imp.list_imports()[:20],
                "execution_result": None,
                "quick_import_results": None,
            }
        )
        return templates.TemplateResponse(request, "importar.html", ctx)

    @app.post("/importar/rapido", response_class=HTMLResponse)
    async def importar_rapido(request: Request) -> HTMLResponse:
        inv, imp, _ = _services()
        parsed_reports: list[tuple[str, str, ParsedVendasBrReport | ParsedEstoqueFullReport]] = []
        quick_results: list[dict[str, Any]] = []
        selected_count = 0

        async with request.form() as form:
            for item in form.getlist("arquivos"):
                filename = getattr(item, "filename", None)
                if not filename:
                    continue
                selected_count += 1
                clean_name = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
                try:
                    content = item.file.read(MAX_FILE_BYTES + 1)
                    if Path(clean_name).suffix.lower() != ".xlsx":
                        raise ValidationError("Selecione uma planilha .xlsx válida.")
                    if not content or len(content) > MAX_FILE_BYTES:
                        raise ValidationError("Arquivo vazio ou maior que 20 MB.")
                    report = parse_xlsx_bytes(content, filename=clean_name)
                    slot_key = "vendas" if isinstance(report, ParsedVendasBrReport) else "estoque_full"
                    report_files.save(slot_key, clean_name, content)
                    parsed_reports.append((clean_name, slot_key, report))
                except (InventoryError, ValueError, OSError) as exc:
                    quick_results.append(
                        {
                            "filename": clean_name,
                            "kind_label": "Não reconhecida",
                            "status": "erro",
                            "message": str(exc),
                            "novos": 0,
                            "atualizados": 0,
                            "pendencias": 0,
                        }
                    )

        if selected_count == 0:
            ctx = _base_ctx(
                request,
                inv,
                active_nav="importar",
                page_title="Importação",
                error_msg="Selecione pelo menos uma planilha (.xlsx) para atualizar.",
            )
            ctx.update(
                {
                    "imports_history": imp.list_imports()[:20],
                    "execution_result": None,
                    "quick_import_results": None,
                }
            )
            return templates.TemplateResponse(request, "importar.html", ctx, status_code=400)

        abertura_em = inv.get_config().get("abertura_em")
        parsed_reports.sort(
            key=lambda entry: (
                isinstance(entry[2], ParsedVendasBrReport)
                if not abertura_em
                else isinstance(entry[2], ParsedEstoqueFullReport),
                entry[0].casefold(),
            )
        )

        success_count = 0
        for clean_name, _slot_key, report in parsed_reports:
            is_vendas = isinstance(report, ParsedVendasBrReport)
            kind_label = "Vendas BR" if is_vendas else "Estoque Geral do Full"
            try:
                if is_vendas and not inv.get_config().get("abertura_em"):
                    created = imp.confirm_report_catalog(report)
                    success_count += 1
                    quick_results.append(
                        {
                            "filename": clean_name,
                            "kind_label": kind_label,
                            "status": "catalogo",
                            "message": (
                                f"Cadastro concluído com {created} peça(s) nova(s). "
                                "Agora informe a contagem inicial em Conferir estoque."
                            ),
                            "novos": created,
                            "atualizados": 0,
                            "pendencias": 0,
                        }
                    )
                else:
                    res = imp.confirm_parsed_report(report, abrangencia=AbrangenciaLoteFull.COMPLETO)
                    success_count += 1
                    quick_results.append(
                        {
                            "filename": clean_name,
                            "kind_label": kind_label,
                            "status": "confirmada",
                            "message": (
                                f"{res.novos_aplicados} novo(s), {res.atualizados_aplicados} atualizado(s), "
                                f"{res.pendencias_abertas} pendência(s)."
                            ),
                            "novos": res.novos_aplicados,
                            "atualizados": res.atualizados_aplicados,
                            "pendencias": res.pendencias_abertas,
                            "result": res,
                        }
                    )
            except IdenticalReportError:
                success_count += 1
                quick_results.append(
                    {
                        "filename": clean_name,
                        "kind_label": kind_label,
                        "status": "identico",
                        "message": "Arquivo idêntico ao já importado (já estava atualizado).",
                        "novos": 0,
                        "atualizados": 0,
                        "pendencias": 0,
                    }
                )
            except (InventoryError, ValueError) as exc:
                quick_results.append(
                    {
                        "filename": clean_name,
                        "kind_label": kind_label,
                        "status": "erro",
                        "message": str(exc),
                        "novos": 0,
                        "atualizados": 0,
                        "pendencias": 0,
                    }
                )

        has_errors = any(r["status"] == "erro" for r in quick_results)
        ok_msg = (
            f"Atualização rápida concluída para {success_count} arquivo(s)."
            if success_count > 0
            else None
        )
        warn_msg = (
            "Alguns arquivos não puderam ser importados. Confira os detalhes abaixo."
            if has_errors and success_count > 0
            else None
        )
        error_msg = (
            "Não foi possível importar os arquivos selecionados."
            if has_errors and success_count == 0
            else None
        )
        ctx = _base_ctx(
            request,
            inv,
            active_nav="importar",
            page_title="Importação",
            ok_msg=ok_msg,
            warn_msg=warn_msg,
            error_msg=error_msg,
        )
        ctx.update(
            {
                "imports_history": imp.list_imports()[:20],
                "execution_result": None,
                "quick_import_results": quick_results,
            }
        )
        return templates.TemplateResponse(
            request,
            "importar.html",
            ctx,
            status_code=400 if (has_errors and success_count == 0) else 200,
        )

    @app.post("/importar/arquivos/salvar-todos")
    async def salvar_todas_planilhas(request: Request) -> RedirectResponse:
        saved = 0
        errors = []
        async with request.form() as form:
            for slot in report_files.list_slots():
                upload = form.get(slot["key"])
                if not getattr(upload, "filename", None):
                    continue
                try:
                    report_files.save(slot["key"], upload.filename,
                                      upload.file.read(MAX_FILE_BYTES + 1))
                    saved += 1
                except (InventoryError, ValueError, OSError) as exc:
                    errors.append(f"{slot['title']}: {exc}")
        message = f"{saved} relatório(s) salvo(s)."
        params = {}
        if saved:
            params["ok"] = message + " Os dados de estoque não foram alterados."
        if errors:
            params["err"] = " ".join(errors)
        elif not saved:
            params["err"] = "Selecione pelo menos um arquivo antes de salvar."
        return RedirectResponse("/importacao?" + urlencode(params), status_code=303)

    @app.post("/importar/arquivos/{kind}/salvar")
    async def salvar_planilha(request: Request, kind: str) -> RedirectResponse:
        try:
            async with request.form() as form:
                arquivo = form.get(kind) or form.get("arquivo")
                if not getattr(arquivo, "filename", None):
                    raise ValidationError("Selecione um arquivo para este relatório antes de salvar.")
                report_files.save(kind, arquivo.filename, arquivo.file.read(MAX_FILE_BYTES + 1))
        except (InventoryError, ValueError, OSError) as exc:
            return RedirectResponse("/importacao?" + urlencode({"err": str(exc)}), status_code=303)
        return RedirectResponse("/importacao?" + urlencode({"ok": "Arquivo salvo. O histórico de estoque não foi alterado."}), status_code=303)

    @app.post("/importar/arquivos/{kind}/remover")
    def remover_planilha(kind: str) -> RedirectResponse:
        try:
            report_files.remove(kind)
        except InventoryError as exc:
            return RedirectResponse("/importacao?" + urlencode({"err": str(exc)}), status_code=303)
        return RedirectResponse("/importacao?" + urlencode({"ok": "Arquivo removido. As importações já confirmadas foram preservadas."}), status_code=303)

    @app.get("/importar/arquivos/{kind}/baixar")
    def baixar_planilha(kind: str) -> Response:
        try:
            filename, content = report_files.content(kind)
        except InventoryError as exc:
            return Response(str(exc), status_code=404)
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe="")})

    @app.post("/importar/arquivos/{kind}/previa", response_class=HTMLResponse)
    def previa_planilha_salva(request: Request, kind: str,
                             abrangencia: str = Form("completo"),
                             referencia_em: str = Form("")) -> Response:
        try:
            if not report_files.definition(kind)[3]:
                raise ValidationError("Este relatório está disponível para armazenamento e consulta; a leitura automática ainda não está integrada.")
            filename, content = report_files.content(kind)
        except InventoryError as exc:
            return RedirectResponse("/importacao?" + urlencode({"err": str(exc)}), status_code=303)
        return importar_previa(request, UploadFile(file=BytesIO(content), filename=filename),
                              abrangencia, referencia_em)

    @app.post("/importar/previa", response_class=HTMLResponse)
    def importar_previa(
        request: Request,
        arquivo: UploadFile = File(...),
        abrangencia: str = Form("completo"),
        referencia_em: str = Form(""),
    ) -> HTMLResponse:
        inv, imp, _ = _services()
        try:
            content = arquivo.file.read(MAX_FILE_BYTES + 1)
            if not content:
                raise ValidationError("Selecione um arquivo .xlsx válido para enviar.")
            if len(content) > MAX_FILE_BYTES:
                raise ValidationError(
                    f"A planilha enviada excede o limite máximo de {_format_upload_limit(MAX_FILE_BYTES)}. "
                    "Nenhum dado foi alterado."
                )
            ref_dt: datetime | None = None
            if referencia_em.strip():
                ref_dt = _parse_form_datetime(referencia_em, field_label="Data de referência")
            abr_enum = AbrangenciaLoteFull(abrangencia)
            clean_filename = Path(arquivo.filename or "planilha.xlsx").name
            report = parse_xlsx_bytes(
                content,
                filename=clean_filename,
                referencia_em=ref_dt,
            )
            preview = imp.preview_parsed_report(report, abrangencia=abr_enum)
            catalog_only = (
                isinstance(report, ParsedVendasBrReport) and not inv.get_config().get("abertura_em")
            )
            token = app.state.preview_store.put((report, abr_enum, catalog_only, clean_filename, content))
        except (InventoryError, ValueError) as exc:
            ctx = _base_ctx(
                request,
                inv,
                active_nav="importar",
                page_title="Importação",
                error_msg=str(exc),
            )
            ctx.update(
                {
                    "imports_history": imp.list_imports()[:20],
                    "execution_result": None,
                    "quick_import_results": None,
                }
            )
            return templates.TemplateResponse(request, "importar.html", ctx, status_code=400)

        ctx = _base_ctx(request, inv, active_nav="importar", page_title="Prévia da Importação")
        ctx.update({"preview": preview, "preview_token": token, "catalog_only": catalog_only})
        return templates.TemplateResponse(request, "importar_previa.html", ctx)

    @app.post("/importar/confirmar", response_class=HTMLResponse)
    def importar_confirmar(
        request: Request,
        token: str = Form(...),
        mode: str = Form("import"),
    ) -> Response:
        inv, imp, _ = _services()
        staged = app.state.preview_store.get(token)
        if staged is None:
            ctx = _base_ctx(
                request,
                inv,
                active_nav="importar",
                page_title="Importação",
                error_msg="Prévia expirada ou já confirmada. Envie a planilha novamente.",
            )
            ctx.update(
                {
                    "imports_history": imp.list_imports()[:20],
                    "execution_result": None,
                    "quick_import_results": None,
                }
            )
            return templates.TemplateResponse(request, "importar.html", ctx, status_code=400)

        try:
            if len(staged) == 5:
                report, abr_enum, catalog_only, raw_filename, raw_bytes = staged
            else:
                report, abr_enum, catalog_only = staged
                raw_filename, raw_bytes = report.nome_arquivo, None
            if catalog_only or mode == "catalog":
                created = imp.confirm_report_catalog(report)
                app.state.preview_store.pop(token)
                return _redirect_with_msg(
                    "/contagem", ok=f"Cadastro concluído. {created} peça(s) nova(s).",
                )
            result = imp.confirm_parsed_report(report, abrangencia=abr_enum)
            if raw_bytes:
                slot_key = "vendas" if isinstance(report, ParsedVendasBrReport) else "estoque_full"
                with suppress(InventoryError, ValueError, OSError):
                    report_files.save(slot_key, raw_filename, raw_bytes)
            app.state.preview_store.pop(token)
        except (InventoryError, ValueError) as exc:
            ctx = _base_ctx(
                request,
                inv,
                active_nav="importar",
                page_title="Importação",
                error_msg=str(exc),
            )
            ctx.update(
                {
                    "imports_history": imp.list_imports()[:20],
                    "execution_result": None,
                    "quick_import_results": None,
                }
            )
            return templates.TemplateResponse(request, "importar.html", ctx, status_code=400)

        ctx = _base_ctx(
            request,
            inv,
            active_nav="importar",
            page_title="Importação Confirmada",
            ok_msg="Importação gravada no banco de dados com sucesso.",
        )
        ctx.update(
            {
                "imports_history": imp.list_imports()[:20],
                "execution_result": result,
                "quick_import_results": None,
            }
        )
        return templates.TemplateResponse(request, "importar.html", ctx)

    # ------------------------------------------------------------------
    # Pendências
    # ------------------------------------------------------------------

    def _render_pendencias(
        request: Request,
        *,
        status_filter: str = "ABERTA",
        categoria_filter: str = "todas",
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, imp, _ = _services()
        if categoria_filter not in {"todas", "calca", "kit_conjunto", "fora_calcas", "full", "operacional"}:
            categoria_filter = "todas"
        oos_links = imp.list_out_of_scope_links()
        if status_filter == "FORA_ESCOPO":
            grouped = {
                "items": [],
                "total_items": 0,
                "truncated": False,
                "link_groups": [],
                "actionable_other": [],
                "historical_notices": [],
                "summary": imp.get_open_pendencias_summary(),
            }
            link_groups = []
            actionable_other = []
        else:
            st = None if status_filter == "TODAS" else StatusPendencia(status_filter)
            grouped = imp.list_pendencias_grouped(status=st)
            link_groups = grouped["link_groups"]
            actionable_other = grouped["actionable_other"]
            if status_filter == "ABERTA" and categoria_filter != "todas":
                if categoria_filter == "operacional":
                    link_groups = []
                else:
                    link_groups = [g for g in link_groups if g["category"] == categoria_filter]
                    actionable_other = []
        catalog_options = inv.list_stock_units(include_inactive=False, include_kits=True)
        ctx = _base_ctx(
            request,
            inv,
            active_nav="pendencias",
            page_title="Fila de Pendências",
            error_msg=error_msg,
        )
        ctx.update(
            {
                "status_filter": status_filter,
                "categoria_filter": categoria_filter,
                "pendencias": grouped["items"],
                "pendencias_total_items": grouped["total_items"],
                "pendencias_truncated": grouped["truncated"],
                "link_groups": link_groups,
                "actionable_other": actionable_other,
                "historical_notices": grouped["historical_notices"],
                "pend_summary": grouped["summary"],
                "catalog_options": catalog_options,
                "oos_links": oos_links,
                "oos_links_count": len(oos_links),
            }
        )
        return templates.TemplateResponse(request, "pendencias.html", ctx, status_code=status_code)

    @app.get("/pendencias", response_class=HTMLResponse)
    def pendencias_page(
        request: Request, status: str = "ABERTA", categoria: str = "todas"
    ) -> HTMLResponse:
        if status not in {"ABERTA", "FORA_ESCOPO", "RESOLVIDA", "IGNORADA", "TODAS"}:
            status = "ABERTA"
        return _render_pendencias(request, status_filter=status, categoria_filter=categoria)

    @app.post("/pendencias/auto-vincular-calcas")
    def pendencias_auto_vincular_calcas(request: Request) -> Response:
        _, imp, _ = _services()
        try:
            res = imp.auto_resolve_pending_calca_links()
            return _redirect_with_msg(
                "/pendencias",
                ok=(
                    f"Auto-vínculo de calças concluído: {res['vinculos_criados']} variação(ões) vinculada(s), "
                    f"{res['pendencias_resolvidas']} pendência(s) resolvida(s), "
                    f"{res['pedidos_aplicados']} pedido(s) aplicado(s)."
                ),
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/lote/fora-de-escopo")
    def pendencias_lote_fora_de_escopo(
        request: Request,
        anuncio_id: str = Form(""),
        categoria: str = Form(""),
    ) -> Response:
        _, imp, _ = _services()
        try:
            if anuncio_id.strip():
                res = imp.mark_listing_out_of_scope(anuncio_id)
                label = f"Anúncio {anuncio_id.strip().upper()} marcado como fora de escopo"
            elif categoria.strip():
                res = imp.mark_category_out_of_scope(categoria.strip())
                label = "Categoria marcada como fora de escopo"
            else:
                raise ValidationError("Informe o anúncio ou categoria para marcar como fora de escopo.")
            return _redirect_with_msg(
                "/pendencias",
                ok=(
                    f"{label}: {res.resolvidas} pendência(s) resolvida(s), "
                    f"{res.itens_aplicados} pedido(s) registrado(s). "
                    "Se marcou por engano, desfaça na aba Fora de escopo."
                ),
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/fora-de-escopo/anuncio/voltar")
    def pendencias_voltar_anuncio_fora_de_escopo(
        request: Request,
        anuncio_id: str = Form(""),
        return_to: str = Form("/pendencias?status=ABERTA"),
    ) -> Response:
        _, imp, _ = _services()
        target = return_to if return_to.startswith("/pendencias") else "/pendencias?status=ABERTA"
        try:
            res = imp.revert_out_of_scope_listing(anuncio_id)
            return _redirect_with_msg(
                target,
                ok=(
                    f"Anúncio {anuncio_id.strip().upper()} devolvido ao escopo: "
                    f"{res['links_reverted']} variação(ões) e {res['pendencias_reabertas']} "
                    "pendência(s) reaberta(s)."
                ),
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/fora-de-escopo/{link_id}/voltar")
    def pendencias_voltar_fora_de_escopo(
        request: Request,
        link_id: int,
        return_to: str = Form("/pendencias?status=ABERTA"),
    ) -> Response:
        _, imp, _ = _services()
        target = return_to if return_to.startswith("/pendencias") else "/pendencias?status=ABERTA"
        try:
            res = imp.revert_out_of_scope_link(link_id)
            return _redirect_with_msg(
                target,
                ok=(
                    f"Produto devolvido ao escopo: {res['pendencias_reabertas']} pendência(s) "
                    "reaberta(s) na aba Abertas."
                ),
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/lote/ignorar-historicos")
    def pendencias_lote_ignorar_historicos(request: Request) -> Response:
        _, imp, _ = _services()
        try:
            count = imp.ignore_historical_notices()
            return _redirect_with_msg(
                "/pendencias",
                ok=f"{count} aviso(s) histórico(s) anterior(es) à abertura arquivado(s).",
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/reaplicar")
    def pendencias_reaplicar(request: Request) -> Response:
        _, imp, _ = _services()
        try:
            res = imp.reapply_open_pendencias()
            return _redirect_with_msg(
                "/pendencias",
                ok=(
                    f"Reaplicação concluída: {res.resolvidas} resolvida(s), "
                    f"{res.itens_aplicados} pedido(s) aplicado(s), "
                    f"{res.lotes_full_vinculados} registro(s) Full vinculado(s)."
                ),
            )
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/{pendencia_id}/vincular")
    def pendencias_vincular(
        request: Request,
        pendencia_id: int,
        acao: str = Form("vincular"),
        produto_id: str = Form(""),
        fator_quantidade: str = Form("1"),
    ) -> Response:
        _, imp, _ = _services()
        try:
            if acao == "fora_de_escopo":
                res = imp.resolve_pending_link(
                    pendencia_id, fora_de_escopo=True, reapply=True
                )
                return _redirect_with_msg(
                    "/pendencias",
                    ok=(
                        f"Marcado como fora de escopo: {res.resolvidas} pendência(s) resolvida(s), "
                        f"{res.itens_aplicados} pedido(s) registrado(s). "
                        "Se marcou por engano, desfaça na aba Fora de escopo."
                    ),
                )
            if not produto_id.strip():
                raise ValidationError("Selecione uma peça ou kit do catálogo antes de vincular.")
            pid = _parse_positive_int(produto_id, field_label="Peça ou kit")
            fator = _parse_positive_int(fator_quantidade, field_label="Fator de quantidade")
            res = imp.resolve_pending_link(
                pendencia_id,
                produto_id=pid,
                fator_quantidade=fator,
                reapply=True,
            )
            return _redirect_with_msg(
                "/pendencias",
                ok=(
                    f"Vínculo salvo e reaplicado: {res.resolvidas} pendência(s) resolvida(s), "
                    f"{res.itens_aplicados} pedido(s) aplicado(s), "
                    f"{res.lotes_full_vinculados} posição(ões) Full vinculada(s)."
                ),
            )
        except (InventoryError, ValueError) as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/{pendencia_id}/despacho")
    def pendencias_despacho(
        request: Request,
        pendencia_id: int,
        dispatched: str = Form(...),
        ocorrido_em: str = Form(...),
    ) -> Response:
        _, imp, _ = _services()
        try:
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora do despacho")
            is_dispatched = dispatched.lower() == "true"
            imp.resolve_pending_dispatch(
                pendencia_id, dispatched=is_dispatched, ocorrido_em=dt
            )
            msg = "Despacho confirmado e baixado do físico." if is_dispatched else "Pendência atualizada sem baixa de despacho."
            return _redirect_with_msg("/pendencias", ok=msg)
        except (InventoryError, ValueError) as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/{pendencia_id}/devolucao")
    def pendencias_devolucao(
        request: Request,
        pendencia_id: int,
        resolucao: str = Form(...),
        ocorrido_em: str = Form(...),
        motivo: str = Form(""),
    ) -> Response:
        _, imp, _ = _services()
        try:
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora da conferência")
            if resolucao == "pre_envio":
                imp.resolve_pending_return(
                    pendencia_id, had_dispatch=False, ocorrido_em=dt, motivo=motivo or None
                )
            elif resolucao == "venda_ok":
                imp.resolve_pending_return(
                    pendencia_id,
                    had_dispatch=True,
                    tipo_retorno=TipoRetorno.VENDA_OK,
                    ocorrido_em=dt,
                    motivo=motivo or None,
                )
            elif resolucao == "avariada":
                imp.resolve_pending_return(
                    pendencia_id,
                    had_dispatch=True,
                    tipo_retorno=TipoRetorno.AVARIADA,
                    ocorrido_em=dt,
                    motivo=motivo or None,
                )
            elif resolucao == "aberta":
                imp.resolve_pending_return(
                    pendencia_id,
                    had_dispatch=True,
                    tipo_retorno=None,
                    ocorrido_em=dt,
                    motivo=motivo or None,
                )
            else:
                raise ValidationError("Opção de resolução de devolução inválida.")
            return _redirect_with_msg("/pendencias", ok="Devolução/cancelamento resolvido com sucesso.")
        except (InventoryError, ValueError) as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/{pendencia_id}/reconhecer")
    def pendencias_reconhecer(request: Request, pendencia_id: int) -> Response:
        _, imp, _ = _services()
        try:
            imp.resolve_negative_stock_pendencia(pendencia_id)
            return _redirect_with_msg("/pendencias", ok="Alerta de estoque negativo marcado como conferido.")
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    @app.post("/pendencias/{pendencia_id}/ignorar")
    def pendencias_ignorar(
        request: Request, pendencia_id: int, motivo: str = Form("")
    ) -> Response:
        _, imp, _ = _services()
        try:
            imp.ignore_pendencia(pendencia_id, motivo=motivo or None)
            return _redirect_with_msg("/pendencias", ok=f"Pendência #{pendencia_id} ignorada.")
        except InventoryError as exc:
            return _render_pendencias(request, error_msg=str(exc), status_code=400)

    # ------------------------------------------------------------------
    # Planejar Reposição (Fase 6B)
    # ------------------------------------------------------------------

    def _reposicao_panel_ctx(
        request: Request,
        inv: InventoryService,
        *,
        semanas: int,
        nivel: NivelSeguranca,
        panel_error_msg: str | None = None,
    ) -> dict[str, Any]:
        rep = ReplenishmentService(db_path_obj)
        plan = rep.generate_plan(horizonte_semanas=semanas, nivel_seguranca=nivel)
        enviar_full_items, comprar_casa_items = split_replenishment_lists(plan)
        enviar_ids = {item.produto_id for item in enviar_full_items}
        comprar_ids = {item.produto_id for item in comprar_casa_items}
        reposicao_acao_items = sorted(
            (item for item in plan.itens if item.necessidade_full > 0 or item.sugestao_compra > 0),
            key=lambda item: (
                not (item.risco_ruptura_antes_chegada and item.necessidade_full > 0),
                -item.enviar_hoje,
                -item.sugestao_compra,
                -item.necessidade_full,
                item.nome.casefold(),
            ),
        )
        reposicao_cobertos_items = sorted(
            (item for item in plan.itens if item.necessidade_full == 0 and item.sugestao_compra == 0),
            key=lambda item: item.nome.casefold(),
        )
        cobertos_full_items = [item for item in plan.itens if item.produto_id not in enviar_ids]
        cobertos_compra_items = [item for item in plan.itens if item.produto_id not in comprar_ids]

        cfg_app = inv.get_config()
        pend_summary = ImportService(db_path_obj).get_open_pendencias_summary()
        vinculo_pendencias_count = int(pend_summary["unique_link_groups"])
        vinculo_pendencias_rows = int(pend_summary["total_vinculo_rows"])
        vinculo_full_groups = int(pend_summary.get("full_groups", 0))

        report_dates = inv.get_last_report_dates()
        full_info = report_dates.get("estoque_full")
        full_alert_kind: str | None = None
        full_ref_dt: str | None = None
        full_age_days = 0
        if not full_info:
            full_alert_kind = "missing"
        else:
            full_ref_dt = str(full_info["referencia_em"])
            ref_dt = ensure_aware_sao_paulo(full_ref_dt)
            age = datetime.now(SAO_PAULO_TZ) - ref_dt
            if age > timedelta(days=2):
                full_alert_kind = "stale"
                full_age_days = max(1, age.days)

        divergent_transit_items = [item for item in plan.itens if item.divergencia_transito_full]

        return {
            "request": request,
            "plan": plan,
            "config": plan.config,
            "semanas": plan.horizonte_semanas,
            "nivel": plan.nivel_seguranca.value,
            "abertura_em": cfg_app.get("abertura_em"),
            "vinculo_pendencias_count": vinculo_pendencias_count,
            "vinculo_pendencias_rows": vinculo_pendencias_rows,
            "vinculo_full_groups": vinculo_full_groups,
            "full_alert_kind": full_alert_kind,
            "full_ref_dt": full_ref_dt,
            "full_age_days": full_age_days,
            "divergent_transit_items": divergent_transit_items,
            "enviar_full_items": enviar_full_items,
            "comprar_casa_items": comprar_casa_items,
            "cobertos_full_items": cobertos_full_items,
            "cobertos_compra_items": cobertos_compra_items,
            "reposicao_acao_items": reposicao_acao_items,
            "reposicao_cobertos_items": reposicao_cobertos_items,
            "total_enviar_hoje": sum(item.enviar_hoje for item in enviar_full_items),
            "risco_count": sum(
                1
                for item in reposicao_acao_items
                if item.risco_ruptura_antes_chegada and item.necessidade_full > 0
            ),
            "total_sugestao_compra": sum(item.sugestao_compra for item in comprar_casa_items),
            "panel_error_msg": panel_error_msg,
        }

    def _render_reposicao(
        request: Request,
        *,
        semanas: str | None = None,
        nivel: str | None = None,
        ok_msg: str | None = None,
        warn_msg: str | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        filter_error: str | None = None
        try:
            chosen_weeks, chosen_nivel, saved_config = _parse_replenishment_filters(inv, semanas, nivel)
        except (InventoryError, ValueError) as exc:
            saved_config = inv.get_replenishment_config()
            chosen_weeks = saved_config.horizonte_padrao_semanas
            chosen_nivel = saved_config.nivel_seguranca_padrao
            filter_error = str(exc)
            if status_code == 200:
                status_code = 400

        panel_ctx = _reposicao_panel_ctx(
            request,
            inv,
            semanas=chosen_weeks,
            nivel=chosen_nivel,
        )
        products = inv.list_stock_units(include_inactive=False, include_kits=False)
        all_purchases = inv.list_supplier_purchases()
        compras_em_caminho = [
            c for c in all_purchases if c.status == StatusCompraFornecedor.EM_CAMINHO
        ]
        compras_historico = [
            c for c in all_purchases if c.status != StatusCompraFornecedor.EM_CAMINHO
        ][:10]
        default_eta = (
            datetime.now(SAO_PAULO_TZ).date()
            + timedelta(days=panel_ctx["config"].lead_time_fornecedor_dias)
        ).isoformat()

        ctx = _base_ctx(
            request,
            inv,
            active_nav="reposicao",
            page_title="Planejar Reposição",
            ok_msg=ok_msg,
            warn_msg=warn_msg,
            error_msg=error_msg or filter_error,
        )
        ctx.update(panel_ctx)
        ctx.update(
            {
                "products": products,
                "saved_config": saved_config,
                "compras_em_caminho": compras_em_caminho,
                "compras_historico": compras_historico,
                "default_previsao_chegada": default_eta,
            }
        )
        return templates.TemplateResponse(request, "reposicao.html", ctx, status_code=status_code)

    @app.get("/reposicao", response_class=HTMLResponse)
    def reposicao_page(
        request: Request,
        semanas: str | None = None,
        nivel: str | None = None,
    ) -> HTMLResponse:
        return _render_reposicao(request, semanas=semanas, nivel=nivel)

    @app.get("/reposicao/painel", response_class=HTMLResponse)
    def reposicao_painel_partial(
        request: Request,
        semanas: str | None = None,
        nivel: str | None = None,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        try:
            chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(inv, semanas, nivel)
        except (InventoryError, ValueError) as exc:
            return templates.TemplateResponse(
                request,
                "partials/reposicao_painel.html",
                {"request": request, "panel_error_msg": str(exc)},
                status_code=400,
            )
        ctx = _reposicao_panel_ctx(
            request,
            inv,
            semanas=chosen_weeks,
            nivel=chosen_nivel,
        )
        return templates.TemplateResponse(request, "partials/reposicao_painel.html", ctx)

    @app.get("/reposicao/exportar.xlsx")
    def reposicao_exportar_xlsx(
        request: Request,
        semanas: str | None = None,
        nivel: str | None = None,
    ) -> Response:
        inv, _, _ = _services()
        try:
            chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(inv, semanas, nivel)
        except (InventoryError, ValueError) as exc:
            ctx = _base_ctx(
                request,
                inv,
                active_nav="reposicao",
                page_title="Erro ao exportar plano",
            )
            ctx.update(
                {
                    "error_title": "Parâmetros inválidos na exportação",
                    "error_message": str(exc),
                    "back_url": "/reposicao",
                }
            )
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=400)

        plan = ReplenishmentService(db_path_obj).generate_plan(
            horizonte_semanas=chosen_weeks,
            nivel_seguranca=chosen_nivel,
        )
        content = export_replenishment_workbook_bytes(plan)
        stamp = datetime.now(SAO_PAULO_TZ).strftime("%Y%m%d_%H%M%S")
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="plano_reposicao_{chosen_weeks}sem_{stamp}.xlsx"'
                )
            },
        )

    @app.post("/reposicao/compras")
    def reposicao_compra_create(
        request: Request,
        produto_id: str = Form(...),
        quantidade: str = Form(...),
        previsao_chegada_em: str = Form(""),
        pedido_em: str = Form(""),
        observacoes: str = Form(""),
        semanas: str = Form(""),
        nivel: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(
                inv, semanas or None, nivel or None
            )
            pid = _parse_positive_int(produto_id, field_label="Peça")
            qty = _parse_positive_int(quantidade, field_label="Quantidade")
            ordered_dt = (
                _parse_form_datetime(pedido_em, field_label="Data do pedido")
                if pedido_em.strip()
                else datetime.now(SAO_PAULO_TZ)
            )
            eta_date = (
                _parse_form_datetime(previsao_chegada_em, field_label="Previsão de chegada").date()
                if previsao_chegada_em.strip()
                else None
            )
            compra = inv.create_supplier_purchase(
                produto_id=pid,
                quantidade=qty,
                pedido_em=ordered_dt,
                previsao_chegada_em=eta_date,
                observacoes=observacoes or None,
            )
            return _redirect_with_msg(
                "/reposicao",
                ok=f"Compra a caminho registrada: {compra.quantidade}x {compra.produto_nome}.",
                extra_params={
                    "semanas": str(chosen_weeks),
                    "nivel": chosen_nivel.value,
                },
            )
        except (InventoryError, ValueError) as exc:
            status = 404 if isinstance(exc, NotFoundError) else 400
            return _render_reposicao(
                request,
                semanas=semanas or None,
                nivel=nivel or None,
                error_msg=str(exc),
                status_code=status,
            )

    @app.post("/reposicao/compras/{compra_id}/chegou")
    def reposicao_compra_chegou(
        request: Request,
        compra_id: int,
        recebida_em: str = Form(""),
        observacoes: str = Form(""),
        semanas: str = Form(""),
        nivel: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(
                inv, semanas or None, nivel or None
            )
            dt = (
                _parse_form_datetime(recebida_em, field_label="Data/hora da chegada")
                if recebida_em.strip()
                else datetime.now(SAO_PAULO_TZ)
            )
            compra = inv.confirm_supplier_purchase_receipt(
                compra_id=compra_id,
                recebida_em=dt,
                observacoes=observacoes or None,
            )
            return _redirect_with_msg(
                "/reposicao",
                ok=(
                    f"Compra recebida: +{compra.quantidade}x {compra.produto_nome} "
                    "lançada no estoque em Casa."
                ),
                extra_params={
                    "semanas": str(chosen_weeks),
                    "nivel": chosen_nivel.value,
                },
            )
        except (InventoryError, ValueError) as exc:
            status = 404 if isinstance(exc, NotFoundError) else 400
            return _render_reposicao(
                request,
                semanas=semanas or None,
                nivel=nivel or None,
                error_msg=str(exc),
                status_code=status,
            )

    @app.post("/reposicao/compras/{compra_id}/cancelar")
    def reposicao_compra_cancelar(
        request: Request,
        compra_id: int,
        motivo: str = Form(""),
        semanas: str = Form(""),
        nivel: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(
                inv, semanas or None, nivel or None
            )
            compra = inv.cancel_supplier_purchase(
                compra_id=compra_id,
                motivo=motivo or None,
            )
            return _redirect_with_msg(
                "/reposicao",
                ok=f"Compra a caminho cancelada: {compra.quantidade}x {compra.produto_nome}.",
                extra_params={
                    "semanas": str(chosen_weeks),
                    "nivel": chosen_nivel.value,
                },
            )
        except (InventoryError, ValueError) as exc:
            status = 404 if isinstance(exc, NotFoundError) else 400
            return _render_reposicao(
                request,
                semanas=semanas or None,
                nivel=nivel or None,
                error_msg=str(exc),
                status_code=status,
            )

    @app.post("/reposicao/config")
    def reposicao_config_update(
        request: Request,
        lead_time_full_dias: str = Form(...),
        ciclo_reposicao_full_dias: str = Form(...),
        lead_time_fornecedor_dias: str = Form(...),
        ciclo_compra_dias: str = Form(...),
        reserva_minima_casa: str = Form(...),
        horizonte_padrao_semanas: str = Form(...),
        nivel_seguranca_padrao: str = Form(...),
    ) -> Response:
        inv, _, _ = _services()
        try:
            lt_full = _parse_non_negative_int(
                lead_time_full_dias, field_label="Prazo total até ficar vendável no Full"
            )
            ciclo_full = _parse_non_negative_int(
                ciclo_reposicao_full_dias, field_label="Ciclo entre envios ao Full"
            )
            lt_forn = _parse_non_negative_int(
                lead_time_fornecedor_dias, field_label="Prazo do fornecedor até Casa"
            )
            ciclo_comp = _parse_non_negative_int(
                ciclo_compra_dias, field_label="Ciclo entre compras"
            )
            reserva = _parse_non_negative_int(
                reserva_minima_casa, field_label="Reserva mínima em Casa"
            )
            horizonte = _parse_positive_int(
                horizonte_padrao_semanas, field_label="Cobertura padrão (semanas)"
            )
            if horizonte not in (1, 2, 3, 4):
                raise ValidationError("A cobertura padrão deve ser de 1, 2, 3 ou 4 semanas.")
            try:
                seg_enum = NivelSeguranca(nivel_seguranca_padrao.strip().upper())
            except ValueError as exc:
                raise ValidationError("A proteção padrão deve ser Normal ou Mais seguro.") from exc

            inv.update_replenishment_config(
                lead_time_full_dias=lt_full,
                ciclo_reposicao_full_dias=ciclo_full,
                lead_time_fornecedor_dias=lt_forn,
                ciclo_compra_dias=ciclo_comp,
                reserva_minima_casa=reserva,
                horizonte_padrao_semanas=horizonte,
                nivel_seguranca_padrao=seg_enum,
            )
            return _redirect_with_msg(
                "/reposicao",
                ok="Parâmetros e prazos da reposição atualizados com sucesso.",
            )
        except (InventoryError, ValueError) as exc:
            return _render_reposicao(
                request,
                error_msg=str(exc),
                status_code=400,
            )

    # ------------------------------------------------------------------
    # Remessas ao Full
    # ------------------------------------------------------------------

    def _render_remessas(
        request: Request,
        *,
        filtro: str = "ABERTAS",
        prefill_rows: list[dict[str, object]] | None = None,
        prefill_notice: str | None = None,
        prefill_observacoes: str | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, imp, _ = _services()
        shipments = inv.list_shipments(status_filter="ABERTAS" if filtro == "ABERTAS" else None)
        products = inv.list_stock_units(include_inactive=False, include_kits=False)
        suggested_code = f"REM-{datetime.now(SAO_PAULO_TZ).strftime('%Y%m%d-%H%M%S')}"
        ctx = _base_ctx(
            request, inv, active_nav="remessas", page_title="Remessas ao Full", error_msg=error_msg
        )
        ctx.update(
            {
                "filtro": filtro,
                "shipments": shipments,
                "products": products,
                "suggestions": imp.suggest_full_shipment_receipts(),
                "suggested_code": suggested_code,
                "prefill_rows": prefill_rows or [],
                "prefill_notice": prefill_notice,
                "prefill_observacoes": prefill_observacoes or "",
            }
        )
        return templates.TemplateResponse(request, "remessas.html", ctx, status_code=status_code)

    @app.get("/remessas", response_class=HTMLResponse)
    def remessas_page(
        request: Request,
        filtro: str = "ABERTAS",
        origem: str = "",
        semanas: str | None = None,
        nivel: str | None = None,
    ) -> HTMLResponse:
        if filtro not in {"ABERTAS", "TODAS"}:
            filtro = "ABERTAS"
        inv, _, _ = _services()
        prefill_rows: list[dict[str, object]] = []
        prefill_notice: str | None = None
        prefill_observacoes: str | None = None
        error_msg: str | None = None
        status_code = 200

        if origem.strip().lower() == "reposicao":
            try:
                chosen_weeks, chosen_nivel, _ = _parse_replenishment_filters(inv, semanas, nivel)
                plan = ReplenishmentService(db_path_obj).generate_plan(
                    horizonte_semanas=chosen_weeks,
                    nivel_seguranca=chosen_nivel,
                )
                enviar_full, _ = split_replenishment_lists(plan)
                for item in enviar_full:
                    if item.enviar_hoje <= 0:
                        continue
                    ml_links = [
                        lnk.valor_identificador
                        for lnk in inv.list_external_links_for_product(item.produto_id)
                        if lnk.tipo_identificador == TipoIdentificadorExterno.CODIGO_ML
                        and lnk.confirmado
                        and not lnk.fora_de_escopo
                    ]
                    prefill_rows.append(
                        {
                            "produto_id": item.produto_id,
                            "quantidade_enviada": item.enviar_hoje,
                            "codigo_ml": ml_links[0] if len(ml_links) == 1 else "",
                        }
                    )
                nivel_label = (
                    "Mais seguro"
                    if chosen_nivel == NivelSeguranca.CONSERVADOR
                    else "Normal"
                )
                if prefill_rows:
                    prefill_notice = (
                        f"Pré-preenchido com {len(prefill_rows)} peça(s) do plano de reposição "
                        f"({chosen_weeks} semana(s), proteção {nivel_label}). "
                        "Confira e clique em Confirmar envio ao Full para efetivar."
                    )
                    prefill_observacoes = f"Reposição planejada ({chosen_weeks} sem.)"
                else:
                    prefill_notice = (
                        f"Nenhuma peça com envio sugerido para hoje no plano "
                        f"({chosen_weeks} semana(s), proteção {nivel_label})."
                    )
            except (InventoryError, ValueError) as exc:
                error_msg = str(exc)
                status_code = 400

        return _render_remessas(
            request,
            filtro=filtro,
            prefill_rows=prefill_rows,
            prefill_notice=prefill_notice,
            prefill_observacoes=prefill_observacoes,
            error_msg=error_msg,
            status_code=status_code,
        )

    @app.post("/remessas")
    async def remessas_create(request: Request) -> Response:
        inv, _, _ = _services()
        form = await request.form()
        codigo = str(form.get("codigo", "")).strip()
        enviada_em = str(form.get("enviada_em", "")).strip()
        observacoes = str(form.get("observacoes", "")).strip()
        prod_ids = form.getlist("produto_id")
        qtds = form.getlist("quantidade_enviada")
        cods_ml = form.getlist("codigo_ml")

        try:
            sent_dt = _parse_form_datetime(enviada_em, field_label="Data/hora do envio")
            itens: list[ShipmentItemInput] = []
            if len(prod_ids) != len(qtds) or len(qtds) != len(cods_ml):
                raise ValidationError("Confira os dados de cada peça da remessa.")
            for raw_pid, raw_qty, raw_ml in zip(prod_ids, qtds, cods_ml, strict=True):
                pid_str = str(raw_pid).strip()
                qty_str = str(raw_qty).strip()
                ml_str = str(raw_ml).strip()
                if not pid_str and not qty_str and not ml_str:
                    continue
                if not pid_str or not qty_str:
                    raise ValidationError("Informe tanto a peça quanto a quantidade em cada linha preenchida.")
                pid = _parse_positive_int(pid_str, field_label="Peça")
                qty = _parse_positive_int(qty_str, field_label="Quantidade enviada")
                if not ml_str:
                    ml_links = [
                        lnk.valor_identificador
                        for lnk in inv.list_external_links_for_product(pid)
                        if lnk.tipo_identificador == TipoIdentificadorExterno.CODIGO_ML
                        and lnk.confirmado and not lnk.fora_de_escopo
                    ]
                    if len(ml_links) == 1:
                        ml_str = ml_links[0]
                itens.append(
                    ShipmentItemInput(
                        produto_id=pid,
                        quantidade_enviada=qty,
                        codigo_ml=ml_str or None,
                    )
                )

            if not itens:
                raise ValidationError("Informe pelo menos uma peça para enviar ao Full.")

            summary = inv.create_shipment(
                codigo=codigo,
                itens=itens,
                enviada_em=sent_dt,
                observacoes=observacoes or None,
            )
            neg_warnings = [
                inv.get_product(it.produto_id).nome
                for it in itens
                if inv.get_stock_balance(it.produto_id).alerta_estoque_negativo
            ]
            warn = (
                f"Alerta: estoque disponível negativo após o envio em {', '.join(neg_warnings)}."
                if neg_warnings
                else None
            )
            return _redirect_with_msg(
                f"/remessas/{summary.id}",
                ok=f"Remessa {summary.codigo} registrada ({summary.total_enviada} peça(s) em trânsito).",
                warn=warn,
            )
        except (InventoryError, ValueError) as exc:
            return _render_remessas(request, error_msg=str(exc), status_code=400)

    def _render_remessa_detalhe(
        request: Request,
        remessa_id: int,
        *,
        sugerir_produto: int | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        try:
            detail = inv.get_shipment_detail(remessa_id)
        except InventoryError as exc:
            ctx = _base_ctx(request, inv, active_nav="remessas", page_title="Remessa não encontrada")
            ctx.update({"error_title": "Remessa não encontrada", "error_message": str(exc), "back_url": "/remessas"})
            return templates.TemplateResponse(request, "erro.html", ctx, status_code=404)

        ctx = _base_ctx(
            request,
            inv,
            active_nav="remessas",
            page_title=f"Remessa {detail['summary'].codigo}",
            error_msg=error_msg,
        )
        ctx.update({"detail": detail, "sugerir_produto": sugerir_produto})
        return templates.TemplateResponse(request, "remessa_detalhe.html", ctx, status_code=status_code)

    @app.get("/remessas/{remessa_id}", response_class=HTMLResponse)
    def remessa_detalhe_page(
        request: Request, remessa_id: int, sugerir_produto: int | None = None
    ) -> HTMLResponse:
        return _render_remessa_detalhe(request, remessa_id, sugerir_produto=sugerir_produto)

    @app.post("/remessas/{remessa_id}/recebimentos")
    def remessa_registrar_recebimento(
        request: Request,
        remessa_id: int,
        produto_id: str = Form(...),
        tipo: str = Form(...),
        quantidade: str = Form(...),
        recebido_em: str = Form(...),
        motivo: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça")
            qty = _parse_positive_int(quantidade, field_label="Quantidade")
            dt = _parse_form_datetime(recebido_em, field_label="Data/hora da confirmação")
            tipo_enum = TipoRecebimento(tipo)
            summary = inv.record_shipment_receipt(
                remessa_id=remessa_id,
                produto_id=pid,
                tipo=tipo_enum,
                quantidade=qty,
                recebido_em=dt,
                motivo=motivo or None,
            )
            return _redirect_with_msg(
                f"/remessas/{remessa_id}",
                ok=f"Movimentação registrada. Status da remessa {summary.codigo}: {summary.status.value}.",
            )
        except (InventoryError, ValueError) as exc:
            return _render_remessa_detalhe(request, remessa_id, error_msg=str(exc), status_code=400)

    @app.post("/remessas/{remessa_id}/estornar")
    def remessa_estornar(
        request: Request,
        remessa_id: int,
        motivo: str = Form(...),
        ocorrido_em: str = Form(...),
    ) -> Response:
        inv, _, _ = _services()
        try:
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora do estorno")
            inv.reverse_shipment(remessa_id=remessa_id, motivo=motivo, ocorrido_em=dt)
            return _redirect_with_msg(
                f"/remessas/{remessa_id}",
                ok="Remessa estornada e peças devolvidas ao físico em casa.",
            )
        except (InventoryError, ValueError) as exc:
            return _render_remessa_detalhe(request, remessa_id, error_msg=str(exc), status_code=400)

    # ------------------------------------------------------------------
    # Lançamentos (Compra, Retirada do Full, Devolução)
    # ------------------------------------------------------------------

    def _render_movimentacoes(
        request: Request,
        *,
        selected_produto_id: int | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request, inv, active_nav="movimentacoes", page_title="Lançamentos", error_msg=error_msg
        )
        ctx.update(
            {
                "products": inv.list_stock_units(include_inactive=False, include_kits=False),
                "eligible_returns": inv.list_eligible_return_items(),
                "recent_movements": inv.list_movements_enriched(limit=40),
                "selected_produto_id": selected_produto_id,
            }
        )
        return templates.TemplateResponse(request, "movimentacoes.html", ctx, status_code=status_code)

    @app.get("/movimentacoes", response_class=HTMLResponse)
    def movimentacoes_page(request: Request, produto_id: int | None = None) -> HTMLResponse:
        return _render_movimentacoes(request, selected_produto_id=produto_id)

    @app.post("/movimentacoes/compra")
    def movimentacoes_compra(
        request: Request,
        produto_id: str = Form(...),
        quantidade: str = Form(...),
        ocorrido_em: str = Form(...),
        motivo: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça")
            qty = _parse_positive_int(quantidade, field_label="Quantidade")
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora")
            inv.record_purchase(produto_id=pid, quantidade=qty, ocorrido_em=dt, motivo=motivo or None)
            return _redirect_with_msg("/movimentacoes", ok=f"Entrada de compra (+{qty}) registrada.")
        except (InventoryError, ValueError) as exc:
            return _render_movimentacoes(request, error_msg=str(exc), status_code=400)

    @app.post("/movimentacoes/retirada-full")
    def movimentacoes_retirada_full(
        request: Request,
        produto_id: str = Form(...),
        quantidade: str = Form(...),
        avariada: str = Form("false"),
        ocorrido_em: str = Form(...),
        motivo: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça")
            qty = _parse_positive_int(quantidade, field_label="Quantidade")
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora")
            is_damaged = avariada.lower() == "true"
            inv.record_full_withdrawal(
                produto_id=pid,
                quantidade=qty,
                ocorrido_em=dt,
                avariada=is_damaged,
                motivo=motivo or None,
            )
            cond = "avariada" if is_damaged else "vendável"
            return _redirect_with_msg("/movimentacoes", ok=f"Retirada do Full (+{qty}, {cond}) registrada.")
        except (InventoryError, ValueError) as exc:
            return _render_movimentacoes(request, error_msg=str(exc), status_code=400)

    @app.post("/movimentacoes/devolucao")
    def movimentacoes_devolucao(
        request: Request,
        chave_item_externa: str = Form(...),
        tipo_retorno: str = Form(...),
        ocorrido_em: str = Form(...),
        motivo: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora")
            ret_enum = TipoRetorno(tipo_retorno)
            inv.confirm_return(
                chave_item_externa=chave_item_externa.strip(),
                tipo_retorno=ret_enum,
                ocorrido_em=dt,
                motivo=motivo or None,
            )
            label = "vendável" if ret_enum == TipoRetorno.VENDA_OK else "avariada"
            return _redirect_with_msg("/movimentacoes", ok=f"Devolução física ({label}) confirmada.")
        except (InventoryError, ValueError) as exc:
            return _render_movimentacoes(request, error_msg=str(exc), status_code=400)

    # ------------------------------------------------------------------
    # Conferir Estoque (Contagem Física & Abertura)
    # ------------------------------------------------------------------

    def _render_contagem(
        request: Request,
        *,
        selected_produto_id: int | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
        opening_draft: dict[str, Any] | None = None,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request, inv, active_nav="contagem", page_title="Conferir Estoque", error_msg=error_msg
        )
        entries = inv.list_stock_overview(include_inactive=True, include_count_state=True)
        stock_items: list[dict[str, Any]] = []
        inactive_items: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            entry["request_id"] = secrets.randbits(62) + 1
            entry["sort_index"] = idx
            if entry["product"].ativo:
                stock_items.append(entry)
            else:
                inactive_items.append(entry)
        ctx.update({
            "stock_items": stock_items,
            "inactive_items": inactive_items,
            "facets": extract_stock_facets(stock_items),
            "matrix": build_color_size_matrix(stock_items),
            "selected_produto_id": selected_produto_id,
            "opening_draft": opening_draft or {},
            "pending_group_suggestions": _pending_group_suggestions(inv),
        })
        return templates.TemplateResponse(request, "contagem.html", ctx, status_code=status_code)

    @app.get("/contagem", response_class=HTMLResponse)
    def contagem_page(request: Request, produto_id: int | None = None) -> HTMLResponse:
        return _render_contagem(request, selected_produto_id=produto_id)

    @app.post("/contagem/linha/{produto_id}")
    def contagem_linha(
        produto_id: int, quantidade: str = Form(...),
        version: str = Form(...), request_id: str = Form(...),
    ) -> JSONResponse:
        inv, _, _ = _services()
        try:
            count = _parse_non_negative_int(quantidade, field_label="Quantidade")
            revision = _parse_non_negative_int(version, field_label="Versão")
            token = _parse_positive_int(request_id, field_label="Envio")
            if count > 2_147_483_647 or token > 2**63 - 1:
                raise ValidationError("Valor fora do intervalo permitido.")
            state, conflict = inv.save_count_row(
                produto_id=produto_id, quantidade=count, version=revision, request_id=token,
            )
        except (InventoryError, ValueError) as exc:
            return JSONResponse({"message": str(exc)}, status_code=400)
        return JSONResponse(
            {**state, "request_id": str(secrets.randbits(62) + 1)},
            status_code=409 if conflict else 200,
        )

    @app.post("/contagem/linha/{produto_id}/status")
    def contagem_linha_status(
        request: Request,
        produto_id: int,
        ativo: str = Form(...),
    ) -> Response:
        inv, _, _ = _services()
        wants_json = "application/json" in request.headers.get("accept", "").lower()
        try:
            raw_ativo = ativo.strip()
            if raw_ativo not in {"0", "1"}:
                raise ValidationError("Status inválido para a peça.")
            product = inv.set_product_active(produto_id=produto_id, ativo=(raw_ativo == "1"))
            state = inv.get_count_row_state(produto_id)
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            if wants_json:
                return JSONResponse({"message": str(exc)}, status_code=status_code)
            return _render_contagem(request, error_msg=str(exc), status_code=status_code)
        message = (
            "Peça reativada na contagem."
            if product.ativo
            else "Peça retirada da contagem."
        )
        if wants_json:
            return JSONResponse(
                {
                    "produto_id": product.id,
                    "ativo": bool(product.ativo),
                    "version": state["version"],
                    "quantity": state["quantity"],
                    "request_id": str(secrets.randbits(62) + 1),
                    "message": message,
                }
            )
        return _redirect_with_msg("/contagem", ok=message)

    @app.post("/contagem/linhas/salvar-todas")
    async def contagem_linhas_salvar_todas(request: Request) -> JSONResponse:
        inv, _, _ = _services()
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"message": "Nenhuma alteração válida enviada."}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"message": "Nenhuma alteração válida enviada."}, status_code=400)
        raw_items = payload.get("itens")
        if not isinstance(raw_items, list) or not raw_items:
            return JSONResponse({"message": "Nenhuma alteração válida enviada."}, status_code=400)
        if len(raw_items) > 5000:
            return JSONResponse({"message": "Limite máximo de alterações por envio excedido."}, status_code=400)

        try:
            if not inv.get_config().get("abertura_em"):
                raise ValidationError("Salve a abertura antes de editar a contagem.")
            seen_pids: set[int] = set()
            valid_items: list[dict[str, int]] = []
            inline_errors: dict[int, dict[str, Any]] = {}
            ordered_pids: list[int] = []

            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    raise ValidationError("Formato inválido na lista de alterações.")
                raw_pid = raw_item.get("produto_id")
                if isinstance(raw_pid, bool) or not isinstance(raw_pid, (int, str)):
                    raise ValidationError("Identificador de peça inválido.")
                pid = _parse_positive_int(str(raw_pid), field_label="Peça")
                if pid in seen_pids:
                    raise ValidationError("Uma peça foi informada mais de uma vez.")
                seen_pids.add(pid)
                ordered_pids.append(pid)

                try:
                    raw_qty = raw_item.get("quantidade")
                    raw_ver = raw_item.get("version")
                    raw_req = raw_item.get("request_id")
                    for val, label in ((raw_qty, "Quantidade"), (raw_ver, "Versão"), (raw_req, "Envio")):
                        if isinstance(val, bool) or not isinstance(val, (int, str)):
                            raise ValidationError(f"{label} inválido.")
                    count = _parse_non_negative_int(str(raw_qty), field_label="Quantidade")
                    revision = _parse_non_negative_int(str(raw_ver), field_label="Versão")
                    token = _parse_positive_int(str(raw_req), field_label="Envio")
                    if count > 2_147_483_647 or token > 2**63 - 1:
                        raise ValidationError("Valor fora do intervalo permitido.")
                    valid_items.append(
                        {
                            "produto_id": pid,
                            "quantidade": count,
                            "version": revision,
                            "request_id": token,
                        }
                    )
                except (InventoryError, ValueError) as exc:
                    inline_errors[pid] = {
                        "produto_id": pid,
                        "status": "error",
                        "message": str(exc),
                    }

            service_by_pid: dict[int, dict[str, Any]] = {}
            if valid_items:
                for res in inv.save_count_rows(valid_items):
                    if res["status"] in {"ok", "conflict"}:
                        res["request_id"] = str(secrets.randbits(62) + 1)
                    service_by_pid[int(res["produto_id"])] = res

            ordered_results = [
                inline_errors[pid] if pid in inline_errors else service_by_pid[pid]
                for pid in ordered_pids
            ]
        except (InventoryError, ValueError) as exc:
            return JSONResponse({"message": str(exc)}, status_code=400)

        saved_count = sum(1 for item in ordered_results if item["status"] == "ok")
        conflict_count = sum(1 for item in ordered_results if item["status"] == "conflict")
        error_count = sum(1 for item in ordered_results if item["status"] == "error")
        return JSONResponse(
            {
                "saved_count": saved_count,
                "conflict_count": conflict_count,
                "error_count": error_count,
                "results": ordered_results,
            }
        )

    @app.post("/contagem")
    def contagem_submit(
        request: Request,
        produto_id: str = Form(...),
        quantidade_contada: str = Form(...),
        motivo: str = Form(...),
        ocorrido_em: str = Form(...),
    ) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça")
            counted = _parse_non_negative_int(quantidade_contada, field_label="Quantidade contada")
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora da contagem")
            mov = inv.record_physical_count(
                produto_id=pid,
                quantidade_contada=counted,
                motivo=motivo,
                ocorrido_em=dt,
            )
            delta_str = f"{mov.delta_fisico:+d}"
            return _redirect_with_msg(
                f"/produtos/{pid}",
                ok=f"Contagem salva ({counted} na prateleira; diferença {delta_str}).",
            )
        except (InventoryError, ValueError) as exc:
            return _render_contagem(request, error_msg=str(exc), status_code=400)

    @app.post("/contagem/lote")
    async def contagem_lote_submit(request: Request) -> Response:
        inv, _, _ = _services()
        form = await request.form()
        raw_dt = str(form.get("ocorrido_em", "")).strip()
        motivo = str(form.get("motivo", "")).strip() or "Conferência da manhã"
        raw_pids = form.getlist("lote_produto_id")

        try:
            dt = (
                _parse_form_datetime(raw_dt, field_label="Data/hora da conferência")
                if raw_dt
                else datetime.now(SAO_PAULO_TZ)
            )
            current_balances = {
                entry["product"].id: entry["balance"].fisico
                for entry in inv.list_stock_overview()
            }
            parsed_updates: list[tuple[int, int]] = []
            unchanged = 0
            for raw_pid in raw_pids:
                pid = _parse_positive_int(str(raw_pid), field_label="Peça")
                if pid not in current_balances:
                    continue
                raw_qty = str(form.get(f"lote_qtd_{pid}", "")).strip()
                if not raw_qty:
                    unchanged += 1
                    continue
                counted = _parse_non_negative_int(raw_qty, field_label="Contado hoje em casa")
                if counted == current_balances[pid]:
                    unchanged += 1
                    continue
                parsed_updates.append((pid, counted))

            for pid, counted in parsed_updates:
                inv.record_physical_count(
                    produto_id=pid,
                    quantidade_contada=counted,
                    motivo=motivo,
                    ocorrido_em=dt,
                )

            if not parsed_updates:
                return _redirect_with_msg(
                    "/estoque",
                    ok="Conferência da manhã salva: nenhuma alteração no estoque de casa.",
                )
            return _redirect_with_msg(
                "/estoque",
                ok=(
                    f"Conferência da manhã salva: {len(parsed_updates)} peça(s) atualizada(s), "
                    f"{unchanged} sem alteração."
                ),
            )
        except (InventoryError, ValueError) as exc:
            return _render_contagem(request, error_msg=str(exc), status_code=400)

    @app.post("/configuracoes/abertura")
    async def configuracoes_abertura(request: Request) -> Response:
        inv, _, _ = _services()
        form = await request.form()
        abertura_em = str(form.get("abertura_em", "")).strip()
        motivo = str(form.get("motivo", "")).strip() or "Contagem física inicial de abertura"
        pids = form.getlist("abertura_produto_id")
        fisicos = form.getlist("abertura_fisico")
        indisps = form.getlist("abertura_indisponivel")

        opening_draft = {
            "date": abertura_em,
            "reason": motivo,
            "rows": {
                str(pid): (str(physical), str(damaged))
                for pid, physical, damaged in zip(pids, fisicos, indisps)
            },
        }
        try:
            dt = _parse_form_datetime(abertura_em, field_label="Data/hora de abertura")
            if not pids or len(pids) != len(fisicos) or len(pids) != len(indisps):
                raise ValidationError("Cadastre as peças e informe todas as quantidades da primeira contagem.")
            counts: list[tuple[int, int, int]] = []
            submitted_ids: set[int] = set()
            for raw_p, raw_f, raw_i in zip(pids, fisicos, indisps, strict=True):
                pid = _parse_positive_int(str(raw_p), field_label="Peça")
                if pid in submitted_ids:
                    raise ValidationError("Uma peça foi informada mais de uma vez.")
                submitted_ids.add(pid)
                i_val = _parse_non_negative_int(str(raw_i), field_label="Avariadas")
                if str(raw_f).strip().upper() in ("", "N/A"):
                    if i_val:
                        raise ValidationError("Informe o total contado para registrar peças avariadas.")
                    continue
                f_val = _parse_non_negative_int(str(raw_f), field_label="Físico contado")
                if f_val > 2_147_483_647:
                    raise ValidationError("Quantidade fora do intervalo permitido.")
                counts.append((pid, f_val, i_val))
            if not counts:
                raise ValidationError("Informe pelo menos uma quantidade para salvar a abertura.")
            inv.record_opening(
                abertura_em=dt, physical_counts=counts, motivo=motivo,
                expected_product_ids=submitted_ids,
            )
            return _redirect_with_msg("/estoque", ok="Contagem inicial de abertura registrada com sucesso.")
        except (InventoryError, ValueError) as exc:
            return _render_contagem(
                request, error_msg=str(exc), status_code=400, opening_draft=opening_draft,
            )

    # ------------------------------------------------------------------
    # Estorno Guiado
    # ------------------------------------------------------------------

    def _render_estorno(
        request: Request,
        *,
        selected_mov_id: int | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request, inv, active_nav="estorno", page_title="Estorno Guiado", error_msg=error_msg
        )
        ctx.update(
            {
                "movements": inv.list_movements_enriched(limit=120),
                "selected_mov_id": selected_mov_id,
            }
        )
        return templates.TemplateResponse(request, "estorno.html", ctx, status_code=status_code)

    @app.get("/estorno", response_class=HTMLResponse)
    def estorno_page(request: Request, movimentacao_id: int | None = None) -> HTMLResponse:
        return _render_estorno(request, selected_mov_id=movimentacao_id)

    @app.post("/estorno/{movimentacao_id}")
    def estorno_submit(
        request: Request,
        movimentacao_id: int,
        motivo: str = Form(...),
        ocorrido_em: str = Form(...),
    ) -> Response:
        inv, _, _ = _services()
        try:
            dt = _parse_form_datetime(ocorrido_em, field_label="Data/hora do estorno")
            rev = inv.reverse_movement(
                movimentacao_id=movimentacao_id,
                motivo=motivo,
                ocorrido_em=dt,
            )
            return _redirect_with_msg(
                "/estorno",
                ok=f"Movimentação #{movimentacao_id} estornada pelo lançamento #{rev.id}.",
            )
        except (InventoryError, ValueError) as exc:
            return _render_estorno(
                request,
                selected_mov_id=movimentacao_id,
                error_msg=str(exc),
                status_code=400,
            )

    # ------------------------------------------------------------------
    # Cadastros (Produtos, Kits e Vínculos)
    # ------------------------------------------------------------------

    def _render_cadastros(
        request: Request,
        *,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        all_items = inv.list_products(include_inactive=True, include_kits=True, include_oos=True)
        physical = inv.list_products(include_inactive=False, include_kits=False, include_oos=False)
        ctx = _base_ctx(
            request, inv, active_nav="cadastros", page_title="Cadastros", error_msg=error_msg
        )
        ctx.update({"all_items": all_items, "physical_products": physical})
        return templates.TemplateResponse(request, "cadastros.html", ctx, status_code=status_code)

    @app.get("/cadastros", response_class=HTMLResponse)
    def cadastros_page(request: Request) -> HTMLResponse:
        return _render_cadastros(request)

    # ------------------------------------------------------------------
    # Grupos de Produtos (Agrupamento de Estoque & Renomeação)
    # ------------------------------------------------------------------

    def _render_grupos(
        request: Request,
        *,
        error_msg: str | None = None,
        status_code: int = 200,
        draft_name: str = "",
        draft_selected_ids: set[int] | None = None,
        draft_stock: str = "",
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request, inv, active_nav="grupos", page_title="Grupos de produtos", error_msg=error_msg
        )
        groups = inv.list_product_groups()
        ungrouped = inv.list_ungrouped_products(include_inactive=True)
        overview_by_pid = {
            entry["product"].id: entry
            for entry in inv.list_stock_overview(include_inactive=True, include_count_state=True)
        }
        group_cards = []
        for g in groups:
            ov = overview_by_pid.get(g.produto_principal_id)
            group_cards.append(
                {
                    "group": g,
                    "overview": ov,
                    "links_count": len(ov["links"]) if ov else 0,
                }
            )
        ungrouped_rows = []
        for p in ungrouped:
            ov = overview_by_pid.get(p.id)
            count_qty = ov["count_state"]["quantity"] if ov and "count_state" in ov else None
            ungrouped_rows.append(
                {
                    "product": p,
                    "count_qty": count_qty,
                    "links": ov["links"] if ov else inv.list_external_links_for_product(p.id),
                }
            )
        ctx.update(
            {
                "groups": group_cards,
                "ungrouped_products": ungrouped_rows,
                "suggested_groups": inv.suggest_product_groups(),
                "draft_name": draft_name,
                "draft_selected_ids": draft_selected_ids or set(),
                "draft_stock": draft_stock,
            }
        )
        return templates.TemplateResponse(request, "grupos.html", ctx, status_code=status_code)

    @app.get("/grupos", response_class=HTMLResponse)
    def grupos_page(request: Request) -> HTMLResponse:
        return _render_grupos(request)

    @app.post("/grupos/sugestoes/aplicar")
    async def grupos_sugestoes_aplicar(request: Request) -> Response:
        inv, _, _ = _services()
        form = await request.form()
        mode = str(form.get("mode", "all")).strip()
        keys = [str(k) for k in form.getlist("suggestion_key") if str(k).strip()]
        raw_redirect = str(form.get("redirect_to", "/grupos")).strip()
        target_path = raw_redirect if raw_redirect in {"/grupos", "/contagem", "/estoque"} else "/grupos"
        try:
            if mode == "pending":
                res = inv.apply_suggested_product_groups(keys=None, exclude_manual_optout=True)
            elif mode == "all":
                res = inv.apply_suggested_product_groups(keys=None, exclude_manual_optout=False)
            else:
                res = inv.apply_suggested_product_groups(keys=keys)
            ok_msg = (
                f"Agrupamento aplicado: {res['grupos_criados']} grupo(s) criado(s), "
                f"{res['pecas_adicionadas']} peça(s) adicionada(s), "
                f"{res['pecas_unificadas']} peça(s) unificada(s)."
            )
            warn_msg = (
                "Alguns grupos unificaram peças que já tinham contagens antigas. Confira os saldos em Conferir estoque."
                if res["avisos_multiplas_contagens"] > 0
                else None
            )
            return _redirect_with_msg(target_path, ok=ok_msg, warn=warn_msg)
        except (InventoryError, ValueError) as exc:
            if target_path != "/grupos":
                return _redirect_with_msg(target_path, err=str(exc))
            return _render_grupos(request, error_msg=str(exc), status_code=400)

    @app.post("/grupos/criar")
    async def grupos_criar(request: Request) -> Response:
        inv, _, _ = _services()
        form = await request.form()
        nome = str(form.get("nome", ""))
        raw_ids = form.getlist("produto_ids")
        raw_stock = str(form.get("estoque_inicial", "")).strip()
        draft_ids: set[int] = set()
        for raw_pid in raw_ids:
            token = str(raw_pid).strip()
            if token.isdigit():
                draft_ids.add(int(token))
        try:
            selected_ids = [
                _parse_positive_int(str(x), field_label="Produto")
                for x in raw_ids
                if str(x).strip()
            ]
            estoque_inicial = (
                _parse_non_negative_int(raw_stock, field_label="Estoque atual em casa")
                if raw_stock
                else None
            )
            if estoque_inicial is not None and estoque_inicial > 2_147_483_647:
                raise ValidationError("Quantidade fora do intervalo permitido.")
            group, had_multiple_counts = inv.create_product_group(
                nome=nome,
                produto_ids=selected_ids,
                estoque_inicial=estoque_inicial,
            )
            ok_msg = f"Grupo “{group.nome}” criado com {len(group.members)} peça(s)."
            warn_msg = (
                "Mais de um produto já tinha contagem registrada. Confira ou ajuste o saldo de casa em Conferir estoque."
                if had_multiple_counts
                else None
            )
            return _redirect_with_msg("/grupos", ok=ok_msg, warn=warn_msg)
        except (InventoryError, ValueError) as exc:
            return _render_grupos(
                request,
                error_msg=str(exc),
                status_code=400,
                draft_name=nome,
                draft_selected_ids=draft_ids,
                draft_stock=raw_stock,
            )

    @app.post("/grupos/{grupo_id}/renomear")
    def grupos_renomear(request: Request, grupo_id: int, nome: str = Form(...)) -> Response:
        inv, _, _ = _services()
        try:
            group = inv.rename_product_group(grupo_id=grupo_id, nome=nome)
            return _redirect_with_msg("/grupos", ok=f"Grupo renomeado para “{group.nome}”.")
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            return _render_grupos(request, error_msg=str(exc), status_code=status_code)

    @app.post("/grupos/{grupo_id}/adicionar")
    def grupos_adicionar(request: Request, grupo_id: int, produto_id: str = Form(...)) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça")
            group, had_multiple = inv.add_product_to_group(grupo_id=grupo_id, produto_id=pid)
            warn_msg = (
                "O grupo e a peça adicionada já tinham contagens salvas. Confira o saldo em Conferir estoque."
                if had_multiple
                else None
            )
            return _redirect_with_msg(
                "/grupos", ok=f"Peça adicionada ao grupo “{group.nome}”.", warn=warn_msg
            )
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            return _render_grupos(request, error_msg=str(exc), status_code=status_code)

    @app.post("/grupos/{grupo_id}/remover/{produto_id}")
    def grupos_remover(request: Request, grupo_id: int, produto_id: int) -> Response:
        inv, _, _ = _services()
        try:
            group, had_movements = inv.remove_product_from_group(
                grupo_id=grupo_id, produto_id=produto_id
            )
            ok_msg = (
                "Peça removida. Como era a última, o grupo foi desfeito."
                if group is None
                else f"Peça removida do grupo “{group.nome}”."
            )
            warn_msg = (
                "Confira as contagens físicas em casa do grupo e da peça separada, se necessário."
                if had_movements
                else None
            )
            return _redirect_with_msg("/grupos", ok=ok_msg, warn=warn_msg)
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            return _render_grupos(request, error_msg=str(exc), status_code=status_code)

    @app.post("/grupos/{grupo_id}/excluir")
    def grupos_excluir(request: Request, grupo_id: int) -> Response:
        inv, _, _ = _services()
        try:
            old_name = inv.delete_product_group(grupo_id=grupo_id)
            return _redirect_with_msg(
                "/grupos",
                ok=f"Grupo “{old_name}” desfeito. As peças continuam cadastradas individualmente.",
            )
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            return _render_grupos(request, error_msg=str(exc), status_code=status_code)

    @app.post("/grupos/produtos/{produto_id}/renomear")
    def grupos_renomear_produto(
        request: Request, produto_id: int, nome: str = Form(...)
    ) -> Response:
        inv, _, _ = _services()
        try:
            product = inv.rename_product(produto_id=produto_id, nome=nome)
            return _redirect_with_msg("/grupos", ok=f"Peça renomeada para “{product.nome}”.")
        except (InventoryError, ValueError) as exc:
            status_code = 404 if isinstance(exc, NotFoundError) else 400
            return _render_grupos(request, error_msg=str(exc), status_code=status_code)

    def _render_catalogo_api(
        request: Request,
        *,
        catalog: CatalogResult | None = None,
        token: str | None = None,
        submitted: _CatalogForm | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request, inv, active_nav="cadastros_api", page_title="Cadastros API", error_msg=error_msg,
        )
        registered = [product for product in inv.list_products(include_kits=True) if product.controla_estoque]
        ctx.update({
            "catalog": catalog,
            "catalog_token": token,
            "submitted": submitted.model_dump(mode="json") if submitted else None,
            "known": CatalogSetupService(inv).existing_assignments(catalog) if catalog else {},
            "registered": registered,
            "registered_by_id": {product.id: product for product in registered},
        })
        return templates.TemplateResponse(request, "cadastros_api.html", ctx, status_code=status_code)

    @app.get("/cadastros/api", response_class=HTMLResponse)
    def catalogo_api_page(request: Request) -> HTMLResponse:
        return _render_catalogo_api(request)

    @app.post("/cadastros/api/buscar", response_class=HTMLResponse)
    def catalogo_api_buscar(request: Request) -> HTMLResponse:
        store, client, _ = _ml_services()
        try:
            state = store.load()
        except OSError:
            return _render_catalogo_api(request, error_msg=_ml_credentials_unavailable_msg, status_code=400)
        if not state.connected:
            return _render_catalogo_api(request, error_msg="Conecte sua conta do Mercado Livre.", status_code=400)
        try:
            catalog = fetch_catalog(client)
            if catalog.seller_id != state.seller_id:
                raise ValidationError("A conta do catálogo é diferente da conta conectada. Reconecte o Mercado Livre.")
        except OSError:
            return _render_catalogo_api(request, error_msg=_ml_credentials_unavailable_msg, status_code=400)
        except (InventoryError, ValueError) as exc:
            return _render_catalogo_api(request, error_msg=str(exc), status_code=400)
        return _render_catalogo_api(request, catalog=catalog, token=catalog_previews.put(catalog))

    @app.post("/cadastros/api/salvar")
    def catalogo_api_salvar(
        request: Request, token: str = Form(...), selecao: str = Form(...),
    ) -> Response:
        store, _, _ = _ml_services()
        try:
            state = store.load()
        except OSError:
            return _render_catalogo_api(request, error_msg=_ml_credentials_unavailable_msg, status_code=400)
        catalog = catalog_previews.get(token)
        if not state.connected or catalog is None or catalog.seller_id != state.seller_id:
            return _render_catalogo_api(
                request, error_msg="A prévia expirou ou a conta mudou. Busque o catálogo novamente.", status_code=400,
            )
        submitted = None
        try:
            submitted = _CatalogForm.model_validate_json(selecao)
            opening_at = (
                _parse_form_datetime(submitted.opening_at, field_label="Data/hora de abertura")
                if submitted.opening_at else None
            )
            inv, _, _ = _services()
            result = CatalogSetupService(inv).save(
                catalog,
                groups=[CatalogGroup(**group.model_dump()) for group in submitted.groups],
                assignments=submitted.assignments,
                opening_at=opening_at,
                refresh_aliases=submitted.refresh_aliases,
            )
        except PayloadError:
            return _render_catalogo_api(
                request, catalog=catalog, token=token,
                error_msg="Confira os códigos, nomes, quantidades e grupos da seleção.", status_code=400,
            )
        except (InventoryError, ValueError) as exc:
            return _render_catalogo_api(
                request, catalog=catalog, token=token, submitted=submitted,
                error_msg=str(exc), status_code=400,
            )
        message = f"{result.linked} anúncio(s) ou variação(ões) vinculados e {result.excluded} fora de escopo."
        if submitted.refresh_aliases:
            message = "Identificadores dos vínculos existentes conferidos."
        if result.opening_counts:
            message += f" Abertura registrada para {result.opening_counts} peça(s)."
        return _redirect_with_msg(
            "/cadastros/api", ok=message,
            warn=(
                f"{result.aliases_in_review} identificador(es) auxiliares ficaram sem novo vínculo. "
                "Confira SKUs, códigos Full e variações com conflito ou dados incompletos."
                if result.aliases_in_review else None
            ),
        )

    @app.post("/cadastros/automatico")
    def cadastros_automatico(request: Request, arquivo: UploadFile = File(...)) -> Response:
        from tempfile import TemporaryDirectory
        from ml_inventory.application.automatic_catalog import create_catalog

        try:
            if not (arquivo.filename or "").lower().endswith(".ods"):
                raise ValidationError("Selecione a planilha de estoque .ods.")
            content = arquivo.file.read(20 * 1024 * 1024 + 1)
            if not content or len(content) > 20 * 1024 * 1024:
                raise ValidationError("Envie uma planilha de até 20 MB.")
            with TemporaryDirectory() as directory:
                path = Path(directory) / "estoque.ods"
                path.write_bytes(content)
                result = create_catalog(db_path_obj, path)
            message = (
                f"{result['created']} calças cadastradas; {result['existing']} já existentes. "
                f"{len(result['review'])} linhas de outros produtos ou rótulos ambíguos ficaram fora do cadastro automático."
            )
            return _redirect_with_msg("/cadastros", ok=message)
        except (InventoryError, ValueError, OSError) as exc:
            return _render_cadastros(request, error_msg=str(exc), status_code=400)

    @app.post("/cadastros/produtos")
    def cadastros_produto_create(
        request: Request,
        codigo_interno: str = Form(...),
        nome: str = Form(...),
        modelo: str = Form(""),
        cor: str = Form(""),
        tamanho: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            prod = inv.register_product(
                codigo_interno=codigo_interno,
                nome=nome,
                modelo=modelo or None,
                cor=cor or None,
                tamanho=tamanho or None,
            )
            return _redirect_with_msg("/cadastros", ok=f"Peça {prod.nome} ({prod.codigo_interno}) cadastrada.")
        except (InventoryError, ValueError) as exc:
            return _render_cadastros(request, error_msg=str(exc), status_code=400)

    @app.post("/cadastros/kits")
    def cadastros_kit_create(
        request: Request,
        codigo_interno: str = Form(...),
        nome: str = Form(...),
        componente_produto_id: str = Form(...),
        quantidade: str = Form(...),
        nome_acessorio: str = Form(""),
    ) -> Response:
        inv, _, _ = _services()
        try:
            comp_pid = _parse_positive_int(componente_produto_id, field_label="Peça do kit")
            qty = _parse_positive_int(quantidade, field_label="Quantidade de peças")
            specs = [
                KitComponentSpec(
                    componente_produto_id=comp_pid,
                    quantidade=qty,
                    controla_estoque=True,
                )
            ]
            if nome_acessorio.strip():
                specs.append(
                    KitComponentSpec(
                        componente_produto_id=None,
                        nome_acessorio=nome_acessorio.strip(),
                        quantidade=1,
                        controla_estoque=False,
                    )
                )
            kit = inv.register_kit(
                codigo_interno=codigo_interno,
                nome=nome,
                components=specs,
            )
            return _redirect_with_msg("/cadastros", ok=f"Kit {kit.nome} ({kit.codigo_interno}) criado.")
        except (InventoryError, ValueError) as exc:
            return _render_cadastros(request, error_msg=str(exc), status_code=400)

    @app.post("/cadastros/vinculos")
    def cadastros_vinculo_create(
        request: Request,
        produto_id: str = Form(...),
        tipo_identificador: str = Form(...),
        valor: str = Form(...),
        variacao: str = Form(""),
        fator_quantidade: str = Form("1"),
    ) -> Response:
        inv, _, _ = _services()
        try:
            pid = _parse_positive_int(produto_id, field_label="Peça ou kit")
            fator = _parse_positive_int(fator_quantidade, field_label="Fator de quantidade")
            tipo = TipoIdentificadorExterno(tipo_identificador)
            if tipo == TipoIdentificadorExterno.ANUNCIO_VARIACAO:
                inv.add_external_link(
                    tipo_identificador=tipo,
                    produto_id=pid,
                    anuncio_id=valor,
                    variacao=variacao,
                    fator_quantidade=fator,
                )
            else:
                inv.add_external_link(
                    tipo_identificador=tipo,
                    produto_id=pid,
                    valor=valor,
                    fator_quantidade=fator,
                )
            return _redirect_with_msg("/cadastros", ok="Vínculo externo adicionado com sucesso.")
        except (InventoryError, ValueError) as exc:
            return _render_cadastros(request, error_msg=str(exc), status_code=400)

    # ------------------------------------------------------------------
    # Backup & Restauração
    # ------------------------------------------------------------------

    def _render_backup(
        request: Request,
        *,
        ok_msg: str | None = None,
        warn_msg: str | None = None,
        error_msg: str | None = None,
        restore_validation: object | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, bak = _services()
        sec_dir = bak.get_secondary_backup_dir()
        ctx = _base_ctx(
            request,
            inv,
            active_nav="backup",
            page_title="Backup e Restauração",
            ok_msg=ok_msg,
            warn_msg=warn_msg,
            error_msg=error_msg,
        )
        ctx.update(
            {
                "primary_dir": str(bak.primary_backup_dir),
                "secondary_dir": str(sec_dir) if sec_dir else None,
                "secondary_health": bak.check_secondary_folder_health(),
                "cloud_suggestions": bak.detect_cloud_backup_suggestions(),
                "backups": bak.list_backups(),
                "restore_validation": restore_validation,
            }
        )
        return templates.TemplateResponse(request, "backup.html", ctx, status_code=status_code)

    @app.get("/backup", response_class=HTMLResponse)
    def backup_page(request: Request) -> HTMLResponse:
        return _render_backup(request)

    @app.post("/backup/configurar-secundaria")
    def backup_configurar_secundaria(
        request: Request,
        pasta_backup: str = Form(""),
        limpar: str = Form(""),
    ) -> Response:
        inv, _, bak = _services()
        try:
            if limpar == "1":
                inv.clear_backup_folder()
                return _redirect_with_msg("/backup", ok="Cópia secundária desativada.")
            cleaned = pasta_backup.strip()
            if not cleaned:
                raise ValidationError("Informe o caminho da pasta secundária ou clique em desativar.")
            resolved_target = Path(cleaned).expanduser().resolve()
            if resolved_target in {
                bak.primary_backup_dir.resolve(),
                db_path_obj.parent.resolve(),
            }:
                raise ValidationError(
                    "Escolha uma pasta externa de nuvem (OneDrive/Google Drive) diferente da pasta local do banco."
                )
            cfg = inv.configure_backup_folder(cleaned)
            return _redirect_with_msg("/backup", ok=f"Pasta secundária configurada e verificada: {cfg['pasta_backup']}")
        except (InventoryError, OSError, ValueError) as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    @app.post("/backup/executar")
    def backup_executar(request: Request) -> Response:
        _, _, bak = _services()
        try:
            res = bak.run_backup(kind="manual", rotate=True, verify_restore=True)
            msg = f"Backup criado e verificado: {res.primary_path.name}."
            if res.restore_validation and res.restore_validation.matches_active_db:
                msg += (
                    f" Restauração isolada validada ({res.restore_validation.skus_checked} SKU(s) "
                    "e posições Full idênticos)."
                )
            if res.secondary_path:
                msg += f" Cópia secundária salva em {res.secondary_path.parent}."
            warnings = [res.secondary_error] if res.secondary_error else []
            if res.restore_validation and not res.restore_validation.matches_active_db:
                warnings.append("O teste de restauração encontrou diferenças em relação à base atual.")
            return _redirect_with_msg("/backup", ok=msg, warn=" ".join(warnings))
        except (InventoryError, OSError) as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    @app.post("/backup/validar-restauracao")
    def backup_validar_restauracao(request: Request, caminho: str = Form(...)) -> Response:
        _, _, bak = _services()
        try:
            resolved = bak.resolve_allowed_backup_path(caminho)
            validation = bak.verify_backup_restore_isolated(resolved)
            if validation.matches_active_db:
                ok_msg = (
                    f"Teste de restauração isolada concluído para {resolved.name}: "
                    f"todos os {validation.skus_checked} SKU(s) e posições Full coincidem com a base ativa "
                    "(base ativa não foi alterada)."
                )
                warn_msg = None
            else:
                ok_msg = None
                warn_msg = (
                    f"Backup {resolved.name} é íntegro (FKs ok), porém diverge do estado atual em "
                    f"{len(validation.divergences)} ponto(s) (normal se houve movimentações após o backup)."
                )
            return _render_backup(
                request,
                ok_msg=ok_msg,
                warn_msg=warn_msg,
                restore_validation=validation,
            )
        except InventoryError as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    @app.get("/backup/baixar")
    def backup_baixar(request: Request, caminho: str) -> Response:
        _, _, bak = _services()
        try:
            resolved = bak.resolve_allowed_backup_path(caminho)
            return FileResponse(
                path=str(resolved),
                filename=resolved.name,
                media_type="application/octet-stream",
            )
        except InventoryError as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    @app.post("/backup/restaurar")
    def backup_restaurar(request: Request, caminho: str = Form(...)) -> Response:
        _, _, bak = _services()
        try:
            resolved = bak.resolve_allowed_backup_path(caminho)
            res = bak.restore_from_backup(resolved)
            safety_note = (
                f" Backup de segurança salvo em {res.pre_restore_backup.name}."
                if res.pre_restore_backup
                else ""
            )
            return _redirect_with_msg(
                "/backup",
                ok=f"Banco restaurado com sucesso a partir de {res.restored_from.name}.{safety_note}",
            )
        except InventoryError as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    @app.post("/backup/restaurar-arquivo")
    def backup_restaurar_arquivo(
        request: Request, arquivo: UploadFile = File(...)
    ) -> Response:
        _, _, bak = _services()
        try:
            content = arquivo.file.read(MAX_BACKUP_UPLOAD_BYTES + 1)
            if not content:
                raise ValidationError("Arquivo de backup enviado está vazio.")
            if len(content) > MAX_BACKUP_UPLOAD_BYTES:
                raise ValidationError(
                    f"O arquivo de backup enviado excede o limite máximo de {_format_upload_limit(MAX_BACKUP_UPLOAD_BYTES)}. "
                    "Nenhum dado foi alterado."
                )
            res = bak.restore_from_uploaded_bytes(content)
            safety_note = (
                f" Backup de segurança salvo em {res.pre_restore_backup.name}."
                if res.pre_restore_backup
                else ""
            )
            return _redirect_with_msg(
                "/backup",
                ok=f"Banco restaurado com sucesso a partir do arquivo enviado.{safety_note}",
            )
        except InventoryError as exc:
            return _render_backup(request, error_msg=str(exc), status_code=400)

    # ------------------------------------------------------------------
    # Integração Mercado Livre (OAuth2 + PKCE + Sync Automático)
    # ------------------------------------------------------------------

    def _render_integracao_ml(
        request: Request,
        *,
        auth_url: str | None = None,
        ok_msg: str | None = None,
        warn_msg: str | None = None,
        error_msg: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        ctx = _base_ctx(
            request,
            inv,
            active_nav="mercadolivre",
            page_title="Conta do Mercado Livre",
            ok_msg=ok_msg,
            warn_msg=warn_msg,
            error_msg=error_msg,
        )
        ctx["auth_url"] = auth_url
        return templates.TemplateResponse(request, "integracao_ml.html", ctx, status_code=status_code)

    @app.get("/integracoes/mercadolivre", response_class=HTMLResponse)
    def integracao_ml_page(request: Request) -> HTMLResponse:
        return _render_integracao_ml(request)

    @app.post("/integracoes/mercadolivre/config")
    def integracao_ml_config(
        request: Request,
        client_id: str = Form(...),
        client_secret: str = Form(""),
        redirect_uri: str = Form(...),
        sync_interval_minutes: str = Form("30"),
        sync_lookback_days: str = Form("14"),
        auto_sync_enabled: str = Form(""),
    ) -> Response:
        store, _, _ = _ml_services()
        try:
            cid = client_id.strip()
            ruri = redirect_uri.strip()
            if not cid:
                raise ValidationError("Informe o App ID (Client ID) do aplicativo no Mercado Livre.")
            ruri = validate_redirect_uri(ruri)
            cur = store.load()
            secret_to_save = client_secret.strip() or cur.client_secret
            if not secret_to_save:
                raise ValidationError("Informe a Client Secret do aplicativo no Mercado Livre.")
            interval = _parse_positive_int(sync_interval_minutes, field_label="Intervalo de sincronização")
            lookback = _parse_positive_int(sync_lookback_days, field_label="Dias para buscar pedidos")
            store.update(
                client_id=cid,
                client_secret=secret_to_save,
                redirect_uri=ruri,
                auto_sync_enabled=(auto_sync_enabled == "1"),
                sync_interval_minutes=max(5, interval),
                sync_lookback_days=min(90, lookback),
            )
            return _redirect_with_msg(
                "/integracoes/mercadolivre",
                ok="Configurações da conta do Mercado Livre salvas com segurança.",
            )
        except OSError:
            return _render_integracao_ml(
                request,
                error_msg=_ml_credentials_unavailable_msg,
                status_code=400,
            )
        except (InventoryError, ValueError) as exc:
            return _render_integracao_ml(request, error_msg=str(exc), status_code=400)

    @app.post("/integracoes/mercadolivre/iniciar")
    def integracao_ml_iniciar(request: Request) -> Response:
        _, client, _ = _ml_services()
        try:
            auth_url = client.start_oauth()
            return _render_integracao_ml(
                request,
                auth_url=auth_url,
                ok_msg="Link de autorização gerado. Abra a página do Mercado Livre, autorize e cole o retorno abaixo.",
            )
        except OSError:
            return _render_integracao_ml(
                request,
                error_msg=_ml_credentials_unavailable_msg,
                status_code=400,
            )
        except (InventoryError, ValueError) as exc:
            return _render_integracao_ml(request, error_msg=str(exc), status_code=400)

    @app.get("/integracoes/mercadolivre/callback")
    def integracao_ml_callback(
        request: Request,
        code: str = "",
        state: str = "",
        error: str = "",
        error_description: str = "",
    ) -> Response:
        _, client, _ = _ml_services()
        errors = request.query_params.getlist("error")
        if any(e.strip() for e in errors):
            err_val = next(e.strip() for e in errors if e.strip())
            return _render_integracao_ml(
                request,
                error_msg=f"Autorização cancelada ou recusada: {error_description or err_val}",
                status_code=400,
            )
        states = request.query_params.getlist("state")
        if len(states) != 1 or not states[0].strip():
            return _render_integracao_ml(
                request,
                error_msg=(
                    "Parâmetro de segurança (state) ausente, vazio ou duplicado no retorno do Mercado Livre. "
                    "Gere um novo link de autorização e tente novamente."
                ),
                status_code=400,
            )
        codes = request.query_params.getlist("code")
        if len(codes) != 1 or not codes[0].strip():
            return _render_integracao_ml(
                request,
                error_msg=(
                    "Parâmetro de autorização (code) ausente, vazio ou duplicado no retorno do Mercado Livre. "
                    "Gere um novo link de autorização e tente novamente."
                ),
                status_code=400,
            )
        try:
            ml_state = client.exchange_code(
                codes[0],
                state_param=states[0],
                allow_bare_code=False,
            )
            return _redirect_with_msg(
                "/integracoes/mercadolivre",
                ok=f"Conta {ml_state.seller_nickname} conectada com sucesso!",
            )
        except OSError:
            return _render_integracao_ml(
                request,
                error_msg=_ml_credentials_unavailable_msg,
                status_code=400,
            )
        except (InventoryError, ValueError) as exc:
            return _render_integracao_ml(request, error_msg=str(exc), status_code=400)

    @app.post("/integracoes/mercadolivre/concluir")
    def integracao_ml_concluir(
        request: Request,
        codigo_ou_url: str = Form(...),
    ) -> Response:
        _, client, _ = _ml_services()
        try:
            ml_state = client.exchange_code(codigo_ou_url, allow_bare_code=True)
            return _redirect_with_msg(
                "/integracoes/mercadolivre",
                ok=f"Conta {ml_state.seller_nickname} conectada com sucesso! Agora você já pode sincronizar.",
            )
        except OSError:
            return _render_integracao_ml(
                request,
                error_msg=_ml_credentials_unavailable_msg,
                status_code=400,
            )
        except (InventoryError, ValueError) as exc:
            return _render_integracao_ml(request, error_msg=str(exc), status_code=400)

    @app.post("/integracoes/mercadolivre/sincronizar")
    def integracao_ml_sincronizar(
        request: Request,
        redirect_to: str = Form("/integracoes/mercadolivre"),
    ) -> Response:
        store, _, sync_svc = _ml_services()
        safe_redirect = (
            redirect_to
            if redirect_to.startswith("/") and not redirect_to.startswith("//")
            else "/integracoes/mercadolivre"
        )
        try:
            res = sync_svc.sync_all(force_finance=True)
            if res.skipped_sales_no_abertura:
                return _redirect_with_msg(safe_redirect, warn=res.summary)
            if res.status == "parcial":
                return _redirect_with_msg(
                    safe_redirect,
                    warn=f"Sincronização parcial: {res.summary}",
                )
            if not res.success:
                return _redirect_with_msg(safe_redirect, err=res.summary)
            return _redirect_with_msg(
                safe_redirect,
                ok=f"Sincronização concluída: {res.summary}",
            )
        except OSError:
            return _redirect_with_msg(safe_redirect, err=_ml_credentials_unavailable_msg)
        except (MercadoLivreAPIError, InventoryError, ValueError) as exc:
            try:
                store.update(last_sync_status="erro", last_sync_error=str(exc))
            except OSError:
                pass
            return _redirect_with_msg(safe_redirect, err=str(exc))

    @app.post("/integracoes/mercadolivre/desconectar")
    def integracao_ml_desconectar(request: Request) -> Response:
        store, _, _ = _ml_services()
        try:
            store.disconnect(clear_app_credentials=False)
        except OSError:
            return _render_integracao_ml(
                request,
                error_msg=_ml_credentials_unavailable_msg,
                status_code=400,
            )
        return _redirect_with_msg(
            "/integracoes/mercadolivre",
            ok="Conta do Mercado Livre desconectada.",
        )

    update_log_path = db_path_obj.parent / "logs" / "updater.log"

    def _effective_self_update_status() -> tuple[bool, str | None]:
        can_apply, cannot_reason = updater_svc.can_self_update()
        if can_apply and app.state.shutdown_callback is None:
            return (
                False,
                "Auto-atualização automática indisponível neste modo de execução. Feche o programa e abra novamente pelo ControleEstoqueML.exe.",
            )
        return can_apply, cannot_reason

    def _render_atualizacoes(
        request: Request,
        *,
        ok_msg: str | None = None,
        warn_msg: str | None = None,
        error_msg: str | None = None,
        updating_in_progress: bool = False,
        status_code: int = 200,
    ) -> HTMLResponse:
        inv, _, _ = _services()
        can_apply, cannot_reason = _effective_self_update_status()
        last_check = app.state.last_update_check
        last_update_error = updater_svc.read_last_update_log(update_log_path)
        target_ver = (
            last_check.latest_version
            if updating_in_progress and last_check is not None
            else None
        )
        return templates.TemplateResponse(
            request,
            "atualizacoes.html",
            {
                **_base_ctx(
                    request,
                    inv,
                    active_nav="atualizacoes",
                    page_title="Atualizações",
                    ok_msg=ok_msg,
                    warn_msg=warn_msg,
                    error_msg=error_msg,
                ),
                "update_repo": updater_svc.DEFAULT_UPDATE_REPO,
                "last_check": last_check,
                "can_apply_automatically": can_apply,
                "cannot_apply_reason": cannot_reason,
                "last_update_error": last_update_error,
                "updating_in_progress": updating_in_progress,
                "updating_target_version": target_ver,
            },
            status_code=status_code,
        )

    @app.get("/atualizacoes", response_class=HTMLResponse)
    def atualizacoes_page(request: Request) -> HTMLResponse:
        return _render_atualizacoes(request)

    @app.get("/atualizacoes/status")
    def atualizacoes_status() -> JSONResponse:
        can_apply, cannot_reason = _effective_self_update_status()
        last_check = app.state.last_update_check
        return JSONResponse(
            {
                "status": "ok",
                "app_version": __version__,
                "repo": updater_svc.DEFAULT_UPDATE_REPO,
                "can_apply_automatically": can_apply,
                "cannot_apply_reason": cannot_reason,
                "updating": bool(app.state.update_applying),
                "last_check": last_check.to_status_dict() if last_check is not None else None,
            }
        )

    @app.post("/atualizacoes/verificar")
    async def atualizacoes_verificar() -> Response:
        try:
            check = await run_in_threadpool(
                updater_svc.check_for_update,
                __version__,
                repo=updater_svc.DEFAULT_UPDATE_REPO,
            )
        except updater_svc.UpdateError as exc:
            return _redirect_with_msg("/atualizacoes", err=str(exc))

        app.state.last_update_check = check
        if check.update_available:
            if not check.has_windows_assets:
                return _redirect_with_msg(
                    "/atualizacoes",
                    warn=f"Nova versão {check.tag_name} encontrada, mas os arquivos do Windows ainda estão sendo publicados. Aguarde alguns minutos e verifique novamente.",
                )
            return _redirect_with_msg(
                "/atualizacoes",
                ok=f"Nova versão disponível: {check.tag_name}!",
            )
        return _redirect_with_msg(
            "/atualizacoes",
            ok=f"Seu CEFML já está na versão mais recente (v{__version__}).",
        )

    @app.post("/atualizacoes/aplicar")
    async def atualizacoes_aplicar(request: Request) -> Response:
        if app.state.update_applying:
            return _render_atualizacoes(
                request,
                warn_msg="A atualização já está em andamento. Aguarde o reinício automático do aplicativo.",
                updating_in_progress=True,
            )

        can_apply, cannot_reason = _effective_self_update_status()
        if not can_apply:
            return _redirect_with_msg(
                "/atualizacoes",
                err=cannot_reason or "Auto-atualização indisponível neste ambiente.",
            )

        try:
            check = await run_in_threadpool(
                updater_svc.check_for_update,
                __version__,
                repo=updater_svc.DEFAULT_UPDATE_REPO,
            )
        except updater_svc.UpdateError as exc:
            return _redirect_with_msg("/atualizacoes", err=str(exc))

        app.state.last_update_check = check
        if not check.update_available:
            return _redirect_with_msg(
                "/atualizacoes",
                ok=f"Seu CEFML já está na versão mais recente (v{__version__}).",
            )

        _, _, backup_svc = _services()
        try:
            await run_in_threadpool(
                backup_svc.run_backup,
                kind="manual",
                rotate=True,
                verify_restore=False,
            )
        except (InventoryError, OSError) as exc:
            return _redirect_with_msg(
                "/atualizacoes",
                err=f"Falha ao salvar backup antes da atualização: {exc}",
            )

        try:
            new_exe = await run_in_threadpool(updater_svc.download_and_verify_exe, check)
        except (updater_svc.UpdateError, OSError) as exc:
            return _redirect_with_msg("/atualizacoes", err=str(exc))

        app.state.update_applying = True
        try:
            updater_svc.schedule_windows_self_update(
                new_exe,
                log_path=update_log_path,
                launch_args=sys.argv[1:],
                shutdown_callback=app.state.shutdown_callback,
            )
        except (OSError, ValueError) as exc:
            app.state.update_applying = False
            try:
                Path(new_exe).unlink(missing_ok=True)
            except OSError:
                pass
            return _redirect_with_msg(
                "/atualizacoes",
                err=f"Falha ao iniciar o processo de troca do executável: {exc}",
            )

        return _render_atualizacoes(
            request,
            ok_msg=f"Backup de segurança salvo e versão {check.tag_name} verificada! Reiniciando o CEFML automaticamente...",
            updating_in_progress=True,
        )

    @app.post("/atualizacoes/baixar")
    async def atualizacoes_baixar() -> Response:
        try:
            check = await run_in_threadpool(
                updater_svc.check_for_update,
                __version__,
                repo=updater_svc.DEFAULT_UPDATE_REPO,
            )
        except updater_svc.UpdateError as exc:
            return _redirect_with_msg("/atualizacoes", err=str(exc))

        app.state.last_update_check = check
        if not check.has_windows_assets:
            return _redirect_with_msg(
                "/atualizacoes",
                err="Os arquivos do Windows desta versão ainda não estão disponíveis no GitHub.",
            )

        dl_dir = Path(tempfile.mkdtemp(prefix="ceml_dl_"))
        target_tmp = dl_dir / updater_svc.WINDOWS_EXE_ASSET
        try:
            verified_path = await run_in_threadpool(
                updater_svc.download_and_verify_exe,
                check,
                target_exe=target_tmp,
            )
        except (updater_svc.UpdateError, OSError) as exc:
            shutil.rmtree(dl_dir, ignore_errors=True)
            return _redirect_with_msg("/atualizacoes", err=str(exc))

        return FileResponse(
            path=str(verified_path),
            filename=updater_svc.WINDOWS_EXE_ASSET,
            media_type="application/octet-stream",
            background=BackgroundTask(shutil.rmtree, dl_dir, True),
        )

    @app.post("/encerrar")
    def encerrar_aplicativo(request: Request) -> Response:
        shutdown_cb = app.state.shutdown_callback
        if shutdown_cb is None:
            return _redirect_with_msg(
                "/estoque",
                warn="Este servidor foi iniciado manualmente no terminal; feche-o por lá.",
            )
        inv, _, _ = _services()
        timer = threading.Timer(0.4, shutdown_cb)
        timer.daemon = True
        timer.start()
        return templates.TemplateResponse(
            request,
            "encerrado.html",
            {
                **_base_ctx(
                    request,
                    inv,
                    active_nav="",
                    page_title="Programa encerrado",
                ),
            },
        )

    return app
