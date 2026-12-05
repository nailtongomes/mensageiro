"""Quick wins do painel compartilhado e dos testes em produção (D-48)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mensageiro import cli
from mensageiro.api.app import create_app
from mensageiro.backup import backup_sqlite
from mensageiro.hashing import canary_key, mask_urls
from mensageiro.repository import AttemptResult, PutRequest
from mensageiro.shares import RateLimiter
from mensageiro.testrun import scenario_requests

from .conftest import ENC_KEY, TOKEN, put

URL = "https://cliente.example/cb"


def fail(clock, error="HTTP 503"):  # type: ignore[no-untyped-def]
    return AttemptResult(clock.now_ms(), 5, 503, False, error=error)


def ok(clock):  # type: ignore[no-untyped-def]
    return AttemptResult(clock.now_ms(), 5, 200, True)


def alert_ids(services):  # type: ignore[no-untyped-def]
    return {a.id for a in services.alerts.evaluate()}


def run_test_scenarios(services, clock):  # type: ignore[no-untyped-def]
    """Cenários de teste até o erro e o timeout expirarem (sem worker: reserva e falha à mão)."""
    services.repo.put_many(scenario_requests(services.settings.test_user_id, "r1"))
    for _ in range(8):
        for claim in services.repo.claim(50):
            services.repo.record_attempt(claim, fail(clock, "HTTP 500 (destino de teste)"))
        clock.advance(11)
        services.maintenance.expire_due()


# ---------------------------------------------------------------- 1. alertas sem o user_id de teste
def test_test_user_does_not_fire_alerts(services, clock):
    services.settings.alert_failure_rate_min_attempts = 1
    services.settings.alert_destination_min_attempts = 1
    run_test_scenarios(services, clock)
    stats = services.stats.summary(window_seconds=900)
    assert stats["window"]["expired"] >= 2  # os cenários expiraram de fato
    assert alert_ids(services) & {"expired_recently", "failure_rate", "expiring_soon"} == set()
    assert not any(a.startswith("destination_failing") for a in alert_ids(services))

    services.settings.alerts_ignore_test_user = False
    assert {"expired_recently", "failure_rate"} <= alert_ids(services)


def test_real_client_still_fires_alerts_with_test_user_present(services, repo, clock):
    services.settings.alert_failure_rate_min_attempts = 1
    run_test_scenarios(services, clock)
    put(repo, key="42:1", user_id="42")
    [claim] = [c for c in repo.claim(50) if c.key == "42:1"]
    repo.record_attempt(claim, fail(clock))
    assert "failure_rate" in alert_ids(services)


# ---------------------------------------------------------------- 9. alerta por cliente
def test_client_failing_alert(services, repo, clock):
    s = services.settings
    for i in range(s.alert_client_failing_min):
        put(repo, key=f"42:{i}", user_id="42", url=f"https://cliente.example/cb?token=s{i}")
    put(repo, key="43:1", user_id="43")
    for claim in repo.claim(50):
        repo.record_attempt(
            claim, fail(clock, f"HTTP 500 em https://cliente.example/cb?token=segredo{claim.id}")
        )
    assert not any(a.startswith("client_failing") for a in alert_ids(services))
    clock.advance(s.alert_client_failing_seconds + 1)
    alerts = {a.id: a for a in services.alerts.evaluate()}
    alert = alerts["client_failing:42"]
    assert alert.message.startswith(
        f"Cliente 42 com {s.alert_client_failing_min} entregas falhando há mais de 30 min"
    )
    assert "GET /v1/reports/failures?user_id=42" in alert.message
    assert "segredo" not in alert.message and "?***" in alert.message
    assert alert.labels == {"user_id": "42"}
    assert "client_failing:43" not in alerts  # só 1 falhando: abaixo do mínimo


# ---------------------------------------------------------------- 2. canário
def test_canary_is_created_on_interval_and_alerts_when_late(services, repo, clock):
    s = services.settings
    s.test_canary_interval = 300
    m = services.maintenance
    assert m.canary() is True
    key = canary_key(s.test_user_id)
    assert repo.get(key)["url"] == "test://ok/" and repo.get(key)["user_id"] == s.test_user_id
    assert m.canary() is False  # dentro do intervalo
    assert "canary" not in alert_ids(services)  # pendente, mas ainda no prazo

    clock.advance(s.test_canary_max_seconds + 1)
    assert "canary" in alert_ids(services)  # worker parado: não foi entregue a tempo

    [claim] = repo.claim(10)
    repo.record_attempt(claim, ok(clock))
    clock.advance(300)
    assert m.canary() is True and repo.get(key)["revision"] == 2
    [claim] = repo.claim(10)
    clock.advance(1)
    repo.record_attempt(claim, ok(clock))
    assert "canary" not in alert_ids(services)


def test_canary_off_by_default(services):
    assert services.maintenance.canary() is False
    assert services.maintenance.run_once()["canary"] is False


# ---------------------------------------------------------------- 7. retenção curta do teste
def test_test_user_has_short_retention(services, repo, clock):
    s = services.settings
    put(repo, key="t:1", user_id=s.test_user_id)
    put(repo, key="42:1", user_id="42")
    for claim in repo.claim(10):
        repo.record_attempt(claim, ok(clock))
    clock.advance(s.test_retention_seconds + 1)
    result = services.maintenance.run_once()
    assert result["test_deleted"] == 1
    assert repo.get("42:1")["status"] == "delivered"  # cliente real: retenção normal
    with pytest.raises(Exception, match="não encontrada"):
        repo.get("t:1")


# ---------------------------------------------------------------- 4-6. painel compartilhado
@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as c:
        yield c


def test_share_view_is_cached_per_user_for_five_minutes(client, anon, services, clock):
    assert services.settings.share_view_cache_seconds == 300
    client.put("/v1/webhooks/42:1", json={"url": URL, "payload": {"a": 1}, "user_id": "42"})
    link = client.post("/v1/shares/42").json()
    first = anon.get(link["path"] + "/data").json()
    client.put("/v1/webhooks/42:2", json={"url": URL, "payload": {"a": 2}, "user_id": "42"})
    assert anon.get(link["path"] + "/data").json() == first  # do cache
    clock.advance(301)
    assert len(anon.get(link["path"] + "/data").json()["recent"]) == 2
    # Revogar vale na hora, mesmo com a visão em cache.
    assert client.delete("/v1/shares/42").status_code == 204
    assert anon.get(link["path"] + "/data").status_code == 404


def test_share_hides_query_string_of_errors(client, anon, services, repo, clock):
    client.put("/v1/webhooks/42:1", json={"url": URL, "payload": {"a": 1}, "user_id": "42"})
    [claim] = repo.claim(10)
    repo.record_attempt(
        claim,
        fail(
            clock,
            "HTTP 301: redirecionamento não seguido (D-07) para https://u:p@x.com/cb?token=abc",
        ),
    )
    link = client.post("/v1/shares/42").json()
    [item] = anon.get(link["path"] + "/data").json()["recent"]
    assert item["last_error"] == (
        "HTTP 301: redirecionamento não seguido (D-07) para https://***@x.com/cb?***"
    )


def test_mask_urls():
    assert mask_urls("para http://h.com/a e https://h.com/b?x=1#f") == (
        "para http://h.com/a e https://h.com/b?***#f"
    )
    assert mask_urls("sem url") == "sem url"


def test_share_rate_limit_per_ip(services, client, anon):
    services.settings.share_rate_limit_per_minute = 3
    with TestClient(create_app(services)) as fresh:  # limite lido ao montar o app
        codes = [fresh.get("/share/shr_inexistente").status_code for _ in range(4)]
    assert codes == [404, 404, 404, 429]


def test_rate_limiter_window():
    rl = RateLimiter(2)
    assert rl.allow("a", now=0)[0] and rl.allow("a", now=1)[0]
    allowed, retry = rl.allow("a", now=2)
    assert not allowed and retry == 58
    assert rl.allow("b", now=2)[0]  # outro IP
    assert rl.allow("a", now=61)[0]  # nova janela
    assert RateLimiter(0).allow("a")[0]  # 0 desliga


# ---------------------------------------------------------------- 3. botão no painel
def test_dashboard_has_share_controls(client):
    html = client.get("/dashboard").text
    assert 'id="a-share"' in html and 'data-tab="shares"' in html
    assert 'data-tab="bans"' in html and 'id="demo"' in html


# ---------------------------------------------------------------- 8. backup
def test_backup_sqlite(services, repo, tmp_path, backend):
    if backend != "sqlite":
        pytest.skip("backup online só para SQLite")
    put(repo, key="42:1", user_id="42")
    source = services.db.sqlite_path()
    assert source is not None
    out = backup_sqlite(source, tmp_path / "copia" / "mensageiro.db")
    assert out["integrity_check"] == "ok" and out["webhooks"] == 1
    assert "MENSAGEIRO_ENCRYPTION_KEYS" in out["reminder"]
    with sqlite3.connect(out["file"]) as conn:
        assert conn.execute("SELECT key FROM webhooks").fetchone() == ("42:1",)
    with pytest.raises(FileExistsError):
        backup_sqlite(source, Path(out["file"]))
    with pytest.raises(ValueError):
        backup_sqlite(source, source, overwrite=True)


def test_backup_cli(services, repo, tmp_path, backend, monkeypatch, capsys):
    s = services.settings
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ENC_KEY)
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    target = tmp_path / "bkp.db"
    if backend != "sqlite":
        with pytest.raises(SystemExit, match="pg_dump"):
            cli.main(["backup", str(target)])
        return
    services.repo.put(PutRequest(key="42:1", url=URL, payload={"a": 1}))
    cli.main(["backup", str(target)])
    out = json.loads(capsys.readouterr().out)
    assert out["integrity_check"] == "ok" and target.exists()
    with pytest.raises(SystemExit, match="já existe"):
        cli.main(["backup", str(target)])
    cli.main(["backup", str(target), "--force"])
