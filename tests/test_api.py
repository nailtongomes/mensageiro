"""Contrato HTTP, filtros, observabilidade e alertas."""

import pytest
from fastapi.testclient import TestClient

from mensageiro.api.app import create_app
from mensageiro.repository import AttemptResult

BODY = {
    "url": "https://example.com/callback",
    "payload": {"order_id": "123", "task_status": "entregue"},
    "source_version": 5,
}


def test_requires_token(services):
    app = create_app(services)
    with TestClient(app) as anon:
        assert anon.put("/v1/webhooks/order:123", json=BODY).status_code == 401
        assert anon.get("/v1/webhooks").status_code == 401
        assert anon.get("/v1/alerts").status_code == 401
        r = anon.get("/v1/webhooks", headers={"authorization": "Bearer errado"})
        assert r.status_code == 401
        assert anon.get("/metrics").status_code == 401
        assert anon.get("/health").status_code == 200
        assert anon.get("/ready").json()["status"] == "ready"
        assert anon.get("/dashboard").status_code == 200


def test_put_contract(client):
    r = client.put("/v1/webhooks/order:123", json=BODY)
    assert r.status_code == 201
    data = r.json()
    assert {k: data[k] for k in ("key", "revision", "status", "changed")} == {
        "key": "order:123",
        "revision": 1,
        "status": "pending",
        "changed": True,
    }
    r = client.put("/v1/webhooks/order:123", json=BODY)
    assert r.status_code == 200 and r.json()["changed"] is False
    r = client.put("/v1/webhooks/order:123", json={**BODY, "payload": {"x": 1}})
    assert r.status_code == 409
    assert r.json()["current_source_version"] == 5
    r = client.put("/v1/webhooks/order:123", json={**BODY, "source_version": 4})
    assert r.status_code == 409
    r = client.put(
        "/v1/webhooks/order:123", json={**BODY, "source_version": 6, "payload": {"x": 1}}
    )
    assert r.json()["revision"] == 2


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "url": "ftp://example.com/x"},
        {**BODY, "url": "https:///sem-host"},
        {**BODY, "payload": [1, 2]},
        {**BODY, "source_version": -1},
        {**BODY, "labels": {"bad name": "x"}},
        {**BODY, "secret": "nao-e-secret"},
        {**BODY, "delivery": {"ttl_seconds": 10**9}},
        {**BODY, "delivery": {"timeout_seconds": 999}},
        {**BODY, "delivery": {"retry_schedule": [0]}},
        {**BODY, "delivery": {"success_status_codes": [99]}},
        {**BODY, "delivery": {"desconhecido": 1}},
        {**BODY, "extra": True},
    ],
)
def test_put_validation(client, body):
    r = client.put("/v1/webhooks/order:1", json=body)
    assert r.status_code in (400, 422), r.text


def test_invalid_key(client):
    assert client.put("/v1/webhooks/ordem%20com%20espaco", json=BODY).status_code == 422


def test_payload_size_limits(client, services):
    services.settings.max_payload_bytes = 1000
    big = {**BODY, "payload": {"x": "a" * 2000}}
    assert client.put("/v1/webhooks/order:1", json=big).status_code == 400
    services.settings.max_body_bytes = 500
    assert client.put("/v1/webhooks/order:1", json=big).status_code == 413


def test_generous_payload_accepted(client):
    payload = {"items": [{"i": i, "text": "x" * 200} for i in range(3000)]}  # ~700 KiB
    r = client.put("/v1/webhooks/order:big", json={"url": BODY["url"], "payload": payload})
    assert r.status_code == 201
    assert client.get("/v1/webhooks/order:big").json()["payload"] == payload


def test_get_and_secret_endpoints(client):
    client.put("/v1/webhooks/order:1", json=BODY)
    data = client.get("/v1/webhooks/order:1").json()
    assert "secret" not in str(data).lower().replace("secret_rotation", "")
    s1 = client.get("/v1/webhooks/order:1/secret")
    assert s1.headers["cache-control"] == "no-store"
    secret = s1.json()["secret"]
    rotated = client.post("/v1/webhooks/order:1/secret/rotate", json={"grace_seconds": 60}).json()
    assert rotated["secret"] != secret and rotated["previous"]["secret"] == secret
    assert client.get("/v1/webhooks/nao:existe").status_code == 404


def test_list_excludes_secrets_and_payload(client):
    client.put("/v1/webhooks/order:1", json=BODY)
    item = client.get("/v1/webhooks").json()["items"][0]
    assert "payload" not in item
    assert not any("secret" in k for k in item)


def test_retry_replay_cancel(client, repo, clock):
    client.put("/v1/webhooks/order:1", json=BODY)
    assert client.post("/v1/webhooks/order:1/replay").status_code == 409
    assert client.post("/v1/webhooks/order:1/retry").json()["status"] == "pending"
    [c] = repo.claim(10)
    repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200, True))
    assert client.post("/v1/webhooks/order:1/retry").status_code == 409
    r = client.post("/v1/webhooks/order:1/replay").json()
    assert (r["status"], r["replay_of_revision"]) == ("pending", 1)
    assert client.delete("/v1/webhooks/order:1").json()["status"] == "cancelled"
    # reativar um cancelado: mesma revisão e mesmo message_id
    r = client.post("/v1/webhooks/order:1/retry").json()
    assert (r["status"], r["revision"]) == ("pending", 1)


def seed(client, repo, clock):
    """user 42: 2 pendentes (1 falhando), 1 entregue; user 7: 1 pendente."""

    def p(key, user, event, host="a.example"):
        body = {
            "url": f"https://{host}/cb",
            "payload": {"k": key},
            "event": event,
            "labels": {"user_id": user, "kind": "order"},
        }
        assert client.put(f"/v1/webhooks/{key}", json=body).status_code == 201

    p("o:1", "42", "status.entregue")
    p("o:2", "42", "status.falha", host="b.example")
    p("o:3", "42", "status.entregue")
    p("o:4", "7", "status.entregue")
    for c in repo.claim(10):
        if c.key == "o:3":
            repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200, True))
        elif c.key == "o:2":
            repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 503, False, "HTTP 503"))
        else:
            repo.release(c)


def keys(resp):
    return sorted(i["key"] for i in resp.json()["items"])


def test_list_filters(client, repo, clock):
    seed(client, repo, clock)
    r = client.get(
        "/v1/webhooks", params={"label": "user_id:42", "status": "pending", "include_total": True}
    )
    assert keys(r) == ["o:1", "o:2"] and r.json()["total"] == 2
    assert keys(
        client.get("/v1/webhooks", params={"status": "pending,delivered", "label": "user_id:42"})
    ) == ["o:1", "o:2", "o:3"]
    assert keys(client.get("/v1/webhooks", params={"event": "status.falha"})) == ["o:2"]
    assert keys(client.get("/v1/webhooks", params={"host": "B.example"})) == ["o:2"]
    assert keys(client.get("/v1/webhooks", params={"min_attempts": 1, "status": "pending"})) == [
        "o:2"
    ]
    assert keys(client.get("/v1/webhooks", params={"key_prefix": "o:"})) == [
        "o:1",
        "o:2",
        "o:3",
        "o:4",
    ]
    assert (
        keys(client.get("/v1/webhooks", params=[("label", "user_id:42"), ("label", "kind:x")]))
        == []
    )
    assert client.get("/v1/webhooks", params={"status": "nope"}).status_code == 400
    assert client.get("/v1/webhooks", params={"label": "semdoispontos"}).status_code == 400


def test_pagination(client):
    for i in range(7):
        client.put(f"/v1/webhooks/p:{i}", json={"url": BODY["url"], "payload": {"i": i}})
    seen = []
    cursor = None
    while True:
        params = {"limit": 3}
        if cursor:
            params["cursor"] = cursor
        page = client.get("/v1/webhooks", params=params).json()
        seen += [i["key"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sorted(seen) == [f"p:{i}" for i in range(7)]


def test_groups(client, repo, clock):
    seed(client, repo, clock)
    by_user = client.get("/v1/stats/groups", params={"by": "label:user_id"}).json()["items"]
    u42 = next(g for g in by_user if g["group"] == "42")
    assert (u42["pending"], u42["failing"], u42["delivered"], u42["total"]) == (2, 1, 1, 3)
    pending_only = client.get(
        "/v1/stats/groups", params={"by": "label:user_id", "status": "pending"}
    ).json()["items"]
    assert {g["group"]: g["total"] for g in pending_only} == {"42": 2, "7": 1}
    by_event = client.get("/v1/stats/groups", params={"by": "event", "only_problems": True}).json()
    assert [g["group"] for g in by_event["items"]] == ["status.falha"]
    by_host = client.get("/v1/stats/groups", params={"by": "host", "sort": "failing"}).json()[
        "items"
    ]
    assert by_host[0]["group"] == "b.example"
    assert by_host[0]["recent"]["failures"] == 1
    assert client.get("/v1/stats/groups", params={"by": "nada"}).status_code == 400


def test_summary(client, repo, clock):
    seed(client, repo, clock)
    s = client.get("/v1/stats/summary").json()
    assert s["by_status"]["pending"] == 3
    assert s["pending"]["retrying"] == 1
    assert s["window"]["attempts"] == 2
    assert s["window"]["delivered"] == 1


def test_alerts(client, repo, clock, services):
    r = client.get("/v1/alerts").json()
    assert r["status"] == "critical"
    assert [a["id"] for a in r["alerts"]] == ["worker_down"]

    services.maintenance.heartbeat("w1", "serve", 0, clock.now_ms())
    assert client.get("/v1/alerts").json() == {"status": "ok", "alerts": []}

    client.put("/v1/webhooks/o:1", json={"url": "https://down.example/cb", "payload": {}})
    for _ in range(3):
        repo.retry("o:1")
        for c in repo.claim(10):
            repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 500, False, "HTTP 500"))
    clock.advance(6 * 86_400 + 60)  # perto de expirar, pendente há muito tempo
    services.maintenance.heartbeat("w1", "serve", 0, clock.now_ms())
    ids = {a["id"] for a in client.get("/v1/alerts").json()["alerts"]}
    assert {
        "destination_failing:down.example",
        "stuck_pending",
        "expiring_soon",
        "delivery_lag",
    } <= ids

    clock.advance(86_400)
    services.maintenance.expire_due()
    services.maintenance.heartbeat("w1", "serve", 0, clock.now_ms())
    body = client.get("/v1/alerts").json()
    assert body["status"] == "critical"
    assert "expired_recently" in {a["id"] for a in body["alerts"]}


def test_alert_state_and_notifications(services, clock, monkeypatch):
    sent = []

    def fake_post(url, **kw):
        sent.append((url, kw))
        import httpx

        return httpx.Response(200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", fake_post)
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    services.settings.alert_webhook_format = "slack"
    out = services.alerts.sync_and_notify()
    assert out == {"firing": 1, "resolved": 0, "notified": 1}
    assert "Nenhum worker" in sent[0][1]["json"]["text"]
    # ainda disparando, sem repetir antes do intervalo
    assert services.alerts.sync_and_notify()["notified"] == 0
    since = services.alerts.evaluate()[0].since
    assert since is not None
    services.maintenance.heartbeat("w1", "worker", 0, clock.now_ms())
    # 1.3.0: só é resolvido depois de ALERT_RESOLVE_SECONDS sem aparecer (oscilação não notifica).
    assert services.alerts.sync_and_notify()["resolved"] == 0
    clock.advance(services.settings.alert_resolve_seconds)
    services.maintenance.heartbeat("w1", "worker", 0, clock.now_ms())
    out = services.alerts.sync_and_notify()
    assert out["resolved"] == 1 and "RESOLVIDO" in sent[-1][1]["json"]["text"]


def test_metrics(client, services):
    client.put("/v1/webhooks/order:1", json=BODY)
    text = client.get("/metrics").text
    assert 'mensageiro_webhooks{status="pending"} 1.0' in text
    assert 'mensageiro_puts_total{result="created"} 1.0' in text
    assert "mensageiro_alerts_firing" in text
    assert 'route="/v1/webhooks/{key}"' in text


def test_metrics_public_option(services):
    services.settings.metrics_public = True
    with TestClient(create_app(services)) as anon:
        assert anon.get("/metrics").status_code == 200


def test_allowed_hosts(client, services):
    services.settings.allowed_hosts = ["example.com", ".partner.io"]
    assert (
        client.put("/v1/webhooks/a", json={**BODY, "url": "https://evil.com/x"}).status_code == 400
    )
    assert (
        client.put("/v1/webhooks/a", json={**BODY, "url": "https://api.partner.io/x"}).status_code
        == 201
    )


def test_bulk_retry(client, repo, clock):
    seed(client, repo, clock)  # o:2 está falhando em b.example, agendado para +60s
    r = client.post("/v1/bulk/retry", params={"host": "a.example"})
    assert r.json() == {"updated": 0}  # a.example já está vencido, nada a antecipar
    r = client.post("/v1/bulk/retry", params={"label": "user_id:42"})
    assert r.json() == {"updated": 1}
    assert "o:2" in [c.key for c in repo.claim(10)]
    assert client.post("/v1/bulk/retry", params={"status": "delivered"}).status_code == 400
