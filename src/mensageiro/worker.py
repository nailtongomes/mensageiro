"""Worker de entrega: reserva snapshots, envia POST assinado e registra o resultado atomicamente."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import secrets
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

import httpx

from . import __version__
from .guard import GuardedTransport
from .headers import delivery_headers
from .hosthealth import HostHealth, parse_retry_after
from .maintenance import Maintenance
from .metrics import Metrics
from .recycle import Recycler
from .repository import AttemptResult, Claim, Repository
from .spool import DB_ERRORS, db_down
from .testrun import delay_seconds, is_test_url, simulate

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10.0
# Threads do executor próprio do worker para o banco: reserva/devolução, gravação de resultados,
# heartbeat e manutenção rodam cada uma em sequência; o resto é folga. Fora do executor padrão
# do laço, que a resolução de nomes do httpx/anyio usa: DNS lento de um destino ocupava todas as
# threads e parava reserva e gravação de todos (Settings.db_pool_max_connections conta estas).
WORKER_DB_THREADS = 6
# Prazo para o corpo da resposta, depois do status (D-86). Numa falha espera um pouco mais: o
# trecho aparece no painel e ajuda a entender a recusa.
BODY_WAIT_SECONDS = 1.0
BODY_WAIT_FAILED_SECONDS = 3.0
BODY_DRAIN_BYTES = 64 * 1024

T = TypeVar("T")


def user_agent(configured: str) -> str:
    """D-38: sem "/" acrescenta a versão do mensageiro; com "/", usa exatamente o configurado."""
    return configured if "/" in configured else f"{configured}/{__version__}"


def _closed_while_idle(steps: list[str], exc: httpx.TransportError) -> bool:
    """O envio usou uma conexão já aberta, e ela caiu antes de qualquer resposta?"""
    if isinstance(exc, httpx.RemoteProtocolError) and "disconnected" not in str(exc):
        return False  # respondeu, mas fora do protocolo
    return (
        "http11.send_request_headers.started" in steps
        and "connection.connect_tcp.started" not in steps
    )


def backoff_delay(failures: int, maximum: float) -> float:
    """1s, 2s, 4s... até ``maximum``: falhas previsíveis do banco não viram laço apertado."""
    return float(min(maximum, 2 ** max(0, failures - 1)))


def _text(value: str | None) -> str | None:
    """Texto que vem do destino, pronto para o banco: o PostgreSQL recusa NUL (D-60)."""
    return value.replace("\x00", "\ufffd") if value and "\x00" in value else value


def _log_db_failure(what: str, exc: BaseException, delay: float) -> None:
    if isinstance(exc, DB_ERRORS):
        log.warning("%s: banco indisponível (%s); nova tentativa em %.0fs", what, exc, delay)
    else:
        log.error("%s: falha inesperada; nova tentativa em %.0fs", what, delay, exc_info=exc)


class Worker:
    def __init__(
        self,
        repo: Repository,
        maintenance: Maintenance,
        metrics: Metrics,
        mode: str = "worker",
        transport: httpx.AsyncBaseTransport | None = None,
        run_maintenance: bool = True,
        alerts_sync: Callable[[], object] | None = None,
        alerts_outage: Callable[[BaseException], object] | None = None,
        max_deliveries: int | None = None,
        recycler: Recycler | None = None,
    ) -> None:
        self.repo = repo
        self.settings = repo.settings
        self.maintenance = maintenance
        self.metrics = metrics
        self.mode = mode
        self.transport = transport
        self.run_maintenance = run_maintenance
        self.alerts_sync = alerts_sync
        self.alerts_outage = alerts_outage
        self.id = f"w_{secrets.token_hex(6)}"
        self.started_at = repo.clock.now_ms()
        self.wake = asyncio.Event()
        self._inflight: set[asyncio.Task[None]] = set()
        self._sending = 0  # envios HTTP em andamento (o resto do _inflight espera a gravação)
        self._host_counts: Counter[str] = Counter()
        # Reservas excedentes de um destino já no limite: esperam uma vaga desse destino em vez
        # de voltar ao banco e serem reservadas de novo no ciclo seguinte.
        self._parked: dict[str, deque[Claim]] = {}
        self._parked_count = 0
        s = self.settings
        # D-72: destinos com falha seguida do servidor recebem um envio por vez, com recuo.
        self.hosts = HostHealth(
            s.host_degrade_after,
            s.host_backoff_seconds,
            s.host_backoff_max_seconds,
            s.degraded_hosts_share,
            s.concurrency,
            s.per_host_concurrency,
        )
        self._stop = asyncio.Event()
        # Resultados aguardando gravação: a escritora grava tudo o que acumulou numa transação.
        self._results: list[tuple[Claim, AttemptResult, asyncio.Future[str]]] = []
        self._results_ready = asyncio.Event()
        self._claim_failures = 0
        # Entregas com resultado ainda não gravado (id -> quantas). Ficam fora da reserva: com a
        # gravação em backoff a reserva expira, e reservar de novo reenviaria o que já deu certo.
        self._unrecorded: Counter[int] = Counter()
        self._db_executor: ThreadPoolExecutor | None = None
        self._fresh: httpx.AsyncClient | None = None  # criado na primeira conexão velha (D-88)
        # Modo worker (D-71): recicla o processo depois de N tentativas gravadas. No serve o
        # worker recicla junto com a API (None aqui).
        self.max_deliveries = max_deliveries
        self.recycler = recycler
        self.attempts_recorded = 0

    def notify(self) -> None:
        """Acorda o loop (chamado pela API no modo ``serve`` após um PUT)."""
        self.wake.set()

    def retry_hosts(self, host: str | None = None) -> None:
        """Retry manual (D-72): esquece a falha de ``host`` (ou de todos) para testar já."""
        self.hosts.reset(host)
        self.metrics.degraded_hosts.set(self.hosts.degraded_total)

    def stop(self) -> None:
        self._stop.set()
        self.wake.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def in_flight(self) -> int:
        return len(self._inflight)

    @property
    def db_failing(self) -> bool:
        """A última reserva falhou por causa do banco (adia a reciclagem, D-71)."""
        return self._claim_failures > 0

    async def _db(self, fn: Callable[..., T], *args: Any) -> T:
        """Chamada bloqueante ao banco no executor próprio do worker."""
        if self._db_executor is None:
            self._db_executor = ThreadPoolExecutor(
                max_workers=WORKER_DB_THREADS, thread_name_prefix="mensageiro-worker-db"
            )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._db_executor, functools.partial(fn, *args))

    async def _check_keys(self) -> None:
        """Na partida: avisa se pendentes não decifram com as chaves configuradas. Não impede
        a partida; essas entregas viram expired:undecryptable quando forem reservadas."""
        try:
            bad = await self._db(self.repo.undecryptable_sample)
        except Exception as exc:
            log.warning("conferência das chaves de criptografia não rodou: %s", exc)
            return
        if bad:
            log.error(
                "%d entregas pendentes da amostra não decifram com MENSAGEIRO_ENCRYPTION_KEYS: "
                "a chave delas foi removida ou trocada. Elas serão encerradas como "
                "expired:undecryptable; restaure a chave e use /retry.",
                bad,
            )

    def http_client(self, reuse: bool = True) -> httpx.AsyncClient:
        """Cliente dos envios (também o do teste de um destino pela API, D-82). Com ``reuse``
        desligado, cada envio abre a própria conexão."""
        s = self.settings
        limits = httpx.Limits(
            max_connections=s.concurrency,
            max_keepalive_connections=s.concurrency if reuse else 0,
        )
        transport = self.transport
        if transport is None and s.block_private_destinations:
            transport = GuardedTransport(limits)  # D-57: confere o IP resolvido no envio
        return httpx.AsyncClient(
            limits=limits,
            follow_redirects=False,
            transport=transport,
            # identity: a resposta de erro fica legível no painel (gzip virava lixo e trazia NUL).
            headers={"user-agent": user_agent(s.user_agent), "accept-encoding": "identity"},
        )

    async def run(self) -> None:
        s = self.settings
        async with self.http_client() as client:
            writer = asyncio.create_task(self._result_writer())
            background = [asyncio.create_task(self._heartbeat_loop())]
            if self.run_maintenance:
                background.append(asyncio.create_task(self._maintenance_loop()))
            log.info("worker %s iniciado (concorrência %d)", self.id, s.concurrency)
            try:
                await self._check_keys()
                await self._run_watched(client, [writer, *background])
            finally:
                if writer.done():
                    # Ninguém mais grava: quem espera o resultado não pode segurar o dreno. A
                    # reserva expira e a entrega é refeita com o mesmo webhook-id (D-06).
                    self._fail_results(RuntimeError("gravador de resultados parado"))
                await self._drain()
                writer.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await writer
                for task in background:
                    task.cancel()
                for task in background:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                if self._fresh is not None:
                    await self._fresh.aclose()
                    self._fresh = None
                with contextlib.suppress(Exception):
                    await self._db(self.maintenance.unregister, self.id)
                if self._db_executor is not None:
                    # Não espera: uma chamada presa no banco não segura o desligamento.
                    self._db_executor.shutdown(wait=False, cancel_futures=True)
                    self._db_executor = None
                log.info("worker %s finalizado", self.id)

    async def _run_watched(
        self, client: httpx.AsyncClient, tasks: list[asyncio.Task[None]]
    ) -> None:
        """Roda o laço de entregas junto com as tarefas de apoio (gravação, heartbeat,
        manutenção). Nenhuma delas termina sozinha: se uma parar, o worker inteiro cai e quem o
        supervisiona sobe outro (D-86). Antes, sem o gravador, as entregas paravam em silêncio
        com o worker constando como ativo."""
        loop = asyncio.create_task(self._loop(client))
        try:
            done, _ = await asyncio.wait({loop, *tasks}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await loop
            raise
        if loop in done:
            await loop
            return
        dead = next(iter(done))
        self.stop()  # sai do laço de forma ordenada, sem abandonar uma reserva pela metade
        with contextlib.suppress(Exception):
            await loop
        cause = None if dead.cancelled() else dead.exception()
        name = getattr(dead.get_coro(), "__name__", "tarefa")
        raise RuntimeError(f"{name} parou: {cause or 'terminou sozinha'}") from cause

    def _fail_results(self, exc: Exception) -> None:
        batch, self._results = self._results, []
        for _, _, fut in batch:
            if not fut.done():
                fut.set_exception(exc)

    async def _loop(self, client: httpx.AsyncClient) -> None:
        s = self.settings
        # Parado: a última reserva não trouxe nada e não há envio em andamento nem reserva
        # estacionada. Só aí a próxima volta confere com uma leitura antes de reservar; com
        # envios em andamento (ex.: destino saturado fora da reserva) a reserva segue direta.
        idle = False
        while not self._stop.is_set():
            await self._unpark(client)
            # Estacionadas só seguram reserva, não vaga de envio: não descontam da concorrência.
            # Senão um destino saturado (envios + fila local) ocupa todas as vagas e os outros
            # destinos esperam: o oposto do isolamento por destino.
            # A concorrência limita envios HTTP. Quem já recebeu a resposta e só espera a
            # gravação do resultado (lock de escrita disputado com a ingestão) não segura vaga
            # de envio; o total em memória fica limitado ao dobro.
            free = min(s.concurrency - self._sending, 2 * s.concurrency - len(self._inflight))
            claimed = 0
            # Limpa o aviso ANTES de reservar: um PUT que chegar durante a reserva deixa o aviso
            # aceso e o loop não dorme (antes, o clear depois da reserva podia apagá-lo).
            self.wake.clear()
            if free > 0:
                now = self.repo.clock.now_ms()
                if self.hosts.forget_idle(now):
                    self.metrics.degraded_hosts.set(self.hosts.degraded_total)
                # Destino com envios e fila local cheios não entra na reserva, nem o degradado
                # que ainda não tem vez (D-72): as entregas dele esperam no banco, sem gastar
                # tentativa, e as dos outros destinos passam.
                saturated = {
                    h
                    for h, c in self._host_counts.items()
                    if c + len(self._parked.get(h, ())) >= 2 * s.per_host_concurrency
                }
                saturated |= self.hosts.exclusions(now, self._host_counts)
                if idle and not await self._has_due(saturated):
                    # Nada vencido: sem a transação de escrita da reserva. Um PUT acorda o
                    # laço (wake) e a próxima volta já vê a linha nova.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.wake.wait(), timeout=s.poll_interval)
                    continue
                try:
                    claims = await self._db(
                        self.repo.claim, min(free, s.claim_batch), saturated, set(self._unrecorded)
                    )
                    self._claim_failures = 0
                except Exception as exc:
                    self._claim_failures += 1
                    self.metrics.db_errors.labels(operation="claim").inc()
                    delay = backoff_delay(self._claim_failures, s.db_retry_max_seconds)
                    _log_db_failure("reserva de entregas", exc, delay)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    continue
                claimed = len(claims)
                idle = not claims and not self._inflight and not self._parked_count
                overflow: list[Claim] = []
                for claim in claims:
                    host = claim.url_host
                    if s.test_destinations and is_test_url(claim.url):
                        self.hosts.trust(host, now)  # sem rede (D-45): fora da conta
                    if self.hosts.room(host, now, self._host_counts):
                        self._start(client, claim)
                    elif self.hosts.restricted(host):
                        overflow.append(claim)  # volta ao banco: destino novo ou com recuo
                    elif len(self._parked.get(host, ())) < s.per_host_concurrency:
                        self._parked.setdefault(host, deque()).append(claim)
                        self._parked_count += 1
                    else:
                        overflow.append(claim)
                if overflow:
                    await self._release(overflow)
            if claimed and claimed >= min(free, s.claim_batch):
                await asyncio.sleep(0)  # ainda há trabalho: continua sem esperar
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), timeout=s.poll_interval)

    async def _has_due(self, saturated: set[str]) -> bool:
        """Leitura barata antes da reserva. Na dúvida (erro), reserva: o tratamento de falha do
        banco (backoff, métrica) fica num lugar só."""
        try:
            return await self._db(self.repo.has_due, saturated, set(self._unrecorded))
        except Exception:
            return True

    async def _unpark(self, client: httpx.AsyncClient) -> None:
        """Inicia reservas estacionadas cujo destino ganhou vaga; devolve as de reserva curta."""
        if not self._parked_count:
            return
        now = self.repo.clock.now_ms()
        stale: list[Claim] = []
        for host in list(self._parked):
            queue = self._parked[host]
            while queue and self.hosts.room(host, now, self._host_counts):
                claim = queue.popleft()
                self._parked_count -= 1
                # Só envia se a reserva ainda cobre um envio inteiro; senão, devolve.
                if claim.lease_expires_at - now > claim.policy.timeout_seconds * 1000 + 1000:
                    self._start(client, claim)
                else:
                    stale.append(claim)
            if queue and self.hosts.restricted(host):
                # Destino que passou a falhar (D-72): a fila local volta ao banco.
                stale.extend(queue)
                self._parked_count -= len(queue)
                queue.clear()
            if not queue:
                del self._parked[host]
        if stale:
            await self._release(stale)

    async def _release(self, claims: list[Claim]) -> None:
        try:
            await self._db(self.repo.release_many, claims)
        except Exception:
            log.exception("falha ao devolver reservas")  # a reserva expira sozinha

    def _start(self, client: httpx.AsyncClient, claim: Claim) -> None:
        self._host_counts[claim.url_host] += 1
        self._sending += 1
        task = asyncio.create_task(self._deliver(client, claim))
        self._inflight.add(task)

        def _done(t: asyncio.Task[None]) -> None:
            self._inflight.discard(t)
            self.wake.set()

        task.add_done_callback(_done)

    def _send_done(self, host: str) -> None:
        self._sending -= 1
        self._host_counts[host] -= 1
        if self._host_counts[host] <= 0:
            del self._host_counts[host]
        self.wake.set()

    async def _deliver(self, client: httpx.AsyncClient, claim: Claim) -> None:
        # As vagas (do destino e da concorrência) valem para o envio HTTP, não para a gravação
        # do resultado: soltar logo que a resposta chega evita que a espera pelo banco (lock de
        # escrita do SQLite disputado com a ingestão) segure vagas de envio.
        try:
            result = await self.send(client, claim)
        finally:
            self._send_done(claim.url_host)
        # Antes de qualquer espera: daqui até a gravação, a reserva não pode pegar esta entrega
        # de novo, nem que o prazo dela vença.
        self._unrecorded[claim.id] += 1
        try:
            outcome = await self._settle(claim, result)
        finally:
            self._unrecorded[claim.id] -= 1
            if self._unrecorded[claim.id] <= 0:
                del self._unrecorded[claim.id]
        # Só depois de gravar: antecipar a fila do destino que voltou (D-86) espera o banco, e o
        # resultado de uma entrega já confirmada não pode esperar por isso.
        now = self.repo.clock.now_ms()
        if self.hosts.take_recovery(claim.url_host, now):
            await self._advance_host(claim.url_host)
        if outcome is None:
            return
        self.metrics.deliveries.labels(outcome=outcome).inc()
        self.metrics.delivery_duration.observe(result.duration_ms / 1000)
        self.attempts_recorded += 1
        limit = self.max_deliveries
        if limit is not None and self.attempts_recorded >= limit and self.recycler is not None:
            self.recycler.request(
                "deliveries", f"reciclando o processo após {self.attempts_recorded} entregas"
            )
        if outcome != "delivered":
            log.info(
                "entrega %s rev=%d tentativa=%d -> %s (%s)",
                claim.key,
                claim.revision,
                claim.attempts + 1,
                outcome,
                result.error or result.status_code,
            )

    async def _settle(self, claim: Claim, result: AttemptResult) -> str | None:
        """Atualiza a saúde do destino e espera a gravação do resultado. ``None``: não gravou."""
        if not (self.settings.test_destinations and is_test_url(claim.url)):
            # Antes de enfileirar o resultado: a chave ainda está reservada e o reagendamento do
            # destino (D-72) não a alcança; ela segue a própria agenda. Só falha faz espera aqui.
            await self._observe_host(claim, result)
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._results.append((claim, result, future))
        self._results_ready.set()
        try:
            return await future
        except Exception:
            # A reserva expira sozinha e a entrega é tentada de novo (at-least-once).
            log.exception("falha ao registrar resultado de %s", claim.key)
            return None

    async def _observe_host(self, claim: Claim, result: AttemptResult) -> None:
        """Atualiza a saúde do destino (D-72). Degradado: as pendentes dele vão para o fim do
        recuo no banco, para não ficarem na frente das outras (nem depois de reiniciar)."""
        now = self.repo.clock.now_ms()
        until = self.hosts.observe(
            claim.url_host, result.status_code, result.success, now, result.retry_after
        )
        self.metrics.degraded_hosts.set(self.hosts.degraded_total)
        if until is None:
            return
        try:
            outage = self.hosts.outage_ms(claim.url_host, now)
            await self._db(self.repo.defer_host, claim.url_host, until, outage)
        except Exception as exc:  # só adianta: sem ele, a reserva pula o destino em memória
            log.warning("falha ao reagendar as entregas de %s: %s", claim.url_host, exc)

    async def _advance_host(self, host: str) -> None:
        """O destino voltou (D-86): as entregas que esperavam horas pela agenda saem agora."""
        try:
            moved = await self._db(self.repo.advance_host, host)
        except Exception as exc:  # só adianta: sem ele, cada chave segue a própria agenda
            log.warning("falha ao antecipar as entregas de %s: %s", host, exc)
            return
        if moved:
            log.info("destino %s voltou: %d entregas antecipadas", host, moved)
            self.wake.set()

    async def _result_writer(self, max_batch: int = 256) -> None:
        """Grava resultados em lote: uma transação para tudo o que chegou desde a última."""
        while True:
            await self._results_ready.wait()
            self._results_ready.clear()
            while self._results:
                batch, self._results = self._results[:max_batch], self._results[max_batch:]
                try:
                    outcomes = await self._write_with_backoff(batch)
                    if outcomes is None:
                        continue
                    for (_, _, fut), outcome in zip(batch, outcomes, strict=True):
                        if not fut.done():
                            fut.set_result(outcome)
                except Exception as exc:
                    # Defeito inesperado: só este lote é refeito; a gravação continua (D-86).
                    log.exception("gravação de %d resultados: falha inesperada", len(batch))
                    for _, _, fut in batch:
                        if not fut.done():
                            fut.set_exception(exc)

    async def _write_with_backoff(
        self, batch: list[tuple[Claim, AttemptResult, asyncio.Future[str]]]
    ) -> list[str] | None:
        """Grava o lote; com o banco fora, tenta de novo com backoff em vez de perder o resultado.

        Gravar tarde é seguro: a comparação usa o token da reserva, que só muda se outro worker
        reservar a chave de novo (aí o resultado vira ``superseded``). Desistir significa
        reenviar depois com o mesmo ``webhook-id``, que o destinatário deduplica.
        """
        failures = 0
        while True:
            try:
                return await self._db(self.repo.record_attempts, [(c, r) for c, r, _ in batch])
            except Exception as exc:
                failures += 1
                self.metrics.db_errors.labels(operation="record_attempts").inc()
                if not db_down(exc) and len(batch) > 1:
                    # D-60: um resultado que o banco recusa não pode segurar os outros.
                    log.warning("gravação de %d resultados falhou (%s); um a um", len(batch), exc)
                    for item in batch:
                        one = await self._write_with_backoff([item])
                        if one is not None and not item[2].done():
                            item[2].set_result(one[0])
                    return None  # cada futuro já recebeu o seu resultado ou erro
                give_up = failures >= 3 and (self._stop.is_set() or not db_down(exc))
                if give_up:
                    for _, _, fut in batch:
                        if not fut.done():
                            fut.set_exception(exc)
                    return None
                delay = backoff_delay(failures, self.settings.db_retry_max_seconds)
                _log_db_failure(f"gravação de {len(batch)} resultados", exc, delay)
                await asyncio.sleep(delay)

    async def send(self, client: httpx.AsyncClient, claim: Claim) -> AttemptResult:
        if self.settings.test_destinations and is_test_url(claim.url):
            started = self.repo.clock.now_ms()
            wait = delay_seconds(claim.url)  # test://delay/<ms>: espera de verdade
            if wait:
                await asyncio.sleep(min(wait, claim.policy.timeout_seconds))
            return simulate(claim, started)  # D-45: sem rede
        headers = delivery_headers(
            secrets=claim.secrets,
            message_id=claim.message_id,
            timestamp=int(time.time()),
            body=claim.body,
            key=claim.key,
            revision=claim.revision,
            attempt=claim.attempts + 1,
            source_version=claim.source_version,
            replay_of_revision=claim.replay_of_revision,
            event=claim.event,
            extra=claim.extra_headers,
        )
        # Authorization cadastrado para o destino vale mais que o usuario:senha@ da URL, que o
        # httpx aplicaria por cima (D-82).
        auth: Any = httpx.USE_CLIENT_DEFAULT
        if any(name.lower() == "authorization" for name in claim.extra_headers):
            auth = httpx.Auth()

        started_at = self.repo.clock.now_ms()
        t0 = time.perf_counter()
        status_code: int | None = None
        error: str | None = None
        excerpt: str | None = None
        response_location: str | None = None
        retry_after: str | None = None
        timeout = claim.policy.timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                async with self._post(
                    client,
                    claim.url,
                    content=claim.body,
                    headers=headers,
                    timeout=timeout,
                    auth=auth,
                ) as response:
                    status_code = response.status_code
                    response_location = response.headers.get("location")
                    if status_code in (429, 503):
                        retry_after = response.headers.get("retry-after")
                    success = status_code in claim.policy.success_status_codes
                    excerpt = await self._read_body(response, success)
        except TimeoutError:
            error = f"timeout após {timeout:g}s"
        except httpx.TimeoutException as exc:
            error = f"timeout: {type(exc).__name__}"
        except httpx.HTTPError as exc:
            error = f"{type(exc).__name__}: {exc}"[:500]
        except Exception as exc:  # nunca derruba o worker por um destino
            error = f"{type(exc).__name__}: {exc}"[:500]
        duration_ms = int((time.perf_counter() - t0) * 1000)
        success = status_code is not None and status_code in claim.policy.success_status_codes
        if status_code is not None and not success:
            error = f"HTTP {status_code}"
            if 300 <= status_code < 400:
                # D-07: redirecionamento não é seguido. Diz para onde ia, para o painel mostrar
                # a causa (ex.: http:// que redireciona para https://).
                location = (response_location or "")[:300]
                error += f": redirecionamento não seguido (D-07) para {location or '?'}"
        if success:
            excerpt = error = None  # só guardamos resposta de falhas
        return AttemptResult(
            started_at=started_at,
            duration_ms=duration_ms,
            status_code=status_code,
            success=success,
            error=_text(error),
            response_excerpt=_text(excerpt),
            retry_after=parse_retry_after(retry_after, time.time()) if retry_after else None,
        )

    @contextlib.asynccontextmanager
    async def _post(
        self, client: httpx.AsyncClient, url: str, *, auth: Any, **request: Any
    ) -> AsyncIterator[httpx.Response]:
        """Um ``POST``. Se saiu por uma conexão reaproveitada que o destino fechou sem responder,
        repete uma vez, na hora, em conexão nova (D-88). O destino estava no ar: antes, isso
        contava como falha, esperava 1 minuto e o deixava degradado. É o mesmo ``webhook-id``,
        dentro do mesmo prazo."""
        steps: list[str] = []

        async def trace(name: str, _info: Any) -> None:
            steps.append(name)

        post = client.build_request("POST", url, extensions={"trace": trace}, **request)
        try:
            response = await client.send(post, auth=auth, stream=True)
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
            if not _closed_while_idle(steps, exc):
                raise
            if self._fresh is None:
                self._fresh = self.http_client(reuse=False)
            post = self._fresh.build_request("POST", url, **request)
            response = await self._fresh.send(post, auth=auth, stream=True)
        try:
            yield response
        finally:
            await response.aclose()

    async def _read_body(self, response: httpx.Response, success: bool) -> str | None:
        """Lê o corpo e devolve o trecho a guardar. O status já decidiu o resultado: o corpo tem
        um prazo curto (``BODY_WAIT_SECONDS``), e um destino que confirma e demora a terminar a
        resposta não segura a vaga até o timeout (D-86). Lido até o fim, a conexão volta para o
        pool; passou do prazo ou de ``BODY_DRAIN_BYTES``, ela é fechada."""
        limit = self.settings.response_excerpt_bytes
        kept = bytearray()
        size = 0
        with contextlib.suppress(TimeoutError, httpx.HTTPError):
            async with asyncio.timeout(BODY_WAIT_SECONDS if success else BODY_WAIT_FAILED_SECONDS):
                async for chunk in response.aiter_raw():
                    size += len(chunk)
                    if len(kept) < limit:
                        kept += chunk[: limit - len(kept)]
                    if size >= max(limit, BODY_DRAIN_BYTES):
                        break
        return kept.decode("utf-8", errors="replace") if kept else None

    async def _drain(self) -> None:
        if self._parked_count:
            parked = [c for q in self._parked.values() for c in q]
            self._parked.clear()
            self._parked_count = 0
            await self._release(parked)
        if not self._inflight:
            return
        log.info("aguardando %d entregas em trânsito", len(self._inflight))
        _, pending = await asyncio.wait(
            set(self._inflight), timeout=self.settings.shutdown_grace_seconds
        )
        for task in pending:
            task.cancel()  # a reserva expira e outra tentativa acontece depois

    async def _heartbeat_loop(self) -> None:
        while True:
            try:
                await self._db(
                    self.maintenance.heartbeat,
                    self.id,
                    self.mode,
                    len(self._inflight),
                    self.started_at,
                )
            except Exception as exc:
                self.metrics.db_errors.labels(operation="heartbeat").inc()
                _log_db_failure("heartbeat", exc, HEARTBEAT_SECONDS)
            await asyncio.sleep(HEARTBEAT_SECONDS)

    async def _maintenance_loop(self) -> None:
        await asyncio.sleep(1)
        while True:
            try:
                result = await self._db(self.maintenance.run_once)
                if result.get("errors"):
                    self.metrics.db_errors.labels(operation="maintenance").inc()
                for kind, value in result.items():
                    if isinstance(value, int) and value:
                        self.metrics.maintenance_runs.labels(kind=kind).inc(value)
                if self.alerts_sync is not None and not result.get("skipped"):
                    await self._db(self.alerts_sync)
            except Exception as exc:
                self.metrics.db_errors.labels(operation="maintenance").inc()
                _log_db_failure("manutenção", exc, self.settings.maintenance_interval)
                if self.alerts_outage is not None and db_down(exc):
                    try:  # notifica o banco fora sem depender do banco
                        await self._db(self.alerts_outage, exc)
                    except Exception:
                        log.exception("falha ao notificar banco indisponível")
            await asyncio.sleep(self.settings.maintenance_interval)
