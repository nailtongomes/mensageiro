"""Issue #18: destinos internos (D-57), observação antes do banimento (D-58) e 410 (D-59)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient

from mensageiro import guard
from mensageiro.api.app import create_app
from mensageiro.bans import Bans, client_ip
from mensageiro.config import Settings
from mensageiro.guard import GuardedBackend, GuardedTransport, host_problem
from mensageiro.policy import DeliveryOverrides
from mensageiro.repository import AttemptResult
from mensageiro.upkeep import config_warnings
from mensageiro.worker import Worker

from .conftest import TOKEN, make_settings, put
from .test_release_v1 import claim_for

PROXY = ("127.0.0.1", 50000)


# ---------------------------------------------------------------- D-57 destinos internos
@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "localhost",
        "LOCALHOST.",
        "api.localhost",
        "::1",
        "0.0.0.0",
        "2130706433",
        "0x7f.1",
        "127.1",
        "017700000001",
        "169.254.169.254",
        "10.0.0.5",
        "172.16.0.9",
        "192.168.1.10",
        "100.64.0.1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "postgres",
        "n8n",
        "metadata.google.internal",
        "impressora.local",
    ],
)
def test_internal_hosts_are_refused(host):
    assert host_problem(host)


@pytest.mark.parametrize(
    "host", ["hooks.zentra.example", "api.github.com", "8.8.8.8", "2606:4700::1111", "deadbeef.io"]
)
def test_public_hosts_pass(host):
    assert host_problem(host) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9/x",
        "http://hooks.zentra.example@127.0.0.1/x",
        "http://[::1]:8080/",
        "http://postgres:5432/",
        "http://n8n:5678/webhook",
        "http://169.254.169.254/latest/meta-data",
    ],
)
def test_put_refuses_internal_destinations(client, url):
    r = client.put("/v1/webhooks/42:1", json={"url": url, "payload": {}})
    assert r.status_code == 400 and "rede interna" in r.json()["message"]
    item = {"key": "42:2", "url": url, "payload": {}}
    batch = client.post("/v1/webhooks:batch", json={"items": [item]})
    assert batch.json()["results"][0]["status_code"] == 400
    assert client.post("/v1/smoke", json={"url": url}).status_code == 400


def test_info_shows_the_destination_policy(client):
    info = client.get("/v1/info").json()
    assert info["block_private_destinations"] is True and info["allowed_hosts_restricted"] is False


def test_put_accepts_public_destinations_and_test_urls(client):
    for n, url in enumerate(["https://hooks.zentra.example/cb", "http://8.8.8.8/cb", "test://ok"]):
        r = client.put(f"/v1/webhooks/42:{n}", json={"url": url, "payload": {}})
        assert r.status_code == 201, r.text


def test_block_can_be_disabled_and_warns(services, tmp_path):
    services.settings.block_private_destinations = False
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        assert c.put(
            "/v1/webhooks/42:1", json={"url": "http://n8n:5678/x", "payload": {}}
        ).is_success
    codes = {w.code for w in config_warnings(services.settings)}
    assert "private_destinations" in codes
    services.settings.allowed_hosts = ["n8n"]  # lista fechada: sem aviso
    assert "private_destinations" not in {w.code for w in config_warnings(services.settings)}
    assert Settings(_env_file=None).block_private_destinations  # type: ignore[call-arg]


class Recorder(httpcore.AsyncNetworkBackend):
    """Backend de rede falso: anota onde conectaria e recusa a conexão."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def connect_tcp(  # type: ignore[no-untyped-def]
        self,
        host,
        port,
        timeout=None,  # noqa: ASYNC109 - assinatura do httpcore
        local_address=None,
        socket_options=None,
    ):
        self.calls.append(host)
        raise httpcore.ConnectError("recusado no teste")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def resolving_to(monkeypatch, *ips: str) -> list[str]:  # type: ignore[no-untyped-def]
    asked: list[str] = []

    async def fake(self, host, port):  # type: ignore[no-untyped-def]
        asked.append(host)
        return list(ips)

    monkeypatch.setattr(GuardedBackend, "resolve", fake)
    return asked


def send(services, transport: httpx.AsyncBaseTransport, url: str) -> AttemptResult:  # type: ignore[no-untyped-def]
    worker = Worker(services.repo, services.maintenance, services.metrics)

    async def go() -> AttemptResult:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as c:
            return await worker.send(c, claim_for(services, url))

    return asyncio.run(go())


def test_worker_blocks_names_that_resolve_inside(services, monkeypatch):
    """DNS rebinding: o nome passou no PUT, mas na hora do envio resolve para a rede interna."""
    asked = resolving_to(monkeypatch, "93.184.216.34", "10.0.0.7")
    inner = Recorder()
    result = send(services, GuardedTransport(httpx.Limits(), inner), "https://rebind.example/cb")
    assert asked == ["rebind.example"] and inner.calls == []  # nem tentou conectar
    assert not result.success and "destino bloqueado" in (result.error or "")
    assert "10.0.0.7" in (result.error or "")


def test_worker_connects_to_the_checked_ip(services, monkeypatch):
    resolving_to(monkeypatch, "93.184.216.34", "93.184.216.35")
    inner = Recorder()
    result = send(services, GuardedTransport(httpx.Limits(), inner), "https://ok.example/cb")
    assert inner.calls == ["93.184.216.34", "93.184.216.35"]  # IPs conferidos, não o nome
    assert not result.success and "recusado no teste" in (result.error or "")


def test_worker_blocks_literal_internal_ip(services):
    inner = Recorder()
    result = send(services, GuardedTransport(httpx.Limits(), inner), "http://127.1:9/cb")
    assert inner.calls == [] and "destino bloqueado" in (result.error or "")


def test_worker_uses_the_guard_only_when_enabled(services, monkeypatch):
    made: list[object] = []
    monkeypatch.setattr(
        "mensageiro.worker.GuardedTransport", lambda limits: made.append(limits) or None
    )
    worker = Worker(services.repo, services.maintenance, services.metrics)
    worker.stop()
    asyncio.run(worker.run())
    assert len(made) == 1
    services.settings.block_private_destinations = False
    worker = Worker(services.repo, services.maintenance, services.metrics)
    worker.stop()
    asyncio.run(worker.run())
    assert len(made) == 1
    assert guard.is_public(guard.literal_ip("8.8.8.8"))  # type: ignore[arg-type]


# ---------------------------------------------------------------- D-58 observar antes de banir
@pytest.fixture
def settings_overrides() -> dict[str, object]:
    return {"client_ip_header": "cf-connecting-ip"}


@pytest.fixture
def anon(services):  # type: ignore[no-untyped-def]
    with TestClient(create_app(services), client=PROXY) as c:
        yield c


def wrong(anon, ip: str, n: int = 1) -> None:  # type: ignore[no-untyped-def]
    for _ in range(n):
        r = anon.put(
            "/v1/webhooks/42:1",
            json={},
            headers={"authorization": "Bearer errado", "cf-connecting-ip": ip, "user-agent": "t/1"},
        )
        assert r.status_code in (401, 403)


def test_defaults_are_50_in_a_day(tmp_path: Path):
    s = make_settings("sqlite", tmp_path)
    assert (s.auth_ban_max_failures, s.auth_ban_window_seconds) == (50, 86_400)


def test_wrong_token_is_observed_before_banning(services, anon, client):
    wrong(anon, "203.0.113.7", 3)
    assert not services.bans.is_banned("203.0.113.7")
    body = client.get("/v1/bans").json()
    [w] = body["watching"]
    assert (w["ip"], w["failures"], w["ban_at"], w["exempt"]) == ("203.0.113.7", 3, 50, False)
    assert w["last_route"] == "PUT /v1/webhooks/42:1" and w["user_agent"] == "t/1"
    assert body["items"] == [] and body["max_failures"] == 50
    [alert] = [a for a in services.alerts.evaluate() if a.id == "auth_failures"]
    assert alert.severity == "warning" and "203.0.113.7 (3/50)" in alert.message

    good = {"authorization": f"Bearer {TOKEN}", "cf-connecting-ip": "203.0.113.7"}
    assert anon.get("/v1/webhooks", headers=good).status_code == 200  # segue funcionando

    wrong(anon, "203.0.113.7", 47)  # 50ª: bane
    assert services.bans.is_banned("203.0.113.7")
    assert anon.get("/v1/webhooks", headers=good).status_code == 403
    assert services.bans.watching() == []
    ids = {a.id for a in services.alerts.evaluate()}
    assert "ip_banned" in ids and "auth_failures" not in ids


def test_observation_window_and_dismiss(services, anon, client, clock):
    wrong(anon, "203.0.113.8", 2)
    clock.advance(86_400 + 1)
    assert services.bans.watching() == []  # saiu da janela
    wrong(anon, "203.0.113.8")
    assert services.bans.watching()[0]["failures"] == 1
    assert client.delete("/v1/bans/203.0.113.8").status_code == 204  # dispensar
    assert services.bans.watching() == []
    assert client.delete("/v1/bans/203.0.113.8").status_code == 404


def test_manual_ban(services, anon, client):
    wrong(anon, "203.0.113.9", 2)
    assert client.post("/v1/bans/203.0.113.9").status_code == 201
    [ban] = client.get("/v1/bans").json()["items"]
    assert ban["ip"] == "203.0.113.9" and ban["failures"] == 2 and "manualmente" in ban["reason"]
    assert services.bans.watching() == []
    good = {"authorization": f"Bearer {TOKEN}", "cf-connecting-ip": "203.0.113.9"}
    assert anon.get("/v1/webhooks", headers=good).status_code == 403
    audit = client.get("/v1/audit").json()["items"]
    assert any(a["action"] == "ip_banned" and a["actor"] != "sistema" for a in audit)

    assert client.post("/v1/bans/10.1.2.3").status_code == 400  # rede privada: nunca
    assert client.post("/v1/bans/nao-e-ip").status_code == 400
    fresh = Bans(services.repo, services.settings)
    fresh.refresh()
    assert fresh.is_banned("203.0.113.9")


def test_private_ips_are_observed_but_never_banned(services, anon):
    wrong(anon, "10.1.2.3", 60)
    [w] = services.bans.watching()
    assert w["exempt"] and w["ban_at"] is None and w["failures"] == 60
    assert not services.bans.list()


def test_disabled_ban_still_observes(services, anon):
    services.bans.max_failures = 0
    wrong(anon, "203.0.113.40", 60)
    assert services.bans.watching()[0]["ban_at"] is None
    assert not services.bans.list()


def test_ip_header_only_counts_from_a_proxy(services):
    header = b"cf-connecting-ip"
    forged = {"client": ("8.8.4.4", 1), "headers": [(header, b"203.0.113.77")]}
    assert client_ip(forged, header) == "8.8.4.4"  # conexão direta: vale o IP dela
    proxied = {"client": ("172.18.0.4", 1), "headers": [(header, b"203.0.113.77")]}
    assert client_ip(proxied, header) == "203.0.113.77"
    unix = {"client": None, "headers": [(header, b"203.0.113.77")]}
    assert client_ip(unix, header) == "203.0.113.77"

    with TestClient(create_app(services), client=("8.8.4.4", 1)) as direct:
        for _ in range(3):
            direct.get(
                "/v1/webhooks",
                headers={"authorization": "Bearer x", "cf-connecting-ip": "203.0.113.77"},
            )
    assert [w["ip"] for w in services.bans.watching()] == ["8.8.4.4"]


# ---------------------------------------------------------------- D-59 410 é final
def test_410_expires_at_once_and_can_be_retried(repo, client, clock):
    put(repo, key="42:1")
    [claim] = repo.claim(10)
    assert repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 410, False, "HTTP 410")) == (
        "expired"
    )
    w = repo.get("42:1")
    assert (w["status"], w["finish_reason"], w["attempts"]) == ("expired", "gone", 1)
    listed = client.get("/v1/webhooks", params={"situation": "expired:gone"}).json()["items"]
    assert [x["key"] for x in listed] == ["42:1"]
    assert client.post("/v1/webhooks/42:1/retry").is_success
    assert repo.get("42:1")["status"] == "pending"


def test_404_and_410_in_success_codes_follow_the_policy(repo, clock):
    put(repo, key="42:2")
    [claim] = repo.claim(10)
    assert repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 404, False, "HTTP 404")) == (
        "failed"
    )
    put(repo, key="42:3", delivery=DeliveryOverrides(success_status_codes=[200, 410]))
    claims = [c for c in repo.claim(10) if c.key == "42:3"]
    assert repo.record_attempt(claims[0], AttemptResult(clock.now_ms(), 5, 410, True)) == (
        "delivered"
    )
