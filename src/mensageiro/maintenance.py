"""Manutenção incremental: expiração por TTL, prune, compactação, checkpoint do SQLite.

Regra de ouro: uma revisão atual pendente nunca é apagada por idade. Ela só sai de
``pending`` por entrega, cancelamento ou expiração (TTL/max_attempts), e só depois
disso entra nas janelas de retenção.
"""

from __future__ import annotations

import logging
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import and_, delete, insert, or_, select, text, update

from . import __version__
from .backup import AutoBackup
from .db import MAINTENANCE_LOCK_ID
from .destinations import Destinations
from .hashing import canary_key
from .repository import CANCELLED, DELIVERED, EXPIRED, PENDING, PutRequest, Repository
from .schema import attempts, audit_log, ignored, incidents, labels, revisions, webhooks, workers
from .spool import db_down
from .texts import plural

log = logging.getLogger(__name__)

TERMINAL = (DELIVERED, CANCELLED, EXPIRED)

# Checkpoint do WAL: PASSIVE na rotina (não espera ninguém nem segura escritores). TRUNCATE, que
# espera os leitores terminarem segurando o lock de escrita, só com o WAL acima disto, e mesmo
# assim com uma espera curta (WAL_TRUNCATE_BUSY_MS) em vez do busy_timeout de segundos.
WAL_TRUNCATE_BYTES = 64 * 1024 * 1024
WAL_TRUNCATE_BUSY_MS = 100
# A limpeza procura só o que venceu desde a última rodada; a procura inteira, que relê os já
# compactados, fica para o início do processo e uma vez por hora (D-84).
FULL_PRUNE_MS = 3_600_000


class Maintenance:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.db = repo.db
        self.settings = repo.settings
        self.clock = repo.clock
        self._last_sqlite_maintenance = 0
        self._full_prune = 0
        self._compacted_until: tuple[int, int] | None = None  # cortes da última rodada completa
        self.destinations = Destinations(repo)
        self.backup = AutoBackup(self.db.sqlite_path(), self.settings, self.clock)
        self.errors: dict[str, str] = {}  # passos que falharam na última rodada (alerta)

    # ------------------------------------------------------------ Heartbeat
    def heartbeat(self, worker_id: str, mode: str, in_flight: int, started_at: int) -> None:
        now = self.clock.now_ms()
        with self.db.write(timed=True) as conn:
            updated = conn.execute(
                update(workers)
                .where(workers.c.id == worker_id)
                .values(heartbeat_at=now, in_flight=in_flight)
            ).rowcount
            if not updated:
                conn.execute(
                    insert(workers).values(
                        id=worker_id,
                        hostname=socket.gethostname(),
                        mode=mode,
                        version=__version__,
                        started_at=started_at,
                        heartbeat_at=now,
                        in_flight=in_flight,
                    )
                )

    def unregister(self, worker_id: str) -> None:
        with self.db.write(timed=True) as conn:
            conn.execute(delete(workers).where(workers.c.id == worker_id))

    # ------------------------------------------------------------ Lock
    @contextmanager
    def leader(self) -> Iterator[bool]:
        """No PostgreSQL só um worker executa a manutenção por vez (advisory lock)."""
        if self.db.is_sqlite:
            yield True
            return
        with self.db.engine.connect() as conn:
            got = bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:id)"), {"id": MAINTENANCE_LOCK_ID}
                ).scalar()
            )
            conn.commit()
            try:
                yield got
            finally:
                if got:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:id)"), {"id": MAINTENANCE_LOCK_ID}
                    )
                    conn.commit()

    # ------------------------------------------------------------ Rodada completa
    def run_once(self) -> dict[str, Any]:
        with self.leader() as is_leader:
            if not is_leader:
                return {"skipped": True}
            result: dict[str, Any] = {}
            errors: dict[str, str] = {}
            # Antes de expirar: o prazo de um destino pausado não corre (D-82).
            steps: list[tuple[str, Callable[[], Any]]] = [
                ("destinations", self.destinations.tick),
                ("expired", self.expire_due),
                ("canary", self.canary),
                ("prune", self.prune),
            ]
            if self.db.is_sqlite:
                steps += [("sqlite", self.sqlite_maintenance), ("backup", self.backup.run_if_due)]
            for name, step in steps:
                if name == "expired" and "destinations" in errors:
                    # Sem a retomada em dia, um destino recém-pausado poderia expirar pedidos.
                    # Expirar não tem volta; atrasar uma rodada, sim.
                    continue
                try:
                    value = step()
                except Exception as exc:
                    # Um passo com defeito não impede os seguintes, o backup principalmente
                    # (D-86). Banco fora não é defeito do passo: sobe, e vira o alerta dele.
                    self._raise_if_down(exc)
                    log.exception("manutenção: o passo %s falhou; os outros continuam", name)
                    errors[name] = f"{type(exc).__name__}: {exc}"[:300]
                    continue
                if name == "prune":
                    result.update(value)
                else:
                    result[name] = value
            self.errors = errors
            if errors:
                result["errors"] = errors
            return result

    def _raise_if_down(self, exc: Exception) -> None:
        if not db_down(exc):
            return
        try:
            self.db.ping()
        except Exception:
            raise exc from None

    def expire_due(self) -> int:
        """Marca como ``expired`` pendentes cujo prazo acabou (e que não estão em trânsito)."""
        total = 0
        for _ in range(self._max_batches()):
            now = self.clock.now_ms()
            with self.db.write() as conn:
                rows = conn.execute(
                    select(webhooks.c.id, webhooks.c.message_id)
                    .where(
                        webhooks.c.status == PENDING,
                        webhooks.c.expires_at <= now,
                        (webhooks.c.lease_token.is_(None)) | (webhooks.c.lease_expires_at <= now),
                    )
                    .limit(self.settings.prune_batch)
                    .with_for_update(skip_locked=True)
                ).all()
                if not rows:
                    break
                ids = [r[0] for r in rows]
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id.in_(ids), webhooks.c.status == PENDING)
                    .values(
                        status=EXPIRED,
                        next_attempt_at=None,
                        lease_token=None,
                        lease_expires_at=None,
                        finished_at=now,
                        finish_reason="ttl",
                        updated_at=now,
                    )
                )
                for wid, mid in rows:
                    self.repo._set_outcome(conn, wid, mid, "expired")
                total += len(rows)
            if len(rows) < self.settings.prune_batch:
                break
        if total:
            log.warning(
                "%s sem confirmação", plural(total, "webhook expirou", "webhooks expiraram")
            )
        return total

    def _max_batches(self) -> int:
        return 20

    def canary(self) -> bool:
        """Canário (TEST_CANARY_INTERVAL): um ``test://ok`` novo a cada N segundos, na mesma chave
        do user_id de teste. O alerta ``canary`` acende se ele não for entregue a tempo."""
        s = self.settings
        if not (s.test_canary_interval and s.test_destinations):
            return False
        key = canary_key(s.test_user_id)
        now = self.clock.now_ms()
        with self.db.read() as conn:
            last = conn.execute(
                select(webhooks.c.revision_created_at).where(
                    webhooks.c.source_id == 1, webhooks.c.key == key
                )
            ).scalar()
        if last is not None and now - last < s.test_canary_interval * 1000:
            return False
        self.repo.put(
            PutRequest(
                key=key,
                url="test://ok",
                payload={"teste": True, "cenario": "canario", "em": now},
                user_id=s.test_user_id,
                event="teste.canario",
                labels={"origem": "teste"},
            )
        )
        return True

    def prune(self) -> dict[str, int]:
        s = self.settings
        now = self.clock.now_ms()
        batch = s.prune_batch
        counts = {
            "attempts_deleted": 0,
            "compacted": 0,
            "tombstones_deleted": 0,
            "workers_deleted": 0,
        }

        # 1) Tentativas antigas (a quantidade por chave já é limitada na inserção).
        cutoff = now - s.attempt_retention_seconds * 1000
        for _ in range(self._max_batches()):
            with self.db.write() as conn:
                ids = (
                    conn.execute(
                        select(attempts.c.id).where(attempts.c.started_at < cutoff).limit(batch)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    conn.execute(delete(attempts).where(attempts.c.id.in_(ids)))
            counts["attempts_deleted"] += len(ids)
            if len(ids) < batch:
                break

        # 2) Compacta finalizadas após a retenção de prestação de contas: fica só chave, dono,
        #    versão, hash e status. Entregues têm retenção própria (padrão 7 dias); expiradas,
        #    canceladas, abortadas e exportadas, outra (padrão 15 dias).
        delivered_cutoff = now - s.retention_delivered_seconds * 1000
        failed_cutoff = now - s.retention_failed_seconds * 1000
        full = self._compacted_until is None or not 0 <= now - self._full_prune < FULL_PRUNE_MS
        since = (0, 0) if full or self._compacted_until is None else self._compacted_until
        due_for_compaction = or_(
            and_(
                webhooks.c.status == DELIVERED,
                webhooks.c.finished_at >= since[0],
                webhooks.c.finished_at < delivered_cutoff,
            ),
            and_(
                webhooks.c.status.in_((EXPIRED, CANCELLED)),
                webhooks.c.finished_at >= since[1],
                webhooks.c.finished_at < failed_cutoff,
            ),
        )
        for _ in range(self._max_batches()):
            found = self._search(batch, due_for_compaction, webhooks.c.compacted == 0)
            if not found:
                self._compacted_until = (delivered_cutoff, failed_cutoff)
                if full:
                    self._full_prune = now
                break
            with self.db.write() as conn:
                ids = (
                    conn.execute(
                        select(webhooks.c.id)
                        .where(
                            webhooks.c.id.in_(found),
                            due_for_compaction,
                            webhooks.c.compacted == 0,
                        )
                        .with_for_update(skip_locked=True)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    conn.execute(
                        update(webhooks)
                        .where(webhooks.c.id.in_(ids), webhooks.c.status.in_(TERMINAL))
                        .values(payload=None, sensitive_enc=None, compacted=1, last_error=None)
                    )
                    conn.execute(delete(attempts).where(attempts.c.webhook_id.in_(ids)))
                    conn.execute(delete(labels).where(labels.c.webhook_id.in_(ids)))
                    conn.execute(delete(revisions).where(revisions.c.webhook_id.in_(ids)))
            counts["compacted"] += len(ids)
            if not ids:
                break  # outra instância está com elas

        # 3) Remove registros mínimos após a janela de deduplicação.
        cutoff = now - s.dedup_window_seconds * 1000
        for _ in range(self._max_batches()):
            with self.db.write() as conn:
                ids = (
                    conn.execute(
                        select(webhooks.c.id)
                        .where(
                            webhooks.c.status.in_(TERMINAL),
                            webhooks.c.compacted == 1,
                            webhooks.c.finished_at < cutoff,
                        )
                        .limit(batch)
                        .with_for_update(skip_locked=True)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    conn.execute(
                        delete(webhooks).where(
                            webhooks.c.id.in_(ids), webhooks.c.status.in_(TERMINAL)
                        )
                    )
            counts["tombstones_deleted"] += len(ids)
            if len(ids) < batch:
                break

        # 4) Pedidos ignorados (contados da última repetição) e trilha de auditoria.
        counts["ignored_deleted"] = self._delete_older(
            ignored, ignored.c.id, ignored.c.last_seen_at, now - s.retention_ignored_seconds * 1000
        )
        counts["audit_deleted"] = self._delete_older(
            audit_log, audit_log.c.id, audit_log.c.at, now - s.audit_retention_seconds * 1000
        )

        self._delete_older(
            incidents, incidents.c.id, incidents.c.resolved_at, now - 30 * 86_400_000
        )

        # 5) user_id de teste (D-45): retenção curta, apaga de vez o que já terminou.
        counts["test_deleted"] = self._prune_test_user(now - s.test_retention_seconds * 1000)

        # 6) Workers que sumiram há mais de um dia.
        with self.db.write() as conn:
            counts["workers_deleted"] = conn.execute(
                delete(workers).where(workers.c.heartbeat_at < now - 86_400_000)
            ).rowcount
        return counts

    def _search(self, batch: int, *conds: Any) -> list[int]:
        """Procura o que apagar fora da transação de escrita: sem nada a fazer, a limpeza não
        segura quem está gravando."""
        with self.db.read() as conn:
            return list(conn.execute(select(webhooks.c.id).where(*conds).limit(batch)).scalars())

    def _prune_test_user(self, cutoff: int) -> int:
        user_id = self.settings.test_user_id
        if not user_id:
            return 0
        total = 0
        batch = self.settings.prune_batch
        conds = (
            webhooks.c.source_id == 1,
            webhooks.c.user_id == user_id,
            webhooks.c.status.in_(TERMINAL),
            # "+ 0": sem isto, o SQLite ia pelo índice de data e lia quase todas as finalizadas
            # em vez das poucas do user_id de teste.
            webhooks.c.finished_at + 0 < cutoff,
        )
        for _ in range(self._max_batches()):
            found = self._search(batch, *conds)
            with self.db.write() as conn:
                ids = (
                    conn.execute(
                        select(webhooks.c.id)
                        .where(webhooks.c.id.in_(found), *conds)
                        .with_for_update(skip_locked=True)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    for table in (attempts, labels, revisions):
                        conn.execute(delete(table).where(table.c.webhook_id.in_(ids)))
                    conn.execute(
                        delete(webhooks).where(
                            webhooks.c.id.in_(ids), webhooks.c.status.in_(TERMINAL)
                        )
                    )
                conn.execute(
                    delete(ignored).where(
                        ignored.c.source_id == 1,
                        ignored.c.user_id == user_id,
                        ignored.c.last_seen_at < cutoff,
                    )
                )
            total += len(ids)
            if len(ids) < batch:
                break
        return total

    def _delete_older(self, table: Any, id_col: Any, time_col: Any, cutoff: int) -> int:
        total = 0
        batch = self.settings.prune_batch
        for _ in range(self._max_batches()):
            with self.db.write() as conn:
                ids = (
                    conn.execute(select(id_col).where(time_col < cutoff).limit(batch))
                    .scalars()
                    .all()
                )
                if ids:
                    conn.execute(delete(table).where(id_col.in_(ids)))
            total += len(ids)
            if len(ids) < batch:
                break
        return total

    def sqlite_maintenance(self, force: bool = False) -> dict[str, Any] | None:
        """Checkpoint do WAL e devolução incremental de páginas livres ao sistema de arquivos."""
        now = self.clock.now_ms()
        interval_ms = self.settings.sqlite_checkpoint_interval * 1000
        if not force and now - self._last_sqlite_maintenance < interval_ms:
            return None
        self._last_sqlite_maintenance = now
        path = self.db.sqlite_path()
        wal = path.with_name(path.name + "-wal") if path is not None else None
        wal_bytes = wal.stat().st_size if wal is not None and wal.exists() else 0
        mode = "TRUNCATE" if wal_bytes > WAL_TRUNCATE_BYTES else "PASSIVE"
        raw = self.db.engine.raw_connection()
        try:
            cur: Any = raw.cursor()
            if mode == "TRUNCATE":
                # Antes, TRUNCATE a cada SQLITE_CHECKPOINT_INTERVAL com o busy_timeout normal
                # (5 s): com um leitor aberto (CSV, relatório), PUTs e o worker esperavam até 5 s.
                cur.execute(f"PRAGMA busy_timeout={WAL_TRUNCATE_BUSY_MS}")
                try:
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    busy, wal_pages, checkpointed = cur.fetchone()
                finally:
                    cur.execute(f"PRAGMA busy_timeout={int(self.settings.sqlite_busy_timeout_ms)}")
                if busy:
                    log.info(
                        "checkpoint TRUNCATE do WAL (%d MiB) não concluiu: leitor ou escritor "
                        "ativo; nova tentativa na próxima rodada",
                        wal_bytes // 1024**2,
                    )
            else:
                cur.execute("PRAGMA wal_checkpoint(PASSIVE)")
                busy, wal_pages, checkpointed = cur.fetchone()
            cur.close()
        finally:
            raw.close()
        released = self._vacuum_and_optimize()
        return {
            "checkpoint_mode": mode,
            "wal_bytes": wal_bytes,
            "checkpoint_busy": busy,
            "wal_pages": wal_pages,
            "checkpointed_pages": checkpointed,
            "pages_released": released,
        }

    def _vacuum_and_optimize(self) -> int | None:
        """``incremental_vacuum`` e ``optimize`` escrevem no banco: entram na vez da fila de
        escrita do processo, como qualquer escrita. Por fora dela, sob escrita contínua, o
        busy_timeout esgotava ("database is locked") e a rodada de manutenção inteira falhava,
        inclusive o backup. Se ainda assim falhar, fica para a próxima rodada."""
        pages = int(self.settings.sqlite_incremental_vacuum_pages)
        try:
            with self.db.write() as conn:
                raw: Any = conn.connection.driver_connection
                free_before = raw.execute("PRAGMA freelist_count").fetchone()[0]
                raw.execute(f"PRAGMA incremental_vacuum({pages})").fetchall()
                free_after = raw.execute("PRAGMA freelist_count").fetchone()[0]
            with self.db.write() as conn:
                conn.connection.driver_connection.execute("PRAGMA optimize")  # type: ignore[union-attr]
        except Exception as exc:
            log.warning("incremental_vacuum/optimize do SQLite adiado: %s", exc)
            return None
        return int(free_before - free_after)
