"""Versão 1.18.1 (D-88): qualquer ``2xx`` confirma, checkpoint sem gravação junto, conexão que o
destino fechou ociosa e a orientação ao receptor."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mensageiro.api.app import create_app
from mensageiro.maintenance import Maintenance
from mensageiro.policy import DeliveryOverrides
from mensageiro.services import build_services
from mensageiro.worker import Worker

from .conftest import make_settings, put


def worker_for(services: Any, handler: Any = None) -> Worker:
    return Worker(
        services.repo,
        Maintenance(services.repo),
        services.metrics,
        transport=httpx.MockTransport(handler) if handler else None,
        run_maintenance=False,
    )


# ---------------------------------------------------------------- 2xx confirma
@pytest.mark.anyio
@pytest.mark.parametrize("code", [200, 201, 202, 204, 299])
async def test_any_2xx_confirms_by_default(services, repo, code):
    put(repo, "a:1", url="https://a.example.com/w")
    worker = worker_for(services, lambda _: httpx.Response(code))
    async with worker.http_client() as http:
        result = await worker.send(http, repo.claim(1)[0])
    assert result.success and result.error is None and result.status_code == code


@pytest.mark.anyio
@pytest.mark.parametrize("code", [301, 400, 404, 500])
async def test_other_codes_still_fail(services, repo, code):
    put(repo, "a:1", url="https://a.example.com/w")
    worker = worker_for(services, lambda _: httpx.Response(code))
    async with worker.http_client() as http:
        assert not (await worker.send(http, repo.claim(1)[0])).success


def test_configured_codes_are_kept(tmp_path, monkeypatch):
    assert make_settings("sqlite", tmp_path).success_status_codes == list(range(200, 300))
    monkeypatch.setenv("MENSAGEIRO_SUCCESS_STATUS_CODES", "200,204")
    assert make_settings("sqlite", tmp_path).success_status_codes == [200, 204]
    monkeypatch.setenv("MENSAGEIRO_SUCCESS_STATUS_CODES", "2xx, 409")
    assert make_settings("sqlite", tmp_path).success_status_codes == [*range(200, 300), 409]


@pytest.mark.anyio
async def test_codes_chosen_for_the_key_win(services, repo):
    delivery = DeliveryOverrides(success_status_codes=[200])
    put(repo, "a:1", url="https://a.example.com/w", delivery=delivery)
    worker = worker_for(services, lambda _: httpx.Response(204))
    async with worker.http_client() as http:
        assert not (await worker.send(http, repo.claim(1)[0])).success


# ---------------------------------------------------------------- checkpoint
@pytest.fixture
def lite(tmp_path):
    svc = build_services(make_settings("sqlite", tmp_path))
    put(svc.repo, "a:1")
    yield svc
    svc.db.dispose()


def test_nobody_writes_during_the_checkpoint(lite, monkeypatch):
    """Nem este processo, nem outro: a trava de gravação do arquivo está tomada."""
    seen: list[str] = []
    original = lite.db.engine.raw_connection

    class Cursor:
        def __init__(self, cur: Any) -> None:
            self.cur = cur

        def __getattr__(self, name: str) -> Any:
            return getattr(self.cur, name)

        def execute(self, sql: str, *args: Any) -> Any:
            if "wal_checkpoint" in sql:
                other = sqlite3.connect(lite.db.sqlite_path(), timeout=0, isolation_level=None)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    seen.append("outro processo gravaria junto")
                except sqlite3.OperationalError as exc:
                    seen.append(str(exc))
                other.close()
            return self.cur.execute(sql, *args)

    def raw_connection() -> Any:
        raw = original()
        cursor = raw.cursor
        monkeypatch.setattr(raw, "cursor", lambda: Cursor(cursor()), raising=False)
        return raw

    monkeypatch.setattr(lite.db.engine, "raw_connection", raw_connection)
    result = lite.maintenance.sqlite_maintenance(force=True)
    assert seen == ["database is locked"]
    assert result["checkpoint_mode"] == "PASSIVE" and result["checkpoint_busy"] == 0
    assert result["checkpointed_pages"] == result["wal_pages"] > 0


def test_checkpoint_waits_for_the_write_in_progress(lite):
    done = threading.Event()

    def run() -> None:
        lite.db.checkpoint("PASSIVE", 5_000)
        done.set()

    with lite.db.write():
        thread = threading.Thread(target=run)
        thread.start()
        assert not done.wait(0.3)
    assert done.wait(5)
    thread.join()


def test_checkpoint_gives_up_when_another_process_writes(tmp_path):
    svc = build_services(make_settings("sqlite", tmp_path, sqlite_busy_timeout_ms=100))
    put(svc.repo, "a:1")
    other = sqlite3.connect(svc.db.sqlite_path(), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    assert svc.db.checkpoint("PASSIVE", 100) == (1, -1, -1)
    other.execute("ROLLBACK")
    other.close()
    assert svc.db.checkpoint("PASSIVE", 100)[0] == 0
    put(svc.repo, "a:2")  # nenhuma trava ficou para trás
    svc.db.dispose()


def test_info_shows_the_sqlite_version(client, services):
    expected = sqlite3.sqlite_version if services.db.is_sqlite else None
    assert client.get("/v1/info").json()["sqlite_version"] == expected


# ---------------------------------------------------------------- conexão que o destino fechou
class Target:
    """Destino que fecha a conexão ao receber o segundo pedido por ela, sem responder: é o que se
    vê quando ele a encerra por ociosidade no instante do reuso."""

    def __init__(self, always: bool = False) -> None:
        self.always = always  # fecha sem responder também na conexão nova
        self.connections = 0
        self.ids: list[str] = []

    async def __aenter__(self) -> Target:
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/w"
        return self

    async def __aexit__(self, *_: object) -> None:
        self.server.close()

    async def serve(self, reader: Any, writer: Any) -> None:
        self.connections += 1
        for turn in range(2):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError:  # quem envia fechou primeiro
                break
            fields = dict(line.split(": ", 1) for line in head.decode().split("\r\n")[1:-2])
            fields = {k.lower(): v for k, v in fields.items()}
            await reader.readexactly(int(fields["content-length"]))
            self.ids.append(fields["webhook-id"])
            if turn or self.always:
                break
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        writer.close()


@pytest.fixture
def open_net(tmp_path):
    """Sem o bloqueio de rede interna: o destino do teste está em 127.0.0.1."""
    svc = build_services(make_settings("sqlite", tmp_path, block_private_destinations=False))
    yield svc
    svc.db.dispose()


@pytest.mark.anyio
async def test_connection_closed_while_idle_is_not_a_failure(open_net):
    worker = worker_for(open_net)
    async with Target() as target, worker.http_client() as http:
        for i in range(3):
            put(open_net.repo, f"a:{i}", url=target.url)
        claims = open_net.repo.claim(3)
        results = [await worker.send(http, c) for c in claims]
        assert worker._fresh is not None
        await worker._fresh.aclose()
    assert [r.success for r in results] == [True, True, True], results
    # O segundo saiu pela conexão velha e de novo pela nova, com o mesmo id.
    second = claims[1].message_id
    assert target.ids.count(second) == 2 and target.ids.count(claims[0].message_id) == 1


@pytest.mark.anyio
async def test_new_connection_closed_without_answer_fails_once(open_net):
    """Conexão nova que cai sem resposta é problema do destino: conta como falha, sem repetir."""
    worker = worker_for(open_net)
    async with Target(always=True) as target, worker.http_client() as http:
        put(open_net.repo, "a:1", url=target.url)
        result = await worker.send(http, open_net.repo.claim(1)[0])
    assert not result.success and "disconnected" in result.error
    assert target.connections == 1 and worker._fresh is None


@pytest.mark.anyio
async def test_repeats_only_once(open_net):
    """Se a conexão nova também cai, a tentativa falha: nada de insistir."""
    worker = worker_for(open_net)
    async with Target() as target, worker.http_client() as http:
        for i in range(2):
            put(open_net.repo, f"a:{i}", url=target.url)
        first, second = open_net.repo.claim(2)
        assert (await worker.send(http, first)).success
        target.always = True
        result = await worker.send(http, second)
        await worker._fresh.aclose()
    assert not result.success and target.ids.count(second.message_id) == 2


# ---------------------------------------------------------------- orientação ao receptor
def test_guide_tells_the_real_deadline(tmp_path):
    svc = build_services(make_settings("sqlite", tmp_path, timeout_seconds=7))
    with TestClient(create_app(svc)) as client:
        guide = client.get("/assinatura.md").text
    assert "em até 7 segundos" in guide and "{prazo}" not in guide
    assert guide.index("Guarde o webhook") < guide.index("Processe depois de responder")
    svc.db.dispose()
