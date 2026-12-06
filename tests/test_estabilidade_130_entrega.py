"""Versão 1.3.0, frente de entrega e banco: cada teste reproduz um achado da revisão."""

from __future__ import annotations

import asyncio
import logging
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import OperationalError

from mensageiro import guard, maintenance
from mensageiro.crypto import SecretBox, generate_secret
from mensageiro.repository import (
    UNDECRYPTABLE_ERROR,
    AttemptResult,
    PutRequest,
    Repository,
)
from mensageiro.schema import revisions, webhooks
from mensageiro.spool import db_down
from mensageiro.stats import summary_text
from mensageiro.worker import WORKER_DB_THREADS, Worker

from .conftest import ENC_KEY, make_settings, put

SLOW_HOST = "slow.example.com"


def failure(clock: Any) -> AttemptResult:
    return AttemptResult(
        started_at=clock.now_ms(), duration_ms=1, status_code=500, success=False, error="HTTP 500"
    )


# ---------------------------------------------------------------- A1 linha que não decifra
def foreign_secret(services: Any, key: str, old_key: str | None = None) -> str:
    """Troca o secret da chave por um cifrado com uma chave que o serviço não tem mais."""
    secret = generate_secret()
    box = SecretBox([old_key or Fernet.generate_key().decode()])
    with services.db.write() as conn:
        conn.execute(
            update(webhooks).where(webhooks.c.key == key).values(secret_enc=box.encrypt(secret))
        )
    return secret


def test_undecryptable_row_does_not_block_the_others(services, repo, clock, caplog):
    put(repo, key="ruim:1", url="https://a.example.com/x")
    clock.advance(1)
    for i in range(5):
        put(repo, key=f"boa:{i}", url="https://b.example.com/x")
    old_key = Fernet.generate_key().decode()
    secret = foreign_secret(services, "ruim:1", old_key)
    clock.advance(5000)

    with caplog.at_level(logging.ERROR, logger="mensageiro.repository"):
        claims = repo.claim(32)
    assert sorted(c.key for c in claims) == [f"boa:{i}" for i in range(5)]
    assert "ruim:1" in caplog.text and "MENSAGEIRO_ENCRYPTION_KEYS" in caplog.text
    assert secret not in caplog.text

    bad = repo.get("ruim:1")
    assert bad["status"] == "expired" and bad["finish_reason"] == "undecryptable"
    assert bad["situation"] == "expired:undecryptable"
    assert bad["last_error"] == UNDECRYPTABLE_ERROR and secret not in bad["last_error"]
    assert bad["attempts"] == 0 and not bad["in_flight"]
    with services.db.read() as conn:
        row = conn.execute(
            select(webhooks.c.id, webhooks.c.lease_token, webhooks.c.next_attempt_at).where(
                webhooks.c.key == "ruim:1"
            )
        ).one()
        outcome = conn.execute(
            select(revisions.c.outcome).where(revisions.c.webhook_id == row[0])
        ).scalar()
    assert row[1:] == (None, None) and outcome == "expired"
    assert repo.claim(32) == []  # nem a ruim volta, nem as boas (reservadas)

    # A chave antiga volta para a lista (depois da atual): o /retry reabre e a entrega sai.
    repo.box = SecretBox([ENC_KEY, old_key])
    assert repo.retry("ruim:1")["status"] == "pending"
    [again] = repo.claim(32)
    assert again.key == "ruim:1" and again.secrets == [secret]


def test_undecryptable_sensitive_fields_also_expire(services, repo, clock):
    put(repo, key="cpf:1", payload={"cpf": "123"}, sensitive_paths=["cpf"])
    put(repo, key="ok:1")
    other = SecretBox([Fernet.generate_key().decode()])
    with services.db.write() as conn:
        conn.execute(
            update(webhooks)
            .where(webhooks.c.key == "cpf:1")
            .values(sensitive_enc=other.encrypt('{"cpf": "123"}'))
        )
    clock.advance(1000)
    assert [c.key for c in repo.claim(32)] == ["ok:1"]
    assert repo.get("cpf:1")["situation"] == "expired:undecryptable"


def test_many_undecryptable_rows_do_not_starve_the_batch(services, repo, clock):
    for i in range(40):
        put(repo, key=f"ruim:{i:02d}")
        foreign_secret(services, f"ruim:{i:02d}")
    clock.advance(1)
    for i in range(3):
        put(repo, key=f"boa:{i}")
    clock.advance(1000)
    # Lote de 10: as 40 ruins saem do caminho na mesma reserva e as boas são reservadas.
    assert sorted(c.key for c in repo.claim(10)) == ["boa:0", "boa:1", "boa:2"]


def test_undecryptable_alert_listing_and_client_text(services, repo, clock, client):
    put(repo, key="ruim:1", user_id="cliente-1")
    foreign_secret(services, "ruim:1")
    clock.advance(1000)
    repo.claim(32)

    [alert] = [a for a in services.alerts.evaluate() if a.id == "undecryptable"]
    assert alert.severity == "critical" and alert.value == 1
    assert "MENSAGEIRO_ENCRYPTION_KEYS" in alert.message

    listed = client.get("/v1/webhooks", params={"situation": "expired:undecryptable"}).json()
    assert [i["key"] for i in listed["items"]] == ["ruim:1"]

    # O texto pronto para o cliente (D-33) não fala de chave nem de configuração.
    group = {
        "total": 1,
        "counts": {"expired": 1},
        "items": [
            {"kind": "expired", "key": "ruim:1", "at": clock.now_ms(), "attempts": 0,
             "detail": UNDECRYPTABLE_ERROR}
        ],
    }  # fmt: skip
    text_ = summary_text(group, 0, clock.now_ms(), -180)
    assert "falha interna" in text_ and "ENCRYPTION" not in text_

    clock.advance(25 * 3600 * 1000)  # fora da janela de 24 h
    assert not [a for a in services.alerts.evaluate() if a.id == "undecryptable"]


def test_worker_start_warns_about_undecryptable_pending(services, repo, caplog):
    put(repo, key="ruim:1")
    foreign_secret(services, "ruim:1")
    put(repo, key="ok:1")
    assert repo.undecryptable_sample() == 1
    worker = Worker(repo, services.maintenance, services.metrics, run_maintenance=False)
    with caplog.at_level(logging.ERROR, logger="mensageiro.worker"):
        asyncio.run(worker._check_keys())
    assert "1 entregas pendentes" in caplog.text and "expired:undecryptable" in caplog.text
    assert repo.get("ruim:1")["status"] == "pending"  # só avisa; não encerra nem recusa


# ---------------------------------------------------------------- A2 DNS lento
@pytest.mark.parametrize("guarded", [True, False])
def test_slow_dns_of_one_destination_does_not_stall_the_worker(
    services, repo, clock, monkeypatch, guarded
):
    """Antes: 8 consultas de DNS presas ocupavam o executor padrão (6 threads em 2 vCPU), que
    também atendia reserva e gravação do worker; nem um ``test://ok`` saía."""
    services.settings.block_private_destinations = guarded
    release = threading.Event()
    real = socket.getaddrinfo

    def slow(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        if host in (SLOW_HOST, SLOW_HOST.encode()):
            release.wait(15)  # servidor de nomes que não responde
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    for i in range(8):
        put(repo, key=f"lento:{i}", url=f"https://{SLOW_HOST}/x")
    clock.advance(1)
    put(repo, key="rapido", url="test://ok")
    worker = Worker(repo, services.maintenance, services.metrics, run_maintenance=False)
    poll = ThreadPoolExecutor(1)

    async def main() -> float:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(6))
        started = loop.time()
        task = asyncio.create_task(worker.run())
        try:
            while loop.time() - started < 5:
                status = await loop.run_in_executor(poll, lambda: repo.get("rapido")["status"])
                if status == "delivered":
                    break
                await asyncio.sleep(0.02)
            return loop.time() - started
        finally:
            release.set()
            worker.stop()
            await task

    elapsed = asyncio.run(main())
    poll.shutdown()
    assert repo.get("rapido")["status"] == "delivered"
    assert elapsed < 3, f"test://ok levou {elapsed:.1f}s com DNS lento em outro destino"


def test_concurrent_lookups_of_the_same_name_share_one_call(monkeypatch):
    calls: list[str] = []
    release = threading.Event()

    def counting(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(host)
        release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", counting)
    backend = guard.GuardedBackend(resolver_threads=4)

    async def main() -> list[list[str]]:
        tasks = [asyncio.create_task(backend.resolve("um.example", 443)) for _ in range(10)]
        # Um envio que desiste (timeout) não cancela a consulta dos outros.
        tasks[0].cancel()
        await asyncio.sleep(0.05)
        release.set()
        return await asyncio.gather(*tasks[1:])

    results = asyncio.run(main())
    backend.close()
    assert calls == ["um.example"]
    assert all(r == ["93.184.216.34"] for r in results)


def test_worker_db_calls_use_their_own_executor(services):
    worker = Worker(services.repo, services.maintenance, services.metrics)
    names: list[str] = []

    async def main() -> None:
        await worker._db(lambda: names.append(threading.current_thread().name))

    asyncio.run(main())
    assert names and names[0].startswith("mensageiro-worker-db")
    assert worker._db_executor is not None
    assert worker._db_executor._max_workers == WORKER_DB_THREADS  # type: ignore[attr-defined]
    worker.stop()
    asyncio.run(worker.run())  # o fim do run desliga o executor
    assert worker._db_executor is None


# ---------------------------------------------------------------- A3 deadlock worker × ingestão
def test_record_attempts_keeps_the_caller_order(repo, clock):
    for key in ("c", "a", "b"):
        put(repo, key=key)
    clock.advance(1000)
    claims = {c.key: c for c in repo.claim(10)}
    ok = AttemptResult(started_at=clock.now_ms(), duration_ms=1, status_code=200, success=True)
    out = repo.record_attempts(
        [(claims["c"], ok), (claims["a"], failure(clock)), (claims["b"], ok)]
    )
    assert out == ["delivered", "failed", "delivered"]


def test_record_attempts_and_ingestion_lock_in_the_same_order(repo, clock, backend, monkeypatch):
    """PostgreSQL: o worker gravava na ordem de chegada (b, a) e a ingestão trava por chave
    (a, b). Cada um segurava uma linha e esperava a outra: deadlock, uma transação abortada."""
    if backend != "postgres":
        pytest.skip("deadlock de linhas só no PostgreSQL (o SQLite serializa as escritas)")
    put(repo, key="a", url="https://a.example.com/x")
    put(repo, key="b", url="https://a.example.com/x")
    clock.advance(1)
    claims = {c.key: c for c in repo.claim(10)}
    real = Repository._record
    holding = threading.Event()
    go = threading.Event()

    def slow_record(self, conn, claim, result):  # type: ignore[no-untyped-def]
        out = real(self, conn, claim, result)
        if not holding.is_set():  # segura a primeira linha gravada até a ingestão chegar
            holding.set()
            go.wait(5)
        return out

    monkeypatch.setattr(Repository, "_record", slow_record)
    errors: dict[str, BaseException] = {}

    def worker() -> None:
        try:
            repo.record_attempts([(claims["b"], failure(clock)), (claims["a"], failure(clock))])
        except BaseException as exc:
            errors["worker"] = exc

    def ingest() -> None:
        holding.wait(5)
        threading.Timer(0.5, go.set).start()
        try:
            reqs = [
                PutRequest(key=k, url="https://a.example.com/x", payload={"v": 2}) for k in "ab"
            ]
            repo.put_many(reqs)
        except BaseException as exc:
            errors["ingest"] = exc

    threads = [threading.Thread(target=worker), threading.Thread(target=ingest)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors, {k: str(v).splitlines()[0] for k, v in errors.items()}
    assert repo.get("a")["revision"] == 2 and repo.get("b")["revision"] == 2


# ---------------------------------------------------------------- A4 checkpoint do SQLite
def _put_timed(repo: Repository, key: str) -> float:
    started = time.perf_counter()
    put(repo, key=key)
    return time.perf_counter() - started


@pytest.mark.parametrize("truncate", [False, True])
def test_checkpoint_does_not_hold_writers_for_seconds(services, backend, monkeypatch, truncate):
    """Antes: TRUNCATE a cada 300 s com o busy_timeout de 5 s; com um leitor aberto (CSV,
    relatório), o checkpoint segurava o lock de escrita e o PUT esperava ~5 s."""
    if backend != "sqlite":
        pytest.skip("checkpoint do WAL só no SQLite")
    if truncate:  # WAL "grande": força o caminho do TRUNCATE
        monkeypatch.setattr(maintenance, "WAL_TRUNCATE_BYTES", -1)
    repo = services.repo
    for i in range(50):
        put(repo, key=f"k{i}")
    busy_on_checkin: list[int] = []

    def on_checkin(dbapi_conn, _record):  # type: ignore[no-untyped-def]
        if dbapi_conn is not None:
            busy_on_checkin.append(dbapi_conn.execute("PRAGMA busy_timeout").fetchone()[0])

    event.listen(services.db.engine, "checkin", on_checkin)
    reader = services.db.engine.connect()
    reader.execute(select(webhooks.c.id)).all()  # leitor com snapshot aberto
    put(repo, key="depois-do-leitor")
    result: dict[str, Any] = {}
    t = threading.Thread(
        target=lambda: result.update(services.maintenance.sqlite_maintenance(force=True) or {})
    )
    t.start()
    time.sleep(0.2)
    elapsed = _put_timed(repo, "vitima")
    reader.rollback()
    reader.close()
    t.join(10)
    event.remove(services.db.engine, "checkin", on_checkin)
    assert elapsed < 1.0, f"PUT esperou {elapsed:.2f}s pelo checkpoint"
    assert result["checkpoint_mode"] == ("TRUNCATE" if truncate else "PASSIVE")
    assert repo.get("vitima")["status"] == "pending"
    # A espera curta do TRUNCATE não fica na conexão que volta ao pool.
    assert busy_on_checkin and set(busy_on_checkin) == {services.settings.sqlite_busy_timeout_ms}


def test_large_wal_is_truncated_when_nobody_is_reading(services, backend, monkeypatch):
    if backend != "sqlite":
        pytest.skip("checkpoint do WAL só no SQLite")
    monkeypatch.setattr(maintenance, "WAL_TRUNCATE_BYTES", 1)
    for i in range(200):
        put(services.repo, key=f"k{i}", payload={"x": "y" * 500})
    path = services.db.sqlite_path()
    assert path is not None
    wal = path.with_name(path.name + "-wal")
    before = wal.stat().st_size
    result = services.maintenance.sqlite_maintenance(force=True)
    assert result is not None and result["checkpoint_mode"] == "TRUNCATE"
    assert result["checkpoint_busy"] == 0
    # Zerado pelo TRUNCATE; o que sobra é do incremental_vacuum e do optimize logo depois.
    assert wal.stat().st_size < before / 4


# ---------------------------------------------------------------- A5 timeouts no PostgreSQL
def test_postgres_connections_have_tcp_keepalive(services, backend):
    if backend != "postgres":
        pytest.skip("parâmetros do libpq")
    with services.db.engine.connect() as conn:
        params = conn.connection.driver_connection.info.get_parameters()  # type: ignore[union-attr]
    assert params.get("keepalives") == "1"
    assert params.get("keepalives_idle") == "30"
    assert params.get("tcp_user_timeout") == "30000"


def test_worker_writes_have_lock_and_statement_timeout(services, repo, clock, backend):
    if backend != "postgres":
        pytest.skip("SET LOCAL statement_timeout só no PostgreSQL")
    with services.db.write(timed=True) as conn:
        assert conn.exec_driver_sql("SHOW statement_timeout").scalar() == "30s"
        assert conn.exec_driver_sql("SHOW lock_timeout").scalar() == "30s"
    with services.db.write() as conn:  # manutenção, recifragem: sem limite
        assert conn.exec_driver_sql("SHOW statement_timeout").scalar() == "0"

    services.settings.db_statement_timeout_seconds = 0.3
    put(repo, key="k")
    clock.advance(1000)
    [claim] = repo.claim(1)
    locker = services.db.engine.connect()
    locker.execute(select(webhooks.c.id).where(webhooks.c.key == "k").with_for_update())
    started = time.perf_counter()
    try:
        with pytest.raises(OperationalError) as info:
            repo.record_attempts([(claim, failure(clock))])
    finally:
        locker.rollback()
        locker.close()
    assert time.perf_counter() - started < 3
    assert db_down(info.value)  # o worker trata como banco indisponível: backoff e repete
    assert repo.record_attempts([(claim, failure(clock))]) == ["failed"]


def test_statement_timeout_setting_is_validated(tmp_path):
    with pytest.raises(ValidationError):
        make_settings("sqlite", tmp_path, db_statement_timeout_seconds=-1)


# ---------------------------------------------------------------- A6 pool do banco
def test_pool_covers_every_thread_that_uses_the_database(services, backend):
    s = services.settings
    pool = services.db.engine.pool
    total = pool.size() + pool._max_overflow  # type: ignore[attr-defined]
    assert total == s.db_pool_max_connections
    assert total >= s.threadpool_threads + s.ingest_writer_threads + WORKER_DB_THREADS + 2
    # PostgreSQL: 40 threads + 4 escritores + worker; antes eram 10 + 10.
    expected_threads = 8 if backend == "sqlite" else 40
    assert s.threadpool_threads == expected_threads


def test_busy_pool_with_healthy_database_does_not_time_out(services, backend):
    """Antes: 21 requisições simultâneas esgotavam 10 + 10 conexões e a 21ª esperava 1 s e
    levantava TimeoutError, tratado como banco fora (PUT no spool, 503)."""
    n = min(25, services.settings.db_pool_max_connections - 2)
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with services.db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                barrier.wait(10)  # todas com uma conexão ao mesmo tempo
                time.sleep(0.2)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=hold) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors[:1]


# ---------------------------------------------------------------- A7 reenvio durante o backoff
def test_success_is_not_resent_while_its_result_waits_for_the_database(
    services, repo, clock, monkeypatch
):
    """Antes: com a gravação em backoff por mais tempo que a reserva, o mesmo worker reservava
    de novo a entrega que o destino já tinha confirmado e reenviava."""
    put(repo, key="k", url="https://destino.example.com/x")
    sent: list[str] = []
    real = repo.record_attempts
    calls = {"n": 0}

    def flaky(items):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= 2:
            clock.advance(120_000)  # queda mais longa que a reserva (timeout + margem)
            raise OperationalError("UPDATE", {}, Exception("server closed the connection"))
        return real(items)

    monkeypatch.setattr(repo, "record_attempts", flaky)
    monkeypatch.setattr("mensageiro.worker.backoff_delay", lambda *_a: 0.3)
    services.settings.poll_interval = 0.05

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["webhook-id"])
        return httpx.Response(200)

    worker = Worker(
        repo, services.maintenance, services.metrics, run_maintenance=False,
        transport=httpx.MockTransport(respond),
    )  # fmt: skip

    async def main() -> None:
        task = asyncio.create_task(worker.run())
        loop = asyncio.get_running_loop()
        started = loop.time()
        while loop.time() - started < 5 and calls["n"] < 3:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # tempo para um eventual reenvio aparecer
        worker.stop()
        await task

    asyncio.run(main())
    assert len(sent) == 1, sent
    assert repo.get("k")["status"] == "delivered"


def test_claim_skips_ids_waiting_for_their_result(repo, clock):
    put(repo, key="a")
    put(repo, key="b")
    clock.advance(1000)
    first = {c.key: c for c in repo.claim(10)}
    clock.advance(10 * 60 * 1000)  # reservas expiradas
    again = repo.claim(10, None, {first["a"].id})
    assert [c.key for c in again] == ["b"]


# ---------------------------------------------------------------- A8 COMMIT do spool que falha
class _FailingCommit:
    """Conexão do spool cujo COMMIT falha como num disco cheio: o SQLite já desfez a transação."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql: str, *args: Any) -> Any:
        if sql == "COMMIT":
            self._conn.execute("ROLLBACK")
            raise sqlite3.OperationalError("database or disk is full")
        return self._conn.execute(sql, *args)

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_spool_commit_failure_reports_the_real_error(services, caplog):
    spool = services.spool
    req = PutRequest(key="k", url="https://cliente.example/cb", payload={"a": 1})
    spool.append(req, 1)  # abre o arquivo próprio
    own = spool._own
    real = own.conn
    own.conn = _FailingCommit(real)
    try:
        with (
            caplog.at_level(logging.ERROR, logger="mensageiro.spool"),
            pytest.raises(sqlite3.OperationalError, match="disk is full"),
        ):
            spool.append(req, 2)
    finally:
        own.conn = real
    assert "disk is full" in caplog.text
    assert "no transaction is active" not in caplog.text
    assert spool.pending == 1  # a entrada que falhou não conta


# ---------------------------------------------------------------- A9 synchronous do SQLite
def test_sqlite_synchronous_defaults_to_full(services, backend, tmp_path):
    if backend != "sqlite":
        pytest.skip("PRAGMA do SQLite")
    with services.db.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar() == 2  # FULL


def test_sqlite_synchronous_normal_is_opt_in(tmp_path):
    from mensageiro.db import Database

    db = Database(make_settings("sqlite", tmp_path, sqlite_synchronous="normal"))
    try:
        with db.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar() == 1  # NORMAL
    finally:
        db.dispose()
    with pytest.raises(ValidationError):
        make_settings("sqlite", tmp_path, sqlite_synchronous="OFF")


def test_vacuum_waits_its_turn_and_never_fails_the_round(services, backend, monkeypatch):
    """incremental_vacuum e optimize escrevem: por fora da fila de escrita do processo, sob
    escrita contínua, davam "database is locked" e a rodada de manutenção inteira falhava."""
    if backend != "sqlite":
        pytest.skip("manutenção do SQLite")
    holding = threading.Event()

    def writer() -> None:
        with services.db.write():
            holding.set()
            time.sleep(0.3)

    t = threading.Thread(target=writer)
    t.start()
    holding.wait(5)
    result = services.maintenance.sqlite_maintenance(force=True)
    t.join()
    assert result is not None and result["pages_released"] is not None  # esperou a vez

    def locked(*_a, **_kw):  # type: ignore[no-untyped-def]
        raise OperationalError("PRAGMA", {}, Exception("database is locked"))

    monkeypatch.setattr(services.db, "write", locked)
    result = services.maintenance.sqlite_maintenance(force=True)
    assert result is not None and result["pages_released"] is None  # adiado, sem exceção
