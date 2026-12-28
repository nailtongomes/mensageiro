"""API HTTP (FastAPI)."""

import asyncio
import contextlib
import functools
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import AsyncIterator, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from importlib import resources
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlsplit

import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from sqlalchemy.exc import DataError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from .. import __version__
from ..analysis import EVENT_KINDS, MAX_DAYS, PAGE_DEFAULT, PAGE_MAX
from ..analysis_schema import SCHEMA
from ..bans import OPEN_PATHS
from ..crypto import is_valid_secret
from ..csvout import to_csv
from ..db import current_revision, head_revision
from ..destinations import BulkDestinationsBody, BulkPauseBody, DestinationBody, PauseBody
from ..diagnostics import markdown
from ..errorclass import CLASSES
from ..guard import host_problem
from ..hashing import canonical_json, encode_payload, mask_urls
from ..infra_report import Section, infrastructure
from ..ingest import Ingestor, Outcome, Spooled
from ..policy import DeliveryOverrides, resolve, validate_overrides
from ..repository import (
    IGNORED_REASONS,
    IGNORED_STATUSES,
    SITUATIONS,
    STATUSES,
    Conflict,
    Filters,
    InvalidItem,
    PutRequest,
    PutResult,
    ServiceError,
)
from ..scope import source_id
from ..sensitive import split as split_sensitive
from ..services import Services
from ..shares import RateLimiter, Shares, Target, install_access_log_filter
from ..sources import Application, Applications, Credential
from ..spool import DB_ERRORS, DatabaseUnavailable
from ..stats import REPORT_KINDS, TtlCache
from ..supervision import (
    Supervisors,
    SupervisorSpec,
    application_report,
    failure_report,
    flow_metrics,
    safe_report,
)
from ..testrun import check_test_url, is_test_url, run_id, scenario_requests
from ..testrun import summary as test_run_summary
from ..versions import parse_source_version
from .errors import (
    header_text,
    http_message,
    not_allowed_action,
    not_found_action,
    recovery,
    translate,
    unknown_parameters,
    validation_message,
    wrong_content_type,
)

log = logging.getLogger(__name__)

KEY_PATTERN = r"^[A-Za-z0-9._:\-]+$"
LABEL_NAME = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
SENSITIVE_PATH = re.compile(r"^(?=.{1,255}$)[^.\s]+(\.[^.\s]+)*$")
EVENT_TEXT = re.compile(r"^[\x20-\x7e]+$")
INT64_MAX = 2**63 - 1
# Worker do serve: reinício depois de uma queda (1 s, 2 s, 4 s... até o teto), e o tempo
# rodando que zera a sequência de quedas.
WORKER_RESTART_MAX_SECONDS = 60.0
WORKER_STABLE_SECONDS = 300.0
# Espera pela consolidação do spool em andamento ao desligar.
SPOOL_CLOSE_SECONDS = 5.0
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="7" fill="#2f6feb"/>'
    '<path d="M7 10h18v12H7z" fill="none" stroke="#fff" stroke-width="2.2" '
    'stroke-linejoin="round"/>'
    '<path d="m7 10 9 7 9-7" fill="none" stroke="#fff" stroke-width="2.2" '
    'stroke-linejoin="round"/></svg>'
)

HTTP_ERROR_CODES = {
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    429: "rate_limited",
}


def _csv_values(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in items or []:
        out.extend(x.strip() for x in item.split(",") if x.strip())
    return out


def _cursor(value: str | None) -> int | None:
    if not value:
        return None
    # isdecimal + ASCII: "²" passa no isdigit e quebrava no int().
    if not (value.isascii() and value.isdecimal()) or int(value) > INT64_MAX:
        raise ServiceError("cursor inválido")
    return int(value)


JSON_PAGE_MAX = 500
CSV_PAGE_MAX = 5_000
FormatParam = Annotated[
    str, Query(pattern="^(json|csv)$", description="json ou csv (planilha, UTF-8 com BOM)")
]
SepParam = Annotated[str, Query(pattern="^[,;]$", description="separador do CSV: , ou ;")]


def _page_limit(limit: int, fmt: str) -> int:
    if fmt == "json" and limit > JSON_PAGE_MAX:
        raise ServiceError(f"limit máximo em JSON é {JSON_PAGE_MAX} (em CSV, {CSV_PAGE_MAX})")
    return limit


def csv_response(
    rows: Iterable[dict[str, Any]],
    filename: str,
    sep: str = ",",
    next_cursor: str | None = None,
    columns: list[str] | None = None,
) -> Response:
    headers = {
        "content-disposition": f'attachment; filename="{filename}"',
        "cache-control": "no-store",
    }
    if next_cursor:
        headers["x-next-cursor"] = next_cursor
    return Response(
        to_csv(rows, columns=columns, sep=sep),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


URL_FORBIDDEN = re.compile(r"[\x00-\x20\x7f]")


def url_text(value: str) -> str:
    """URL sem espaço nem caractere de controle (\\x00-\\x1f, \\x7f). Aceitos, viravam outra
    requisição no destino: ``https://x/a\\r\\nX: 1`` saía com o caminho adulterado. NUL também
    não vai para o PostgreSQL (D-60)."""
    bad = URL_FORBIDDEN.search(value)
    if bad is not None:
        if bad.group() == "\x00":
            raise ValueError("caractere NUL (\\u0000) não é aceito")
        raise ValueError(
            f"url com espaço ou caractere de controle na posição {bad.start()}; "
            "codifique-o (ex.: espaço como %20)"
        )
    return value


SURROGATE_MESSAGE = (
    "texto com caractere inválido: metade de um par UTF-16 sem a outra (ex.: \\ud800) não é "
    "UTF-8 válido; corrija a codificação na origem"
)


@dataclass
class IgnoredScope:
    conds: list[Any]
    params: dict[str, Any] = field(default_factory=dict)


class PutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2048)
    payload: dict[str, Any]
    # Inteiro ou data RFC 3339 com fuso (vira epoch em µs, D-46).
    source_version: Annotated[int, BeforeValidator(parse_source_version)] | None = Field(
        default=None, ge=0, le=2**63 - 1
    )
    # Mesma source_version com conteúdo diferente: "reject" (409) ou "replace" (vence o último a
    # chegar, auditado). Omitido: VERSION_TIE do servidor (D-46).
    on_version_tie: Literal["reject", "replace"] | None = None
    event: str | None = Field(default=None, min_length=1, max_length=255)
    labels: dict[str, str] | None = None
    delivery: DeliveryOverrides | None = None
    secret: str | None = None
    user_id: str | None = Field(default=None, min_length=1, max_length=255)
    terminal: bool = False
    # Caminhos do payload (ex.: "verify_code", "data.cpf") guardados cifrados e mascarados nas
    # leituras; o destino recebe o valor real (D-36). Omitido: mantém os da chave.
    sensitive_paths: list[str] | None = None

    @field_validator("url")
    @classmethod
    def _url_text(cls, value: str) -> str:
        return url_text(value)

    @field_validator("user_id")
    @classmethod
    def _no_nul(cls, value: str | None) -> str | None:
        # D-60: o PostgreSQL não guarda NUL em texto; aceito aqui, travava o spool.
        if value is not None and "\x00" in value:
            raise ValueError("caractere NUL (\\u0000) não é aceito")
        return value

    @field_validator("event")
    @classmethod
    def _event(cls, value: str | None) -> str | None:
        # D-60: vai no cabeçalho x-mensageiro-event, que só aceita ASCII.
        if value is not None and not EVENT_TEXT.match(value):
            raise ValueError(
                "event só aceita ASCII imprimível (vai no cabeçalho x-mensageiro-event)"
            )
        return value

    @field_validator("sensitive_paths")
    @classmethod
    def _sensitive(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        for path in value:
            if not SENSITIVE_PATH.match(path):
                raise ValueError(f"caminho sensível inválido: {path!r} (use nomes separados por .)")
        return sorted(set(value))

    @field_validator("labels")
    @classmethod
    def _labels(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return value
        for name, v in value.items():
            if not LABEL_NAME.match(name):
                raise ValueError(f"nome de label inválido: {name!r}")
            if len(v) > 255:
                raise ValueError(f"valor da label {name!r} excede 255 caracteres")
            if "\x00" in v:
                raise ValueError(f"valor da label {name!r} com caractere NUL (\\u0000)")
        return value

    @field_validator("secret")
    @classmethod
    def _secret(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_secret(value):
            raise ValueError("secret deve ter o formato whsec_<base64 de 24 a 64 bytes>")
        return value


class BatchItem(PutBody):
    key: str = Field(min_length=1, pattern=KEY_PATTERN)


class BatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Validados item a item: um item inválido não derruba o lote (resultado 422 só nele).
    items: list[Any] = Field(min_length=1)


class PutResponse(BaseModel):
    key: str
    # Nulos quando o pedido foi para o spool (202): a revisão só existe após a consolidação.
    revision: int | None
    status: str
    changed: bool | None
    source_version: int | None
    message_id: str | None
    spooled: bool = False
    # Pedido não aplicado (ex.: chave já fechada por um estado terminal), com o motivo.
    ignored: bool = False
    reason: str | None = None
    ignored_id: int | None = None
    # Aplicado, mas algo do pedido não valeu (ex.: secret novo com conteúdo repetido, D-85).
    warnings: list[str] = Field(default_factory=list)


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=1000)


class DestinationShareBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pattern: str = Field(min_length=1, max_length=500)


class DestinationTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Padrão: a URL do webhook mais recente que o destino alcança.
    url: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def _url_text(cls, value: str | None) -> str | None:
        return None if value is None else url_text(value)


class RotateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret: str | None = None
    grace_seconds: int | None = Field(default=None, ge=0, le=30 * 86_400)

    @field_validator("secret")
    @classmethod
    def _secret(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_secret(value):
            raise ValueError("secret deve ter o formato whsec_<base64 de 24 a 64 bytes>")
        return value


class SecretLinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: int = Field(default=72, ge=1, le=168, description="validade do link, em horas")


class LinkTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=128)


class SignatureCheckBody(BaseModel):
    """O que chegou num envio, como texto. Nada é gravado."""

    model_config = ConfigDict(extra="forbid")
    headers: str = Field(max_length=20_000, description="cabeçalhos, em linhas, JSON ou curl")
    body: str = Field(description="corpo exatamente como chegou")
    computed: str | None = Field(
        default=None, max_length=1_000, description="assinatura que o código do cliente calculou"
    )


class LinkCheckBody(LinkTokenBody, SignatureCheckBody):
    pass


class _BodyTooLarge(Exception):
    pass


class _BodyTimeout(Exception):
    pass


class _GuardAndMeasure:
    def __init__(self, app: Any, services: Services) -> None:
        self.app = app
        self.settings = services.settings
        self.metrics = services.metrics
        self.bans = services.bans
        self.paths: dict[Any, str] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Sempre: o banimento manual vale mesmo com AUTH_BAN_MAX_FAILURES=0 (antes, o POST
        # /v1/bans respondia 201 e não bloqueava nada).
        if scope["path"] not in OPEN_PATHS:
            ip = self.bans.ip_of(scope)
            if self.bans.is_banned(ip):
                self.metrics.auth_failures.labels(result="blocked").inc()
                response = JSONResponse(
                    {
                        "error": "ip_banned",
                        "message": "IP bloqueado por tentativas com token inválido; peça ao "
                        "administrador para revisar e remover o banimento",
                    },
                    status_code=403,
                )
                await response(scope, receive, send)
                return
        for name, value in scope["headers"]:
            if name == b"content-length":
                if value.isdigit() and int(value) > self.settings.max_body_bytes:
                    response = JSONResponse(
                        {"error": "payload_too_large", "message": "corpo maior que o limite"},
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
                break
        status = 500
        t0 = time.perf_counter()
        # Corpo sem Content-Length (chunked) também tem limite: conta o que chega e corta.
        limit = self.settings.max_body_bytes
        # Prazo para o corpo inteiro chegar (cliente lento ou parado, slowloris): 408.
        body_timeout = self.settings.http_body_timeout_seconds
        body_deadline = time.monotonic() + body_timeout
        body_done = False
        received = 0
        cut: int | None = None  # 413 ou 408: a requisição foi cortada
        answered = False

        async def receive_wrapper() -> Any:
            nonlocal received, cut, body_done
            if body_done:  # depois do corpo: só a desconexão, sem prazo
                return await receive()
            try:
                async with asyncio.timeout(max(body_deadline - time.monotonic(), 0.001)):
                    message = await receive()
            except TimeoutError:
                cut = 408
                raise _BodyTimeout from None
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    cut = 413
                    raise _BodyTooLarge
                body_done = not message.get("more_body", False)
            else:
                body_done = True
            return message

        async def reply_cut() -> None:
            nonlocal status, answered
            if answered or cut is None:
                return
            answered, status = True, cut
            if cut == 408:
                self.metrics.http_body_timeouts.inc()
                body = {
                    "error": "request_timeout",
                    "message": f"o corpo da requisição não chegou em {body_timeout:g}s",
                }
            else:
                body = {"error": "payload_too_large", "message": "corpo maior que o limite"}
            response = JSONResponse(body, status_code=cut, headers={"connection": "close"})
            await response(scope, receive, send)

        async def send_wrapper(message: Any) -> None:
            nonlocal status
            if cut is not None:  # a app transformou o corte em outro erro (ex.: 400): vale ele
                if message["type"] == "http.response.start":
                    await reply_cut()
                return
            if message["type"] == "http.response.start":
                status = message["status"]
                if scope["app"].state.close_connections:  # reciclagem do processo (D-71)
                    message["headers"] = [*message.get("headers", ()), (b"connection", b"close")]
            await send(message)

        scope_token = source_id.set(1)
        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except (_BodyTooLarge, _BodyTimeout):
            await reply_cut()
        finally:
            source_id.reset(scope_token)
            route = self._route(scope)
            self.metrics.http_requests.labels(
                method=scope["method"], route=route, status=str(status)
            ).inc()
            self.metrics.http_latency.labels(route=route).observe(time.perf_counter() - t0)

    def _route(self, scope: Any) -> str:
        endpoint = scope.get("endpoint")
        if endpoint is None:
            return "unmatched"
        path = self.paths.get(endpoint)
        if path is None:
            path = "unmatched"
            for r in scope["app"].router.routes:
                if getattr(r, "endpoint", None) is endpoint:
                    path = getattr(r, "path", "unmatched")
                    break
            self.paths[endpoint] = path
        return path


def create_app(services: Services, run_worker: bool = False) -> FastAPI:
    settings = services.settings
    repo = services.repo
    tokens = [t.encode() for t in settings.api_tokens]
    readonly_tokens = [t.encode() for t in settings.api_readonly_tokens]
    state: dict[str, Any] = {
        "worker": None,
        "loop": None,
        # Estado do worker no serve: None (modo api), running, down (caiu, aguarda reinício),
        # stopping, stopped.
        "worker_state": None,
        "worker_error": None,
        "worker_crashes": 0,
        "stopping": False,
        "stop_event": None,
        # Última vez que a ingestão não gravou no banco (foi ao spool ou falhou), em ms.
        "ingest_db_failure_at": None,
    }
    ingestor = Ingestor(
        repo,
        services.spool,
        services.metrics,
        max_batch=settings.ingest_batch_max,
        writers=settings.ingest_writers or (1 if services.db.is_sqlite else 4),
    )

    def begin_shutdown() -> None:
        """Início do desligamento: o worker para de reservar entregas já, e termina as em voo
        enquanto o uvicorn espera as conexões HTTP (em paralelo, não uma depois da outra).
        Chamado pelo sinal (``cli``) e, de novo, no fim do lifespan; repetir não faz nada."""
        if state["stopping"]:
            return
        state["stopping"] = True
        if state["stop_event"] is not None:
            state["stop_event"].set()
        worker = state["worker"]
        if worker is not None:
            log.info("desligamento: o worker para de reservar entregas")
            worker.stop()
            state["worker_state"] = "stopping"

    def begin_shutdown_threadsafe() -> None:
        """Para o manipulador de sinal: agenda ``begin_shutdown`` no laço de eventos."""
        loop = state["loop"]
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(begin_shutdown)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state["loop"] = asyncio.get_running_loop()
        state["stop_event"] = asyncio.Event()
        state["stopping"] = False
        pool = settings.threadpool_threads
        anyio.to_thread.current_default_thread_limiter().total_tokens = pool
        supervisor = None
        consolidator = None
        # Sempre: o banimento manual e a regravação dos não gravados valem com o automático
        # desligado (AUTH_BAN_MAX_FAILURES=0).
        refresher = asyncio.create_task(refresh_bans())
        # Executor próprio do spool: o padrão do asyncio também resolve DNS (worker, httpx), e uma
        # consolidação longa não pode segurar essas threads (nem o contrário).
        spool_executor = ThreadPoolExecutor(1, thread_name_prefix="mensageiro-spool")
        if services.spool is not None:
            consolidator = asyncio.create_task(consolidate_spool(spool_executor))
        if run_worker:
            state["worker_state"] = "starting"
            supervisor = asyncio.create_task(supervise_worker())
        try:
            yield
        finally:
            begin_shutdown()
            # Cada passo roda mesmo se o anterior falhar: sem isso, um worker que caiu fazia o
            # `await` levantar e pulava o fechamento da ingestão e do spool.
            if supervisor is not None:
                try:
                    # O dreno do worker já começou no sinal e tem SHUTDOWN_GRACE_SECONDS.
                    await asyncio.wait_for(supervisor, settings.shutdown_grace_seconds + 5)
                except TimeoutError:
                    log.error("desligamento: worker não terminou no prazo; seguindo")
                except Exception:
                    log.exception("desligamento: falha ao parar o worker")
            try:
                await ingestor.aclose()
            except Exception:
                log.exception("desligamento: falha ao fechar a ingestão")
            for task in (refresher, consolidator):
                if task is None:
                    continue
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            spool_executor.shutdown(wait=False, cancel_futures=True)
            if services.spool is not None:
                try:
                    # Espera a consolidação em andamento (thread) terminar, com prazo.
                    await asyncio.to_thread(services.spool.close, SPOOL_CLOSE_SECONDS)
                except Exception:
                    log.exception("desligamento: falha ao fechar o spool")
            await asyncio.to_thread(services.db.fold_wal)

    async def supervise_worker() -> None:
        """Roda o worker do ``serve`` e o reinicia se ele cair.

        Antes, uma exceção no worker parava as entregas, a manutenção e os alertas em silêncio,
        com ``/health`` e ``/ready`` dizendo que estava tudo bem. Agora a queda vai para o log e
        para as métricas, o ``/ready`` responde ``503 worker_down`` enquanto ele está fora, e um
        worker novo sobe depois de 1 s, 2 s, 4 s... até 60 s (volta a 1 s depois de 5 minutos
        rodando). As reservas do que caiu expiram e as entregas são retomadas (D-06)."""
        from ..worker import Worker

        stop_event = state["stop_event"]
        assert stop_event is not None
        streak = 0
        while not state["stopping"]:
            worker = Worker(
                repo,
                services.maintenance,
                services.metrics,
                mode="serve",
                alerts_sync=services.alerts.sync_and_notify,
                alerts_outage=services.alerts.database_unreachable,
            )
            state["worker"] = worker
            state["worker_state"] = "running"
            services.metrics.worker_running.set(1)
            started = time.monotonic()
            error: BaseException | None = None
            try:
                await worker.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = exc
            if state["stopping"]:
                break
            services.metrics.worker_running.set(0)
            services.metrics.worker_crashes.inc()
            state["worker_crashes"] += 1
            state["worker_state"] = "down"
            state["worker_error"] = (
                f"{type(error).__name__}: {error}"[:300] if error else "o laço terminou sozinho"
            )
            streak = 1 if time.monotonic() - started > WORKER_STABLE_SECONDS else streak + 1
            delay = min(2.0 ** (streak - 1), WORKER_RESTART_MAX_SECONDS)
            log.error(
                "worker caiu (%s); entregas, manutenção e alertas parados; reinício em %.0fs",
                state["worker_error"],
                delay,
                exc_info=error,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
        services.metrics.worker_running.set(0)
        state["worker_state"] = "stopped"

    async def refresh_bans() -> None:
        """Relê os banimentos do banco (outros processos, remoção pela CLI) (D-51)."""
        while True:
            try:
                await asyncio.to_thread(services.bans.refresh)
            except Exception as exc:
                log.debug("banimentos: releitura falhou (%s); mantém a lista em memória", exc)
            await asyncio.sleep(settings.auth_ban_refresh_seconds)

    async def consolidate_spool(executor: ThreadPoolExecutor) -> None:
        """Aplica o spool no banco principal; com backoff enquanto o banco estiver fora."""
        spool = services.spool
        assert spool is not None
        loop = asyncio.get_running_loop()
        interval = settings.spool_consolidate_interval
        delay = 0.0
        last_scan = 0.0
        while True:
            await asyncio.sleep(delay)
            scan = time.monotonic() - last_scan >= 10  # órfãos de processos que morreram
            if not spool.pending and not scan:
                delay = interval
                continue
            try:
                report = await loop.run_in_executor(
                    executor,
                    functools.partial(spool.consolidate, repo.put_many, include_orphans=scan),
                )
            except Exception as exc:
                services.metrics.db_errors.labels(operation="spool_consolidate").inc()
                delay = min(max(delay * 2, interval), settings.spool_max_backoff_seconds)
                if isinstance(exc, DB_ERRORS):
                    log.warning(
                        "spool: banco indisponível (%s); %d pendentes, nova tentativa em %.0fs",
                        type(exc).__name__,
                        spool.pending,
                        delay,
                    )
                else:
                    log.exception("spool: falha ao consolidar; nova tentativa em %.0fs", delay)
                continue
            if scan:
                last_scan = time.monotonic()
            for name in ("applied", "unchanged", "stale", "rejected", "ignored"):
                if value := getattr(report, name):
                    services.metrics.spool_consolidated.labels(result=name).inc(value)
            if report.total:
                log.info(
                    "spool: %d aplicados, %d repetidos, %d obsoletos, %d em conflito, "
                    "%d ignorados (terminal)",
                    report.applied,
                    report.unchanged,
                    report.stale,
                    report.rejected,
                    report.ignored,
                )
            if report.applied:
                notify_worker()
            delay = interval

    app = FastAPI(
        title="mensageiro",
        version=__version__,
        description="Fila persistente de webhooks com sobrescrita por chave.",
        lifespan=lifespan,
    )
    # Chamado pelo servidor (cli) assim que chega o SIGTERM/SIGINT, antes da espera das conexões.
    app.state.begin_shutdown = begin_shutdown_threadsafe
    app.state.probe_transport = None  # transporte do teste de destino (os testes trocam)

    def recycle_blocker() -> str | None:
        """Motivo para adiar a reciclagem do processo (D-71). Com o banco fora, o processo novo
        esperaria o banco na partida (até STARTUP_DB_WAIT_SECONDS) em vez de aceitar pedidos
        pelo spool (D-04); este continua atendendo e recicla quando o banco voltar."""
        if services.spool is not None and services.spool.pending:
            return "há pedidos no spool esperando o banco"
        failed_at = state["ingest_db_failure_at"]
        if failed_at is not None and repo.clock.now_ms() - failed_at < 60_000:
            return "a ingestão não gravou no banco no último minuto"
        worker = state["worker"]
        if worker is not None and worker.db_failing:
            return "o worker não alcança o banco"
        return None

    app.state.recycle_blocker = recycle_blocker

    def record_restart(reason: str) -> None:
        """O processo anterior caiu ou travou e este tomou o lugar (D-86): fica na auditoria."""
        try:
            repo.audit("sistema", "process_restart", None, 1, reason)
        except Exception as exc:
            log.warning("reinício (%s) não registrado na auditoria: %s", reason, exc)

    app.state.record_restart = record_restart
    # Reciclando: cada resposta leva "Connection: close" e o cliente reconecta no processo novo.
    app.state.close_connections = False
    app.state.metrics = services.metrics

    # ------------------------------------------------------------ middleware
    # ASGI puro (BaseHTTPMiddleware custa caro por requisição): limite de corpo + métricas.
    app.add_middleware(_GuardAndMeasure, services=services)

    @app.exception_handler(ServiceError)
    async def service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            {"error": exc.code, "message": exc.message, **exc.details, **recovery(exc.status_code)},
            status_code=exc.status_code,
            headers={"Retry-After": "5"} if exc.status_code == 503 else None,
        )

    class PermissionDenied(HTTPException):
        def __init__(self, message: str, required: str, action: str) -> None:
            super().__init__(403, message)
            self.required_permission = required
            self.next_action = action

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Mesmo formato dos outros erros ({"error", "message"}, api.md); "detail" continua
        # para quem já lê o formato do FastAPI (D-53: /v1 só ganha campos).
        # O texto padrão do Starlette ("Method Not Allowed", "Not Found") vira português (D-75).
        message = http_message(exc.status_code, exc.detail)
        guidance = recovery(exc.status_code)
        if exc.status_code == 403 and request.scope.get("endpoint") is operations_infrastructure:
            guidance["next_action"] = (
                "Use uma credencial de supervisão global sem seletor de aplicação."
            )
        path = request.scope["path"]
        matched = request.scope.get("endpoint") is not None
        if exc.status_code == 404:
            guidance["next_action"] = not_found_action(path, matched)
        if exc.status_code == 405:
            methods = {
                m
                for route in app.router.routes
                if route.matches(request.scope)[0] is not Match.NONE
                for m in getattr(route, "methods", None) or ()
            }
            allowed = sorted(methods - {"HEAD", "OPTIONS"})
            guidance["next_action"] = not_allowed_action(request.method, path, allowed)
        if exc.status_code == 404 and request.scope.get("endpoint") is issue_supervisor:
            guidance["next_action"] = (
                "Consulte GET /v1/sources e use o source_id de uma aplicação ativa."
            )
        return JSONResponse(
            {
                "error": HTTP_ERROR_CODES.get(exc.status_code, "http_error"),
                "message": message,
                **guidance,
                "detail": message if isinstance(exc.detail, str) else exc.detail,
                **(
                    {"required_permission": exc.required_permission, "next_action": exc.next_action}
                    if isinstance(exc, PermissionDenied)
                    else {}
                ),
            },
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Mesmo formato dos outros erros, em português; "detail" continua com a lista do
        # FastAPI (D-53), com o "msg" de cada item traduzido (D-75).
        errors = exc.errors()
        return JSONResponse(
            {
                "error": "validation_error",
                **recovery(422),
                "message": wrong_content_type(errors, request.headers.get("content-type", ""))
                or validation_message(errors),
                "detail": jsonable_encoder(translate(errors)),
            },
            status_code=422,
        )

    @app.exception_handler(OverflowError)
    async def overflow_error(_: Request, exc: OverflowError) -> JSONResponse:
        # Inteiro maior que 64 bits num filtro (o SQLite levanta OverflowError): erro do pedido.
        return JSONResponse(
            {"error": "bad_request", "message": "número fora da faixa (máximo 2^63-1)"},
            status_code=400,
        )

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(DatabaseUnavailable)
    async def database_error(_: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, DataError):
            # O banco recusou o valor (número fora da faixa, NUL...): é o pedido, não o banco.
            # Antes virava 503 com Retry-After e log "banco indisponível" (D-60).
            return JSONResponse(
                {"error": "bad_request", "message": "valor recusado pelo banco (fora da faixa?)"},
                status_code=400,
            )
        log.warning("banco indisponível: %s", exc)
        return JSONResponse(
            {
                "error": "database_unavailable",
                "message": "banco principal indisponível",
                **recovery(503),
            },
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError) -> JSONResponse:
        # UnicodeEncodeError (surrogate isolado, "\ud800", no JSON): o texto do codec ("'utf-8'
        # codec can't encode...") não diz nada a quem integra; vai uma mensagem clara.
        message = SURROGATE_MESSAGE if isinstance(exc, UnicodeError) else str(exc)
        return JSONResponse({"error": "bad_request", "message": message}, status_code=400)

    # ------------------------------------------------------------ auth
    bans = services.bans

    async def auth_failure(request: Request | None, route: str | None = None) -> None:
        """Token errado (D-51, D-58): o IP entra em observação e é banido ao atingir
        AUTH_BAN_MAX_FAILURES na janela."""
        services.metrics.auth_failures.labels(result="invalid").inc()
        if request is None:
            return
        ip = bans.ip_of(request.scope)
        path = route or request.scope.get("route_path") or request.url.path
        where = f"{request.method} {path}"
        agent = request.headers.get("user-agent")
        total = bans.count_failure(ip, where, agent)
        if total is not None:
            services.metrics.auth_failures.labels(result="banned").inc()
            await anyio.to_thread.run_sync(bans.persist, ip, total, where, agent)

    def match_role(authorization: str | None) -> str | None:
        """``admin`` (API_TOKENS), ``read`` (API_READONLY_TOKENS), ``""`` (token errado) ou
        ``None`` (sem token)."""
        if not authorization or not authorization.lower().startswith("bearer "):
            return None
        given = authorization[7:].strip().encode()
        # Compara com todos (sem curto-circuito) para não vazar pelo tempo qual lista casou.
        admin = [hmac.compare_digest(given, t) for t in tokens]
        read = [hmac.compare_digest(given, t) for t in readonly_tokens]
        if any(admin):
            return "admin"
        if any(read):
            return "read"
        return ""

    def missing_token(authorization: str | None) -> str:
        if authorization:
            return "falta o prefixo Bearer; envie o cabeçalho Authorization: Bearer <token>"
        return "token ausente"

    supervisors_api = Supervisors(repo)
    applications = Applications(repo)
    readable = {
        "get_webhook",
        "list_webhooks",
        "list_ignored",
        "get_ignored",
        "stats_groups",
        "stats_summary",
        "failures_report",
        "whoami",
        "info",
        "efficiency",
        "diagnosis",
    }
    publishable = {"put_webhook", "put_webhooks_batch", "validate_webhook"}

    async def managed(raw: str, request: Request, ingest: bool = False) -> str | None:
        if not raw.startswith("app_"):
            return None
        try:
            identity = await anyio.to_thread.run_sync(
                applications.authenticate,
                raw,
                bans.ip_of(request.scope),
                request.headers.get("user-agent", ""),
                ingest,
            )
        except DB_ERRORS as exc:
            raise HTTPException(
                503, "não foi possível verificar a credencial", headers={"Retry-After": "30"}
            ) from exc
        if not identity:
            return None
        source_id.set(identity["source_id"])
        request.state.source = identity["slug"]
        return str(identity["role"])

    async def token_role(authorization: str | None, request: Request) -> str:
        role = match_role(authorization)
        if role is None:
            raise HTTPException(
                401, missing_token(authorization), headers={"WWW-Authenticate": "Bearer"}
            )
        selected = request.headers.get("x-mensageiro-source-id")
        endpoint = request.scope["endpoint"].__name__
        if role:
            # Credenciais legadas publicam exclusivamente na aplicação padrão.
            if selected and selected != "1":
                if endpoint in {"smoke", "test_run"}:
                    raise PermissionDenied(
                        "use a aplicação padrão para executar testes",
                        "default_application",
                        "Execute o teste sem X-Mensageiro-Source-Id, na aplicação padrão.",
                    )
                if endpoint in publishable:
                    raise PermissionDenied(
                        "use o token da aplicação para publicar",
                        "application_publisher",
                        "Use um token publisher da aplicação de destino.",
                    )
                if not re.fullmatch(r"[1-9][0-9]{0,8}", selected):
                    raise HTTPException(400, "aplicação inválida")
                await anyio.to_thread.run_sync(applications.lookup, int(selected))
                source_id.set(int(selected))
            return role
        raw = (authorization or "")[7:].strip()
        if raw.startswith("sup_"):
            try:
                identity = await anyio.to_thread.run_sync(
                    supervisors_api.verify, raw, endpoint, selected is not None
                )
            except DB_ERRORS as exc:
                raise HTTPException(503, "Supervisão temporariamente indisponível") from exc
            if identity:
                request.state.supervisor = identity
                return "supervisor"
        role = await managed(raw, request) or ""
        if not role:
            await auth_failure(request)
            raise HTTPException(401, "token inválido", headers={"WWW-Authenticate": "Bearer"})
        if selected or (
            endpoint not in readable and not (role == "publisher" and endpoint in publishable)
        ):
            if selected:
                raise PermissionDenied(
                    "operação fora do escopo da credencial",
                    "application_scope",
                    "Retire X-Mensageiro-Source-Id; o token já define a aplicação.",
                )
            if endpoint in publishable:
                raise PermissionDenied(
                    "operação fora do escopo da credencial",
                    "publisher",
                    "Use um token publisher da aplicação ou token global administrativo.",
                )
            if endpoint == "smoke":
                raise PermissionDenied(
                    "operação fora do escopo da credencial",
                    "global_access",
                    "Use token global; somente administrador pode fornecer URL no smoke.",
                )
            raise PermissionDenied(
                "operação fora do escopo da credencial",
                "global_admin",
                "Use um cliente separado com token global administrativo.",
            )
        return role

    bearer = HTTPBearer(
        scheme_name="Bearer",
        auto_error=False,
        description="Informe apenas o token, sem o prefixo Bearer.",
    )

    async def raw_authorization(
        request: Request, _: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> str | None:
        # OpenAPI usa o esquema HTTP. A validação e a auditoria mantêm o cabeçalho original.
        return request.headers.get("authorization")

    Authorization = Annotated[str | None, Depends(raw_authorization)]

    async def require_publisher(request: Request, authorization: Authorization) -> None:
        if await token_role(authorization, request) not in ("admin", "publisher"):
            raise PermissionDenied(
                "credencial sem permissão para publicar",
                "publisher",
                "Use um token publisher da aplicação ou token global administrativo.",
            )

    publish = [Depends(require_publisher)]

    async def require_token(request: Request, authorization: Authorization) -> str:
        """Leitura: aceita token completo ou só de leitura."""
        return await token_role(authorization, request)

    async def require_admin(request: Request, authorization: Authorization) -> None:
        """Escrita, ações, exportação e secrets: só token completo (D-28)."""
        if await token_role(authorization, request) != "admin":
            raise PermissionDenied(
                "token só de leitura não pode fazer esta operação",
                "global_admin",
                "Use um cliente separado com token global administrativo.",
            )

    accepted_params: dict[Any, frozenset[str]] = {}

    def query_problem(request: Request) -> str | None:
        if not request.scope.get("query_string"):
            return None
        route = request.scope["route"]
        names = accepted_params.get(route.endpoint)
        if names is None:
            found: set[str] = set()
            queue = [route.dependant]
            while queue:
                dependant = queue.pop()
                found.update(p.alias for p in dependant.query_params)
                queue.extend(dependant.dependencies)
            names = accepted_params[route.endpoint] = frozenset(found)
        return unknown_parameters(request.query_params.keys(), names)

    async def only_known_params(request: Request) -> None:
        """Ação em lote (D-86): um parâmetro com o nome errado era ignorado, e ``dryrun=true``
        executava de verdade. Aqui a ação não roda."""
        problem = query_problem(request)
        if problem:
            raise ServiceError(f"{problem}; nada foi feito")

    def with_warnings(request: Request, data: Any) -> Any:
        """Consulta: responde como sempre e avisa do parâmetro que não teve efeito."""
        problem = query_problem(request)
        if problem:
            text = f"{problem}; ignorado"
            if isinstance(data, Response):
                data.headers["x-mensageiro-aviso"] = header_text(text)
            else:
                return {**data, "warnings": [text]}
        return data

    auth = [Depends(require_token)]
    admin = [Depends(require_admin)]
    bulk = [*admin, Depends(only_known_params)]

    def actor_of(authorization: str | None) -> str:
        """Quem fez a ação: impressão digital do token (nunca o token)."""
        given = (authorization or "")[7:].strip().encode()
        return "token:" + hashlib.sha256(given).hexdigest()[:10]

    async def actor(authorization: Authorization) -> str:
        return actor_of(authorization)

    Actor = Annotated[str, Depends(actor)]
    KeyParam = Annotated[
        str, Path(min_length=1, max_length=settings.max_key_length, pattern=KEY_PATTERN)
    ]

    def notify_worker(retry_hosts: bool = False, host: str | None = None) -> None:
        """Acorda o worker do ``serve``. ``retry_hosts``: um operador pediu nova tentativa; os
        destinos degradados (ou só ``host``) são testados de novo já, sem esperar o recuo
        (D-72)."""
        worker, loop = state["worker"], state["loop"]
        if worker is not None and loop is not None:
            if retry_hosts:
                loop.call_soon_threadsafe(worker.retry_hosts, host)
            loop.call_soon_threadsafe(worker.notify)

    def check_url(url: str) -> None:
        if URL_FORBIDDEN.search(url):  # os modelos já recusam (422); defesa para outros caminhos
            raise ServiceError("url com espaço ou caractere de controle")
        if settings.test_destinations and is_test_url(url):
            problem = check_test_url(url)  # D-45: resolvido pelo worker, sem rede
            if problem:
                raise ServiceError(problem)
            return
        parts = urlsplit(url)
        if parts.scheme.lower() not in settings.allowed_url_schemes:
            raise ServiceError(
                f"esquema de URL não permitido; use {', '.join(settings.allowed_url_schemes)}"
            )
        host = (parts.hostname or "").lower()
        if not host:
            raise ServiceError("URL sem host")
        if settings.allowed_hosts and not any(
            host == h or (h.startswith(".") and host.endswith(h)) for h in settings.allowed_hosts
        ):
            raise ServiceError("host de destino não permitido", host=host)
        if settings.block_private_destinations:
            problem = host_problem(host)
            if problem:
                raise ServiceError(
                    f"destino em rede interna não permitido ({problem}); ver "
                    "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS",
                    host=host,
                )

    # ------------------------------------------------------------ webhooks
    def check_put(body: PutBody) -> None:
        """Regras que dependem da configuração (400); o formato já foi validado (422)."""
        check_url(body.url)
        if len(encode_payload(body.payload).encode()) > settings.max_payload_bytes:
            raise ServiceError("payload maior que o limite configurado")
        if body.labels and len(body.labels) > settings.max_labels:
            raise ServiceError(f"no máximo {settings.max_labels} labels")
        if body.sensitive_paths and len(body.sensitive_paths) > settings.max_sensitive_paths:
            raise ServiceError(f"no máximo {settings.max_sensitive_paths} sensitive_paths")
        if body.delivery is not None:
            errors = validate_overrides(body.delivery, settings)
            if errors:
                raise ServiceError("; ".join(errors))

    @app.post("/v1/webhooks/{key}/validate", dependencies=publish, tags=["webhooks"])
    def validate_webhook(key: KeyParam, body: PutBody) -> dict[str, Any]:
        check_put(body)
        return {
            "valid": True,
            "key": key,
            "delivery": resolve(
                body.delivery.to_json() if body.delivery else None, settings
            ).as_dict(),
            "warnings": [
                "Validação de formato e configuração; DNS, receptor, estado atual da "
                "chave e conflitos de versão só são verificados na operação real."
            ],
        }

    def to_request(key: str, body: PutBody) -> PutRequest:
        return PutRequest(
            source_id=source_id.get(),
            publication=True,
            key=key,
            url=body.url,
            payload=body.payload,
            source_version=body.source_version,
            event=body.event,
            labels=body.labels,
            delivery=body.delivery,
            secret=body.secret,
            user_id=body.user_id,
            terminal=body.terminal,
            sensitive_paths=body.sensitive_paths,
            on_version_tie=body.on_version_tie,
        )

    def count_outcome(outcome: Outcome) -> None:
        if isinstance(outcome, PutResult):
            if outcome.ignored:
                kind = f"ignored_{outcome.reason}"
            elif outcome.created:
                kind = "created"
            else:
                kind = "changed" if outcome.changed else "unchanged"
        elif isinstance(outcome, Spooled):
            kind = "spooled"
        elif isinstance(outcome, ServiceError):
            kind = outcome.code
        else:
            kind = "error"
        services.metrics.puts.labels(result=kind).inc()

    def put_response(outcome: PutResult | Spooled) -> tuple[int, PutResponse]:
        if isinstance(outcome, Spooled):
            return 202, PutResponse(
                key=outcome.key,
                revision=None,
                status="queued",
                changed=None,
                source_version=outcome.source_version,
                message_id=None,
                spooled=True,
            )
        return 201 if outcome.created else 200, PutResponse(
            key=outcome.key,
            revision=outcome.revision,
            status=outcome.status,
            changed=outcome.changed,
            source_version=outcome.source_version,
            message_id=outcome.message_id,
            ignored=outcome.ignored,
            reason=outcome.reason,
            ignored_id=outcome.ignored_id,
            warnings=outcome.warnings,
        )

    async def ingest(items: list[tuple[PutRequest, int]]) -> list[Outcome]:
        outcomes = await ingestor.submit(items)
        for outcome in outcomes:
            count_outcome(outcome)
            if isinstance(outcome, Spooled) or (
                isinstance(outcome, Exception) and not isinstance(outcome, ServiceError)
            ):
                state["ingest_db_failure_at"] = repo.clock.now_ms()  # informado no /ready
        if any(isinstance(o, PutResult) and o.changed for o in outcomes):
            notify_worker()
        return outcomes

    @app.put(
        "/v1/webhooks/{key}", dependencies=publish, response_model=PutResponse, tags=["webhooks"]
    )
    async def put_webhook(key: KeyParam, body: PutBody, response: Response) -> PutResponse:
        check_put(body)
        received_at = repo.clock.now_ms()
        (outcome,) = await ingest([(to_request(key, body), received_at)])
        if isinstance(outcome, Exception):
            raise outcome  # 409/400/503 pelos handlers de ServiceError e do banco
        response.status_code, data = put_response(outcome)
        return data

    @app.post("/v1/webhooks:batch", dependencies=publish, tags=["webhooks"])
    async def put_webhooks_batch(body: BatchBody) -> dict[str, Any]:
        """Vários PUTs numa chamada, com resultado por item (D-37).

        Cada item tem as mesmas regras do PUT unitário e o campo ``key``. A chamada responde
        ``200`` com ``results`` na ordem dos itens (``status_code`` de cada um: 201, 200, 202,
        409, 400, 422, 503); não é uma transação única. Itens da mesma chave são aplicados na
        ordem em que aparecem.
        """
        if len(body.items) > settings.max_batch_items:
            raise ServiceError(f"no máximo {settings.max_batch_items} itens por chamada")
        received_at = repo.clock.now_ms()
        results: list[dict[str, Any] | None] = [None] * len(body.items)
        valid: list[tuple[int, PutRequest]] = []
        for index, raw in enumerate(body.items):
            key = raw.get("key") if isinstance(raw, dict) else None
            try:
                item = BatchItem.model_validate(raw)
                if len(item.key) > settings.max_key_length:
                    raise ServiceError(f"key maior que {settings.max_key_length} caracteres")
                check_put(item)
            except ValidationError as exc:
                results[index] = {
                    "index": index,
                    "key": key if isinstance(key, str) else None,
                    "status_code": 422,
                    "error": "validation_error",
                    "message": validation_message(exc.errors()),
                    # Sem os valores recebidos: o payload pode ter dados sensíveis.
                    "detail": translate(
                        exc.errors(include_url=False, include_input=False, include_context=False)
                    ),
                }
                continue
            except ServiceError as exc:
                results[index] = {
                    "index": index,
                    "key": key,
                    "status_code": exc.status_code,
                    "error": exc.code,
                    "message": exc.message,
                    **exc.details,
                }
                continue
            valid.append((index, to_request(item.key, item)))
        outcomes = await ingest([(req, received_at) for _, req in valid])
        for (index, req), outcome in zip(valid, outcomes, strict=True):
            if isinstance(outcome, ServiceError):
                results[index] = {
                    "index": index,
                    "key": req.key,
                    "status_code": outcome.status_code,
                    "error": outcome.code,
                    "message": outcome.message,
                    **outcome.details,
                }
            elif isinstance(outcome, Exception):
                db_error = isinstance(outcome, (SQLAlchemyError, DatabaseUnavailable))
                if not db_error:
                    log.error("lote: item %s falhou", req.key, exc_info=outcome)
                results[index] = {
                    "index": index,
                    "key": req.key,
                    "status_code": 503 if db_error else 500,
                    "error": "database_unavailable" if db_error else "internal_error",
                }
            else:
                code, data = put_response(outcome)
                results[index] = {"index": index, "status_code": code, **data.model_dump()}
        counts: dict[str, int] = {}
        for r in results:
            assert r is not None
            counts[str(r["status_code"])] = counts.get(str(r["status_code"]), 0) + 1
        return {"total": len(results), "counts": counts, "results": results}

    # ------------------------------------------------------------ ingestão de filas legadas (D-49)
    ingest_tokens = [t.encode() for t in settings.ingest_tokens]

    def invalid_item(raw: Any, detail: str) -> InvalidItem:
        """O item recusado, guardado para revisão sem valores sensíveis e com tamanho limitado."""
        item = raw if isinstance(raw, dict) else {}
        key = item.get("key")
        key = key[:255] if isinstance(key, str) and key else "?"
        user_id = item.get("user_id")
        url = item.get("url")
        event = item.get("event")
        payload = item.get("payload")
        paths = item.get("sensitive_paths")
        if isinstance(payload, dict) and isinstance(paths, list):
            payload, _ = split_sensitive(payload, [p for p in paths if isinstance(p, str)])
        stored = json.dumps(payload, ensure_ascii=False, default=str)
        if len(stored.encode()) > settings.max_payload_bytes:
            stored = json.dumps({"_omitido": f"payload com {len(stored.encode())} bytes"})
        return InvalidItem(
            key=key,
            user_id=user_id[:255] if isinstance(user_id, str) else None,
            url=url[:2048] if isinstance(url, str) else "",
            event=event[:255] if isinstance(event, str) else None,
            payload=stored,
            detail=detail,
            material=canonical_json({"item": raw, "detail": detail}),
        )

    def validation_text(exc: ValidationError) -> str:
        # Sem os valores recebidos: o payload pode ter dados sensíveis.
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'item'}: {e['msg']}"
            for e in exc.errors(include_url=False, include_input=False, include_context=False)
        )

    @app.post("/v1/ingest/{token}", tags=["webhooks"])
    async def ingest_legacy(token: str, request: Request) -> JSONResponse:
        """Ingestão para filas legadas sem ``Authorization`` (D-49): token só de ingestão no
        caminho, corpo ``{"items": [...]}`` igual ao lote.

        Responde ``200`` sempre que cada item foi **resolvido** (aplicado, repetido, versão
        menor, ignorado por terminal, ou inválido: registrado em ``/v1/ignored?reason=invalid``),
        para a fila de origem apagar o item. ``503`` com ``Retry-After`` só para condição
        temporária (banco fora sem spool, spool cheio): a fila repete, e repetir é seguro.
        """
        given = token.encode()
        if not any([hmac.compare_digest(given, t) for t in ingest_tokens]) and not await managed(
            token, request, True
        ):
            await auth_failure(request, "/v1/ingest/{token}")
            raise HTTPException(401, "token de ingestão inválido")
        actor_id = "ingest:" + hashlib.sha256(given).hexdigest()[:10]
        raw_body = await request.body()
        try:
            data = json.loads(raw_body)
        except ValueError:
            data = None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items or len(items) > settings.max_batch_items:
            reason = (
                f"mais de {settings.max_batch_items} itens"
                if isinstance(items, list) and items
                else 'corpo deve ser {"items": [...]} com ao menos um item'
            )
            bad = InvalidItem(
                key="?",
                user_id=None,
                url="",
                event=None,
                payload=json.dumps({"_omitido": f"corpo de {len(raw_body)} bytes"}),
                detail=f"corpo inválido: {reason}",
                material=hashlib.sha256(raw_body).hexdigest(),
            )
            try:
                await anyio.to_thread.run_sync(repo.record_invalid, [bad], actor_id)
            except DB_ERRORS:
                return JSONResponse(
                    {"error": "database_unavailable", "message": "tente de novo"},
                    status_code=503,
                    headers={"Retry-After": "30"},
                )
            services.metrics.puts.labels(result="ingest_invalid").inc()
            return JSONResponse(
                {"total": 0, "resolved": 0, "invalid_body": True, "message": bad.detail}
            )

        received_at = repo.clock.now_ms()
        results: list[dict[str, Any]] = [{} for _ in items]
        invalid: list[tuple[int, InvalidItem]] = []
        valid: list[tuple[int, PutRequest]] = []
        for index, raw in enumerate(items):
            try:
                item = BatchItem.model_validate(raw)
                if len(item.key) > settings.max_key_length:
                    raise ServiceError(f"key maior que {settings.max_key_length} caracteres")
                check_put(item)
            except ValidationError as exc:
                invalid.append((index, invalid_item(raw, validation_text(exc))))
                continue
            except ServiceError as exc:
                invalid.append((index, invalid_item(raw, exc.message)))
                continue
            valid.append((index, to_request(item.key, item)))
        outcomes = await ingest([(req, received_at) for _, req in valid])
        temporary = False
        for (index, req), outcome in zip(valid, outcomes, strict=True):
            entry: dict[str, Any] = {"index": index, "key": req.key}
            if isinstance(outcome, Conflict):
                entry.update(status_code=409, outcome="stale", message=outcome.message)
            elif isinstance(outcome, ServiceError) and outcome.status_code < 500:
                invalid.append((index, invalid_item(items[index], outcome.message)))
                continue
            elif isinstance(outcome, Exception):
                if not isinstance(outcome, (ServiceError, SQLAlchemyError, DatabaseUnavailable)):
                    log.error("ingestão: item %s falhou", req.key, exc_info=outcome)
                temporary = True
                entry.update(status_code=503, outcome="temporary")
            else:
                code, put = put_response(outcome)
                if isinstance(outcome, Spooled):
                    kind = "queued"
                elif outcome.ignored:
                    kind = "ignored"
                else:
                    kind = "applied" if outcome.changed else "unchanged"
                entry.update(status_code=code, outcome=kind, **put.model_dump())
            results[index] = entry
        if invalid:
            ids: list[int | None]
            try:
                ids = list(
                    await anyio.to_thread.run_sync(
                        repo.record_invalid, [i for _, i in invalid], actor_id
                    )
                )
            except DB_ERRORS:
                temporary = True
                ids = [None for _ in invalid]
            for (index, bad), ignored_id in zip(invalid, ids, strict=True):
                services.metrics.puts.labels(result="ingest_invalid").inc()
                results[index] = {
                    "index": index,
                    "key": bad.key,
                    "status_code": 200 if ignored_id is not None else 503,
                    "outcome": "invalid" if ignored_id is not None else "temporary",
                    "ignored_id": ignored_id,
                    "message": bad.detail,
                }
        counts: dict[str, int] = {}
        for r in results:
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
        body = {
            "total": len(results),
            "resolved": len(results) - counts.get("temporary", 0),
            "counts": counts,
            "results": results,
        }
        if temporary:
            return JSONResponse(body, status_code=503, headers={"Retry-After": "30"})
        return JSONResponse(body)

    @app.get("/v1/webhooks/{key}", dependencies=auth, tags=["webhooks"])
    def get_webhook(
        key: KeyParam, attempts: Annotated[int, Query(ge=0, le=100)] = 20
    ) -> dict[str, Any]:
        data = repo.get(key, attempt_limit=attempts)
        worker = state["worker"]
        degraded = None if worker is None else worker.hosts.snapshot()
        # Logo depois da identificação: é o que quem abre o pedido quer saber (D-86).
        return {**data, "explanation": repo.explanation(data, degraded)}

    def filters_dep(
        status: Annotated[list[str] | None, Query()] = None,
        event: str | None = None,
        host: str | None = None,
        key_prefix: str | None = None,
        label: Annotated[
            list[str] | None, Query(description="nome:valor, pode repetir (ex.: user_id:42)")
        ] = None,
        min_attempts: Annotated[int | None, Query(ge=0)] = None,
        in_flight: bool | None = None,
        has_error: bool | None = None,
        overdue_seconds: Annotated[
            int | None, Query(ge=0, description="pendentes com revisão mais velha que N segundos")
        ] = None,
        created_after: int | None = None,
        created_before: int | None = None,
        updated_after: int | None = None,
        updated_before: int | None = None,
        user_id: str | None = None,
        url_prefix: Annotated[
            str | None, Query(description="prefixo da URL de destino (ex.: https://x.com/hooks)")
        ] = None,
        situation: Annotated[
            list[str] | None,
            Query(description=f"repetível ou por vírgula: {', '.join(SITUATIONS)}"),
        ] = None,
        terminal: bool | None = None,
        finished_after: int | None = None,
        finished_before: int | None = None,
        status_code: Annotated[
            list[str] | None,
            Query(description="último código HTTP; repetível ou por vírgula (ex.: 401,403)"),
        ] = None,
        paused: Annotated[
            bool | None, Query(description="pendentes de destino pausado (true) ou as demais")
        ] = None,
    ) -> Filters:
        statuses = _csv_values(status)
        bad = [s for s in statuses if s not in STATUSES]
        if bad:
            raise ServiceError(f"status inválido: {', '.join(bad)}; use {', '.join(STATUSES)}")
        situations = _csv_values(situation)
        bad = [s for s in situations if s not in SITUATIONS]
        if bad:
            raise ServiceError(f"situation inválida: {', '.join(bad)}; use {', '.join(SITUATIONS)}")
        codes = _csv_values(status_code)
        bad = [c for c in codes if not re.fullmatch(r"[1-5][0-9]{2}", c)]
        if bad:
            raise ServiceError(f"status_code inválido: {', '.join(bad)}; use de 100 a 599")
        label_map: dict[str, str] = {}
        for item in label or []:
            name, sep, value = item.partition(":")
            if not sep or not name:
                raise ServiceError("label deve ter o formato nome:valor")
            label_map[name] = value
        return Filters(
            status=statuses,
            event=event,
            host=host,
            key_prefix=key_prefix,
            labels=label_map,
            min_attempts=min_attempts,
            in_flight=in_flight,
            has_error=has_error,
            overdue_seconds=overdue_seconds,
            created_after=created_after,
            created_before=created_before,
            updated_after=updated_after,
            updated_before=updated_before,
            user_id=user_id,
            url_prefix=url_prefix,
            situation=situations,
            terminal=terminal,
            finished_after=finished_after,
            finished_before=finished_before,
            status_code=[int(c) for c in codes],
            paused=paused,
        )

    @app.get("/v1/webhooks", dependencies=auth, tags=["webhooks"])
    def list_webhooks(
        request: Request,
        f: Annotated[Filters, Depends(filters_dep)],
        limit: Annotated[int, Query(ge=1, le=CSV_PAGE_MAX)] = 50,
        cursor: str | None = None,
        include_total: bool = False,
        format: FormatParam = "json",
        sep: SepParam = ",",
    ) -> Any:
        """Lista paginada. ``format=csv`` devolve planilha (até 5.000 linhas por página; próxima
        página no cabeçalho ``x-next-cursor``)."""
        data = repo.list(
            f,
            limit=_page_limit(limit, format),
            cursor=_cursor(cursor),
            include_total=include_total,
        )
        if format == "csv":
            table = csv_response(data["items"], "webhooks.csv", sep, data["next_cursor"])
            return with_warnings(request, table)
        return with_warnings(request, data)

    @app.post("/v1/webhooks/{key}/retry", dependencies=admin, tags=["webhooks"])
    def retry_webhook(key: KeyParam, who: Actor) -> dict[str, Any]:
        data = repo.retry(key, actor=who)
        notify_worker(retry_hosts=True, host=data.get("host"))
        return data

    @app.post("/v1/webhooks/{key}/replay", dependencies=admin, tags=["webhooks"])
    def replay_webhook(key: KeyParam, who: Actor) -> dict[str, Any]:
        data = repo.replay(key, actor=who)
        notify_worker(retry_hosts=True, host=data.get("host"))
        return data

    @app.post("/v1/bulk/retry", dependencies=bulk, tags=["webhooks"])
    def bulk_retry(
        f: Annotated[Filters, Depends(filters_dep)],
        who: Actor,
        limit: Annotated[int, Query(ge=1, le=100_000)] = 10_000,
        dry_run: bool = False,
        cursor: Annotated[int | None, Query(ge=0)] = None,
    ) -> dict[str, Any]:
        """Antecipa as pendentes filtradas (ex.: ``?host=api.cliente.com`` após uma queda).

        Com ``status=expired`` (ou ``pending,expired``), reabre também as expiradas filtradas
        que ainda têm payload, com prazo novo; exige outro filtro além do status.
        ``dry_run=true`` só conta. Passou do ``limit``? ``remaining`` diz quantas faltam, e
        ``cursor=<next_cursor>`` continua de onde parou. ``paused``: pendentes de destino pausado,
        que esperam ele voltar.
        """
        if set(f.status) - {"pending", "expired"}:
            raise ServiceError("bulk retry só se aplica a status pending e expired")
        if "expired" in f.status:
            require_scope(replace(f, status=[]), False)
        r = repo.retry_bulk(f, limit, actor=who, dry_run=dry_run, cursor=cursor)
        if dry_run:
            matched = min(r.total, limit)
            return {"dry_run": True, "matched": matched, "total": r.total, "paused": r.paused}
        if r.done:
            notify_worker(retry_hosts=True)
        return {
            "updated": r.done,
            "paused": r.paused,
            "remaining": r.remaining,
            "next_cursor": r.next_cursor,
        }

    @app.delete("/v1/webhooks/{key}", dependencies=admin, tags=["webhooks"])
    def cancel_webhook(key: KeyParam, who: Actor) -> dict[str, Any]:
        return repo.cancel(key, actor=who)

    def require_scope(f: Filters, all_: bool) -> None:
        if f.is_empty() and not all_:
            raise ServiceError(
                "informe ao menos um filtro (ex.: user_id, url_prefix, host) ou all=true"
            )

    @app.post("/v1/bulk/abort", dependencies=bulk, tags=["administração"])
    def bulk_abort(
        f: Annotated[Filters, Depends(filters_dep)],
        who: Actor,
        body: NoteBody | None = None,
        dry_run: bool = False,
        all: bool = False,
        limit: Annotated[int, Query(ge=1, le=100_000)] = 10_000,
        cursor: Annotated[int | None, Query(ge=0)] = None,
    ) -> dict[str, Any]:
        """Aborta as pendentes filtradas (ex.: ``?user_id=42`` ou ``?url_prefix=https://x.com/``).

        ``dry_run=true`` só conta. Viram ``cancelled`` com ``finish_reason=aborted``; ``/retry``
        reabre uma delas enquanto o payload existir. Passou do ``limit``? ``remaining`` diz quantas
        faltam, e ``cursor=<next_cursor>`` continua.
        """
        require_scope(f, all)
        if f.status and f.status != ["pending"]:
            raise ServiceError("abort só se aplica a status pending")
        note = body.note if body else None
        r = repo.abort_bulk(f, limit, actor=who, note=note, dry_run=dry_run, cursor=cursor)
        if dry_run:
            return {"dry_run": True, "matched": min(r.total, limit), "total": r.total}
        return {
            "dry_run": False,
            "aborted": r.done,
            "remaining": r.remaining,
            "next_cursor": r.next_cursor,
        }

    def export_response(data: dict[str, Any], fmt: str) -> Response:
        if fmt == "json":
            return JSONResponse(data, headers={"cache-control": "no-store"})
        lines = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in data["items"])
        headers = {"cache-control": "no-store"}
        if data["next_cursor"]:
            headers["x-next-cursor"] = data["next_cursor"]
        return Response(lines, media_type="application/x-ndjson", headers=headers)

    @app.get("/v1/export", dependencies=admin, tags=["administração"])
    def export(
        request: Request,
        f: Annotated[Filters, Depends(filters_dep)],
        who: Actor,
        format: Annotated[str, Query(pattern="^(ndjson|json)$")] = "ndjson",
        include_secret: bool = False,
        limit: Annotated[int, Query(ge=1, le=5_000)] = 1_000,
        cursor: str | None = None,
    ) -> Response:
        """Exporta requisições prontas para envio externo, sem mudar nada no serviço.

        NDJSON (uma requisição por linha; próxima página no cabeçalho ``x-next-cursor``) ou
        JSON. Cabeçalhos já assinados agora; ``include_secret=true`` inclui o secret.
        """
        data = repo.export(
            f, limit, cursor=_cursor(cursor), include_secret=include_secret, actor=who
        )
        response: Response = with_warnings(request, export_response(data, format))
        return response

    @app.post("/v1/export/handoff", dependencies=bulk, tags=["administração"])
    def export_handoff(
        f: Annotated[Filters, Depends(filters_dep)],
        who: Actor,
        body: NoteBody | None = None,
        format: Annotated[str, Query(pattern="^(ndjson|json)$")] = "ndjson",
        include_secret: bool = False,
        all: bool = False,
        limit: Annotated[int, Query(ge=1, le=5_000)] = 1_000,
    ) -> Response:
        """Exporta e transfere o envio para o processo externo: as pendentes e expiradas
        exportadas viram ``cancelled`` (``finish_reason=exported``) na mesma transação."""
        require_scope(f, all)
        data = repo.export(
            f,
            limit,
            include_secret=include_secret,
            handoff=True,
            actor=who,
            note=body.note if body else None,
        )
        return export_response(data, format)

    # ------------------------------------------------------------ ignorados
    def ignored_conds(
        status: Annotated[list[str] | None, Query()] = None,
        reason: Annotated[list[str] | None, Query()] = None,
        user_id: str | None = None,
        key_prefix: str | None = None,
        since: int | None = None,
        until: int | None = None,
    ) -> IgnoredScope:
        statuses = _csv_values(status)
        reasons = _csv_values(reason)
        if bad := [x for x in statuses if x not in IGNORED_STATUSES]:
            raise ServiceError(
                f"status inválido: {', '.join(bad)}; use {', '.join(IGNORED_STATUSES)}"
            )
        if bad := [x for x in reasons if x not in IGNORED_REASONS]:
            raise ServiceError(
                f"reason inválido: {', '.join(bad)}; use {', '.join(IGNORED_REASONS)}"
            )
        params = {
            "status": statuses,
            "reason": reasons,
            "user_id": user_id,
            "key_prefix": key_prefix,
            "since": since,
            "until": until,
        }
        return IgnoredScope(
            repo.ignored_conditions(statuses, reasons, user_id, key_prefix, since, until),
            {k: v for k, v in params.items() if v not in (None, [], "")},
        )

    @app.get("/v1/ignored", dependencies=auth, tags=["ignorados"])
    def list_ignored(
        request: Request,
        scope: Annotated[IgnoredScope, Depends(ignored_conds)],
        limit: Annotated[int, Query(ge=1, le=CSV_PAGE_MAX)] = 50,
        cursor: str | None = None,
        include_total: bool = False,
        format: FormatParam = "json",
        sep: SepParam = ",",
    ) -> Any:
        data = repo.list_ignored(
            scope.conds,
            limit=_page_limit(limit, format),
            cursor=_cursor(cursor),
            include_total=include_total,
        )
        if format == "csv":
            table = csv_response(data["items"], "ignorados.csv", sep, data["next_cursor"])
            return with_warnings(request, table)
        return with_warnings(request, data)

    def resolve_ignored_bulk(
        action: str,
        scope: IgnoredScope,
        who: str,
        body: NoteBody | None,
        dry_run: bool,
        all_: bool,
        limit: int,
    ) -> dict[str, Any]:
        # status sozinho não delimita nada: a ação já só alcança os que aguardam revisão.
        if not {k for k in scope.params if k != "status"} and not all_:
            raise ServiceError(
                "informe ao menos um filtro (ex.: user_id, reason, key_prefix, since) ou all=true"
            )
        if scope.params.get("status") and scope.params["status"] != ["ignored"]:
            raise ServiceError("só pedidos com status ignored podem ser liberados ou descartados")
        return repo.resolve_ignored_bulk(
            action,
            scope.conds,
            limit,
            scope=json.dumps(scope.params, sort_keys=True, ensure_ascii=False),
            actor=who,
            note=body.note if body else None,
            dry_run=dry_run,
        )

    @app.post("/v1/ignored/release", dependencies=bulk, tags=["ignorados"])
    def release_ignored_bulk(
        scope: Annotated[IgnoredScope, Depends(ignored_conds)],
        who: Actor,
        body: NoteBody | None = None,
        dry_run: bool = False,
        all: bool = False,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1_000,
    ) -> dict[str, Any]:
        """Libera em lote os ignorados que aguardam revisão e casam com o filtro (ex.: um falso
        positivo que atingiu vários pedidos de um cliente). ``dry_run=true`` só conta."""
        data = resolve_ignored_bulk("release", scope, who, body, dry_run, all, limit)
        if data.get("changed"):
            notify_worker()
        return data

    @app.post("/v1/ignored/dismiss", dependencies=bulk, tags=["ignorados"])
    def dismiss_ignored_bulk(
        scope: Annotated[IgnoredScope, Depends(ignored_conds)],
        who: Actor,
        body: NoteBody | None = None,
        dry_run: bool = False,
        all: bool = False,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1_000,
    ) -> dict[str, Any]:
        """Marca em lote como revisados (ignorar estava certo). ``dry_run=true`` só conta."""
        return resolve_ignored_bulk("dismiss", scope, who, body, dry_run, all, limit)

    @app.get("/v1/ignored/{ignored_id}", dependencies=auth, tags=["ignorados"])
    def get_ignored(ignored_id: int) -> dict[str, Any]:
        return repo.get_ignored(ignored_id)

    @app.post("/v1/ignored/{ignored_id}/release", dependencies=admin, tags=["ignorados"])
    def release_ignored(
        ignored_id: int, who: Actor, body: NoteBody | None = None
    ) -> dict[str, Any]:
        """Falso positivo: aplica o pedido como nova revisão (passa por cima do terminal)."""
        data = repo.release_ignored(ignored_id, actor=who, note=body.note if body else None)
        if data["changed"]:
            notify_worker()
        return data

    @app.post("/v1/ignored/{ignored_id}/dismiss", dependencies=admin, tags=["ignorados"])
    def dismiss_ignored(
        ignored_id: int, who: Actor, body: NoteBody | None = None
    ) -> dict[str, Any]:
        """Revisado: ignorar estava certo."""
        return repo.dismiss_ignored(ignored_id, actor=who, note=body.note if body else None)

    # ------------------------------------------------------------ relatórios e auditoria
    @app.get("/v1/reports/failures", dependencies=auth, tags=["relatórios"])
    def failures_report(
        since: Annotated[int, Query(description="início, em ms")],
        until: int | None = None,
        user_id: str | None = None,
        kinds: Annotated[
            list[str] | None, Query(description="expired, aborted, exported, ignored")
        ] = None,
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1_000,
        include_payload: bool = False,
        tz_offset_minutes: Annotated[
            int,
            Query(ge=-720, le=840, description="fuso dos horários no summary_text (-180 = BRT)"),
        ] = -180,
        format: FormatParam = "json",
        sep: SepParam = ",",
    ) -> Any:
        """Falhas do período agrupadas por ``user_id``, para avisar cada cliente (ex.: n8n
        toda segunda-feira). Cada grupo traz ``summary_text``, um texto pronto em português.
        ``format=csv`` devolve uma linha por item."""
        chosen = _csv_values(kinds) or ["expired", "ignored"]
        if bad := [k for k in chosen if k not in REPORT_KINDS]:
            raise ServiceError(f"kinds inválido: {', '.join(bad)}; use {', '.join(REPORT_KINDS)}")
        data = services.stats.failures_report(
            since,
            until,
            user_id=user_id,
            kinds=chosen,
            limit=limit,
            include_payload=include_payload,
            tz_offset_minutes=tz_offset_minutes,
        )
        if format == "csv":
            rows = [item for group in data["users"] for item in group["items"]]
            columns: list[str] = []
            for row in rows:
                columns.extend(k for k in row if k not in columns and k != "error_class")
            # coluna nova (1.7.0) vai no fim: não desloca as outras
            if any("error_class" in row for row in rows):
                columns.append("error_class")
            return csv_response(rows, "falhas.csv", sep, columns=columns)
        return data

    @app.get("/v1/audit", dependencies=auth, tags=["relatórios"])
    def audit(
        limit: Annotated[int, Query(ge=1, le=CSV_PAGE_MAX)] = 50,
        cursor: str | None = None,
        action: str | None = None,
        actor: Annotated[str | None, Query(description="ex.: cli ou token:1a2b3c4d5e")] = None,
        format: FormatParam = "json",
        sep: SepParam = ",",
    ) -> Any:
        data = repo.list_audit(
            limit=_page_limit(limit, format), cursor=_cursor(cursor), action=action, actor=actor
        )
        if format == "csv":
            return csv_response(data["items"], "auditoria.csv", sep, data["next_cursor"])
        return data

    @app.get("/v1/sources", tags=["aplicações"])
    def list_sources(
        response: Response, role: Annotated[str, Depends(require_token)]
    ) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        return {"items": applications.overview(role == "admin")}

    @app.post("/v1/sources", dependencies=admin, status_code=201, tags=["aplicações"])
    def create_source(body: Application, who: Actor) -> dict[str, Any]:
        return applications.create(body, who)

    @app.patch("/v1/sources/{ident}", dependencies=admin, tags=["aplicações"])
    def enable_source(ident: int, enabled: bool, who: Actor) -> dict[str, Any]:
        return applications.enable(ident, enabled, who)

    @app.post(
        "/v1/sources/{ident}/tokens", dependencies=admin, status_code=201, tags=["aplicações"]
    )
    def issue_token(ident: int, body: Credential, who: Actor, response: Response) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        return applications.issue(ident, body, who)

    @app.delete(
        "/v1/sources/{ident}/tokens/{tid}", dependencies=admin, status_code=204, tags=["aplicações"]
    )
    def revoke_token(ident: int, tid: int, who: Actor) -> Response:
        applications.revoke(ident, tid, who)
        return Response(status_code=204)

    @app.put("/v1/sources/{ident}/monitor", dependencies=admin, tags=["aplicações"])
    def monitor_source(
        ident: int, max_silence_minutes: Annotated[int, Query(ge=0, le=525600)], who: Actor
    ) -> dict[str, Any]:
        return applications.monitor(ident, max_silence_minutes, who)

    @app.get("/v1/reports/health", dependencies=auth, tags=["relatórios"])
    def application_health() -> dict[int, dict[str, Any]]:
        return services.alerts.diagnostics.reports()

    @app.get("/v1/reports/usage", dependencies=admin, tags=["relatórios"])
    def usage() -> dict[str, Any]:
        return applications.usage()

    @app.get("/v1/reports/diagnosis", dependencies=auth, tags=["relatórios"])
    def diagnosis() -> dict[str, Any]:
        return services.alerts.diagnostics.get(source_id.get())

    @app.get("/v1/reports/efficiency", dependencies=auth, tags=["relatórios"])
    def efficiency() -> dict[str, Any]:
        return applications.efficiency()

    # ------------------------------------------------------------ destinos (D-82)
    # Só token completo, inclusive a leitura: os valores dos cabeçalhos são credenciais.
    registry = services.maintenance.destinations

    @app.get("/v1/destinations", dependencies=admin, tags=["destinos"])
    def list_destinations(response: Response) -> dict[str, Any]:
        """Destinos cadastrados na aplicação, com quantas pendentes cada um alcança."""
        response.headers["cache-control"] = "no-store"
        return {"items": registry.listing()}

    @app.get("/v1/destinations/preview", dependencies=admin, tags=["destinos"])
    def preview_destination(
        pattern: Annotated[str, Query(min_length=1, max_length=500)],
    ) -> dict[str, Any]:
        """Quantas pendentes, URLs e clientes o padrão alcança, sem gravar nada."""
        return registry.preview(pattern)

    @app.post("/v1/destinations", dependencies=admin, status_code=201, tags=["destinos"])
    def create_destination(body: DestinationBody, who: Actor, response: Response) -> dict[str, Any]:
        """Cadastra cabeçalhos adicionais para um destino (``*`` vale no host e no caminho). As
        pendentes alcançadas são antecipadas e saem com eles (``advanced``)."""
        response.headers["cache-control"] = "no-store"
        data = registry.create(body, who)
        notify_worker(retry_hosts=True)
        return data

    @app.put("/v1/destinations/{ident}", dependencies=admin, tags=["destinos"])
    def update_destination(
        ident: int, body: DestinationBody, who: Actor, response: Response
    ) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        data = registry.update(ident, body, who)
        notify_worker(retry_hosts=True)
        return data

    @app.delete("/v1/destinations/{ident}", dependencies=admin, status_code=204, tags=["destinos"])
    def delete_destination(ident: int, who: Actor) -> Response:
        """Remove o cadastro. Se estava pausado, as pendentes voltam para a fila."""
        registry.delete(ident, who)
        notify_worker()
        return Response(status_code=204)

    @app.post("/v1/destinations/{ident}/pause", dependencies=admin, tags=["destinos"])
    def pause_destination(
        ident: int, who: Actor, response: Response, body: PauseBody | None = None
    ) -> dict[str, Any]:
        """Para os envios ao destino. Pedidos novos continuam aceitos e esperam; o prazo não
        corre. Envios já reservados terminam."""
        response.headers["cache-control"] = "no-store"
        return registry.pause(ident, body or PauseBody(), who)

    @app.post("/v1/destinations/{ident}/resume", dependencies=admin, tags=["destinos"])
    def resume_destination(ident: int, who: Actor, response: Response) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        data = registry.resume(ident, who)
        notify_worker(retry_hosts=True)
        return data

    @app.post("/v1/bulk/destinations/pause", dependencies=bulk, tags=["destinos"])
    def bulk_pause_destinations(
        body: BulkPauseBody, who: Actor, response: Response
    ) -> dict[str, Any]:
        """Pausa vários destinos juntos, com o mesmo motivo e a mesma data de retorno. Em
        ``patterns``, o destino que ainda não existe é cadastrado. Ou todos, ou nenhum."""
        response.headers["cache-control"] = "no-store"
        return {"items": registry.pause_many(body.ids, body.patterns, body, who)}

    @app.post("/v1/bulk/destinations/resume", dependencies=bulk, tags=["destinos"])
    def bulk_resume_destinations(
        body: BulkDestinationsBody, who: Actor, response: Response
    ) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        items = registry.resume_many(body.ids, body.patterns, who)
        notify_worker(retry_hosts=True)
        return {"items": items}

    @app.post("/v1/destinations/{ident}/test", dependencies=admin, tags=["destinos"])
    async def test_destination(
        ident: int, who: Actor, body: DestinationTestBody | None = None
    ) -> dict[str, Any]:
        """Faz um envio real de teste, com os cabeçalhos do destino, e devolve a resposta. Não
        entra na fila nem no histórico, e vale também com o destino pausado."""
        from ..worker import Worker

        url = body.url if body else None
        if url is not None:
            check_url(url)
        claim = await anyio.to_thread.run_sync(registry.probe, ident, url)
        sender = Worker(
            repo, services.maintenance, services.metrics, transport=app.state.probe_transport
        )
        async with sender.http_client() as http:
            result = await sender.send(http, claim)
        await anyio.to_thread.run_sync(
            repo.audit, who, "destination_test", mask_urls(claim.url), 1, result.error
        )
        return {
            "url": claim.url,
            "headers": list(claim.extra_headers),
            "ok": result.success,
            "status_code": result.status_code,
            "error": result.error,
            "response_excerpt": result.response_excerpt,
            "duration_ms": result.duration_ms,
        }

    # ------------------------------------------------------------ secret do destino (D-85)
    signing = registry.signing

    @app.get("/v1/destinations/{ident}/secret", dependencies=admin, tags=["secrets"])
    def get_destination_secret(ident: int, response: Response) -> dict[str, Any]:
        """Secret de assinatura do destino (``null`` se não há), o anterior enquanto valer e o
        estado do link de uso único."""
        response.headers["cache-control"] = "no-store"
        return signing.get(ident)

    @app.post("/v1/destinations/{ident}/secret", dependencies=admin, tags=["secrets"])
    def set_destination_secret(
        ident: int, who: Actor, response: Response, body: RotateBody | None = None
    ) -> dict[str, Any]:
        """Cria o secret do destino, ou o troca. Todos os envios que o padrão alcança, inclusive
        os pendentes, passam a levar também esta assinatura."""
        response.headers["cache-control"] = "no-store"
        body = body or RotateBody()
        grace = body.grace_seconds
        if grace is None:
            grace = settings.secret_rotation_grace_seconds
        return signing.set(ident, body.secret, grace, who)

    @app.delete(
        "/v1/destinations/{ident}/secret", dependencies=admin, status_code=204, tags=["secrets"]
    )
    def delete_destination_secret(ident: int, who: Actor) -> Response:
        """Os próximos envios saem só com a assinatura de cada chave."""
        signing.remove(ident, who)
        return Response(status_code=204)

    @app.post(
        "/v1/destinations/{ident}/secret/link",
        dependencies=admin,
        status_code=201,
        tags=["secrets"],
    )
    def create_secret_link(
        ident: int,
        who: Actor,
        request: Request,
        response: Response,
        body: SecretLinkBody | None = None,
    ) -> dict[str, Any]:
        """Link que mostra o secret ao cliente **uma única vez**, com as instruções. Substitui o
        anterior."""
        response.headers["cache-control"] = "no-store"
        data = signing.create_link(ident, (body or SecretLinkBody()).hours, who)
        base = settings.public_url or str(request.base_url).rstrip("/")
        # No fragmento: o navegador não o envia, então não fica em log de proxy nem de servidor.
        return {**data, "url": f"{base}/assinatura#{data['token']}"}

    @app.delete(
        "/v1/destinations/{ident}/secret/link",
        dependencies=admin,
        status_code=204,
        tags=["secrets"],
    )
    def revoke_secret_link(ident: int, who: Actor) -> Response:
        signing.revoke_link(ident, who)
        return Response(status_code=204)

    @app.post("/v1/destinations/{ident}/secret/check", dependencies=admin, tags=["secrets"])
    def check_destination_signature(ident: int, body: SignatureCheckBody) -> dict[str, Any]:
        """Confere a assinatura de um envio e diz o que está errado. Nada é gravado."""
        return signing.check(ident, body.headers, body.body, body.computed)

    @app.post("/v1/supervisors", dependencies=admin, status_code=201)
    def issue_supervisor(body: SupervisorSpec, who: Actor, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return supervisors_api.issue(body, who)

    @app.get("/v1/supervisors", dependencies=admin)
    def list_supervisors(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return {"items": supervisors_api.listing()}

    @app.delete("/v1/supervisors/{sid}", dependencies=admin, status_code=204)
    def revoke_supervisor(sid: int, who: Actor) -> Response:
        supervisors_api.revoke(sid, who)
        return Response(status_code=204)

    @app.get("/v1/operations/summary", dependencies=auth)
    def operations_summary(request: Request, response: Response) -> dict[str, Any]:
        identity = getattr(request.state, "supervisor", None)
        if not identity:
            raise HTTPException(403, "Use uma credencial de supervisão")
        response.headers["Cache-Control"] = "no-store"
        sid = identity["source_id"]
        diagnostics = services.alerts.diagnostics
        reports = diagnostics.reports() if sid is None else {sid: diagnostics.get(sid)}
        now = repo.clock.now_ms()
        return {
            "schema_version": 1,
            "service_version": __version__,
            "window_minutes": 15,
            "applications": [
                {"source_id": key, **safe_report(report, now)} for key, report in reports.items()
            ],
        }

    @app.get("/v1/operations/applications/{sid}", dependencies=auth)
    def operations_application(sid: int, request: Request, response: Response) -> dict[str, Any]:
        identity = getattr(request.state, "supervisor", None)
        if not identity or identity["source_id"] not in (None, sid):
            raise HTTPException(403, "Aplicação fora do escopo de supervisão")
        response.headers["Cache-Control"] = "no-store"
        diagnostics = services.alerts.diagnostics
        # Não invalidar o cache compartilhado em buscas globais por IDs inexistentes.
        report = (
            diagnostics.reports().get(sid)
            if identity["source_id"] is None
            else diagnostics.get(sid)
        )
        if report is None:
            raise HTTPException(404, "Aplicação ausente no diagnóstico")
        return {
            "schema_version": 1,
            "source_id": sid,
            **application_report(report, repo.clock.now_ms()),
            "flow": flow_metrics(repo, sid, report),
        }

    @app.get("/v1/operations/applications/{sid}/failures", dependencies=auth)
    def operations_failures(
        sid: Annotated[int, Path(ge=1, le=2147483647)], request: Request, response: Response
    ) -> dict[str, Any]:
        identity = getattr(request.state, "supervisor", None)
        if not identity or identity["source_id"] not in (None, sid):
            raise HTTPException(403, "Aplicação fora do escopo de supervisão")
        response.headers["Cache-Control"] = "no-store"
        return failure_report(repo, sid)

    @app.get("/v1/operations/infrastructure/{section}", dependencies=auth)
    def operations_infrastructure(
        section: Section, request: Request, response: Response
    ) -> dict[str, Any]:
        identity = getattr(request.state, "supervisor", None)
        if not identity or identity["source_id"] is not None:
            raise HTTPException(403, "Use uma credencial de supervisão global")
        response.headers["Cache-Control"] = "no-store"
        return infrastructure(services, section)

    @app.get("/v1/whoami", tags=["relatórios"])
    async def whoami(request: Request, authorization: Authorization) -> dict[str, Any]:
        """Papel, aplicação e capacidades do token, com identidade para auditoria.

        ``can_write`` é administração global; ``can_publish`` inclui publisher.
        """
        role = await token_role(authorization, request)
        return {
            "role": role,
            "actor": actor_of(authorization),
            "can_write": role == "admin",
            "source_id": request.state.supervisor["source_id"]
            if role == "supervisor"
            else source_id.get(),
            "source": getattr(request.state, "source", None),
            "can_publish": role in ("admin", "publisher"),
            "capabilities": {
                **(
                    {
                        "operations_summary": True,
                        "operations_application": True,
                        "operations_failures": True,
                        "operations_infrastructure": request.state.supervisor["source_id"] is None,
                    }
                    if role == "supervisor"
                    else {}
                ),
                "publish": role == "publisher" or (role == "admin" and source_id.get() == 1),
                "read": role in ("admin", "read", "publisher", "reader"),
                "manage_shares": role == "admin",
                "read_secrets": role == "admin",
                "run_smoke": role in ("admin", "read") and source_id.get() == 1,
                "run_smoke_with_url": role == "admin" and source_id.get() == 1,
                "manage_applications": role == "admin",
            },
            "global_access": role in ("admin", "read"),
        }

    @app.get("/v1/webhooks/{key}/secret", dependencies=admin, tags=["secrets"])
    def get_secret(key: KeyParam, response: Response) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        return repo.get_secret(key)

    @app.post("/v1/webhooks/{key}/secret/rotate", dependencies=admin, tags=["secrets"])
    def rotate_secret(
        key: KeyParam, response: Response, body: RotateBody | None = None
    ) -> dict[str, Any]:
        response.headers["cache-control"] = "no-store"
        body = body or RotateBody()
        grace = (
            body.grace_seconds
            if body.grace_seconds is not None
            else settings.secret_rotation_grace_seconds
        )
        return repo.rotate_secret(key, body.secret, grace)

    # ------------------------------------------------------------ observabilidade
    # Cache curto do resumo e dos alertas (STATS_CACHE_SECONDS): cada aba do painel pede os dois
    # a cada 10 s, e cada pedido agrega as tabelas.
    stats_cache = TtlCache(settings.stats_cache_seconds)

    @app.get("/v1/stats/summary", dependencies=auth, tags=["observabilidade"])
    def stats_summary(
        request: Request, window: Annotated[int, Query(ge=60, le=7 * 86_400)] = 3600
    ) -> dict[str, Any]:
        cached = stats_cache.get(
            ("summary", source_id.get(), window),
            lambda: services.stats.summary(window_seconds=window, scoped=True),
        )
        if hasattr(request.state, "source"):
            return {k: v for k, v in cached.items() if k not in ("workers", "db_size_bytes")}
        summary = dict(cached)  # o spool é do processo e barato: sempre atual
        if services.spool is not None:
            summary["spool"] = services.spool.stats()
        # D-72: só o processo que roda o worker (serve) sabe; com api e worker separados, None.
        worker = state["worker"]
        summary["degraded_hosts"] = None if worker is None else worker.hosts.snapshot()
        return summary

    @app.get("/v1/stats/groups", dependencies=auth, tags=["observabilidade"])
    def stats_groups(
        request: Request,
        f: Annotated[Filters, Depends(filters_dep)],
        by: Annotated[
            str,
            Query(
                description="host | event | status | situation | user_id | status_code | "
                "finish_reason | error_class | label:<nome>"
            ),
        ] = "host",
        sort: str = "pending",
        only_problems: bool = False,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> dict[str, Any]:
        data = services.stats.groups(by, f, limit=limit, sort=sort, only_problems=only_problems)
        out: dict[str, Any] = with_warnings(request, data)
        return out

    @app.get("/v1/alerts", dependencies=auth, tags=["observabilidade"])
    def list_alerts() -> dict[str, Any]:
        try:
            # Instantâneo compartilhado com o /metrics e a manutenção (STATS_CACHE_SECONDS).
            alerts = services.alerts.snapshot()
        except DB_ERRORS as exc:
            alerts = services.alerts.database_down(exc)  # sem cache: não depende do banco
        return {
            "status": "critical"
            if any(a.severity == "critical" for a in alerts)
            else ("warning" if alerts else "ok"),
            "alerts": [a.as_dict() for a in alerts],
        }

    @app.get("/v1/spool", dependencies=auth, tags=["observabilidade"])
    def spool_status(limit: Annotated[int, Query(ge=1, le=500)] = 50) -> dict[str, Any]:
        if services.spool is None:
            return {"enabled": False}
        return {
            "enabled": True,
            **services.spool.stats(),
            "process_pending": services.spool.pending,
            "rejected": services.spool.rejected(limit),
        }

    @app.get("/health", tags=["observabilidade"])
    async def health() -> dict[str, str]:
        # async: responde no laço de eventos, sem esperar vaga no pool de threads das rotas de
        # leitura (8 no SQLite). Atrás de leituras lentas levava 2,7 s, e o healthcheck do
        # contêiner dá 4 s.
        return {"status": "ok", "version": __version__}

    # Vagas próprias do /ready: ele toca o banco (ping e revisão), mas não espera atrás das
    # leituras lentas no pool das rotas. Duas bastam: monitores fazem uma chamada por vez.
    ready_limiter = anyio.CapacityLimiter(2)

    def ready_check() -> tuple[int, dict[str, Any]]:
        try:
            services.db.ping()
            current = current_revision(services.db)
            if "head" not in state:
                state["head"] = head_revision(services.db)
            head = state["head"]
        except Exception as exc:
            log.warning("ready: banco indisponível: %s", exc)
            if services.spool is not None:
                # Continua recebendo pedidos pelo spool: pronto, mas degradado.
                return 200, {"status": "degraded", "reason": "database", "accepting": "spool"}
            return 503, {"status": "unavailable", "reason": "database"}
        if current != head:
            return 503, {
                "status": "unavailable",
                "reason": "migrations",
                "current": current,
                "head": head,
            }
        if services.db.corrupted:
            # Uma parte do arquivo ainda responde ao ping, mas gravar ou ler pode falhar a
            # qualquer momento (D-86). Com o spool, os pedidos continuam sendo aceitos.
            spool = services.spool is not None
            return 200 if spool else 503, {
                "status": "degraded" if spool else "unavailable",
                "reason": "database_corrupt",
                **({"accepting": "spool"} if spool else {}),
            }
        return 200, {"status": "ready", "backend": services.db.dialect, "schema": current}

    @app.get("/ready", tags=["observabilidade"])
    async def ready() -> JSONResponse:
        """Pronto para receber pedidos. O SQLite só travado continua ``ready`` (os PUTs vão para
        o spool, D-04); o banco fora vira ``degraded`` com spool. ``503`` com ``worker_down``
        quando o worker do ``serve`` caiu e aguarda reinício (nada está sendo entregue)."""
        code, body = await anyio.to_thread.run_sync(ready_check, limiter=ready_limiter)
        worker_state = state["worker_state"]
        if worker_state is not None:
            body["worker"] = {"state": worker_state, "crashes": state["worker_crashes"]}
            if worker_state == "down":
                body["worker"]["error"] = state["worker_error"]
                body.update(status="unavailable", reason="worker_down")
                code = 503
        if services.spool is not None:
            body["spool_pending"] = services.spool.pending
        body["ingest_db_failure_at"] = state["ingest_db_failure_at"]
        return JSONResponse(body, status_code=code)

    @app.get(
        "/metrics", tags=["observabilidade"], dependencies=[] if settings.metrics_public else auth
    )
    async def metrics() -> Response:
        body = await anyio.to_thread.run_sync(generate_latest, services.metrics.registry)
        return Response(body, media_type=CONTENT_TYPE_LATEST)

    # ------------------------------------------------------------ painel compartilhado (D-44)
    shares = Shares(repo)
    install_access_log_filter()
    UserIdParam = Annotated[str, Path(min_length=1, max_length=255)]
    share_html = (
        resources.files("mensageiro").joinpath("dashboard/share.html").read_text(encoding="utf-8")
    )
    share_invalid_html = (
        resources.files("mensageiro")
        .joinpath("dashboard/share-invalid.html")
        .read_text(encoding="utf-8")
    )
    share_headers = {
        "cache-control": "no-store",
        "referrer-policy": "no-referrer",
        "x-content-type-options": "nosniff",
        "x-robots-tag": "noindex, nofollow",
    }

    share_limiter = RateLimiter(settings.share_rate_limit_per_minute)

    def share_limit(request: Request) -> None:
        """Limite por IP em /share/* (inclusive tokens inválidos)."""
        ip = bans.ip_of(request.scope)  # IP real atrás do proxy (D-48: limite por IP)
        allowed, retry_after = share_limiter.allow(ip)
        if not allowed:
            raise HTTPException(
                429,
                "muitas requisições; tente de novo em instantes",
                headers={**share_headers, "retry-after": str(retry_after)},
            )

    share_limited = [Depends(share_limit)]

    def share_url(request: Request, token: str) -> str:
        base = settings.public_url or str(request.base_url).rstrip("/")
        return f"{base}/share/{token}"

    @app.post(
        "/v1/shares/{user_id}",
        dependencies=admin,
        status_code=201,
        tags=["painel compartilhado"],
    )
    def create_share(
        user_id: UserIdParam, request: Request, response: Response, who: Actor
    ) -> dict[str, Any]:
        """Cria (ou substitui) o link do painel deste ``user_id``. O anterior para na hora."""
        response.headers["cache-control"] = "no-store"
        data = shares.create(user_id, who)
        shares.forget(Target("user_id", user_id))
        data["path"] = f"/share/{data['token']}"
        data["url"] = share_url(request, data["token"])
        return data

    @app.get("/v1/shares", dependencies=auth, tags=["painel compartilhado"])
    def list_shares() -> dict[str, Any]:
        """Clientes (``items``) e destinos (``destinations``) com link ativo, sem o token, que
        só aparece ao criar."""
        return {"items": shares.list(), "destinations": shares.list_destinations()}

    @app.delete(
        "/v1/shares/{user_id}",
        dependencies=admin,
        status_code=204,
        tags=["painel compartilhado"],
    )
    def revoke_share(user_id: UserIdParam, who: Actor) -> Response:
        shares.revoke(user_id, who)
        shares.forget(Target("user_id", user_id))
        return Response(status_code=204)

    @app.post(
        "/v1/destination-shares",
        dependencies=admin,
        status_code=201,
        tags=["painel compartilhado"],
    )
    def create_destination_share(
        body: DestinationShareBody, request: Request, response: Response, who: Actor
    ) -> dict[str, Any]:
        """Cria (ou substitui) o link do painel de um destino: host, URL ou padrão com ``*``.
        Mostra as entregas de **todos os clientes** para ele."""
        response.headers["cache-control"] = "no-store"
        data = shares.create_destination(body.pattern, who)
        shares.forget(Target("destination", data["pattern"]))
        data["path"] = f"/share/{data['token']}"
        data["url"] = share_url(request, data["token"])
        return data

    @app.delete(
        "/v1/destination-shares/{ident}",
        dependencies=admin,
        status_code=204,
        tags=["painel compartilhado"],
    )
    def revoke_destination_share(ident: int, who: Actor) -> Response:
        shares.revoke_destination(ident, who)
        return Response(status_code=204)

    # ------------------------------------------------------------ assinatura: página do cliente
    signing_html = (
        resources.files("mensageiro")
        .joinpath("dashboard/assinatura.html")
        .read_text(encoding="utf-8")
    )
    signing_guide = resources.files("mensageiro").joinpath("assinatura.md").read_text("utf-8")
    signing_guide = signing_guide.replace("{prazo}", f"{settings.timeout_seconds:g}")

    @app.get("/assinatura.md", include_in_schema=False)
    def signature_guide() -> PlainTextResponse:
        return PlainTextResponse(signing_guide, media_type="text/markdown")

    @app.get("/assinatura", include_in_schema=False)
    def signature_page() -> HTMLResponse:
        """Instruções e, com o token no fragmento, o secret do destino."""
        return HTMLResponse(
            signing_html,
            headers={
                **share_headers,
                "content-security-policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            },
        )

    @app.post("/assinatura/abrir", include_in_schema=False, dependencies=share_limited)
    def open_secret_link(
        body: LinkTokenBody, request: Request, response: Response
    ) -> dict[str, Any]:
        response.headers.update(share_headers)
        return signing.open_link(body.token, f"IP {bans.ip_of(request.scope)}")

    @app.post("/assinatura/conferir", include_in_schema=False, dependencies=share_limited)
    def check_by_link(body: LinkCheckBody, response: Response) -> dict[str, Any]:
        response.headers.update(share_headers)
        return signing.check_by_token(body.token, body.headers, body.body, body.computed)

    @app.get("/share/{token}", include_in_schema=False, dependencies=share_limited)
    def share_page(token: str) -> HTMLResponse:
        if shares.resolve(token) is None:
            return HTMLResponse(
                share_invalid_html,
                status_code=404,
                headers=share_headers,
            )
        return HTMLResponse(
            share_html,
            headers={
                **share_headers,
                "content-security-policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                f"frame-ancestors {settings.share_frame_ancestors}",
            },
        )

    @app.get("/share/{token}/data", include_in_schema=False, dependencies=share_limited)
    def share_data(token: str, response: Response) -> dict[str, Any]:
        target = shares.resolve(token)
        if target is None:
            raise HTTPException(404, "link inválido ou revogado")
        response.headers.update(share_headers)
        return shares.cached_view(target)

    # ------------------------------------------------------------ link de análise (D-74)
    analysis = services.analysis
    analysis_limiter = RateLimiter(settings.share_rate_limit_per_minute)
    if analysis is not None:
        # Destinos degradados (D-72): só este processo sabe, quando roda o worker (serve).
        analysis.degraded_hosts = lambda: (
            state["worker"].hosts.snapshot() if state["worker"] is not None else None
        )

    def analysis_guard(token: str, request: Request) -> None:
        """Limite por IP, token do dia e registro do acesso (sem o token no registro)."""
        ip = bans.ip_of(request.scope)
        allowed, retry_after = analysis_limiter.allow(ip)
        if not allowed:
            raise HTTPException(
                429,
                "muitas requisições; tente de novo em instantes",
                headers={**share_headers, "retry-after": str(retry_after)},
            )
        if analysis is None or not analysis.valid(token):
            raise HTTPException(404, "link inválido, vencido ou desligado", headers=share_headers)
        route = request.url.path.replace(token, "…")
        analysis.record_view(ip, request.headers.get("user-agent"), route)

    async def analysis_scope(token: str) -> None:
        match = re.fullmatch(r"anl_([1-9][0-9]{0,8})_[A-Za-z0-9_-]{32}", token)
        if match:
            source_id.set(int(match[1]))

    analysis_guarded = [Depends(analysis_scope), Depends(analysis_guard)]

    def analysis_base(request: Request, token: str) -> str:
        root = settings.public_url or str(request.base_url).rstrip("/")
        return f"{root}/analysis/{token}"

    Days = Annotated[int, Query(ge=1, le=MAX_DAYS)]

    @app.get(
        "/analysis/{token}/diagnostico.json", include_in_schema=False, dependencies=analysis_guarded
    )
    def diagnostic_json(response: Response) -> dict[str, Any]:
        response.headers.update(share_headers)
        return diagnosis()

    @app.get(
        "/analysis/{token}/diagnostico.md", include_in_schema=False, dependencies=analysis_guarded
    )
    def diagnostic_md() -> PlainTextResponse:
        return PlainTextResponse(
            markdown(diagnosis()), headers=share_headers, media_type="text/markdown"
        )

    @app.get("/analysis/{token}", include_in_schema=False, dependencies=analysis_guarded)
    def analysis_document(token: str, request: Request, dias: Days = 7) -> PlainTextResponse:
        assert analysis is not None
        text = analysis.document(analysis_base(request, token), dias)
        return PlainTextResponse(text, headers=share_headers)

    @app.get(
        "/analysis/{token}/resumo.json", include_in_schema=False, dependencies=analysis_guarded
    )
    def analysis_summary(token: str, response: Response, dias: Days = 7) -> dict[str, Any]:
        assert analysis is not None
        response.headers.update(share_headers)
        return analysis.summary(dias)

    @app.get(
        "/analysis/{token}/eventos.json", include_in_schema=False, dependencies=analysis_guarded
    )
    def analysis_events(
        token: str,
        request: Request,
        response: Response,
        tipo: Literal["tentativas", "revisoes", "chaves"] = "tentativas",
        dias: Days = 7,
        cursor: Annotated[int, Query(ge=0)] = 0,
        limite: Annotated[int, Query(ge=1, le=PAGE_MAX)] = PAGE_DEFAULT,
        corte: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
        destino: Annotated[str | None, Query(pattern=r"^destino-[0-9a-f]{8}$")] = None,
        cliente: Annotated[str | None, Query(pattern=r"^cliente-[0-9a-f]{8}$")] = None,
        chave: Annotated[str | None, Query(pattern=r"^chave-[0-9a-f]{12}$")] = None,
        classe: Annotated[str | None, Query(max_length=30)] = None,
    ) -> dict[str, Any]:
        assert analysis is not None and tipo in EVENT_KINDS
        response.headers.update(share_headers)
        if corte is not None and corte > repo.clock.now_ms() + 1:
            raise HTTPException(422, "corte não pode estar no futuro")
        if classe is not None and (classe not in CLASSES or tipo != "tentativas"):
            raise HTTPException(422, "classe válida exige tipo=tentativas")
        page = analysis.events(
            tipo,
            dias,
            cursor,
            limite,
            end=corte,
            destination=destino,
            client=cliente,
            key=chave,
            klass=classe,
        )
        nxt = page.pop("proximo_cursor")
        params = {
            "tipo": tipo,
            "dias": dias,
            "cursor": nxt,
            "limite": limite,
            "corte": page["corte"],
            "destino": destino,
            "cliente": cliente,
            "chave": chave,
            "classe": classe,
        }
        query = urlencode({k: v for k, v in params.items() if v is not None})
        page["proximo"] = (
            f"{analysis_base(request, token)}/eventos.json?{query}" if nxt is not None else None
        )
        return page

    @app.get(
        "/analysis/{token}/schema.json", include_in_schema=False, dependencies=analysis_guarded
    )
    def analysis_schema(token: str, response: Response) -> dict[str, Any]:
        response.headers.update(share_headers)
        return SCHEMA

    @app.get(
        "/analysis/{token}/compacto.md", include_in_schema=False, dependencies=analysis_guarded
    )
    def analysis_compact(token: str, request: Request, dias: Days = 7) -> PlainTextResponse:
        assert analysis is not None
        return PlainTextResponse(
            analysis.compact(analysis_base(request, token), dias), headers=share_headers
        )

    @app.get("/analysis/{token}/painel", include_in_schema=False, dependencies=analysis_guarded)
    def analysis_panel(token: str) -> HTMLResponse:
        html = resources.files("mensageiro").joinpath("dashboard/analysis.html").read_text("utf-8")
        return HTMLResponse(
            html,
            headers={
                **share_headers,
                "Content-Security-Policy": "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "frame-ancestors 'none'; base-uri 'none'",
            },
        )

    @app.get("/agents.md", include_in_schema=False)
    def agent_guide() -> PlainTextResponse:
        guide = resources.files("mensageiro").joinpath("agents.md").read_text("utf-8")
        return PlainTextResponse(guide)

    @app.get("/v1/analysis-link", dependencies=admin, tags=["link de análise"])
    def get_analysis_link(request: Request, response: Response) -> dict[str, Any]:
        """Link de análise de hoje (D-74), com quem já o abriu. Desligado: diz como ligar."""
        response.headers["cache-control"] = "no-store"
        if analysis is None:
            raise HTTPException(404, "link de análise indisponível")
        root = settings.public_url or str(request.base_url).rstrip("/")
        return analysis.link_info(root)

    @app.post("/v1/analysis-link/rotate", dependencies=admin, tags=["link de análise"])
    def rotate_analysis_link(request: Request, response: Response, who: Actor) -> dict[str, Any]:
        """Troca o link de hoje: o atual para na hora; o novo vale até a meia-noite UTC."""
        response.headers["cache-control"] = "no-store"
        if analysis is None or not analysis.enabled:
            raise HTTPException(409, "link de análise desligado (MENSAGEIRO_ANALYSIS_LINK)")
        analysis.rotate(who)
        root = settings.public_url or str(request.base_url).rstrip("/")
        return analysis.link_info(root)

    # ------------------------------------------------------------ testes em produção (D-45)
    class TestRunBody(BaseModel):
        model_config = ConfigDict(extra="forbid")
        user_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._\-]{1,64}$")

    @app.post("/v1/test-run", dependencies=admin, status_code=201, tags=["testes em produção"])
    async def test_run(who: Actor, body: TestRunBody | None = None) -> dict[str, Any]:
        """Cria cenários de teste (``test://``) sob um ``user_id`` de teste, para ver no painel."""
        if not settings.test_destinations:
            raise HTTPException(404, "destinos de teste desligados (MENSAGEIRO_TEST_DESTINATIONS)")
        user_id = (body.user_id if body else None) or settings.test_user_id
        run = run_id(repo.clock.now_ms())
        requests = scenario_requests(user_id, run)
        now = repo.clock.now_ms()
        outcomes = await ingest([(r, now) for r in requests])
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome
        await anyio.to_thread.run_sync(repo.audit, who, "test_run", user_id, len(requests), run)
        return test_run_summary(user_id, run, requests)

    # ------------------------------------------------------------ informações do servidor
    @app.get("/v1/info", dependencies=auth, tags=["observabilidade"])
    def info() -> dict[str, Any]:
        """Configuração relevante para integrações (sem segredos): versão, política de empate,
        códigos de sucesso, destinos de teste... O roteiro de adequação confere isto."""
        from ..worker import user_agent

        return {
            "version": __version__,
            "agent_guide": "/agents.md",
            "signature_guide": "/assinatura.md",
            "diagnosis": "/v1/reports/diagnosis",
            "applications": {
                "identity": "token",
                "roles": ["publisher", "reader", "ingest"],
                "self": "/v1/whoami",
                "efficiency": "/v1/reports/efficiency",
            },
            "openapi": "/openapi.json",
            "validation_path": "/v1/webhooks/{key}/validate",
            "analysis_schema_version": 1,
            "demo": settings.demo,
            "backend": services.db.dialect,
            # A corrupção rara do WAL só foi corrigida no SQLite 3.51.3 (D-88).
            "sqlite_version": sqlite3.sqlite_version if services.db.is_sqlite else None,
            "version_tie": settings.version_tie,
            "ordered_delivery": True,
            "success_status_codes": settings.success_status_codes,
            "user_agent": user_agent(settings.user_agent),
            "timeout_seconds": settings.timeout_seconds,
            "max_batch_items": settings.max_batch_items,
            "max_payload_bytes": settings.max_payload_bytes,
            "spool_enabled": services.spool is not None,
            "test_destinations": settings.test_destinations,
            "test_user_id": settings.test_user_id,
            # D-57: destino na rede interna é recusado; ALLOWED_HOSTS, se houver, vale junto.
            "block_private_destinations": settings.block_private_destinations,
            "allowed_hosts_restricted": bool(settings.allowed_hosts),
            "ingest_enabled": bool(settings.ingest_tokens),
            "auth_ban": {
                "max_failures": settings.auth_ban_max_failures,
                "window_seconds": settings.auth_ban_window_seconds,
                "client_ip_header": settings.client_ip_header,
            },
        }

    # ------------------------------------------------------------ banimentos (D-51)
    @app.get("/v1/bans", dependencies=auth, tags=["administração"])
    def list_bans() -> dict[str, Any]:
        """IPs banidos por token inválido (ficam até alguém remover) e IPs em observação
        (token errado na janela, ainda abaixo do limite; D-58)."""
        return {
            "items": bans.list(),
            "watching": bans.watching(),
            "enabled": bans.enabled,
            "max_failures": settings.auth_ban_max_failures,
            "window_seconds": settings.auth_ban_window_seconds,
        }

    @app.post("/v1/bans/{ip}", dependencies=admin, status_code=201, tags=["administração"])
    def ban(ip: Annotated[str, Path(min_length=1, max_length=64)], who: Actor) -> dict[str, str]:
        """Bane o IP agora (auditado), sem esperar o limite. Vale até alguém remover."""
        bans.ban(ip, who)  # ValueError -> 400
        return {"ip": ip, "status": "banned"}

    @app.delete("/v1/bans/{ip}", dependencies=admin, status_code=204, tags=["administração"])
    def unban(ip: Annotated[str, Path(min_length=1, max_length=64)], who: Actor) -> Response:
        """Remove o banimento (auditado) ou tira o IP da observação. Corrija o token do cliente
        antes, senão ele volta."""
        if not bans.unban(ip, who):
            raise HTTPException(404, "IP não está banido nem em observação")
        return Response(status_code=204)

    # ------------------------------------------------------------ smoke de produção (D-52)
    class SmokeBody(BaseModel):
        model_config = ConfigDict(extra="forbid")
        # Padrão: test://ok (sem rede). Uma URL real faz uma entrega de verdade (só token
        # completo): testa também a saída para a internet e o destino.
        url: str | None = Field(default=None, min_length=1, max_length=2048)
        timeout_seconds: float = Field(default=15.0, ge=1, le=60)

        @field_validator("url")
        @classmethod
        def _url_text(cls, value: str | None) -> str | None:
            return None if value is None else url_text(value)

    @app.post("/v1/smoke", tags=["testes em produção"])
    async def smoke(
        request: Request,
        authorization: Authorization,
        body: SmokeBody | None = None,
    ) -> JSONResponse:
        """Teste de ponta a ponta: grava um webhook sob o ``user_id`` de teste e espera a
        entrega (reserva, envio, gravação do resultado). ``200`` se entregou no prazo; ``503``
        com o passo que falhou (``database``, ``worker`` ou ``destination``)."""
        role = await token_role(authorization, request)
        body = body or SmokeBody()
        url = body.url or "test://ok"
        if body.url and role != "admin":
            raise PermissionDenied(
                "smoke com URL real exige token completo",
                "global_admin",
                "Use token global administrativo para smoke com URL explícita.",
            )
        if is_test_url(url) and not settings.test_destinations:
            raise HTTPException(404, "destinos de teste desligados (MENSAGEIRO_TEST_DESTINATIONS)")
        check_url(url)
        t0 = time.perf_counter()
        now = repo.clock.now_ms()
        key = f"{settings.test_user_id}:smoke-{run_id(now)}-{secrets.token_hex(3)}"
        timeout = min(body.timeout_seconds, settings.max_timeout_seconds)
        req = PutRequest(
            key=key,
            url=url,
            payload={"smoke": True, "key": key, "at": now, "version": __version__},
            user_id=settings.test_user_id,
            event="mensageiro.smoke",
            labels={"origem": "smoke"},
            delivery=DeliveryOverrides(
                retry_schedule=[max(settings.min_retry_interval, 5)],
                ttl_seconds=600,
                timeout_seconds=min(10.0, timeout, settings.max_timeout_seconds),
            ),
        )
        checks: dict[str, Any] = {"version": __version__, "key": key, "url": url}
        (outcome,) = await ingest([(req, now)])
        if isinstance(outcome, (Exception, Spooled)):
            checks.update(ok=False, failed="database", message="o banco não gravou o pedido")
            return JSONResponse(checks, status_code=503, headers={"Retry-After": "10"})
        checks["accepted_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        deadline = time.perf_counter() + timeout
        data: dict[str, Any] = {}
        while time.perf_counter() < deadline:
            data = await anyio.to_thread.run_sync(repo.get, key, 5)
            if data["status"] != "pending":
                break
            await asyncio.sleep(0.1)
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        checks.update(status=data.get("status"), attempts=data.get("attempts"), total_ms=elapsed)
        if data.get("status") == "delivered":
            checks.update(ok=True)
            return JSONResponse(checks)
        if not data.get("attempts"):
            failed, message = "worker", "nenhuma tentativa no prazo: worker parado ou atrasado"
        else:
            failed = "destination"
            message = f"destino não confirmou: {mask_urls(data.get('last_error') or '')}"
        checks.update(ok=False, failed=failed, message=message)
        return JSONResponse(checks, status_code=503, headers={"Retry-After": "10"})

    # ------------------------------------------------------------ dashboard
    dashboard_html = (
        resources.files("mensageiro").joinpath("dashboard/index.html").read_text(encoding="utf-8")
    )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/dashboard")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        # O painel já traz o ícone embutido; isto evita o 404 de quem pede o padrão.
        return Response(
            FAVICON_SVG,
            media_type="image/svg+xml",
            headers={"cache-control": "public, max-age=86400"},
        )

    @app.get("/dashboard", include_in_schema=False)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(
            dashboard_html,
            headers={
                "cache-control": "no-store",
                "content-security-policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
                "x-content-type-options": "nosniff",
                "referrer-policy": "no-referrer",
            },
        )

    return app


def app_from_env() -> FastAPI:
    """Fábrica usada pelo uvicorn com vários processos (``MENSAGEIRO_API_WORKERS``)."""
    import os
    import signal

    from .. import recycle
    from ..config import Settings
    from ..services import build_services

    settings = Settings()
    app = create_app(build_services(settings))
    # D-71: aqui o limite de requisições é do próprio uvicorn. O teto de RSS recicla com um
    # SIGTERM para si mesmo (o servidor deste processo sai em ordem) e o supervisor do uvicorn
    # sobe outro processo no lugar.
    recycler = recycle.Recycler(
        settings,
        app.state.metrics,
        lambda: os.kill(os.getpid(), signal.SIGTERM),
        app.state.recycle_blocker,
    )
    recycler.start_rss_watch()
    recycle.freeze_heap(settings)
    return app
