from .test_sources import BODY, KEY, auth, create, issue, scope

PATH = "/v1/supervisors"
SUMMARY = "/v1/operations/summary"


def supervisor(client, sid):
    r = client.post(PATH, json={"name": "plantão", "source_id": sid, "days": 1})
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    return r.json()


def test_isolation(client, clock):
    sid = create(client)
    pub = auth(issue(client, sid))
    client.put(KEY, json=dict(BODY, payload={"private": "secret-data"}), headers=pub)
    for origin, expected in [(1, [1]), (sid, [sid]), (None, [1, sid])]:
        credential = supervisor(client, origin)
        headers = auth(credential)
        me = client.get("/v1/whoami", headers=headers).json()
        assert me["source_id"] == origin and me["role"] == "supervisor"
        assert me["capabilities"]["operations_summary"] and not me["can_publish"]
        r = client.get(SUMMARY, headers=headers)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        rows = r.json()["applications"]
        assert sorted(x["source_id"] for x in rows) == expected
        assert sum(x["current"]["due"] for x in rows) == int(sid in expected)
        for value in ("example.com", "secret-data", "pedido:1", "loja", credential["token"]):
            assert value not in r.text
        assert client.get(SUMMARY, headers=headers | scope(1)).status_code == 403
        assert credential["token"] not in client.get(PATH).text + client.get("/v1/audit").text
        assert client.get(PATH).json()["items"][0]["last_used_at"]
    assert "supervisor_query" in client.get("/v1/audit").text
    clock.advance(86401)
    assert client.get(SUMMARY, headers=headers).status_code == 401


def test_denials(client):
    assert client.post(PATH, json={"name": "a"}).status_code == 422
    key = supervisor(client, None)
    h = auth(key)
    for path in [
        PATH,
        KEY,
        KEY + "/secret",
        "/v1/alerts",
        "/v1/ignored",
        "/v1/shares",
        "/v1/audit",
        "/v1/spool",
        "/v1/analysis-link",
        "/v1/export",
        "/v1/sources",
        "/v1/reports/usage",
    ]:
        assert client.get(path, headers=h).status_code == 403, path
    for path in ["/v1/smoke", "/v1/test-run", KEY + "/retry", KEY + "/replay", PATH]:
        assert client.post(path, headers=h, json={}).status_code == 403, path
    assert client.put(KEY, json=BODY, headers=h).status_code == 403
    assert client.delete(KEY, headers=h).status_code == 403
    assert client.get(SUMMARY, headers=auth(issue(client))).status_code == 403
    assert client.delete(PATH + "/" + str(key["id"])).status_code == 204
    assert client.get(SUMMARY, headers=h).status_code == 401


def test_disable_and_limit(client):
    sid = create(client)
    h = auth(supervisor(client, sid))
    client.patch(f"/v1/sources/{sid}?enabled=false")
    assert client.get(SUMMARY, headers=h).status_code == 401


def test_limit(client, monkeypatch):
    h = auth(supervisor(client, 1))
    from mensageiro.shares import RateLimiter

    original = RateLimiter.allow
    monkeypatch.setattr(RateLimiter, "allow", lambda self, ip, now=None: original(self, ip, 60))
    for _ in range(30):
        assert client.get(SUMMARY, headers=h).status_code == 200
    assert client.get(SUMMARY, headers=h).status_code == 429


def test_application_diagnostics(client):
    sid = create(client)
    pub = auth(issue(client, sid))
    client.put(KEY, json=dict(BODY, payload={"private": "secret-data"}), headers=pub)
    path = "/v1/operations/applications/"
    own = auth(supervisor(client, sid))
    unrestricted = auth(supervisor(client, None))
    for h in (own, unrestricted):
        r = client.get(path + str(sid), headers=h)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        data = r.json()
        assert data["source_id"] == sid and data["current"]["due"] == 1
        assert data["previous"]["attempts"] == 0 and not data["comparable"]
        assert (data["window_minutes"], data["baseline_minutes"]) == (15, 60)
        assert "previous" not in client.get(SUMMARY, headers=h).json()["applications"][0]
        for value in ("example.com", "secret-data", "pedido:1", "loja"):
            assert value not in r.text
    assert client.get(path + "1", headers=unrestricted).json()["current"]["due"] == 0
    assert client.get(path + "999", headers=unrestricted).status_code == 404
    for target in ("1", "999"):
        assert client.get(path + target, headers=own).status_code == 403
    for headers in ({}, pub, own | scope(sid)):
        assert client.get(path + str(sid), headers=headers).status_code == 403
    assert "operations_application" in client.get("/v1/audit").text


def test_infrastructure(client, monkeypatch):
    from mensageiro.alerts import Alert, Alerts
    from mensageiro.backup import AutoBackup

    path = "/v1/operations/infrastructure/"
    pub = issue(client)
    local = auth(supervisor(client, 1))
    key = supervisor(client, None)
    h = auth(key)
    for headers, allowed in [(local, False), (h, True)]:
        assert (
            client.get("/v1/whoami", headers=headers).json()["capabilities"][
                "operations_infrastructure"
            ]
            is allowed
        )
    monkeypatch.setattr(
        Alerts,
        "snapshot",
        lambda self: [Alert("client_failing:private", "warning", "private", "private")] * 2,
    )
    monkeypatch.setattr(
        AutoBackup,
        "health",
        lambda self, now: dict(enabled=True, failed="private", last_ok_at=None, stale_seconds=None),
    )
    for section in ("service", "storage", "alerts", "credentials"):
        for headers in ({}, local, auth(pub), h | scope(1)):
            assert client.get(path + section, headers=headers).status_code == 403
        r = client.get(path + section, headers=h)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        for value in (
            "private",
            "plantão",
            "produção",
            pub["token"],
            key["token"],
            '"path"',
            '"files"',
        ):
            assert value not in r.text
        data = r.json()
        if section == "credentials":
            assert data["supervisors"]["expiring_7d"] == 2
            assert data["source_tokens"]["unrevoked"] == 1
        elif section == "service":
            assert data["workers_alive"] == 0
        elif section == "storage":
            assert data["backup"]["failed"] is True
        else:
            assert data["items"] == [dict(code="client_failing", severity="warning", count=2)]
    assert client.get(path + "raw", headers=h).status_code == 422
