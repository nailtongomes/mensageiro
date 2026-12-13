"""Compatibilidade da aplicação padrão, sinais antecipados e diagnóstico sem dados pessoais."""

from types import SimpleNamespace

import pytest

from mensageiro.diagnostics import evaluate
from mensageiro.repository import AttemptResult, PutRequest

from .conftest import put
from .test_sources import BODY, KEY, auth, create, issue, scope


@pytest.fixture
def settings_overrides():
    return {
        "analysis_link": True,
        "api_readonly_tokens": ["global"],
        "ingest_tokens": ["fila-legada-producao"],
        "spool_consolidate_interval": 3600,
    }


def alerts(services):
    return {a.id: a for a in services.alerts.evaluate()}


def test_clients_do_not_merge(client, services, repo, clock):
    sid = create(client)
    services.settings.alert_client_failing_min = 2
    for origin in [1, sid]:
        put(repo, key="same", user_id="42", source_id=origin)
    for c in repo.claim(5):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 20, 500, False, "erro"))
    clock.advance(1900)
    assert not any("client_failing" in k for k in alerts(services))
    put(repo, key="another", user_id="42", source_id=sid)
    for c in repo.claim(5):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 20, 500, False, "erro"))
    clock.advance(1900)
    found = alerts(services)
    assert "client_failing:42" not in found
    assert found[f"source_client_failing:{sid}:42"].value == 2


def test_reserved_user_in_other_application(client, repo, services, clock):
    sid = create(client)
    pub = auth(issue(client, sid))
    body = dict(BODY, user_id=services.settings.test_user_id, terminal=True)
    for headers in [{}, pub]:
        assert client.put(KEY, json=body, headers=headers).status_code == 201
        late = client.put(
            KEY, json=dict(body, source_version=6, payload={"new": 1}), headers=headers
        )
        assert late.json()["ignored"]
    for c in repo.claim(5):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 20, 200, True))
    clock.advance(2)
    for headers, n in [({}, 0), (scope(sid), 1)]:
        path = client.get("/v1/analysis-link", headers=headers).json()["path"]
        assert client.get(path + "/resumo.json").json()["totais"]["tentativas"]["atual"] == n
        assert client.get(path + "/diagnostico.json").json()["current"]["attempts"] == n
    clock.advance(86401)
    services.maintenance.prune()
    assert client.get(KEY).status_code == 404
    assert client.get(KEY, headers=pub).status_code == 200
    assert not client.get("/v1/ignored").json()["items"]
    assert len(client.get("/v1/ignored", headers=pub).json()["items"]) == 1


def test_spool_files_and_progress(services, clock, client):
    spool = services.spool
    spool.append(PutRequest(key="q", source_id=2, **BODY), clock.now_ms())
    size = spool.stats()["size_bytes"]
    spool.max_bytes = int(size / 0.75)
    assert alerts(services)["spool_capacity"].severity == "warning"
    spool.max_bytes = size
    bad = spool.dir / "spool-broken.db"
    bad.write_bytes(b"not a sqlite file")
    assert spool.stats()["unreadable_files"] == 1
    metrics = client.get("/metrics").text
    assert "mensageiro_spool_unreadable_files 1.0" in metrics
    assert "mensageiro_spool_max_file_ratio" in metrics
    clock.advance(121)
    found = alerts(services)
    assert found["spool_unreadable"].severity == "critical"
    assert found["spool_capacity"].severity == "critical"
    assert found["spool_stalled"].severity == "warning"
    clock.advance(180)
    assert alerts(services)["spool_stalled"].severity == "critical"
    bad.unlink()
    spool.consolidate(lambda reqs: [ValueError("invalid") for req in reqs])
    assert spool.rejected()[0]["source_id"] == 2
    assert "spool_stalled" not in alerts(services)


def test_silence_only_real_publication(client, services, clock):
    sid = create(client)
    pub = auth(issue(client, sid))
    path = f"/v1/sources/{sid}/monitor?max_silence_minutes="
    key = f"publisher_silent:{sid}"
    assert key not in alerts(services)
    assert client.put(path + "1", headers=pub).status_code == 403
    assert client.put(path + "1").status_code == 200
    clock.advance(61)
    client.get("/v1/whoami", headers=pub)
    client.put(KEY, json=BODY)
    client.post(KEY + "/validate", json=BODY, headers=pub)
    assert key in alerts(services)
    for code in [201, 200]:
        assert client.put(KEY, json=BODY, headers=pub).status_code == code
        assert key not in alerts(services)
        clock.advance(61)
    assert client.put(KEY, json=dict(BODY, source_version=1), headers=pub).status_code == 409
    assert key in alerts(services)
    assert client.put(path + "0").status_code == 200
    assert key not in alerts(services)


def test_credentials(client, services, clock):
    sid = create(client)
    assert f"no_publisher:{sid}" in alerts(services)
    assert "no_publisher:1" not in alerts(services)
    old = issue(client, sid, expires_at=clock.now_ms() + 2 * 86400000)
    new = issue(client, sid)
    assert client.get("/v1/whoami", headers=auth(old)).status_code == 200
    key = "token_expiring:" + str(old["id"])
    assert alerts(services)[key].severity == "warning"
    clock.advance(86401)
    assert alerts(services)[key].severity == "critical"
    assert "rotation_pending:" + str(new["id"]) in alerts(services)
    clock.advance(86400)
    assert "token_expired:" + str(old["id"]) in alerts(services)
    assert f"no_publisher:{sid}" not in alerts(services)


def test_usage_and_public_privacy(client, clock, services):
    sid = create(client)
    pub = auth(issue(client, sid))
    client.put(KEY, json=dict(BODY, payload={"name": "sensível"}), headers=pub)
    client.put(KEY, json=BODY)
    clock.advance(301)
    for path in ["/v1/reports/usage", "/v1/reports/health"]:
        assert client.get(path, headers=pub).status_code == 403
    assert (
        client.get("/v1/reports/usage", headers={"authorization": "Bearer global"}).status_code
        == 403
    )
    rows = client.get("/v1/reports/usage").json()["items"]
    row = next(r for r in rows if r["source_id"] == sid)
    assert row["keys"] == row["pending"] == row["revision_delta"] == 1
    assert row["pending_share"] == 0.5 and row["payload_bytes"] > 0
    assert "sensível" not in str(row)
    path = client.get("/v1/analysis-link", headers=scope(sid)).json()["path"]
    route = path + "/diagnostico"
    for ext in [".json", ".md"]:
        r = client.get(route + ext)
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        for secret in ["example.com", "pedido:1", "sensível", "loja", pub["authorization"][7:]]:
            assert secret not in r.text
    report = client.get(route + ".json").json()
    assert report == client.get("/v1/reports/diagnosis", headers=pub).json()
    assert report["status"] == "critical" and report["current"]["due"] == 1
    assert client.post("/v1/analysis-link/rotate", headers=scope(sid)).status_code == 200
    assert client.get(route + ".md").status_code == 404
    assert client.get(route + ".json").status_code == 404


def test_early_signals_need_confirmation(services):
    ok = SimpleNamespace(duration_ms=100, outcome="delivered")
    slow = SimpleNamespace(duration_ms=600, outcome="delivered")
    bad = SimpleNamespace(duration_ms=600, outcome="failed")
    a = [slow] * 6 + [bad] * 4

    def diagnose(windows):
        return evaluate(1000, windows, 12, 20, False, services.settings)

    assert diagnose([[], [], []])["status"] == "insufficient_data"
    assert diagnose([[ok] * 120, [ok] * 10, a])["status"] == "healthy"
    report = diagnose([[ok] * 120, a, a])
    assert report["trend"] == "worsening"
    assert {f["code"] for f in report["findings"]} == {
        "latency_rising",
        "failures_rising",
        "retries_rising",
        "throughput_down",
    }


def test_growing_queue(client, clock, repo):
    for i in range(3):
        for n in range(4):
            put(repo, key=f"k{i}{n}")
        data = client.get("/v1/reports/diagnosis").json()
        assert ("queue_growing" in [r["code"] for r in data["findings"]]) == (i == 2)
        clock.advance(61)


def test_monitor_same_batch_and_delayed_spool(client, services, clock):
    sid = create(client)
    for ident in (sid, 1):
        assert client.put(f"/v1/sources/{ident}/monitor?max_silence_minutes=2").status_code == 200
    old = clock.now_ms()
    services.spool.append(PutRequest(key="delayed", publication=True, source_id=sid, **BODY), old)
    clock.advance(130)
    services.spool.consolidate(services.repo.put_many)
    assert f"publisher_silent:{sid}" in alerts(services)
    rows = client.get("/v1/sources").json()["items"]
    assert next(r for r in rows if r["id"] == sid)["last_publication_at"] == old
    # A chegada tardia de um item não retrocede o relógio de um publicador ativo.
    services.repo.put_many(
        [
            PutRequest(key="a", publication=True, source_id=sid, **BODY),
            PutRequest(key="b", publication=True, source_id=1, received_at=old, **BODY),
            PutRequest(key="c", publication=True, source_id=sid, received_at=old, **BODY),
        ]
    )
    found = alerts(services)
    assert f"publisher_silent:{sid}" not in found
    assert "publisher_silent:1" in found
