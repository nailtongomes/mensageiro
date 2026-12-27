"""Ingestão de PUTs com commit em grupo (D-35).

As rotas de PUT são ``async``: validam o pedido no laço de eventos e entregam o trabalho de banco
a um escritor dedicado (thread própria, fora do pool das rotas de leitura). O escritor pega tudo
o que chegou enquanto a transação anterior gravava e aplica numa transação só (``put_many``).

- Sem disputa (um PUT por vez), o lote tem um item: nenhuma espera artificial.
- Em rajada, N PUTs viram poucas transações em vez de N transações disputando o lock de escrita.
- A semântica de cada item não muda: ``_put`` valida a regra (409/400) antes de escrever, então
  um conflito vale só para o item; os demais do lote seguem.
- Banco travado ou fora do ar: o lote inteiro vai para o spool, em ordem e num ``fsync``.
- Spool com pendências deste processo: o lote vai para o spool atrás delas (ordem preservada).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.exc import DataError

from .repository import PutRequest, PutResult, ServiceError, Unavailable
from .spool import SpoolFull, db_down

if TYPE_CHECKING:
    from .metrics import Metrics
    from .repository import Repository
    from .spool import Spool

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spooled:
    """Aceito pelo spool local (``202``): a revisão só existe depois da consolidação."""

    key: str
    source_version: int | None


# Resultado de um item: aplicado, no spool, recusado pela regra (409/400/503) ou erro inesperado.
Outcome = PutResult | Spooled | Exception
Item = tuple[PutRequest, int]  # (pedido, instante de recebimento em ms)


class _Job:
    __slots__ = ("future", "items")

    def __init__(self, items: list[Item], future: asyncio.Future[list[Outcome]]) -> None:
        self.items = items
        self.future = future


class Ingestor:
    def __init__(
        self,
        repo: Repository,
        spool: Spool | None,
        metrics: Metrics,
        *,
        max_batch: int,
        writers: int,
    ) -> None:
        self.repo = repo
        self.spool = spool
        self.metrics = metrics
        self.max_batch = max(1, max_batch)
        self.writers = max(1, writers)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[_Job] | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._executor: ThreadPoolExecutor | None = None

    # ------------------------------------------------------------ API
    async def submit(self, items: list[Item]) -> list[Outcome]:
        """Enfileira os itens (na ordem) e espera o resultado de cada um.

        Listas grandes (rota de lote) são quebradas em pedaços de ``max_batch``: cada pedaço é
        uma transação, e PUTs avulsos que chegarem no meio não esperam o lote inteiro. Os
        pedaços de uma chamada vão um depois do outro: com vários escritores (PostgreSQL), uma
        chave repetida em pedaços diferentes ainda é aplicada na ordem da lista.
        """
        if not items:
            return []
        queue = self._ensure_started()
        loop = asyncio.get_running_loop()
        out: list[Outcome] = []
        for start in range(0, len(items), self.max_batch):
            future: asyncio.Future[list[Outcome]] = loop.create_future()
            queue.put_nowait(_Job(items[start : start + self.max_batch], future))
            self.metrics.ingest_queue.set(queue.qsize())
            out.extend(await future)
        return out

    async def aclose(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - laço de outro event loop já encerrado
                log.debug("escritor de ingestão encerrado com erro", exc_info=True)
        self._loop = None
        self._queue = None
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    # ------------------------------------------------------------ escritor
    def _ensure_started(self) -> asyncio.Queue[_Job]:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._queue is None:
            # Primeiro uso (ou outro event loop, como em testes): escritores novos neste loop.
            self._loop = loop
            self._queue = asyncio.Queue()
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self.writers, thread_name_prefix="mensageiro-ingest"
                )
            self._tasks = [loop.create_task(self._writer(self._queue)) for _ in range(self.writers)]
        return self._queue

    async def _writer(self, queue: asyncio.Queue[_Job]) -> None:
        loop = asyncio.get_running_loop()
        while True:
            jobs = [await queue.get()]
            size = len(jobs[0].items)
            # Junta o que já está esperando, sem esperar mais ninguém.
            while size < self.max_batch and not queue.empty():
                job = queue.get_nowait()
                jobs.append(job)
                size += len(job.items)
            self.metrics.ingest_queue.set(queue.qsize())
            items = [item for job in jobs for item in job.items]
            self.metrics.ingest_batch.observe(len(items))
            try:
                assert self._executor is not None
                outcomes = await loop.run_in_executor(self._executor, self.apply, items)
            except asyncio.CancelledError:
                for job in jobs:
                    if not job.future.done():
                        job.future.set_exception(Unavailable("serviço encerrando"))
                raise
            except Exception as exc:  # pragma: no cover - apply já converte erros por item
                outcomes = [exc] * len(items)
            pos = 0
            for job in jobs:
                n = len(job.items)
                if not job.future.done():  # cliente desistiu: o resultado já está gravado
                    job.future.set_result(outcomes[pos : pos + n])
                pos += n

    # ------------------------------------------------------------ banco (thread do escritor)
    def apply(self, items: list[Item]) -> list[Outcome]:
        """Aplica os itens numa transação; com o banco indisponível, grava todos no spool."""
        spool = self.spool
        if spool is not None and spool.pending:
            # Há pedidos deste processo no spool: estes vão atrás deles, preservando a ordem.
            return self._to_spool(items)
        # Ordena por chave (estável: a ordem de cada chave se mantém). Assim escritores
        # paralelos (PostgreSQL) travam linhas sempre na mesma ordem e não entram em deadlock.
        order = sorted(range(len(items)), key=lambda i: (items[i][0].source_id, items[i][0].key))
        try:
            applied = self.repo.put_many([items[i][0] for i in order])
        except Exception as exc:
            if not db_down(exc):
                return self._item_failure(items, exc)
            self.metrics.db_errors.labels(operation="put").inc()
            if spool is None:
                assert isinstance(exc, Exception)
                return [exc] * len(items)
            log.warning(
                "PUT de %d pedido(s): banco indisponível (%s); gravando no spool",
                len(items),
                type(exc).__name__,
            )
            return self._to_spool(items)
        out: list[Outcome] = list(applied)
        for pos, i in enumerate(order):
            out[i] = applied[pos]
        return out

    def _item_failure(self, items: list[Item], exc: Exception) -> list[Outcome]:
        if len(items) == 1:
            if isinstance(exc, DataError):  # D-60: o dado, não o banco; repetir não resolve
                orig = getattr(exc, "orig", None) or exc
                return [ServiceError(f"dado recusado pelo banco: {str(orig)[:200]}")]
            return [exc]
        # Erro num item não pode derrubar os outros: refaz um a um.
        if isinstance(exc, DataError):
            log.warning("lote de %d PUTs recusado pelo banco; aplicando um a um", len(items))
        else:
            log.exception("lote de %d PUTs falhou; aplicando um a um", len(items))
        return [self.apply([item])[0] for item in items]

    def _to_spool(self, items: list[Item]) -> list[Outcome]:
        assert self.spool is not None
        try:
            self.spool.append_many(items)
        except Exception as exc:
            if isinstance(exc, (SpoolFull, OSError, sqlite3.Error)):
                log.error("spool indisponível: %s", exc)
            else:  # defeito: o cliente ainda recebe 503 com Retry-After, e não 500 (D-86)
                log.exception("spool indisponível: falha inesperada")
            err = Unavailable("banco principal e spool local indisponíveis")
            err.__cause__ = exc
            return [err] * len(items)
        return [Spooled(req.key, req.source_version) for req, _ in items]
