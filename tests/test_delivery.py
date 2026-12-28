"""Entrega real pelo worker (transporte HTTP simulado), assinatura e retentativas."""

import asyncio
import json
import random

import httpx
import pytest
from standardwebhooks.webhooks import Webhook

from mensageiro.policy import DeliveryOverrides, Policy, backoff_seconds
from mensageiro.worker import Worker

from .conftest import put


@pytest.fixture
def settings_overrides():
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


class Receiver:
    def __init__(self, responses=None):
        self.requests: list[httpx.Request] = []
        self.responses = responses or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        action = self.responses.pop(0) if self.responses else 200
        if isinstance(action, Exception):
            raise action
        return httpx.Response(action, text=f"status {action}")


def run_worker(services, receiver, until, timeout=5.0):
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(receiver),
        run_maintenance=False,
    )

    async def main():
        task = asyncio.create_task(worker.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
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


def status_of(repo, key="order:1"):
    return lambda: repo.get(key)["status"]


def test_delivers_with_standard_webhooks_signature(services, repo):
    put(
        repo,
        payload={"order_id": "123", "task_status": "entregue"},
        source_version=5,
        event="task_status",
    )
    rx = Receiver()
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    [req] = rx.requests
    assert req.method == "POST"
    assert req.headers["content-type"] == "application/json"
    assert req.headers["x-mensageiro-key"] == "order:1"
    assert req.headers["x-mensageiro-revision"] == "1"
    assert req.headers["x-mensageiro-source-version"] == "5"
    assert req.headers["x-mensageiro-event"] == "task_status"
    body = req.content
    assert json.loads(body) == {"order_id": "123", "task_status": "entregue"}
    secret = repo.get_secret("order:1")["secret"]
    verified = Webhook(secret).verify(body, dict(req.headers))
    assert verified["task_status"] == "entregue"
    assert req.headers["webhook-id"] == repo.get("order:1")["message_id"]


def test_retries_keep_message_id_and_renew_signature(services, repo, clock):
    put(repo)
    rx = Receiver([500])
    run_worker(services, rx, lambda: repo.get("order:1")["attempts"] == 1)
    state = repo.get("order:1")
    assert state["status"] == "pending"
    assert state["last_status_code"] == 500
    assert state["next_attempt_at"] == clock.now_ms() + 60_000  # primeiro degrau: 1 min
    clock.advance(61)
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    first, second = rx.requests
    assert first.headers["webhook-id"] == second.headers["webhook-id"]
    assert first.headers["x-mensageiro-attempt"] == "1"
    assert second.headers["x-mensageiro-attempt"] == "2"
    secret = repo.get_secret("order:1")["secret"]
    Webhook(secret).verify(second.content, dict(second.headers))


def test_new_revision_gets_new_message_id(services, repo):
    put(repo, payload={"s": "a"})
    rx = Receiver()
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    put(repo, payload={"s": "b"})
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    assert rx.requests[0].headers["webhook-id"] != rx.requests[1].headers["webhook-id"]
    assert rx.requests[1].headers["x-mensageiro-revision"] == "2"


@pytest.mark.parametrize("code", [201, 204, 302, 404, 500])
def test_only_the_configured_codes_confirm(services, repo, code):
    """Com só ``200`` (o padrão até a 1.18.0; desde a D-88, qualquer ``2xx``)."""
    services.settings.success_status_codes = [200]
    put(repo)
    run_worker(services, Receiver([code]), lambda: repo.get("order:1")["attempts"] == 1)
    state = repo.get("order:1")
    assert state["status"] == "pending"
    assert state["last_error"].startswith(f"HTTP {code}")
    if code == 302:  # D-07: o erro diz que o redirecionamento não foi seguido
        assert "redirecionamento não seguido" in state["last_error"]
    else:
        assert state["last_error"] == f"HTTP {code}"


def test_client_defined_success_codes(services, repo):
    put(repo, delivery=DeliveryOverrides(success_status_codes=[200, 202, 204]))
    run_worker(services, Receiver([204]), lambda: status_of(repo)() == "delivered")


def test_network_errors_and_timeouts_keep_pending(services, repo):
    # Destinos diferentes: no mesmo, a primeira falha degradaria o destino e a segunda chave
    # esperaria o recuo dele (D-72).
    put(repo, key="a")
    put(repo, key="b", url="https://other.example/cb")
    rx = Receiver([httpx.ConnectError("recusado"), httpx.ReadTimeout("lento")])
    run_worker(
        services,
        rx,
        lambda: repo.get("a")["attempts"] == 1 and repo.get("b")["attempts"] == 1,
    )
    errors = sorted([repo.get("a")["last_error"], repo.get("b")["last_error"]])
    assert errors[0].startswith("ConnectError")
    assert errors[1].startswith("timeout")
    assert {repo.get(k)["status"] for k in "ab"} == {"pending"}


def test_slow_receiver_hits_total_timeout(services, repo):
    put(repo, delivery=DeliveryOverrides(timeout_seconds=0.2))

    async def slow(request):
        await asyncio.sleep(2)
        return httpx.Response(200)

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(slow),
        run_maintenance=False,
    )

    async def main():
        task = asyncio.create_task(worker.run())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if await asyncio.to_thread(lambda: repo.get("order:1")["attempts"]) == 1:
                break
        worker.stop()
        await task

    asyncio.run(main())
    assert repo.get("order:1")["last_error"].startswith("timeout")


def test_ttl_expiry_after_failures(services, repo, clock):
    put(repo, delivery=DeliveryOverrides(ttl_seconds=600, retry_schedule=[60]))
    rx = Receiver([500] * 100)
    for _ in range(30):
        services.maintenance.expire_due()  # o loop de manutenção faz isso em produção
        state = repo.get("order:1")
        if state["status"] != "pending":
            break
        n = state["attempts"]
        run_worker(services, rx, lambda n=n: repo.get("order:1")["attempts"] > n)
        clock.advance(61)
    state = repo.get("order:1")
    assert state["status"] == "expired"
    assert state["finish_reason"] == "ttl"
    # tentou ao longo de todo o prazo, inclusive perto do fim
    assert state["attempts"] >= 9


def test_max_attempts(services, repo, clock):
    put(repo, delivery=DeliveryOverrides(max_attempts=2, retry_schedule=[1]))
    rx = Receiver([500, 500, 500])
    run_worker(services, rx, lambda: repo.get("order:1")["attempts"] == 1)
    clock.advance(2)
    run_worker(services, rx, lambda: status_of(repo)() == "expired")
    assert repo.get("order:1")["finish_reason"] == "max_attempts"


def test_retry_brings_attempt_forward(services, repo, clock):
    put(repo)
    rx = Receiver([500])
    run_worker(services, rx, lambda: repo.get("order:1")["attempts"] == 1)
    assert repo.claim(10) == []  # agendado para daqui a 1 min
    repo.retry("order:1")
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    assert repo.get("order:1")["revision"] == 1


def test_retry_reopens_expired_with_same_message(services, repo, clock):
    put(repo, delivery=DeliveryOverrides(max_attempts=1))
    rx = Receiver([500])
    run_worker(services, rx, lambda: status_of(repo)() == "expired")
    repo.retry("order:1")
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    assert rx.requests[0].headers["webhook-id"] == rx.requests[1].headers["webhook-id"]


def test_replay_uses_new_message_id_and_references_revision(services, repo):
    put(repo)
    rx = Receiver()
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    data = repo.replay("order:1")
    assert data["replay_of_revision"] == 1
    assert data["revision"] == 1
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    first, second = rx.requests
    assert first.headers["webhook-id"] != second.headers["webhook-id"]
    assert second.headers["x-mensageiro-replay-of-revision"] == "1"
    kinds = [r["kind"] for r in repo.get("order:1")["revisions"]]
    assert kinds == ["replay", "revision"]


def test_replay_requires_delivered(repo):
    from mensageiro.repository import Conflict

    put(repo)
    with pytest.raises(Conflict):
        repo.replay("order:1")


def test_secret_rotation_signs_with_both_during_grace(services, repo):
    put(repo)
    old = repo.get_secret("order:1")["secret"]
    rotated = repo.rotate_secret("order:1", None, grace_seconds=3600)
    new = rotated["secret"]
    assert rotated["previous"]["secret"] == old
    rx = Receiver()
    run_worker(services, rx, lambda: status_of(repo)() == "delivered")
    [req] = rx.requests
    assert len(req.headers["webhook-signature"].split(" ")) == 2
    Webhook(old).verify(req.content, dict(req.headers))
    Webhook(new).verify(req.content, dict(req.headers))


def test_per_host_concurrency_limit(services, repo):
    services.settings.per_host_concurrency = 2
    for i in range(6):
        put(repo, key=f"k:{i}", url="https://one.example/cb")
    current = 0
    peak = 0

    async def handler(request):
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0.05)
        current -= 1
        return httpx.Response(200)

    def all_done():
        return all(repo.get(f"k:{i}")["status"] == "delivered" for i in range(6))

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )

    async def main():
        task = asyncio.create_task(worker.run())
        for _ in range(200):
            await asyncio.sleep(0.03)
            if await asyncio.to_thread(all_done):
                break
        worker.stop()
        await task

    asyncio.run(main())
    assert all_done()
    assert peak <= 2


def test_slow_result_write_does_not_hold_send_slots(services, repo, monkeypatch):
    """Vagas de envio valem para o HTTP: gravação lenta do resultado não segura a fila.

    Com o lock de escrita disputado (ex.: ingestão em rajada), o resultado demora a ser gravado.
    Antes, cada entrega segurava a vaga do destino e da concorrência até a gravação e o worker
    reservava menos do que podia enviar.
    """
    services.settings.concurrency = 2
    services.settings.per_host_concurrency = 1
    for i in range(4):
        put(repo, key=f"k:{i}", url="https://one.example/cb", payload={"i": i})
    current = 0
    peak = 0
    sent: list[str] = []
    gate = asyncio.Event()
    original = services.repo.record_attempts

    def slow_record(items):  # type: ignore[no-untyped-def]
        import time

        time.sleep(0.3)  # thread do worker presa no banco
        return original(items)

    monkeypatch.setattr(services.repo, "record_attempts", slow_record)

    async def handler(request):
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        sent.append(json.loads(request.content)["i"])
        await asyncio.sleep(0.01)
        current -= 1
        if len(sent) == 4:
            gate.set()
        return httpx.Response(200)

    def all_done():
        return all(repo.get(f"k:{i}")["status"] == "delivered" for i in range(4))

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
        t0 = loop.time()
        await asyncio.wait_for(gate.wait(), timeout=5)
        elapsed = loop.time() - t0
        for _ in range(200):
            if await asyncio.to_thread(all_done):
                break
            await asyncio.sleep(0.03)
        worker.stop()
        await task
        return elapsed

    elapsed = asyncio.run(main())
    assert all_done()
    assert peak <= 1  # o limite por destino continua valendo para o envio
    # Os 4 envios não esperaram 4 gravações em série (4 x 0,3 s).
    assert elapsed < 0.9, elapsed


@pytest.mark.parametrize("lease_margin, expect_released", [(30, 0), (0, 2)])
def test_surplus_claims_wait_for_host_slot(services, repo, lease_margin, expect_released):
    """Excedente de um destino cheio espera vaga localmente, se a reserva ainda cobre o envio."""
    services.settings.per_host_concurrency = 2
    services.settings.lease_margin_seconds = lease_margin
    for i in range(4):
        put(repo, key=f"k:{i}", url="https://one.example/cb")
    released: list[int] = []
    original = services.repo.release_many

    def spy(claims):
        released.extend(c.id for c in claims)
        original(claims)

    services.repo.release_many = spy

    async def handler(request):
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    def all_done():
        return all(repo.get(f"k:{i}")["status"] == "delivered" for i in range(4))

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )
    # Destino que já respondeu: um destino novo recebe um envio por vez e o excedente volta ao
    # banco (D-72, testado em test_destinos_150); aqui vale a fila local de um destino conhecido.
    worker.hosts.trust("one.example", services.repo.clock.now_ms())

    async def main():
        task = asyncio.create_task(worker.run())
        for _ in range(200):
            await asyncio.sleep(0.03)
            if await asyncio.to_thread(all_done):
                break
        worker.stop()
        await task

    asyncio.run(main())
    assert all_done()
    assert len(released) == expect_released
    assert all(repo.get(f"k:{i}")["attempts"] == 1 for i in range(4))


def test_backoff_schedule_and_jitter():
    p = Policy((200,), (60, 300, 1800, 7200, 21600), 21600, None, 604800, 10, 0.0)
    assert [backoff_seconds(p, n) for n in range(1, 8)] == [
        60,
        300,
        1800,
        7200,
        21600,
        21600,
        21600,
    ]
    capped = Policy((200,), (60, 300, 1800), 120, None, 604800, 10, 0.0)
    assert backoff_seconds(capped, 3) == 120
    jittered = Policy((200,), (100,), 1000, None, 604800, 10, 0.2)
    rng = random.Random(1)
    values = [backoff_seconds(jittered, 1, rng) for _ in range(500)]
    assert min(values) >= 80 and max(values) <= 120
    assert len({round(v) for v in values}) > 20


def test_backoff_delay_grows_and_caps():
    from mensageiro.worker import backoff_delay

    assert [backoff_delay(n, 30) for n in range(1, 8)] == [1, 2, 4, 8, 16, 30, 30]


def _run_until(worker, done, rounds=300):  # type: ignore[no-untyped-def]
    async def main():
        task = asyncio.create_task(worker.run())
        for _ in range(rounds):
            await asyncio.sleep(0.02)
            if await asyncio.to_thread(done):
                break
        worker.stop()
        await task

    asyncio.run(main())


def test_worker_backs_off_while_claim_fails_and_recovers(services, repo, monkeypatch):
    from sqlalchemy.exc import OperationalError

    services.settings.db_retry_max_seconds = 0.05
    put(repo, key="k:1")
    real_claim = services.repo.claim
    calls = {"n": 0}

    def flaky(*a, **kw):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= 3:
            raise OperationalError("SELECT", {}, Exception("database is locked"))
        return real_claim(*a, **kw)

    monkeypatch.setattr(services.repo, "claim", flaky)
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        run_maintenance=False,
    )
    _run_until(worker, lambda: repo.get("k:1")["status"] == "delivered")
    assert repo.get("k:1")["status"] == "delivered"
    assert calls["n"] >= 4


def test_result_write_is_retried_instead_of_resending(services, repo, monkeypatch):
    from sqlalchemy.exc import OperationalError

    services.settings.db_retry_max_seconds = 0.05
    put(repo, key="k:1")
    real = services.repo.record_attempts
    calls = {"n": 0}

    def flaky(items):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return real(items)

    monkeypatch.setattr(services.repo, "record_attempts", flaky)
    sent = []

    def handler(request):  # type: ignore[no-untyped-def]
        sent.append(request.headers["webhook-id"])
        return httpx.Response(200)

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )
    _run_until(worker, lambda: repo.get("k:1")["status"] == "delivered")
    assert repo.get("k:1")["status"] == "delivered"
    assert len(sent) == 1  # o resultado esperou o banco; nada foi reenviado


def test_saturated_host_does_not_starve_other_hosts(services, repo):
    """Destino travado com fila local cheia não pode tomar as vagas dos outros destinos."""
    services.settings.concurrency = 4
    services.settings.per_host_concurrency = 2
    for i in range(10):
        put(repo, key=f"slow:{i}", url="https://slow.example/cb")
    for i in range(3):
        put(repo, key=f"fast:{i}", url="https://fast.example/cb")
    release = asyncio.Event()

    async def handler(request):
        if request.url.host == "slow.example":
            await release.wait()
        return httpx.Response(200)

    def fast_done():
        return all(repo.get(f"fast:{i}")["status"] == "delivered" for i in range(3))

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(handler),
        run_maintenance=False,
    )
    seen = {}

    async def main():
        task = asyncio.create_task(worker.run())
        for _ in range(150):
            await asyncio.sleep(0.02)
            if await asyncio.to_thread(fast_done):
                break
        seen["fast"] = await asyncio.to_thread(fast_done)
        release.set()
        worker.stop()
        await task

    asyncio.run(main())
    assert seen["fast"], "destino rápido ficou sem vaga por causa do destino travado"
