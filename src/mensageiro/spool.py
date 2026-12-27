"""Spool local de ingestão: aceita pedidos de envio mesmo com o banco principal indisponível.

Quando gravar no banco principal falha por um motivo previsível (lock, timeout, conexão
recusada, banco fora do ar), o PUT é gravado num SQLite auxiliar local com ``fsync`` e o
cliente recebe ``202`` (``spooled: true``). Um consolidador aplica as entradas no banco
principal, em ordem de chegada, com as mesmas regras de um PUT, e com backoff enquanto o
banco continuar indisponível.

Garantias e regras:

- **Durável antes de responder:** a entrada só é confirmada após o commit com
  ``synchronous=FULL`` no arquivo do spool.
- **Ordem por processo:** enquanto houver entradas pendentes, os PUTs seguintes do mesmo
  processo também vão para o spool, para que uma versão nova nunca seja aplicada antes de uma
  antiga que ainda está no spool.
- **Versão antiga não sobrescreve nova:** com ``source_version``, as regras normais decidem
  (uma entrada mais antiga é registrada como ignorada, motivo ``spool_conflict``). Sem
  ``source_version``, uma entrada cujo conteúdo é diferente e que chegou antes da revisão atual
  do banco é registrada como ignorada (``spool_stale``). Ambas ficam em ``ignored_requests`` no
  banco principal e podem ser liberadas.
- **Um arquivo por processo**, com ``flock``. Arquivos de processos que morreram (órfãos) são
  drenados por qualquer processo vivo que compartilhe o diretório.
- **Reaplicar é seguro:** se o processo cair entre o commit no banco principal e a remoção da
  entrada, reaplicá-la é uma repetição (mesmo conteúdo, sem nova revisão).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from sqlalchemy.exc import DataError, SQLAlchemyError

from .clock import Clock
from .crypto import SecretBox
from .policy import DeliveryOverrides
from .repository import PutRequest, PutResult, ServiceError
from .sensitive import dumps_values, merge, split

ApplyBatch = Callable[[list[PutRequest]], list[PutResult | ServiceError]]

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    body TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rejected (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL,
    body TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    rejected_at INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_rejected_at ON rejected (rejected_at);
"""


class DatabaseUnavailable(Exception):
    """O banco principal não respondeu a tempo (lock, timeout ou indisponibilidade)."""


# Falhas previsíveis do banco principal: vão para o spool (PUT) ou para o backoff (consolidação).
DB_ERRORS: tuple[type[BaseException], ...] = (SQLAlchemyError, DatabaseUnavailable, TimeoutError)


def db_down(exc: BaseException) -> bool:
    """Falha do banco (backoff, spool), e não do dado. ``DataError`` (ex.: NUL num texto no
    PostgreSQL, número fora da faixa) é do pedido: repetir não resolve e travava a fila (D-60)."""
    return isinstance(exc, DB_ERRORS) and not isinstance(exc, DataError)


class SpoolFull(Exception):
    pass


@dataclass
class ConsolidationReport:
    applied: int = 0
    unchanged: int = 0
    stale: int = 0
    rejected: int = 0
    ignored: int = 0
    orphans_removed: int = 0
    changed_keys: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.applied + self.unchanged + self.stale + self.rejected + self.ignored


def encode_request(req: PutRequest, box: SecretBox) -> str:
    # Campos protegidos (D-36) também não ficam em texto puro no disco do spool.
    payload, values = split(req.payload, req.sensitive_paths)
    return json.dumps(
        {
            "url": req.url,
            "payload": payload,
            "sensitive_paths": req.sensitive_paths,
            "sensitive_enc": box.encrypt(dumps_values(values)) if values else None,
            "source_version": req.source_version,
            "event": req.event,
            "labels": req.labels,
            "source_id": req.source_id,
            "publication": req.publication,
            "user_id": req.user_id,
            "terminal": req.terminal,
            "on_version_tie": req.on_version_tie,
            "delivery": req.delivery.model_dump(exclude_none=True) if req.delivery else None,
            # O secret opcional do cliente nunca fica em texto puro no disco.
            "secret_enc": box.encrypt(req.secret) if req.secret else None,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )


def decode_request(key: str, body: str, received_at: int, box: SecretBox) -> PutRequest:
    data = json.loads(body)
    return PutRequest(
        key=key,
        url=data["url"],
        payload=merge(
            data["payload"],
            json.loads(box.decrypt(data["sensitive_enc"])) if data.get("sensitive_enc") else None,
        ),
        sensitive_paths=data.get("sensitive_paths"),
        source_version=data.get("source_version"),
        event=data.get("event"),
        labels=data.get("labels"),
        delivery=DeliveryOverrides.model_validate(data["delivery"])
        if data.get("delivery")
        else None,
        secret=box.decrypt(data["secret_enc"]) if data.get("secret_enc") else None,
        source_id=data.get("source_id", 1),
        publication=data.get("publication", False),
        user_id=data.get("user_id"),
        terminal=bool(data.get("terminal")),
        on_version_tie=data.get("on_version_tie"),
        received_at=received_at,
    )


class _SpoolFile:
    """Um arquivo de spool aberto, com o lock exclusivo do processo dono."""

    def __init__(self, path: Path, lock: IO[str]) -> None:
        self.path = path
        self.lock = lock
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(_SCHEMA)
        except BaseException:
            self.conn.close()
            raise

    def count(self) -> int:
        row = self.conn.execute("SELECT count(*) FROM entries").fetchone()
        return int(row[0])

    def close(self, remove: bool = False) -> None:
        self.conn.close()
        if remove:
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self.path}{suffix}").unlink(missing_ok=True)
            self.path.with_suffix(".lock").unlink(missing_ok=True)
        _unlock(self.lock)


def _unlock(lock: IO[str]) -> None:
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()


def _damaged(exc: BaseException) -> bool:
    """O arquivo do spool está corrompido (e não só sem espaço ou travado)?"""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error as exc:
            log.warning("ROLLBACK do spool falhou: %s", exc)


def _try_lock(path: Path) -> IO[str] | None:
    handle = open(path, "a+")  # noqa: SIM115 - o lock vive enquanto o arquivo estiver aberto
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


class Spool:
    def __init__(
        self,
        directory: Path,
        box: SecretBox,
        clock: Clock,
        max_bytes: int = 1024**3,
        rejected_retention_seconds: int = 7 * 86_400,
    ) -> None:
        self.dir = directory
        self.box = box
        self.clock = clock
        self.max_bytes = max_bytes
        self.rejected_retention_ms = rejected_retention_seconds * 1000
        self._new_id()
        self._own: _SpoolFile | None = None
        self._lock = threading.Lock()  # protege o arquivo próprio e o contador
        self._consolidate_lock = threading.Lock()  # uma consolidação por vez no processo
        self._pending = 0
        self._observations: dict[Path, tuple[int | None, int]] = {}
        self._observe_lock = threading.Lock()
        self.on_spooled: Callable[[], None] | None = None

    # ------------------------------------------------------------ escrita (PUT)
    @property
    def pending(self) -> int:
        """Entradas do próprio processo ainda não consolidadas."""
        return self._pending

    def _open_own(self) -> _SpoolFile:
        if self._own is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self.dir / f"spool-{self.id}.db"
            lock = _try_lock(path.with_suffix(".lock"))
            if lock is None:  # pragma: no cover - id único por processo
                raise RuntimeError(f"spool {path} já está em uso")
            try:
                own = _SpoolFile(path, lock)
                self._pending = own.count()
            except BaseException as exc:
                # Sem soltar o lock, a tentativa seguinte via o próprio arquivo como "em uso" e
                # o spool ficava inutilizado até reiniciar, mesmo com espaço de novo (D-86).
                _unlock(lock)
                if _damaged(exc):
                    self._new_id()
                raise
            self._own = own
        return self._own

    def _new_id(self) -> None:
        self.id = f"{int(time.time())}-{os.getpid()}-{secrets.token_hex(3)}"

    def _set_aside(self, exc: BaseException) -> None:
        """Arquivo próprio corrompido: larga-o no diretório (o alerta ``spool_unreadable``
        aponta para ele) e o próximo pedido abre outro. Chamado com ``self._lock``."""
        own, self._own = self._own, None
        if own is None:
            return
        log.error("spool %s corrompido (%s); abrindo outro arquivo", own.path, exc)
        with suppress(sqlite3.Error):
            own.close()
        self._pending = 0
        self._new_id()

    def append(self, req: PutRequest, received_at: int) -> int:
        """Grava o pedido de forma durável e devolve o id da entrada."""
        return self.append_many([(req, received_at)])[0]

    def append_many(self, items: list[tuple[PutRequest, int]]) -> list[int]:
        """Grava vários pedidos, em ordem, numa transação (um ``fsync``): tudo ou nada."""
        if not items:
            return []
        rows = [(req.key, encode_request(req, self.box), at) for req, at in items]
        ids: list[int] = []
        with self._lock:
            own = self._open_own()
            if self._size(own.path) + sum(len(r[1]) for r in rows) > self.max_bytes:
                raise SpoolFull("spool local cheio")
            try:
                own.conn.execute("BEGIN IMMEDIATE")
                for row in rows:
                    cur = own.conn.execute(
                        "INSERT INTO entries (key, body, received_at) VALUES (?, ?, ?)", row
                    )
                    ids.append(int(cur.lastrowid or 0))
                own.conn.execute("COMMIT")
            except BaseException as exc:
                # COMMIT que falha (disco cheio) já desfez a transação no SQLite: um ROLLBACK
                # aqui levantava "no transaction is active" e escondia o erro real no log.
                _rollback(own.conn)
                log.error("gravação no spool falhou: %s", exc)
                if _damaged(exc):
                    self._set_aside(exc)
                raise
            self._pending += len(ids)
        if self.on_spooled:
            self.on_spooled()
        return ids

    @staticmethod
    def _size(path: Path) -> int:
        total = 0
        for suffix in ("", "-wal"):
            p = Path(f"{path}{suffix}")
            with suppress(FileNotFoundError):
                total += p.stat().st_size
        return total

    # ------------------------------------------------------------ consolidação
    def consolidate(
        self,
        apply: ApplyBatch,
        batch: int = 200,
        include_orphans: bool = True,
    ) -> ConsolidationReport:
        """Aplica entradas no banco principal, em ordem. Propaga as falhas previsíveis do banco
        (``DB_ERRORS``) para que o chamador aplique backoff; o que já foi aplicado fica aplicado.
        """
        report = ConsolidationReport()
        with self._consolidate_lock:
            if self._own is not None:
                try:
                    self._drain(self._own, apply, batch, report, own=True)
                except sqlite3.DatabaseError as exc:
                    if not _damaged(exc):
                        raise
                    with self._lock:
                        self._set_aside(exc)
            if include_orphans:
                orphans = self._claim_orphans()
                try:
                    while orphans:
                        self._drain_orphan(orphans.pop(0), apply, batch, report)
                finally:
                    for orphan in orphans:  # banco fora: os outros ficam para a próxima
                        orphan.close()
            self._prune_rejected()
        return report

    def _drain_orphan(
        self, orphan: _SpoolFile, apply: ApplyBatch, batch: int, report: ConsolidationReport
    ) -> None:
        empty = False
        try:
            self._drain(orphan, apply, batch, report, own=False)
            empty = orphan.count() == 0
        except sqlite3.Error as exc:
            # Do arquivo, e não do banco principal (que chega como SQLAlchemyError): um órfão
            # corrompido não pode impedir os outros de serem aplicados.
            log.error("spool: falha ao ler o órfão %s: %s", orphan.path, exc)
        finally:
            orphan.close(remove=empty)
        report.orphans_removed += int(empty)

    def _apply_rows(self, rows: list[Any], apply: ApplyBatch) -> list[Any]:
        """Decodifica e aplica um lote. Falha do banco sobe (backoff); falha de uma entrada
        vira o resultado dela, sem impedir as outras."""
        decoded: list[PutRequest | Exception] = []
        for _, key, body, received_at in rows:
            try:
                decoded.append(decode_request(key, body, received_at, self.box))
            except Exception as exc:
                decoded.append(exc)
        reqs = [r for r in decoded if isinstance(r, PutRequest)]
        try:
            applied: list[Any] = list(apply(reqs)) if reqs else []
        except Exception as exc:
            if db_down(exc):
                raise
            if len(reqs) == 1:
                applied = [exc]
            else:
                applied = []
                for req in reqs:  # um a um: só a entrada com problema fica de fora
                    try:
                        applied.extend(apply([req]))
                    except Exception as one:
                        if db_down(one):
                            raise
                        applied.append(one)
        it = iter(applied)
        return [r if isinstance(r, Exception) else next(it) for r in decoded]

    def _drain(
        self,
        sf: _SpoolFile,
        apply: ApplyBatch,
        batch: int,
        report: ConsolidationReport,
        own: bool,
    ) -> None:
        while True:
            rows = sf.conn.execute(
                "SELECT id, key, body, received_at FROM entries ORDER BY id LIMIT ?", (batch,)
            ).fetchall()
            if not rows:
                return
            results = self._apply_rows(rows, apply)
            now = self.clock.now_ms()
            rejected: list[tuple[int, str, str, int, int, str]] = []
            for (entry_id, key, body, received_at), result in zip(rows, results, strict=True):
                if isinstance(result, Exception):
                    # Entrada que nunca vai entrar (chave de cifra removida, dado recusado pelo
                    # banco): sai da fila para "rejected" em vez de travar tudo atrás dela (D-60).
                    if isinstance(result, ServiceError):  # 409/400: regra, não falha do banco
                        reason = f"{result.code}: {result.message}"
                    else:
                        reason = f"{type(result).__name__}: {str(result)[:300]}"
                    rejected.append((entry_id, key, body, received_at, now, reason))
                    report.rejected += 1
                    log.warning("spool: entrada %s (%s) rejeitada: %s", entry_id, key, reason)
                elif result.ignored:
                    # Registrado no banco principal (ignored_requests), com motivo e opção de
                    # liberar: quem enviou já recebeu 202 e não pode ficar sem resposta.
                    if result.reason == "spool_stale":
                        report.stale += 1
                    elif result.reason == "spool_conflict":
                        report.rejected += 1
                    else:
                        report.ignored += 1
                elif result.changed:
                    report.applied += 1
                    report.changed_keys.append(key)
                else:
                    report.unchanged += 1
            # Só remove depois do commit no banco principal: reaplicar após uma queda é repetição.
            with self._lock if own else _nolock:
                try:
                    sf.conn.execute("BEGIN")
                    if rejected:
                        sf.conn.executemany(
                            "INSERT INTO rejected "
                            "(id, key, body, received_at, rejected_at, reason) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            rejected,
                        )
                    sf.conn.executemany(
                        "DELETE FROM entries WHERE id = ?", [(row[0],) for row in rows]
                    )
                    sf.conn.execute("COMMIT")
                except BaseException:
                    # Sem isto, a transação ficava aberta e toda gravação seguinte falhava.
                    _rollback(sf.conn)
                    raise
                # O contador só cai depois de aplicada e removida: até lá, PUTs novos do
                # processo continuam indo para o spool, atrás destas entradas.
                if own:
                    self._pending -= len(rows)

    def _claim_orphans(self) -> list[_SpoolFile]:
        if not self.dir.exists():
            return []
        own_path = self._own.path if self._own else None
        found: list[_SpoolFile] = []
        for path in sorted(self.dir.glob("spool-*.db")):
            if path == own_path:
                continue
            lock = _try_lock(path.with_suffix(".lock"))
            if lock is None:
                continue  # dono vivo
            try:
                found.append(_SpoolFile(path, lock))
            except sqlite3.Error:
                log.exception("spool: não foi possível abrir o órfão %s", path)
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
        return found

    def _prune_rejected(self) -> None:
        if self._own is None:
            return
        cutoff = self.clock.now_ms() - self.rejected_retention_ms
        with self._lock:
            self._own.conn.execute("DELETE FROM rejected WHERE rejected_at < ?", (cutoff,))

    # ------------------------------------------------------------ observação
    def stats(self) -> dict[str, Any]:
        """Visão de todos os arquivos do diretório (todos os processos do container)."""
        with self._observe_lock:
            return self._observe()

    def _observe(self) -> dict[str, Any]:
        now = self.clock.now_ms()
        observed: dict[Path, tuple[int | None, int]] = {}
        unreadable = unreadable_ms = stalled_ms = largest = 0
        pending = 0
        oldest: int | None = None
        rejected_recent = 0
        files = 0
        size = 0
        since = self.clock.now_ms() - 86_400_000
        if self.dir.exists():
            for path in self.dir.glob("spool-*.db"):
                files += 1
                try:
                    file_size = self._size(path)
                    size += file_size
                    largest = max(largest, file_size)
                    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
                    try:
                        n, first, head = conn.execute(
                            "SELECT count(*), min(received_at), min(id) FROM entries"
                        ).fetchone()
                        r = conn.execute(
                            "SELECT count(*) FROM rejected WHERE rejected_at >= ?", (since,)
                        ).fetchone()[0]
                    finally:
                        conn.close()
                except (sqlite3.Error, OSError):
                    if path.exists():
                        unreadable += 1
                        prev = self._observations.get(path)
                        start = prev[1] if prev and prev[0] is None else now
                        observed[path] = (None, start)
                        unreadable_ms = max(unreadable_ms, now - start)
                    continue
                if n:
                    prev = self._observations.get(path)
                    start = prev[1] if prev and prev[0] == head else now
                    observed[path] = (head, start)
                    stalled_ms = max(stalled_ms, now - start)
                pending += n
                rejected_recent += r
                if first is not None and (oldest is None or first < oldest):
                    oldest = first
        self._observations = observed
        return {
            "unreadable_files": unreadable,
            "unreadable_seconds": unreadable_ms // 1000,
            "no_progress_seconds": stalled_ms // 1000,
            "max_file_percent": round(100 * largest / max(1, self.max_bytes), 2),
            "pending": pending,
            "oldest_age_seconds": round((now - oldest) / 1000, 1) if oldest else None,
            "rejected_last_24h": rejected_recent,
            "files": files,
            "size_bytes": size,
        }

    def rejected(self, limit: int = 50) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.dir.exists():
            return out
        for path in self.dir.glob("spool-*.db"):
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
                try:
                    rows = conn.execute(
                        "SELECT key, received_at, rejected_at, reason, CASE WHEN json_valid(body) "
                        "THEN COALESCE(json_extract(body, '$.source_id'),1) END FROM rejected "
                        "ORDER BY rejected_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            out += [
                {
                    "key": k,
                    "received_at": ra,
                    "rejected_at": rj,
                    "reason": reason,
                    "source_id": sid if isinstance(sid, int) else None,
                }
                for k, ra, rj, reason, sid in rows
            ]
        out.sort(key=lambda r: r["rejected_at"], reverse=True)
        return out[:limit]

    def close(self, timeout: float = 5.0) -> bool:
        """Fecha o arquivo próprio. Espera até ``timeout`` segundos uma consolidação em
        andamento (numa thread, que o cancelamento da tarefa não interrompe): fechar a conexão
        no meio dela quebraria a consolidação. Se não der tempo, deixa o arquivo aberto (o
        processo está saindo; o lock some com ele e o arquivo vira órfão, consolidado depois).
        Devolve se fechou."""
        if not self._consolidate_lock.acquire(timeout=max(timeout, 0)):
            log.warning(
                "spool: consolidação ainda em andamento após %.0fs; arquivo fica para a próxima "
                "partida (órfão)",
                timeout,
            )
            return False
        try:
            with self._lock:
                if self._own is not None:
                    empty = self._own.count() == 0
                    self._own.close(remove=empty)
                    self._own = None
        finally:
            self._consolidate_lock.release()
        return True


class _NoLock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


_nolock = _NoLock()
