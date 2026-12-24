"""Destinos (D-82): cabeçalhos adicionais, pausa, filtro por código HTTP e reabertura em lote."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

from mensageiro.api.app import create_app
from mensageiro.destination_rules import matcher, normalize_pattern
from mensageiro.repository import AttemptResult, Filters
from mensageiro.schema import webhooks
from mensageiro.worker import Worker

from .conftest import put

HOST = "sistema.cliente.com.br"
URL = f"https://{HOST}/api/webhook"
KEY = {"name": "X-Api-Key", "value": "abc123"}
DAY = 86_400


@pytest.fixture
def settings_overrides():
    return {
        "poll_interval": 0.02,
        "maintenance_interval": 3600,
        "analysis_link": False,
        "alert_client_failing_min": 1,
    }


def fail(repo, code=403):
    for claim in repo.claim(100):
        repo.record_attempt(
            claim, AttemptResult(repo.clock.now_ms(), 5, code, False, "HTTP " + str(code))
        )


def deliver(services, handler):
    """Roda o worker com um destino falso até a fila vencida esvaziar."""

    async def run():
        w = Worker(
            services.repo,
            services.maintenance,
            services.metrics,
            transport=httpx.MockTransport(handler),
            run_maintenance=False,
        )
        task = asyncio.create_task(w.run())
        idle = 0  # uma leitura só pode cair entre a reserva e o início do envio
        for _ in range(300):
            await asyncio.sleep(0.02)
            idle = 0 if services.repo.has_due() or w.in_flight else idle + 1
            if idle == 5:
                break
        w.stop()
        await task

    asyncio.run(run())


def create(client, pattern=HOST, headers=(KEY,)):
    r = client.post("/v1/destinations", json={"pattern": pattern, "headers": list(headers)})
    assert r.status_code == 201, r.text
    return r.json()


def state(repo, key="order:1"):
    with repo.db.read() as conn:
        return conn.execute(select(webhooks).where(webhooks.c.key == key)).mappings().one()


# ------------------------------------------------------------------ padrão de URL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("sistema.cliente.com.br\t", "sistema.cliente.com.br"),
        ("  Sistema.Cliente.com.br/ ", "sistema.cliente.com.br"),
        ("https://Sistema.cliente.com.br:443/*", "https://sistema.cliente.com.br"),
        ("https://u:s@x.com/A/b?c=1#z", "https://x.com/A/b?c=1"),
        ("*.cliente.com.br", "*.cliente.com.br"),
        ("x.com:8443/a/*", "x.com:8443/a/*"),
    ],
)
def test_pattern_is_normalized(text, expected):
    assert normalize_pattern(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "ftp://x.com", "a b.com", "/so/caminho", "https://"])
def test_bad_pattern_is_refused(text):
    with pytest.raises(ValueError):
        normalize_pattern(text)


@pytest.mark.parametrize(
    ("pattern", "url", "hit"),
    [
        (HOST, URL, True),
        (HOST, f"http://{HOST}/x?y=1", True),
        (HOST, "https://outro.com/", False),
        (HOST, f"https://{HOST}.evil.com/", False),
        ("*.cliente.com.br", URL, True),
        ("*.cliente.com.br", "https://cliente.com.br/", False),
        # O curinga do host não alcança o caminho de outro servidor.
        ("*.cliente.com.br", "https://evil.com/x.cliente.com.br", False),
        ("*cliente.com.br/*", "https://evil.com/cliente.com.br/a", False),
        (f"{HOST}/api/*", URL, True),
        (f"{HOST}/api/*", f"https://{HOST}/outra", False),
        (URL, URL + "?token=1", True),  # sem query no padrão, a query não importa
        (URL + "?token=1", URL + "?token=2", False),
        (URL + "?token=*", URL + "?token=2", True),
        (URL + "?a=1", f"https://{HOST}/api/webhookXa=1", False),  # "?" é texto comum
        (f"https://{HOST}", f"http://{HOST}/", False),
        ("x.com:8443", "https://x.com:8443/a", True),
        ("x.com:8443", "https://x.com/a", False),
        ("x.com", "https://x.com:8443/a", True),
        ("*", URL, True),
        ("*", "test://ok", False),  # canário, smoke e test-run ficam fora
    ],
)
def test_pattern_match(pattern, url, hit):
    assert matcher(normalize_pattern(pattern)).matches(url) is hit


# ------------------------------------------------------------------ cabeçalhos


def test_headers_are_added_and_pending_goes_out_now(client, services):
    repo = services.repo
    put(repo, "a", url=URL)
    put(repo, "outro", url="https://example.com/cb")
    fail(repo)
    assert not repo.has_due()  # próxima tentativa só depois do intervalo
    out = create(client, headers=[KEY, {"name": "X-Cliente", "value": "ajus"}])
    assert out["advanced"] == 1 and out["pending"] == 1 and out["refused_pending"] == 1
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200 if request.headers.get("x-api-key") == "abc123" else 403)

    deliver(services, handler)
    assert [r.url.host for r in seen] == [HOST]  # o outro destino segue a própria agenda
    assert seen[0].headers["x-cliente"] == "ajus"
    assert seen[0].headers["webhook-signature"] and seen[0].headers["x-mensageiro-key"] == "a"
    assert repo.get("a")["status"] == "delivered"


def test_without_registration_the_request_is_unchanged(services):
    put(services.repo, "a", url=URL)
    seen = []
    deliver(services, lambda r: seen.append(r) or httpx.Response(200))
    names = {k for k in seen[0].headers if k not in ("host", "accept", "connection")}
    assert names == {
        "user-agent",
        "accept-encoding",
        "content-type",
        "content-length",
        "webhook-id",
        "webhook-timestamp",
        "webhook-signature",
        "x-mensageiro-key",
        "x-mensageiro-revision",
        "x-mensageiro-attempt",
    }


def test_registered_value_wins_once(client, services):
    """Nome repetido sai uma vez, e Authorization vale mais que o usuario:senha@ da URL."""
    create(
        client,
        headers=[
            {"name": "Authorization", "value": "Bearer K"},
            {"name": "Content-Type", "value": "application/cloudevents+json"},
        ],
    )
    put(services.repo, "a", url=f"https://u:p@{HOST}/x")
    seen = []
    deliver(services, lambda r: seen.append(r) or httpx.Response(200))
    assert seen[0].headers.get_list("authorization") == ["Bearer K"]
    assert seen[0].headers.get_list("content-type") == ["application/cloudevents+json"]


def test_most_specific_pattern_wins(client, services):
    create(client, HOST, [{"name": "X-Api-Key", "value": "geral"}])
    create(client, f"{HOST}/b/*", [{"name": "X-Api-Key", "value": "so-b"}])
    put(services.repo, "a", url=f"https://{HOST}/a/1")
    put(services.repo, "b", url=f"https://{HOST}/b/1")
    seen = {}

    def handler(request):
        seen[request.url.path] = request.headers["x-api-key"]
        return httpx.Response(200)

    deliver(services, handler)
    assert seen == {"/a/1": "geral", "/b/1": "so-b"}


def test_header_limits_and_errors(client):
    def post(headers, pattern=HOST):
        return client.post("/v1/destinations", json={"pattern": pattern, "headers": headers})

    four = [{"name": f"X-{i}", "value": "v"} for i in range(4)]
    assert "máximo 3" in post(four).json()["message"]
    twice = [KEY, {"name": "x-api-key", "value": "z"}]
    assert "repetido" in post(twice).json()["message"]
    assert post([{"name": "X Y", "value": "v"}]).status_code == 422
    assert post([{"name": "X", "value": "a\r\nB: 1"}]).status_code == 422
    assert post([], "ftp://x").status_code == 422
    created = create(client)
    conflict = post([KEY], f" {HOST.upper()}/ ")
    assert conflict.status_code == 409 and conflict.json()["id"] == created["id"]
    assert client.get("/v1/destinations/preview", params={"pattern": "a b"}).status_code == 400
    assert client.put("/v1/destinations/99", json={"pattern": "x.com"}).status_code == 404


def test_registration_is_audited_without_values_and_admin_only(client, services):
    ident = create(client)["id"]
    body = {"pattern": f"{HOST}/api/*", "headers": [KEY | {"value": "novo"}]}
    assert client.put(f"/v1/destinations/{ident}", json=body).json()["pattern"] == f"{HOST}/api/*"
    assert client.get("/v1/destinations").json()["items"][0]["headers"][0]["value"] == "novo"
    assert client.delete(f"/v1/destinations/{ident}").status_code == 204
    items = client.get("/v1/audit").json()["items"]
    assert [i["action"] for i in items] == [
        "destination_delete",
        "destination_update",
        "destination_create",
    ]
    assert "abc123" not in json.dumps(items) and "X-Api-Key" in items[-1]["note"]
    services.settings.api_readonly_tokens.append("leitura-token")
    from fastapi.testclient import TestClient

    with TestClient(create_app(services), headers={"authorization": "Bearer leitura-token"}) as ro:
        assert ro.get("/v1/destinations").status_code == 403


def test_each_application_has_its_own_destinations(client, services):
    app2 = client.post("/v1/sources", json={"slug": "dois", "name": "Dois"}).json()["id"]
    create(client)
    put(services.repo, "um", url=URL)
    put(services.repo, "dois", url=URL, source_id=app2)
    other = client.get("/v1/destinations", headers={"x-mensageiro-source-id": str(app2)})
    assert other.json()["items"] == []
    claims = {c.key: c.extra_headers for c in services.repo.claim(10)}
    assert claims == {"um": {"X-Api-Key": "abc123"}, "dois": {}}


def test_export_carries_the_headers(client, services):
    create(client)
    put(services.repo, "a", url=URL)
    item = client.get("/v1/export", params={"format": "json"}).json()["items"][0]
    assert item["headers"]["X-Api-Key"] == "abc123"


# ------------------------------------------------------------------ pausa


def test_pause_holds_everything_and_freezes_the_deadline(client, services, clock):
    repo = services.repo
    ident = create(client, headers=[])["id"]
    put(repo, "velho", url=URL)
    put(repo, "livre", url="https://example.com/cb")
    clock.advance(6 * DAY)  # resta 1 dia dos 7
    r = client.post(f"/v1/destinations/{ident}/pause", json={"reason": "manutenção do cliente"})
    assert r.json()["paused"] and r.json()["paused_pending"] == 1
    # Pedido novo continua aceito e já entra segurado.
    assert client.put("/v1/webhooks/novo", json={"url": URL, "payload": {}}).status_code == 201
    assert [c.key for c in repo.claim(10)] == ["livre"]
    assert not repo.has_due()
    clock.advance(30 * DAY)
    services.maintenance.run_once()
    for key in ("velho", "novo"):
        data = repo.get(key)
        assert data["status"] == "pending" and data["paused"] is True
        assert data["next_attempt_at"] is None and data["expires_at"] is None
    r = client.post("/v1/webhooks/velho/retry")
    assert r.status_code == 409 and "destino pausado" in r.json()["message"]
    assert client.get("/v1/webhooks", params={"paused": True}).json()["items"][0]["paused"]

    client.post(f"/v1/destinations/{ident}/resume")
    now = clock.now_ms()
    assert repo.get("velho")["expires_at"] == now + DAY * 1000
    assert repo.get("novo")["expires_at"] == now + 7 * DAY * 1000
    assert {c.key for c in repo.claim(10)} == {"velho", "novo"}


def test_new_revision_and_in_flight_send_while_paused(client, services, clock):
    repo = services.repo
    ident = create(client, headers=[])["id"]
    put(repo, "voo", url=URL)
    (flying,) = repo.claim(10)
    client.post(f"/v1/destinations/{ident}/pause")
    assert repo.get("voo")["paused"] is False  # o envio em voo termina
    outcome = repo.record_attempt(flying, AttemptResult(clock.now_ms(), 5, 503, False, "HTTP 503"))
    assert outcome == "failed"
    clock.advance(DAY)
    assert repo.claim(10) == [] and repo.get("voo")["paused"]
    # Revisão nova numa chave segurada: prazo inteiro de novo, e continua segurada.
    put(repo, "voo", url=URL, payload={"v": 2})
    assert repo.get("voo")["paused"] is True
    assert repo.claim(10) == [] and repo.get("voo")["paused"]
    client.post(f"/v1/destinations/{ident}/resume")
    (claim,) = repo.claim(10)
    assert claim.revision == 2 and claim.expires_at == clock.now_ms() + 7 * DAY * 1000


def test_pause_returns_by_date(client, services, clock):
    repo = services.repo
    ident = create(client)["id"]
    put(repo, "a", url=URL)
    past = client.post(f"/v1/destinations/{ident}/pause", json={"until": clock.now_ms() - 1})
    assert past.status_code == 400
    until = clock.now_ms() + 3600_000
    client.post(f"/v1/destinations/{ident}/pause", json={"until": until})
    assert services.maintenance.run_once()["destinations"] == 0
    clock.advance(3601)
    services.maintenance.run_once()
    item = client.get("/v1/destinations").json()["items"][0]
    assert not item["paused"] and item["headers"] == [KEY]
    assert repo.claim(10)[0].key == "a"
    assert client.get("/v1/audit").json()["items"][0]["actor"] == "sistema"


def test_overlapping_pauses_and_delete(client, services):
    repo = services.repo
    put(repo, "a", url=URL)
    host = create(client, HOST, [])["id"]
    wide = create(client, "*.cliente.com.br", [])["id"]
    client.post(f"/v1/destinations/{host}/pause")
    client.post(f"/v1/destinations/{wide}/pause")
    client.post(f"/v1/destinations/{host}/resume")
    assert repo.get("a")["paused"] and repo.claim(10) == []
    client.delete(f"/v1/destinations/{wide}")
    assert not repo.get("a")["paused"] and len(repo.claim(10)) == 1


def test_editing_the_pattern_of_a_paused_destination_moves_the_hold(client, services):
    put(services.repo, "a", url=f"https://{HOST}/a")
    put(services.repo, "b", url=f"https://{HOST}/b")
    ident = create(client, f"{HOST}/a", [])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    client.put(f"/v1/destinations/{ident}", json={"pattern": f"{HOST}/b"})
    assert not services.repo.get("a")["paused"] and services.repo.get("b")["paused"]


def test_many_paused_rows_do_not_starve_the_queue(client, services):
    """Pausados na frente da fila (pausa gravada por outro processo) não seguram os demais."""
    repo = services.repo
    ident = create(client, headers=[])["id"]
    services.maintenance.destinations.sync = lambda *a: 0  # a queda entre a pausa e o acerto
    for i in range(30):
        put(repo, f"p{i}", url=URL)
    client.post(f"/v1/destinations/{ident}/pause")
    put(repo, "livre", url="https://example.com/cb")
    assert [c.key for c in repo.claim(5)] == ["livre"]


def test_paused_destination_raises_only_its_own_alert(client, services, clock):
    repo = services.repo
    put(repo, "a", url=URL, user_id="42")
    for _ in range(4):
        fail(repo)
        clock.advance(6 * 3600)
    services.repo.settings.alert_stuck_pending_seconds = 3600
    ids = {a.id for a in services.alerts.evaluate()}
    assert {f"destination_failing:{HOST}", "client_failing:42", "stuck_pending"} <= ids
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause", json={"reason": "férias"})
    kinds = ("destination", "client", "stuck", "delivery_lag", "expiring")
    assert not [a.id for a in services.alerts.evaluate() if a.id.startswith(kinds)]
    pending = services.stats.summary()["pending"]
    assert pending["paused"] == 1 and pending["scheduled"] == 0
    clock.advance(DAY + 1)
    found = {a.id: a for a in services.alerts.evaluate()}
    assert [i for i in found if i.startswith(kinds)] == [f"destination_paused:{ident}"]
    assert "férias" in found[f"destination_paused:{ident}"].message


# ------------------------------------------------------------------ 403: alerta, filtro, lote


def test_refused_credential_alert(services, clock):
    repo = services.repo
    put(repo, "a", url=URL)
    put(repo, "b", url="https://example.com/cb")
    for _ in range(3):
        for claim in repo.claim(10):
            code = 403 if claim.key == "a" else 500
            repo.record_attempt(
                claim, AttemptResult(clock.now_ms(), 5, code, False, f"HTTP {code}")
            )
        clock.advance(6 * 3600)
    alerts = {a.id: a for a in services.alerts.evaluate()}
    refused = alerts[f"destination_failing:{HOST}"]
    assert refused.title.startswith("Destino recusou a credencial")
    assert "1 recebeu 401 ou 403" in refused.message and refused.labels["refused"] == "1"
    assert alerts["destination_failing:example.com"].title.startswith("Destino falhando")


def test_filter_by_status_code(client, services):
    repo = services.repo
    put(repo, "a", url=URL)
    fail(repo, 403)
    put(repo, "b", url=URL)
    fail(repo, 500)

    def keys(**params):
        return [i["key"] for i in client.get("/v1/webhooks", params=params).json()["items"]]

    assert keys(status_code="403") == ["a"]
    assert keys(status_code="403,500") == ["b", "a"]
    assert "a" in client.get("/v1/webhooks", params={"status_code": 403, "format": "csv"}).text
    assert client.get("/v1/webhooks", params={"status_code": "abc"}).status_code == 400
    assert client.post("/v1/bulk/retry", params={"status_code": 403}).json()["updated"] == 1


def test_bulk_reopens_expired(client, services, clock):
    repo = services.repo
    for key in ("a", "b"):
        put(repo, key, url=URL)
    fail(repo)
    put(repo, "fora", url="https://example.com/cb")
    clock.advance(8 * DAY)
    services.maintenance.run_once()
    q = {"status": "expired", "status_code": 403}
    assert client.post("/v1/bulk/retry", params={"status": "expired"}).status_code == 400
    assert client.post("/v1/bulk/retry", params={"status": "delivered"}).status_code == 400
    # Sem pedir as expiradas, o lote segue só com as pendentes, como antes.
    assert client.post("/v1/bulk/retry", params={"status_code": 403}).json()["updated"] == 0
    dry = client.post("/v1/bulk/retry", params=q | {"dry_run": True}).json()
    assert dry["total"] == dry["matched"] == 2 and repo.get("a")["status"] == "expired"
    before = repo.get("a")["message_id"]
    assert client.post("/v1/bulk/retry", params=q).json()["updated"] == 2
    a = repo.get("a")
    assert a["status"] == "pending" and a["attempts"] == 0 and a["message_id"] == before
    assert a["expires_at"] == clock.now_ms() + 7 * DAY * 1000
    assert a["revisions"][0]["outcome"] is None
    assert repo.get("fora")["status"] == "expired"
    assert repo.list(Filters(status=["expired"]), 10)["items"][0]["key"] == "fora"


# ------------------------------------------------------------------ teste do destino


def test_probe_sends_now_and_records_nothing(client, services):
    ident = create(client)["id"]
    path = f"/v1/destinations/{ident}/test"
    assert "informe a URL" in client.post(path).json()["message"]
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(403, stream=httpx.ByteStream("chave inválida".encode()))

    client.app.state.probe_transport = httpx.MockTransport(handler)
    put(services.repo, "a", url=URL)
    client.post(f"/v1/destinations/{ident}/pause")
    r = client.post(path).json()
    assert r["url"] == URL and r["status_code"] == 403 and r["ok"] is False
    assert r["response_excerpt"] == "chave inválida" and r["headers"] == ["X-Api-Key"]
    assert seen[0].headers["x-api-key"] == "abc123"
    assert json.loads(seen[0].content)["teste"] is True
    assert client.post(path, json={"url": f"https://{HOST}/outra"}).json()["url"].endswith("/outra")
    assert client.post(path, json={"url": "https://outro.com/"}).status_code == 400
    assert client.get("/v1/webhooks").json()["items"][0]["attempts"] == 0


def test_probe_signs_with_the_secret_of_that_url(client, services):
    from mensageiro.crypto import signature_header

    ident = create(client)["id"]
    put(services.repo, "a", url=URL)
    seen = []
    client.app.state.probe_transport = httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200)
    )
    assert client.post(f"/v1/destinations/{ident}/test").json()["ok"] is True
    secret = services.repo.get_secret("a")["secret"]
    h = seen[0].headers
    expected = signature_header(
        [secret], h["webhook-id"], int(h["webhook-timestamp"]), seen[0].content
    )
    assert h["webhook-signature"] == expected
