"""Saúde por destino no worker (D-72) e filho que sai quando o supervisor morre (issue #24)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import uvicorn

from mensageiro.cli import _server_class
from mensageiro.hosthealth import HostHealth, host_failed, parse_retry_after
from mensageiro.policy import DeliveryOverrides
from mensageiro.worker import Worker

from .conftest import put


@pytest.fixture
def settings_overrides():
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


def health(**kw: float) -> HostHealth:
    values: dict[str, float] = {
        "degrade_after": 1,
        "backoff_seconds": 5,
        "backoff_max_seconds": 300,
        "share": 0.25,
        "concurrency": 32,
        "per_host": 8,
    }
    values.update(kw)
    return HostHealth(
        int(values["degrade_after"]),
        values["backoff_seconds"],
        values["backoff_max_seconds"],
        values["share"],
        int(values["concurrency"]),
        int(values["per_host"]),
    )


# ------------------------------------------------------------------ unidade


def test_only_server_failures_degrade_a_host():
    assert host_failed(None, False)  # timeout, conexão, DNS, TLS, destino bloqueado
    assert host_failed(500, False) and host_failed(503, False) and host_failed(429, False)
    # 4xx diz respeito à URL ou ao payload, não ao servidor; 3xx não é seguido (D-07).
    assert not host_failed(404, False) and not host_failed(400, False)
    assert not host_failed(301, False)
    assert not host_failed(500, True)  # 500 nos success_status_codes do cliente


def test_backoff_grows_until_the_cap_and_success_normalizes(caplog):
    h = health()
    now = 1_000_000
    with caplog.at_level(logging.INFO, logger="mensageiro.hosthealth"):
        h.observe("a.example", None, False, now)
        assert h.degraded("a.example") and h.degraded_total == 1
        assert not h.room("a.example", now + 4_999, {})
        assert h.room("a.example", now + 5_000, {})
        delays = []
        for _ in range(9):
            h.observe("a.example", 502, False, now)
            delays.append(h._failing["a.example"].until - now)
        assert delays == [10_000, 20_000, 40_000, 80_000, 160_000] + [300_000] * 4
        h.observe("a.example", 404, False, now)  # respondeu: o servidor está de pé
    assert not h.degraded("a.example") and h.degraded_total == 0
    assert "destino a.example degradado (sem resposta)" in caplog.text
    assert "destino a.example normalizado após 10 falhas seguidas" in caplog.text


def test_degraded_host_gets_one_send_at_a_time_within_the_shared_cap():
    h = health(concurrency=8, share=0.25)  # dois envios para todos os degradados juntos
    assert h.cap == 2
    for host in ("a", "b", "c"):
        h.observe(host, None, False, 0)
    later = 60_000
    assert h.room("a", later, {})
    assert not h.room("a", later, {"a": 1})  # um envio por vez
    assert h.room("b", later, {"a": 1})
    assert not h.room("c", later, {"a": 1, "b": 1})  # teto dos degradados
    assert h.room("healthy", later, {"a": 1, "b": 1})  # quem não falhou não entra na conta
    assert h.exclusions(later, {"a": 1}) == {"a"}
    assert h.exclusions(later, {"a": 1, "b": 1}) == {"a", "b", "c"}
    assert h.exclusions(1_000, {}) == {"a", "b", "c"}  # ainda no recuo


def test_new_host_gets_one_send_until_it_answers():
    h = health(per_host=8)
    assert h.room("new", 0, {}) and not h.room("new", 0, {"new": 1})
    assert h.restricted("new") and h.exclusions(0, {"new": 1}) == {"new"}
    h.observe("new", 200, True, 0)
    assert h.room("new", 0, {"new": 7}) and not h.room("new", 0, {"new": 8})
    assert not h.restricted("new") and h.exclusions(0, {"new": 7}) == set()
    h.trust("ok", 0)  # test:// (D-45)
    assert h.room("ok", 0, {"ok": 3}) and not h.restricted("ok")
    off = health(degrade_after=0)  # desligado: como antes da 1.5.0
    assert off.room("x", 0, {"x": 7}) and not off.room("x", 0, {"x": 8})
    assert not off.restricted("x") and off.exclusions(0, {"x": 1}) == set()
    assert off.observe("x", None, False, 0) is None


def test_retry_after_extends_the_backoff_up_to_the_cap():
    h = health()
    h.observe("a", 429, False, 0, retry_after=120)
    assert h._failing["a"].until == 120_000
    h.observe("b", 503, False, 0, retry_after=999_999)
    assert h._failing["b"].until == 300_000  # teto: HOST_BACKOFF_MAX_SECONDS
    h.observe("c", 429, False, 0, retry_after=1)
    assert h._failing["c"].until == 5_000  # nunca abaixo do recuo do próprio destino


def test_parse_retry_after():
    assert parse_retry_after("120", 0) == 120
    when = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    header = format_datetime(when + timedelta(seconds=90), usegmt=True)
    assert parse_retry_after(header, when.timestamp()) == pytest.approx(90)
    assert parse_retry_after("ontem", 0) is None
    assert parse_retry_after("", 0) is None
    assert parse_retry_after("-5", 0) is None


def test_threshold_and_disabled():
    h = health(degrade_after=3)
    for _ in range(2):
        h.observe("a", None, False, 0)
    assert not h.degraded("a") and h.room("a", 0, {"a": 5})
    h.observe("a", None, False, 0)
    assert h.degraded("a")
    off = health(degrade_after=0)
    off.observe("a", None, False, 0)
    assert not off.degraded("a") and not off.enabled


def test_idle_hosts_are_forgotten():
    h = health()
    h.observe("a", None, False, 0)
    assert h.forget_idle(60_000) and h.degraded("a")
    assert not h.forget_idle(61_000)  # confere no máximo a cada minuto
    assert h.forget_idle(3_700_000)
    assert not h.degraded("a") and h.degraded_total == 0


# ------------------------------------------------------------- com o worker


def run(services, handler, until, timeout=5.0):
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )

    async def main():
        task = asyncio.create_task(worker.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        done = False
        while loop.time() < deadline:
            done = await asyncio.to_thread(until)
            if done:
                break
            await asyncio.sleep(0.02)
        worker.stop()
        await task
        assert done, "condição não atingida a tempo"

    asyncio.run(main())
    return worker


def test_hanging_hosts_do_not_starve_healthy_deliveries(services, repo, clock):
    """B1 da issue #24 em escala pequena: destinos que aceitam e nunca respondem ocupavam todas
    as vagas (cada uma presa até o timeout) e os saudáveis esperavam. Os ruins chegaram antes,
    então vêm primeiro na reserva."""
    s = services.settings
    s.concurrency = 8
    s.per_host_concurrency = 8
    s.timeout_seconds = 0.4
    bad = [f"bad{i}.example" for i in range(6)]
    for host in bad:
        for i in range(8):
            put(repo, key=f"{host}:{i}", url=f"https://{host}/cb")
    for i in range(30):
        put(repo, key=f"ok:{i}", url="https://ok.example/cb")
    calls: dict[str, int] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls[host] = calls.get(host, 0) + 1
        if host.startswith("bad"):
            await asyncio.sleep(5)  # o worker corta no timeout
        return httpx.Response(200)

    def healthy_done():
        return all(repo.get(f"ok:{i}")["status"] == "delivered" for i in range(30))

    worker = run(services, handler, healthy_done)
    # Um envio por destino novo: o primeiro timeout já degrada o destino e, com o relógio
    # parado, o recuo não termina e ele não é tentado de novo.
    assert all(calls.get(h, 0) <= 1 for h in bad), calls
    tried = [h for h in bad if calls.get(h)]
    assert worker.hosts.degraded_total == len(tried)
    assert services.metrics.degraded_hosts._value.get() == len(tried)
    # As outras entregas do destino degradado foram para o fim do recuo, sem gastar tentativa.
    for host in tried:
        rows = [repo.get(f"{host}:{i}") for i in range(8)]
        waiting = [r for r in rows if r["attempts"] == 0]
        assert len(waiting) == 7
        assert all(
            r["status"] == "pending" and r["next_attempt_at"] == clock.now_ms() + 5_000
            for r in waiting
        )


def test_degraded_host_is_probed_after_backoff_and_then_flows_again(services, repo, clock):
    services.settings.per_host_concurrency = 4
    for i in range(6):
        put(repo, key=f"k:{i}", url="https://flaky.example/cb")
    sent = 0
    current = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent, current, peak
        sent += 1
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0.05)
        current -= 1
        return httpx.Response(200)

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )
    worker.hosts.observe("flaky.example", 503, False, clock.now_ms())  # acabou de falhar

    def all_delivered() -> bool:
        return all(repo.get(f"k:{i}")["status"] == "delivered" for i in range(6))

    async def main() -> int:
        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.3)
        during_backoff = sent  # relógio parado: o recuo não termina
        clock.advance(5)  # fim do recuo: um envio de teste, que dá certo, e o resto sai
        for _ in range(200):
            await asyncio.sleep(0.03)
            if await asyncio.to_thread(all_delivered):
                break
        worker.stop()
        await task
        return during_backoff

    assert asyncio.run(main()) == 0
    assert all_delivered()
    assert not worker.hosts.degraded("flaky.example")
    assert peak > 1  # normalizado: volta a PER_HOST_CONCURRENCY
    assert all(repo.get(f"k:{i}")["attempts"] == 1 for i in range(6))  # ninguém gastou tentativa


def test_url_errors_do_not_degrade_the_host(services, repo):
    """Um 404 numa URL não segura as outras URLs do mesmo servidor (ex.: n8n compartilhado)."""
    services.settings.per_host_concurrency = 4
    put(repo, key="wrong:1", url="https://n8n.example/webhook/errada")
    for i in range(8):
        put(repo, key=f"ok:{i}", url="https://n8n.example/webhook/certa")
    current = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal current, peak
        if request.url.path.endswith("errada"):
            return httpx.Response(404)
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0.05)
        current -= 1
        return httpx.Response(200)

    worker = run(
        services,
        handler,
        lambda: all(repo.get(f"ok:{i}")["status"] == "delivered" for i in range(8)),
    )
    assert not worker.hosts.degraded("n8n.example")
    assert peak > 1


def test_test_destinations_stay_out_of_host_health(services, repo):
    put(repo, key="t:1", url="test://status/500")
    worker = run(services, lambda r: httpx.Response(200), lambda: repo.get("t:1")["attempts"] >= 1)
    assert worker.hosts.degraded_total == 0 and not worker.hosts._failing


def test_defer_host_moves_only_free_pending_rows(services, repo, clock):
    now = clock.now_ms()
    put(repo, key="a:1", url="https://down.example/cb")
    put(repo, key="a:2", url="https://down.example/cb", delivery=DeliveryOverrides(ttl_seconds=60))
    put(repo, key="b:1", url="https://other.example/cb")
    [claimed] = repo.claim(1, exclude_hosts={"other.example"})  # a:1 em voo
    assert claimed.key == "a:1"
    assert repo.defer_host("down.example", now + 120_000) == 1
    assert repo.get("a:1")["next_attempt_at"] == now  # reservada: fica como está
    assert repo.get("a:2")["next_attempt_at"] == now + 60_000  # não passa do prazo
    assert repo.get("b:1")["next_attempt_at"] == now  # outro destino
    assert repo.get("a:2")["attempts"] == 0


def test_new_host_parked_claims_go_back_to_the_database(services, repo):
    """Reservas a mais de um destino novo voltam ao banco em vez de esperar na fila local."""
    for i in range(3):
        put(repo, key=f"k:{i}", url="https://down.example/cb")
    released: list[int] = []
    original = services.repo.release_many

    def spy(claims):  # type: ignore[no-untyped-def]
        released.extend(c.id for c in claims)
        original(claims)

    services.repo.release_many = spy

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("recusada")

    worker = run(services, handler, lambda: repo.get("k:0")["attempts"] == 1)
    assert worker.hosts.degraded("down.example")
    assert len(released) == 2
    assert sum(repo.get(f"k:{i}")["attempts"] for i in range(3)) == 1
    assert not any(repo.get(f"k:{i}")["in_flight"] for i in range(3))


# --------------------------------------------------------- R1: supervisor morto


def test_child_stops_when_the_supervisor_dies(caplog):
    hook_calls: list[int] = []
    server = _server_class()(uvicorn.Config(app=lambda *a: None), lambda: hook_calls.append(1))

    async def tick(counter: int) -> bool:
        return bool(await server.on_tick(counter))

    server.parent_pid = os.getppid()
    assert asyncio.run(tick(10)) is False and not hook_calls  # pai vivo
    server.parent_pid = os.getppid() + 100_000  # pai sumiu: o filho foi adotado por outro
    assert asyncio.run(tick(9)) is False  # só confere a cada 10 ticks (~1 s)
    with caplog.at_level(logging.WARNING, logger="mensageiro.cli"):
        assert asyncio.run(tick(10)) is True
    assert server.should_exit and hook_calls == [1]
    assert "encerrando o processo filho" in caplog.text
    assert server.parent_pid is None  # não repete (um segundo sinal forçaria a saída)


# ------------------------------------------------------ retry manual (operador)


def test_reset_forgets_failures():
    h = health()
    for host in ("a", "b"):
        h.observe(host, None, False, 0)
    h.reset("a")
    assert not h.degraded("a") and h.degraded("b") and h.degraded_total == 1
    assert h.room("a", 0, {}) and not h.room("a", 0, {"a": 1})  # como destino novo
    h.reset()
    assert h.degraded_total == 0 and not h.degraded("b")


def test_manual_retry_tests_degraded_hosts_again_in_serve(services, monkeypatch):
    """No ``serve``, ``/retry``, ``/replay`` e o retry em lote não esperam o recuo do destino."""
    from fastapi.testclient import TestClient

    from mensageiro import worker as worker_module
    from mensageiro.api.app import create_app

    from .conftest import TOKEN

    calls: list[str | None] = []

    class Spy(worker_module.Worker):
        def retry_hosts(self, host: str | None = None) -> None:
            calls.append(host)
            super().retry_hosts(host)

    monkeypatch.setattr(worker_module, "Worker", Spy)
    services.settings.retry_schedule = [3600]
    body = {"url": "test://status/500", "payload": {"a": 1}}
    with TestClient(
        create_app(services, run_worker=True), headers={"authorization": f"Bearer {TOKEN}"}
    ) as c:
        assert c.put("/v1/webhooks/k:1", json=body).status_code == 201
        for _ in range(100):
            if c.get("/v1/webhooks/k:1").json()["attempts"]:
                break
            time.sleep(0.05)
        # Em lote primeiro, com a chave parada (próxima tentativa em 1 h, relógio parado):
        # depois do /retry ela pode estar em voo, e o lote pula o que está em voo.
        assert c.post("/v1/bulk/retry").json()["updated"] == 1
        assert c.post("/v1/webhooks/k:1/retry").status_code == 200
        for _ in range(100):
            if len(calls) >= 2:
                break
            time.sleep(0.02)
    assert calls[:2] == [None, "status"]
