"""Caso FlaskHub v2 (issue #13): versão por data, empate resolvido pelo serviço e entrega ordenada.

D-46 (empate e data como versão) e D-47 (entrega ordenada por chave).
"""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest
from sqlalchemy import select

from mensageiro.repository import AttemptResult, Conflict, PutRequest
from mensageiro.schema import audit_log
from mensageiro.versions import datetime_to_version
from mensageiro.worker import Worker

from .conftest import put

TS = 1_764_950_400_000  # updated_at em epoch ms, resolução de 1 s
URL = "https://cliente.example/cb"


def ok(clock):  # type: ignore[no-untyped-def]
    return AttemptResult(clock.now_ms(), 5, 200, True)


def fail(clock):  # type: ignore[no-untyped-def]
    return AttemptResult(clock.now_ms(), 5, 503, False, error="HTTP 503")


def audit_rows(services, action):  # type: ignore[no-untyped-def]
    with services.db.read() as conn:
        return conn.execute(select(audit_log).where(audit_log.c.action == action)).mappings().all()


# ------------------------------------------------------------------ empate (D-46)
def test_empate_continua_409_por_padrao(repo):
    put(repo, key="42:1", payload={"task_status": "executando"}, source_version=TS)
    with pytest.raises(Conflict):
        put(repo, key="42:1", payload={"task_status": "pendente"}, source_version=TS)


def test_empate_com_replace_vira_nova_revisao_auditada(services, repo):
    put(repo, key="42:1", payload={"task_status": "executando"}, source_version=TS)
    r = put(
        repo,
        key="42:1",
        payload={"task_status": "pendente"},
        source_version=TS,
        on_version_tie="replace",
    )
    assert (r.revision, r.changed, r.source_version) == (2, True, TS)
    got = repo.get("42:1")
    assert got["payload"] == {"task_status": "pendente"} and got["revision"] == 2
    [row] = audit_rows(services, "version_tie")
    assert row["actor"] == "origem" and row["target"] == "42:1"
    assert "substituída pela 2" in row["note"]


def test_empate_com_mesmo_conteudo_continua_repeticao(services, repo):
    put(repo, key="42:1", payload={"s": "a"}, source_version=TS, on_version_tie="replace")
    r = put(repo, key="42:1", payload={"s": "a"}, source_version=TS, on_version_tie="replace")
    assert (r.revision, r.changed) == (1, False)
    assert audit_rows(services, "version_tie") == []


def test_versao_menor_continua_409_com_replace(repo):
    put(repo, key="42:1", payload={"s": "b"}, source_version=TS)
    with pytest.raises(Conflict):
        put(repo, key="42:1", payload={"s": "a"}, source_version=TS - 1, on_version_tie="replace")


def test_politica_padrao_do_servidor(services, repo):
    services.settings.version_tie = "replace"
    put(repo, key="42:1", payload={"s": "a"}, source_version=TS)
    assert put(repo, key="42:1", payload={"s": "b"}, source_version=TS).revision == 2
    # O PUT pode pedir o comportamento estrito mesmo com o padrão "replace".
    with pytest.raises(Conflict):
        put(repo, key="42:1", payload={"s": "c"}, source_version=TS, on_version_tie="reject")


def test_complemento_terminal_no_mesmo_segundo(repo):
    kw = {"source_version": TS, "terminal": True, "event": "order.entregue"}
    put(repo, key="42:2", payload={"s": "entregue"}, **kw)
    # Sem a política, continua ignorado (D-39 exige versão maior).
    r = put(repo, key="42:2", payload={"s": "entregue", "pdf": "x.pdf"}, **kw)
    assert r.ignored and r.reason == "terminal"
    r = put(
        repo, key="42:2", payload={"s": "entregue", "pdf": "x.pdf"}, on_version_tie="replace", **kw
    )
    assert not r.ignored and r.revision == 2
    got = repo.get("42:2")
    assert got["terminal"] and got["payload"]["pdf"] == "x.pdf"


def test_empate_nao_reabre_chave_terminal(repo):
    put(
        repo,
        key="42:2",
        payload={"s": "entregue"},
        source_version=TS,
        terminal=True,
        event="order.entregue",
    )
    # Aviso atrasado de outro estado, mesmo segundo: continua ignorado (D-10).
    r = put(
        repo,
        key="42:2",
        payload={"s": "executando"},
        source_version=TS,
        event="order.executando",
        on_version_tie="replace",
    )
    assert r.ignored and r.reason == "terminal"


def test_empate_no_spool_vira_revisao_e_nao_conflito(services, clock):
    base = {"key": "42:5", "url": URL, "source_version": TS, "on_version_tie": "replace"}
    services.repo.put(PutRequest(payload={"s": "executando"}, **base))  # type: ignore[arg-type]
    services.spool.append(
        PutRequest(payload={"s": "pendente"}, **base),  # type: ignore[arg-type]
        received_at=clock.now_ms(),
    )
    report = services.spool.consolidate(services.repo.put_many)
    assert report.applied == 1 and report.ignored == 0
    got = services.repo.get("42:5")
    assert got["payload"] == {"s": "pendente"} and got["revision"] == 2


# ------------------------------------------------------------------ data como versão (D-46)
def test_conversao_da_data():
    assert datetime_to_version("1970-01-01T00:00:00Z") == 0
    assert datetime_to_version("2026-12-05T10:00:00.123456-03:00") == datetime_to_version(
        "2026-12-05T13:00:00.123456Z"
    )
    assert (
        datetime_to_version("2026-12-05T13:00:00.5Z")
        == datetime_to_version("2026-12-05T13:00:00Z") + 500_000
    )
    for bad in (
        "2026-12-05T10:00:00",  # sem fuso
        "2026-12-05",
        "2026-12-05T10:00:00.1234567Z",  # mais que µs
        "ontem",
    ):
        with pytest.raises(ValueError):
            datetime_to_version(bad)


def test_data_iso_e_aceita_como_versao(client):
    body = {"url": URL, "payload": {"a": 1}, "source_version": "2026-12-05T10:00:00.123456-03:00"}
    r = client.put("/v1/webhooks/42:4", json=body)
    assert r.status_code == 201, r.text
    micros = datetime_to_version("2026-12-05T10:00:00.123456-03:00")
    assert r.json()["source_version"] == micros
    # Mesmo instante em outro fuso: mesma versão; conteúdo igual é repetição.
    same = {**body, "source_version": "2026-12-05T13:00:00.123456Z"}
    assert client.put("/v1/webhooks/42:4", json=same).json()["changed"] is False
    # Um microssegundo depois, conteúdo novo: nova revisão.
    newer = {"url": URL, "payload": {"a": 2}, "source_version": "2026-12-05T13:00:00.123457Z"}
    assert client.put("/v1/webhooks/42:4", json=newer).json()["revision"] == 2
    older = {"url": URL, "payload": {"a": 3}, "source_version": "2026-12-05T13:00:00Z"}
    assert client.put("/v1/webhooks/42:4", json=older).status_code == 409


@pytest.mark.parametrize(
    "value", ["2026-12-05T10:00:00", "2026-12-05", "1969-12-31T23:59:59Z", "abc", "-1"]
)
def test_data_invalida_e_422(client, value):
    r = client.put(
        "/v1/webhooks/42:4", json={"url": URL, "payload": {"a": 1}, "source_version": value}
    )
    assert r.status_code == 422


def test_lote_com_data_e_empate(client):
    item = {
        "key": "42:6",
        "url": URL,
        "source_version": "2026-12-05T10:00:00-03:00",
        "on_version_tie": "replace",
    }
    r = client.post(
        "/v1/webhooks:batch",
        json={
            "items": [
                {**item, "payload": {"s": "executando"}},
                {**item, "payload": {"s": "pendente"}},
            ]
        },
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [x["revision"] for x in results] == [1, 2]
    assert client.get("/v1/webhooks/42:6").json()["payload"] == {"s": "pendente"}


# ------------------------------------------------------------------ entrega ordenada (D-47)
def test_revisao_nova_so_e_reservada_depois_do_resultado_da_antiga(repo, clock):
    put(repo, key="42:3", payload={"s": "executando"}, source_version=TS)
    [first] = repo.claim(10)
    assert first.revision == 1
    put(repo, key="42:3", payload={"s": "entregue"}, source_version=TS + 1000)
    assert repo.claim(10) == []  # a 1 ainda está em voo
    assert repo.get("42:3")["in_flight"] is True
    # O resultado da 1 não marca a 2 como entregue, mas solta a chave.
    assert repo.record_attempt(first, ok(clock)) == "superseded"
    got = repo.get("42:3")
    assert (got["status"], got["revision"], got["attempts"]) == ("pending", 2, 0)
    [second] = repo.claim(10)
    assert second.revision == 2 and second.body == b'{"s":"entregue"}'
    assert repo.record_attempt(second, ok(clock)) == "delivered"


def test_falha_da_antiga_nao_conta_na_nova(repo, clock):
    put(repo, key="42:3", payload={"s": "a"})
    [first] = repo.claim(10)
    put(repo, key="42:3", payload={"s": "b"})
    assert repo.record_attempt(first, fail(clock)) == "superseded"
    got = repo.get("42:3")
    assert (got["attempts"], got["last_error"], got["next_attempt_at"]) == (
        0,
        None,
        clock.now_ms(),
    )
    assert [c.revision for c in repo.claim(10)] == [2]


def test_reserva_presa_expira_e_libera_a_revisao_nova(repo, clock):
    put(repo, key="42:3", payload={"s": "a"})
    [first] = repo.claim(10)
    put(repo, key="42:3", payload={"s": "b"})
    assert repo.claim(10) == []
    # Worker caiu no meio do envio: a reserva expira e a revisão nova sai.
    clock.advance(first.policy.timeout_seconds + repo.settings.lease_margin_seconds + 1)
    [second] = repo.claim(10)
    assert second.revision == 2
    assert repo.record_attempt(first, ok(clock)) == "superseded"
    # O resultado atrasado da antiga não solta a reserva da nova.
    assert repo.claim(10) == []
    assert repo.record_attempt(second, ok(clock)) == "delivered"


def test_varias_revisoes_durante_o_voo_enviam_so_a_mais_nova(repo, clock):
    put(repo, key="42:3", payload={"s": "a"})
    [first] = repo.claim(10)
    for s in ("b", "c", "d"):
        put(repo, key="42:3", payload={"s": s})
    repo.record_attempt(first, fail(clock))
    [last] = repo.claim(10)
    assert (last.revision, last.body) == (4, b'{"s":"d"}')


def test_destino_recebe_em_ordem_e_nunca_em_paralelo(services, repo):
    services.settings.poll_interval = 0.02
    services.settings.maintenance_interval = 3600
    received: list[dict[str, str]] = []
    current = peak = 0
    first_started = threading.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        received.append(json.loads(request.content))
        first_started.set()
        await asyncio.sleep(0.3 if len(received) == 1 else 0.01)
        current -= 1
        return httpx.Response(200)

    put(repo, key="42:3", payload={"s": "executando"}, source_version=TS)
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )

    async def main() -> None:
        task = asyncio.create_task(worker.run())
        await asyncio.to_thread(first_started.wait, 5)
        await asyncio.to_thread(
            put, repo, key="42:3", payload={"s": "entregue"}, source_version=TS + 1000
        )
        worker.wake.set()
        for _ in range(250):
            await asyncio.sleep(0.02)
            got = await asyncio.to_thread(repo.get, "42:3")
            if got["status"] == "delivered" and got["revision"] == 2:
                break
        worker.stop()
        await task

    asyncio.run(main())
    assert received == [{"s": "executando"}, {"s": "entregue"}]
    assert peak == 1
    got = repo.get("42:3")
    assert (got["status"], got["revision"]) == ("delivered", 2)


# ------------------------------------------------------------------ campos protegidos (D-36)
def test_revisao_nova_entrega_os_valores_protegidos_novos(repo):
    # Regressão: a revisão nova mantinha os valores cifrados da anterior, e o destino recebia o
    # verify_code/pedido serializado antigos.
    paths = ["verify_code", "data.order"]
    put(
        repo,
        key="42:7",
        payload={"verify_code": "v1", "data": {"order": {"a": 1}}},
        sensitive_paths=paths,
    )
    put(
        repo,
        key="42:7",
        payload={"verify_code": "v2", "data": {"order": {"a": 1, "pdf": "x.pdf"}}},
        sensitive_paths=paths,
    )
    [claim] = repo.claim(10)
    assert json.loads(claim.body) == {
        "verify_code": "v2",
        "data": {"order": {"a": 1, "pdf": "x.pdf"}},
    }
    # Sem campos protegidos na revisão nova: nada da anterior volta para o payload.
    put(repo, key="42:7", payload={"verify_code": "aberto"}, sensitive_paths=[])
    repo.record_attempt(claim, ok(repo.clock))
    [claim] = repo.claim(10)
    assert json.loads(claim.body) == {"verify_code": "aberto"}
