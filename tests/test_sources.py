"""Transição do FlaskHub e separação entre publicadores."""

import json

import pytest
from sqlalchemy import select

from mensageiro.repository import AttemptResult, PutRequest
from mensageiro.schema import source_tokens
from mensageiro.spool import decode_request, encode_request


@pytest.fixture
def settings_overrides():
    return {
        "default_source": "flaskhub",
        "ingest_tokens": ["antigo-flaskhub-token"],
        "analysis_link": True,
        "api_readonly_tokens": ["global"],
    }


KEY = "/v1/webhooks/pedido:1"
BODY = {
    "url": "https://example.com/hook",
    "payload": {"n": 1},
    "user_id": "42",
    "source_version": 5,
}
BATCH = {"items": [dict(BODY, key="pedido:1")]}


def create(client):
    response = client.post("/v1/sources", json={"slug": "loja", "name": "Loja"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def issue(client, sid=1, role="publisher", **fields):
    r = client.post(f"/v1/sources/{sid}/tokens", json=dict(name="produção", role=role, **fields))
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def auth(token):
    return {"authorization": "Bearer " + token["token"]}


def scope(sid):
    return {"X-Mensageiro-Source-Id": str(sid)}


def test_flaskhub_rotation(client, repo):
    original = client.put(KEY, json=BODY).json()
    secret = client.get(KEY + "/secret").json()
    first = issue(client)
    second = issue(client)
    for headers in [auth(first), auth(second), {}]:
        response = client.put(KEY, json=BODY, headers=headers)
        assert response.status_code == 200
        assert response.json()["message_id"] == original["message_id"]
        assert response.json()["changed"] is False
    assert client.get("/v1/whoami", headers=auth(second)).json()["source"] == "flaskhub"
    assert client.delete(f"/v1/sources/1/tokens/{first['id']}").status_code == 204
    assert client.put(KEY, json=BODY, headers=auth(first)).status_code == 401
    newer = dict(BODY, payload={"n": 2}, source_version=6)
    assert client.put(KEY, json=newer, headers=auth(second)).json()["revision"] == 2
    assert client.put(KEY, json=BODY).status_code == 409
    assert client.get(KEY + "/secret").json() == secret
    listing = client.get("/v1/sources")
    assert listing.json()["items"][0]["tokens"][1]["last_used_at"]
    with repo.db.read() as conn:
        stored = conn.execute(select(source_tokens)).all()
    for credential in (first, second):
        assert credential["token"] not in str(stored) + listing.text + client.get("/v1/audit").text
    assert "token_hash" not in listing.text
    assert client.patch("/v1/sources/1?enabled=false").status_code == 409


@pytest.mark.parametrize("new_source", [False, True])
def test_publisher_publishes_but_cannot_administer_links_smoke_or_secret(client, new_source):
    sid = create(client) if new_source else 1
    headers = auth(issue(client, sid))
    assert client.put(KEY, json=BODY, headers=headers).status_code == 201
    assert client.get(KEY, headers=headers).status_code == 200
    me = client.get("/v1/whoami", headers=headers).json()
    assert me["role"] == "publisher" and me["source_id"] == sid
    assert me["can_publish"] is True and me["can_write"] is False
    admin_headers = scope(sid)
    link = client.post("/v1/shares/42", headers=admin_headers)
    assert link.status_code == 201
    for method, path in [
        ("POST", "/v1/shares/42"),
        ("GET", "/v1/shares"),
        ("DELETE", "/v1/shares/42"),
        ("POST", "/v1/smoke"),
        ("GET", KEY + "/secret"),
    ]:
        response = client.request(method, path, headers=headers)
        assert response.status_code == 403, (method, path, response.text)
    assert client.get(KEY + "/secret", headers=admin_headers).status_code == 200
    assert client.get(link.json()["path"] + "/data").status_code == 200
    assert len(client.get("/v1/shares", headers=admin_headers).json()["items"]) == 1


def test_same_user_and_key(client, clock):
    sid = create(client)
    pub = auth(issue(client, sid))
    reader = auth(issue(client, sid, "reader"))
    assert client.put(KEY, json=BODY).status_code == 201
    assert client.get(KEY, headers=reader).status_code == 404
    assert (
        client.post("/v1/webhooks:batch", json=BATCH, headers=pub).json()["results"][0][
            "status_code"
        ]
        == 201
    )
    assert client.put(KEY + "x", json=BODY, headers=pub).status_code == 201
    assert (
        client.get(KEY + "/secret").json() != client.get(KEY + "/secret", headers=scope(sid)).json()
    )
    for headers, count in [({}, 1), (pub, 2), (reader, 2), (scope(sid), 2)]:
        assert len(client.get("/v1/webhooks?user_id=42", headers=headers).json()["items"]) == count
        assert client.get("/v1/stats/summary", headers=headers).json()["pending"]["total"] == count
    for headers in (reader, pub):
        for path in ("/v1/sources", KEY + "/secret", "/v1/alerts", "/v1/audit"):
            assert client.get(path, headers=headers).status_code == 403
        assert client.delete(KEY, headers=headers).status_code == 403
        assert client.get(KEY, headers=headers | scope(1)).status_code == 403
    assert client.put(KEY, json=BODY, headers=reader).status_code == 403
    assert client.put(KEY, json=BODY, headers=scope(sid)).status_code == 403
    assert client.put(KEY, json=dict(BODY, source="loja"), headers=pub).status_code == 422
    assert client.delete(KEY, headers=scope(sid)).status_code == 200
    assert client.get(KEY).json()["status"] == "pending"
    assert client.patch(f"/v1/sources/{sid}?enabled=false").status_code == 200
    assert client.get(KEY, headers=reader).status_code == 401
    assert client.patch(f"/v1/sources/{sid}?enabled=true").status_code == 200
    assert client.get(KEY, headers=reader).status_code == 200
    short = auth(issue(client, sid, expires_at=clock.now_ms() + 1000))
    clock.advance(1)
    assert client.get(KEY, headers=short).status_code == 401
    global_read = {"authorization": "Bearer global"}
    assert all(
        not s["tokens"] for s in client.get("/v1/sources", headers=global_read).json()["items"]
    )
    assert (
        client.post("/v1/sources/1/tokens", headers=global_read, json={"name": "x"}).status_code
        == 403
    )


def test_ingest_transition(client):
    sid = create(client)
    for token, outcome in [
        ("antigo-flaskhub-token", "applied"),
        (issue(client, 1, "ingest")["token"], "unchanged"),
        (issue(client, sid, "ingest")["token"], "applied"),
    ]:
        r = client.post("/v1/ingest/" + token, json=BATCH)
        assert r.json()["results"][0]["outcome"] == outcome
    assert client.get(KEY, headers={"authorization": "Bearer " + token}).status_code == 401
    assert client.post("/v1/ingest/" + issue(client, sid)["token"], json=BATCH).status_code == 401
    assert client.post("/v1/ingest/" + token, json={"items": [{"key": "bad"}]}).status_code == 200
    assert not client.get("/v1/ignored").json()["items"]
    row = client.get("/v1/ignored", headers=scope(sid)).json()["items"][0]
    assert client.get("/v1/ignored/" + str(row["id"])).status_code == 404


def test_public_views(client, clock):
    sid = create(client)
    client.put(KEY, json=BODY)
    client.put(KEY + "x", json=BODY, headers=auth(issue(client, sid)))
    clock.advance(2)
    links = []
    for headers, key in [({}, "pedido:1"), (scope(sid), "pedido:1x")]:
        share = client.post("/v1/shares/42", headers=headers).json()["path"] + "/data"
        assert [x["key"] for x in client.get(share).json()["recent"]] == [key]
        path = client.get("/v1/analysis-link", headers=headers).json()["path"]
        data = client.get(path + "/resumo.json").json()
        assert data["totais"]["revisoes"]["atual"] == 1
        assert len(client.get(path + "/eventos.json?tipo=chaves").json()["itens"]) == 1
        links.append((path, share))
    client.post("/v1/analysis-link/rotate", headers=scope(sid))
    client.delete("/v1/shares/42", headers=scope(sid))
    for pair, status in zip(links, [200, 404], strict=True):
        for url in pair:
            assert client.get(url).status_code == status


def test_efficiency(client, repo, clock):
    pub = auth(issue(client, create(client)))
    client.put(KEY, json=BODY, headers=pub)
    [claim] = repo.claim(1)
    repo.record_attempt(claim, AttemptResult(clock.now_ms(), 10, 503, False, "HTTP 503"))
    clock.advance(3600)
    [claim] = repo.claim(1)
    repo.record_attempt(claim, AttemptResult(clock.now_ms(), 10, 200, True))
    data = client.get("/v1/reports/efficiency", headers=pub).json()
    assert data["recovered"] == data["extra_attempts"] == data["failures"] == 1
    assert client.get("/v1/reports/efficiency").json()["attempts"] == 0


def test_spool_compatibility(repo):
    req = PutRequest(key="k", source_id=2, **BODY)
    encoded = encode_request(req, repo.box)
    assert decode_request("k", encoded, 1, repo.box).source_id == 2
    old = json.loads(encoded)
    del old["source_id"]
    assert decode_request("k", json.dumps(old), 1, repo.box).source_id == 1


def test_terminal_release_stays_in_source(client):
    sid = create(client)
    pub = auth(issue(client, sid))
    for headers in ({}, pub):
        assert client.put(KEY, json=dict(BODY, terminal=True), headers=headers).status_code == 201
        late = client.put(KEY, json=dict(BODY, payload={"n": 3}, source_version=6), headers=headers)
        assert late.json()["ignored"]
    path = f"/v1/ignored/{late.json()['ignored_id']}/release"
    assert client.post(path).status_code == 404
    assert client.post(path, headers=scope(sid)).status_code == 200
    assert client.get(KEY).json()["payload"] == BODY["payload"]
    assert client.get(KEY, headers=pub).json()["payload"] == {"n": 3}


def test_revocation_check_failure(client, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from mensageiro.sources import Applications

    pub = auth(issue(client))

    def unavailable(*args):
        raise OperationalError("SELECT", {}, Exception("offline"))

    monkeypatch.setattr(Applications, "authenticate", unavailable)
    response = client.put(KEY, json=BODY, headers=pub)
    assert response.status_code == 503 and response.headers["retry-after"] == "30"
    assert client.put(KEY, json=BODY).status_code == 201


def test_capabilities_and_permission_guidance(client):
    admin = client.get("/v1/whoami").json()["capabilities"]
    assert all(admin.values())
    for role in ("publisher", "reader"):
        token = issue(client, role=role)
        headers = auth(token)
        caps = client.get("/v1/whoami", headers=headers).json()["capabilities"]
        assert caps["read"] is True
        assert caps["publish"] is (role == "publisher")
        assert not any(v for k, v in caps.items() if k not in ("publish", "read"))
        for path in ("/v1/shares", KEY + "/secret"):
            response = client.get(path, headers=headers)
            assert response.status_code == 403
            assert response.json()["error"] == "forbidden"
            assert response.json()["required_permission"] == "global_admin"
            assert response.json()["next_action"]
            assert token["token"] not in response.text
        denied = client.get(KEY, headers=headers | scope(1)).json()
        assert denied["required_permission"] == "application_scope"
    reader = auth(issue(client, role="reader"))
    assert client.put(KEY, json=BODY, headers=reader).json()["required_permission"] == "publisher"
    global_read = {"authorization": "Bearer global"}
    caps = client.get("/v1/whoami", headers=global_read).json()["capabilities"]
    assert caps["read"] and caps["run_smoke"] and not caps["run_smoke_with_url"]
    assert (
        client.post("/v1/smoke", headers=global_read, json={"url": "test://ok"}).json()[
            "required_permission"
        ]
        == "global_admin"
    )
    sid = create(client)
    caps = client.get("/v1/whoami", headers=scope(sid)).json()["capabilities"]
    assert not caps["publish"] and not caps["run_smoke"]
    assert caps["manage_shares"]
