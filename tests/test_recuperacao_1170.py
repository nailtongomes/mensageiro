"""Versão 1.17.0 (D-86): o serviço se recupera sozinho de falhas parciais."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from mensageiro import hosthealth, recycle, worker
from mensageiro.api.app import create_app
from mensageiro.hosthealth import HostHealth
from mensageiro.maintenance import Maintenance
from mensageiro.repository import RECOVERY_PER_SECOND, PutRequest
from mensageiro.schema import webhooks
from mensageiro.worker import Worker

from .conftest import put


# ---------------------------------------------------------------- vigia do processo
def child_script(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "filho.py"
    script.write_text(
        "import os, signal, sys, time\n"
        f"runs = {str(tmp_path / 'partidas')!r}\n"
        "reason = os.environ.get('MENSAGEIRO_RESTART_REASON', '-')\n"
        "with open(runs, 'a') as f: f.write(reason + '\\n')\n"
        "first = len(open(runs).readlines()) == 1\n"
        "fd = int(os.environ['MENSAGEIRO_WATCH_FD'])\n" + textwrap.dedent(body)
    )
    return [sys.executable, str(script)]


def test_supervisor_replaces_a_child_that_stops_beating(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(recycle, "WATCH_POLL_SECONDS", 0.1)
    monkeypatch.setattr(recycle, "STUCK_DUMP_SECONDS", 0.05)
    command = child_script(
        tmp_path,
        """
        if first:
            os.write(fd, b"1\\n")
            os.kill(os.getpid(), signal.SIGSTOP)  # vivo, mas sem responder a nada
        sys.exit(3)
        """,
    )
    started = time.monotonic()
    assert recycle.supervise(command) == 3
    assert time.monotonic() - started < 10
    # O filho seguinte sabe por que nasceu.
    assert (tmp_path / "partidas").read_text().split() == ["-", "travado"]
    assert "sem responder" in caplog.text


def test_supervisor_waits_for_a_slow_start(tmp_path, monkeypatch):
    """Sem o primeiro batimento, o filho ainda está na partida (migration, espera do banco)."""
    monkeypatch.setattr(recycle, "WATCH_POLL_SECONDS", 0.05)
    command = child_script(tmp_path, "time.sleep(1)\nsys.exit(3)\n")
    assert recycle.supervise(command) == 3
    assert (tmp_path / "partidas").read_text().split() == ["-"]


def test_supervisor_reports_a_crash_to_the_next_child(tmp_path, monkeypatch):
    monkeypatch.setattr(recycle, "CHILD_MIN_LIFE_SECONDS", 0.0)
    command = child_script(tmp_path, "sys.exit(9 if first else 3)\n")
    assert recycle.supervise(command) == 3
    assert (tmp_path / "partidas").read_text().splitlines() == ["-", "código 9"]


def test_heartbeat_without_supervisor_detects_a_blocked_loop(monkeypatch):
    monkeypatch.setattr(recycle, "WATCH_POLL_SECONDS", 0.05)
    stuck: list[float] = []
    beat = recycle.Heartbeat(0.3)
    beat.start(on_stuck=lambda: stuck.append(time.monotonic()))
    time.sleep(0.6)
    assert not stuck  # partida: sem batimento ainda, não conta
    for _ in range(8):
        beat.beat()
        time.sleep(0.1)
    assert not stuck
    time.sleep(1)
    assert len(stuck) == 1


def test_heartbeat_off_does_nothing(monkeypatch):
    beat = recycle.Heartbeat(0)
    beat.start(on_stuck=lambda: pytest.fail("vigia desligado"))
    beat.beat()
    assert beat._watch is None


def test_restart_is_written_to_the_audit(services, client):
    client.app.state.record_restart("travado")
    [row] = client.get("/v1/audit?action=process_restart").json()["items"]
    assert row["actor"] == "sistema" and row["note"] == "travado"


# ---------------------------------------------------------------- worker
def make_worker(services: Any, handler: Any, **kw: Any) -> Worker:
    return Worker(
        services.repo,
        Maintenance(services.repo),
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
        **kw,
    )


async def until(check: Any) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, "não aconteceu a tempo"
        await asyncio.sleep(0.02)


@pytest.mark.anyio
async def test_unexpected_error_in_one_batch_does_not_stop_the_writer(services, repo, monkeypatch):
    w = make_worker(services, lambda r: httpx.Response(200))
    real, calls = w._write_with_backoff, []

    async def flaky(batch: Any) -> Any:
        calls.append(len(batch))
        if len(calls) == 1:
            raise ZeroDivisionError("defeito")
        return await real(batch)

    monkeypatch.setattr(w, "_write_with_backoff", flaky)
    put(repo, "a:1")
    task = asyncio.create_task(w.run())
    await until(lambda: calls)
    put(repo, "a:2")
    w.notify()
    await until(lambda: repo.get("a:2")["status"] == "delivered")
    w.stop()
    await task
    assert repo.get("a:1")["status"] == "pending"  # refeita quando a reserva vencer


@pytest.mark.anyio
@pytest.mark.parametrize("loop_name", ["_result_writer", "_heartbeat_loop"])
async def test_worker_falls_when_a_background_task_dies(services, repo, monkeypatch, loop_name):
    """Antes, sem o gravador o worker constava como ativo e nada mais era registrado."""
    w = make_worker(services, lambda r: httpx.Response(200))

    async def dies(*_: Any) -> None:
        await asyncio.sleep(0.1)
        raise ZeroDivisionError("defeito")

    monkeypatch.setattr(w, loop_name, dies)
    put(repo, "a:1")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="dies parou: defeito"):
        await w.run()
    assert time.monotonic() - started < 5  # sem esperar o dreno inteiro


def test_serve_replaces_the_worker_whose_writer_died(services, repo, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr("mensageiro.api.app.WORKER_RESTART_MAX_SECONDS", 0.1)
    real, first = Worker._result_writer, []

    async def once(self: Worker, max_batch: int = 256) -> None:
        if not first:
            first.append(self)
            raise ZeroDivisionError("defeito")
        await real(self, max_batch)

    monkeypatch.setattr(Worker, "_result_writer", once)
    app = create_app(services, run_worker=True)
    with TestClient(app, headers={"authorization": "Bearer test-token"}) as c:
        deadline = time.monotonic() + 15
        while c.get("/ready").json()["worker"] != {"state": "running", "crashes": 1}:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        put(repo, "a:1", url="test://ok")
        while repo.get("a:1")["status"] != "delivered":
            assert time.monotonic() < deadline
            time.sleep(0.05)


# ---------------------------------------------------------------- resposta lenta
class SlowBody(httpx.AsyncByteStream):
    def __init__(self, first: bytes = b"", wait: float = 30) -> None:
        self.first, self.wait, self.closed = first, wait, False

    async def __aiter__(self) -> Any:
        if self.first:
            yield self.first
        await asyncio.sleep(self.wait)
        yield b"fim"

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_confirmed_delivery_does_not_wait_for_a_slow_body(services, repo, monkeypatch):
    monkeypatch.setattr(worker, "BODY_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(worker, "BODY_WAIT_FAILED_SECONDS", 0.1)
    put(repo, "ok:1")
    put(repo, "ruim:1")
    body = SlowBody(b"motivo parcial")
    w = make_worker(services, lambda r: httpx.Response(200, stream=body))
    ok, bad = sorted(repo.claim(10), key=lambda c: c.key)
    async with w.http_client() as http:
        started = time.monotonic()
        done = await w.send(http, ok)
        assert done.success and done.error is None and done.response_excerpt is None
        assert time.monotonic() - started < 2 and body.closed
    w = make_worker(services, lambda r: httpx.Response(500, stream=SlowBody(b"motivo parcial")))
    async with w.http_client() as http:
        failed = await w.send(http, bad)
    # O que já tinha chegado da recusa continua no painel.
    assert (failed.error, failed.response_excerpt) == ("HTTP 500", "motivo parcial")


# ---------------------------------------------------------------- volta do destino
def later(services: Any, key: str, **values: Any) -> None:
    with services.db.write() as conn:
        conn.execute(update(webhooks).where(webhooks.c.key == key).values(**values))


@pytest.mark.anyio
async def test_waiting_deliveries_go_out_when_the_destination_returns(services, repo, clock):
    """A agenda da chave pode marcar a próxima tentativa para 6 h depois; o destino já voltou."""
    now, hours = clock.now_ms(), 6 * 3_600_000
    for i in range(30):
        put(repo, f"fora:{i}", url="https://a.example.com/x")
        later(services, f"fora:{i}", attempts=4, next_attempt_at=now + hours, last_status_code=503)
    put(repo, "timeout:1", url="https://a.example.com/x")
    later(services, "timeout:1", attempts=4, next_attempt_at=now + hours, last_error="timeout")
    # Recusa do pedido (404) e outro destino: seguem a agenda deles.
    put(repo, "recusa:1", url="https://a.example.com/x")
    later(services, "recusa:1", attempts=4, next_attempt_at=now + hours, last_status_code=404)
    put(repo, "outro:1", url="https://b.example.com/x")
    later(services, "outro:1", attempts=4, next_attempt_at=now + hours, last_status_code=503)
    put(repo, "nova:1", url="https://a.example.com/x")

    w = make_worker(services, lambda r: httpx.Response(200))
    task = asyncio.create_task(w.run())
    await until(lambda: repo.get("nova:1")["status"] == "delivered")
    w.stop()
    await task
    keys = [*(f"fora:{i}" for i in range(30)), "timeout:1"]
    waits = [(repo.get(k)["next_attempt_at"] or now) - now for k in keys]
    limit = 31 * 1000 // RECOVERY_PER_SECOND
    assert max(waits) <= limit and len(set(waits)) > 20  # espalhadas, não todas de uma vez
    for key in ("recusa:1", "outro:1"):
        assert repo.get(key)["next_attempt_at"] == now + hours
        assert repo.get(key)["attempts"] == 4


def test_advance_respects_pause_and_running_deliveries(services, repo, clock):
    now = clock.now_ms()
    for key in ("pausada", "enviando", "logo"):
        put(repo, key, url="https://a.example.com/x")
        later(services, key, attempts=2, last_status_code=503, next_attempt_at=now + 3_600_000)
    later(services, "pausada", paused_left_ms=1000, next_attempt_at=None)
    later(services, "enviando", lease_token="t", lease_expires_at=now + 60_000)
    later(services, "logo", next_attempt_at=now + 1)
    assert repo.advance_host("a.example.com") <= 1  # só "logo", e só se for para mais cedo
    assert repo.get("pausada")["paused"] and repo.get("pausada")["next_attempt_at"] is None
    assert repo.get("enviando")["next_attempt_at"] == now + 3_600_000
    assert repo.get("logo")["next_attempt_at"] <= now + 1
    assert repo.advance_host("ninguem.example.com") == 0


def health() -> HostHealth:
    return HostHealth(1, 5, 300, 0.25, 32, 8)


def test_an_oscillating_destination_is_not_advanced_every_time():
    """Uma rota responde e outra, no mesmo servidor, falha sempre: cada resposta boa não pode
    dar mais uma tentativa à rota ruim."""
    h, now, advanced = health(), 1_000_000, []
    for minute in range(24 * 60):
        at = now + minute * 60_000
        h.observe("a", 500, False, at)
        h.observe("a", 200, True, at + 1)
        if h.take_recovery("a", at + 1):
            advanced.append(minute)
    assert advanced[:4] == [0, 5, 15, 35]
    assert len(advanced) <= 10  # em 24 h; pela agenda padrão já seriam 4 por chave


def test_recovery_is_asked_again_after_the_wait():
    h, now = health(), 1_000_000
    h.observe("a", 200, True, now)
    assert h.take_recovery("a", now) and not h.take_recovery("a", now)
    h.observe("a", None, False, now + 1000)
    h.observe("a", 200, True, now + 2000)
    assert not h.take_recovery("a", now + 2000)  # cedo demais: fica marcado
    h.observe("a", 200, True, now + hosthealth.RECOVERY_WAIT_MS)
    assert h.take_recovery("a", now + hosthealth.RECOVERY_WAIT_MS)
    h.observe("a", None, False, now + 400_000)
    assert not h.take_recovery("a", now + 9_000_000)  # fora do ar: nada a antecipar


# ---------------------------------------------------------------- spool
class Broken:
    """Conexão que falha num comando, uma vez."""

    def __init__(self, conn: sqlite3.Connection, command: str, exc: Exception) -> None:
        self._conn, self._command, self._exc = conn, command, exc

    def execute(self, sql: str, *args: Any) -> Any:
        if self._exc and sql.startswith(self._command):
            exc, self._exc = self._exc, None  # type: ignore[assignment]
            raise exc
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def request(key: str = "a:1") -> PutRequest:
    return PutRequest(key=key, url="https://example.com/cb", payload={"n": 1})


def test_spool_opens_again_after_the_disk_was_full(services, monkeypatch):
    """Antes: "spool já está em uso" (erro 500) até reiniciar, mesmo com espaço de novo."""
    from mensageiro import spool as module

    real, failures = module._SpoolFile, [1, 1]

    def full(path: Path, lock: Any) -> Any:
        if failures:
            failures.pop()
            raise sqlite3.OperationalError("database or disk is full")
        return real(path, lock)

    monkeypatch.setattr(module, "_SpoolFile", full)
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            services.spool.append(request(), 1)
    services.spool.append(request(), 1)
    assert services.spool.pending == 1


def test_failed_removal_from_the_spool_does_not_lock_it(services, repo):
    spool = services.spool
    spool.append(request(), 1)
    own = spool._own
    own.conn = Broken(own.conn, "COMMIT", sqlite3.OperationalError("database or disk is full"))
    with pytest.raises(sqlite3.OperationalError):
        spool.consolidate(repo.put_many)
    assert not own.conn.in_transaction and spool.pending == 1
    spool.append(request("a:2"), 2)
    spool.consolidate(repo.put_many)  # a primeira é repetida: mesma chave e conteúdo
    assert spool.pending == 0
    assert repo.get("a:1")["revision"] == 1 and repo.get("a:2")["revision"] == 1


def corrupt() -> sqlite3.DatabaseError:
    exc = sqlite3.DatabaseError("database disk image is malformed")
    exc.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    return exc


def test_damaged_spool_file_is_replaced(services, caplog):
    spool = services.spool
    spool.append(request(), 1)
    old = spool._own
    old.conn = Broken(old.conn, "BEGIN", corrupt())
    with pytest.raises(sqlite3.DatabaseError):
        spool.append(request("a:2"), 2)
    spool.append(request("a:3"), 3)  # já no arquivo novo
    assert spool._own.path != old.path and old.path.exists() and spool.pending == 1
    assert "corrompido" in caplog.text


def test_damaged_orphan_does_not_block_the_others(services, repo, clock):
    from mensageiro.spool import Spool

    directory = services.spool.dir
    for i in range(2):
        dead = Spool(directory, repo.box, clock)
        dead.append(request(f"o:{i}"), 1)
        dead._own.conn.close()
        dead._own.lock.close()
    first = sorted(directory.glob("spool-*.db"))[0]
    data = bytearray(first.read_bytes())
    data[4096:] = b"\xff" * (len(data) - 4096)  # o cabeçalho abre; as páginas, não
    first.write_bytes(data)
    services.spool.consolidate(repo.put_many)
    found = [k for k in ("o:0", "o:1") if repo.list(filters(k))["items"]]
    assert len(found) == 1 and first.exists()


def filters(key: str) -> Any:
    from mensageiro.repository import Filters

    return Filters(key_prefix=key)


def test_unexpected_spool_error_is_a_503(services, client, monkeypatch):
    def down(*_: Any, **__: Any) -> None:
        raise OperationalError("PUT", {}, Exception("banco fora"))

    monkeypatch.setattr(services.repo, "put_many", down)
    monkeypatch.setattr(
        services.spool, "append_many", lambda items: (_ for _ in ()).throw(RuntimeError("em uso"))
    )
    r = client.put("/v1/webhooks/a:1", json={"url": "https://example.com/x", "payload": {}})
    assert r.status_code == 503 and r.json()["retryable"] is True
    assert "Retry-After" in r.headers


# ---------------------------------------------------------------- manutenção
def boom(*_: Any) -> None:
    raise ZeroDivisionError("defeito")


@pytest.mark.parametrize("step", ["canary", "prune", "expire_due"])
def test_broken_maintenance_step_does_not_stop_the_others(
    services, repo, clock, monkeypatch, step, client
):
    m = services.maintenance
    ran: list[str] = []
    monkeypatch.setattr(m, step, boom)
    monkeypatch.setattr(m.backup, "run_if_due", lambda: ran.append("backup"))
    if step != "expire_due":
        put(repo, "velha:1")
        later(services, "velha:1", expires_at=clock.now_ms() - 1)
    result = m.run_once()
    name = {"expire_due": "expired"}.get(step, step)
    assert result["errors"] == {name: "ZeroDivisionError: defeito"}
    if services.db.is_sqlite:
        assert ran == ["backup"]  # antes, o backup deixava de ser feito
    if step != "expire_due":
        assert repo.get("velha:1")["status"] == "expired"
    [alert] = [a for a in client.get("/v1/alerts").json()["alerts"] if "maintenance" in a["id"]]
    assert alert["severity"] == "warning" and "defeito" in alert["message"]

    monkeypatch.undo()
    assert "errors" not in m.run_once()
    assert not [a for a in services.alerts.evaluate() if a.id == "maintenance_failed"]


def test_nothing_expires_while_the_pause_step_is_broken(services, repo, clock, monkeypatch):
    """O prazo de um destino pausado não corre (D-82): sem conferir as pausas, não expira."""
    monkeypatch.setattr(services.maintenance.destinations, "tick", boom)
    put(repo, "velha:1")
    later(services, "velha:1", expires_at=clock.now_ms() - 1)
    result = services.maintenance.run_once()
    assert set(result["errors"]) == {"destinations"} and "expired" not in result
    assert repo.get("velha:1")["status"] == "pending"


def test_database_down_still_stops_the_round(services, monkeypatch):
    def down(*_: Any) -> None:
        raise OperationalError("x", {}, Exception("banco fora"))

    monkeypatch.setattr(services.maintenance, "expire_due", down)
    monkeypatch.setattr(services.db, "ping", down)
    with pytest.raises(OperationalError):
        services.maintenance.run_once()
