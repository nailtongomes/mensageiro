"""Spool local: PUT aceito com o banco travado ou fora do ar, e consolidado depois."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from mensageiro.api.app import create_app
from mensageiro.repository import PutRequest
from mensageiro.spool import Spool

from .conftest import PG_URL, TOKEN

URL = "https://cliente.example/cb"


@pytest.fixture
def settings_overrides() -> dict[str, object]:
    # Consolidação manual nos testes (o laço de fundo dorme), e timeouts curtos de ingestão.
    return {
        "spool_consolidate_interval": 3600,
        # Diferentes de propósito: exercita a troca do busy_timeout na ingestão do SQLite.
        "ingest_db_timeout_ms": 300,
        "sqlite_busy_timeout_ms": 2000,
    }


def db_down(*_args, **_kwargs):  # type: ignore[no-untyped-def]
    raise OperationalError("SELECT 1", {}, Exception("database is locked"))


def body(status: str, **extra: object) -> dict[str, object]:
    return {"url": URL, "payload": {"task_status": status}, **extra}


def consolidate(services):  # type: ignore[no-untyped-def]
    return services.spool.consolidate(services.repo.put_many)


def test_put_is_spooled_when_database_fails_and_consolidated_later(client, services, monkeypatch):
    real_put = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    r = client.put("/v1/webhooks/order:1", json=body("pendente", labels={"user_id": "7"}))
    assert r.status_code == 202
    assert r.json() == {
        "key": "order:1",
        "revision": None,
        "status": "queued",
        "changed": None,
        "source_version": None,
        "message_id": None,
        "spooled": True,
        "ignored": False,
        "reason": None,
        "ignored_id": None,
        "warnings": [],
    }
    assert client.get("/v1/webhooks/order:1").status_code == 404
    assert client.get("/v1/spool").json()["pending"] == 1

    monkeypatch.setattr(services.repo, "put_many", real_put)
    report = consolidate(services)
    assert (report.applied, report.rejected) == (1, 0)
    got = client.get("/v1/webhooks/order:1").json()
    assert got["status"] == "pending" and got["revision"] == 1
    assert got["payload"] == {"task_status": "pendente"}
    assert got["labels"] == {"user_id": "7"}
    assert services.spool.pending == 0
    assert client.get("/v1/spool").json()["pending"] == 0


def test_requests_after_a_spooled_one_keep_arrival_order(client, services, monkeypatch):
    real_put = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    assert client.put("/v1/webhooks/order:1", json=body("pendente")).status_code == 202
    # O banco voltou, mas ainda há entrada no spool: o pedido seguinte vai atrás dela.
    monkeypatch.setattr(services.repo, "put_many", real_put)
    r = client.put("/v1/webhooks/order:1", json=body("executando"))
    assert r.status_code == 202 and r.json()["spooled"]
    report = consolidate(services)
    assert report.applied == 2
    got = services.repo.get("order:1")
    assert got["payload"] == {"task_status": "executando"} and got["revision"] == 2
    # Spool vazio: volta a gravar direto no banco.
    r = client.put("/v1/webhooks/order:1", json=body("entregue"))
    assert r.status_code == 200 and r.json()["revision"] == 3


def test_stale_spooled_entry_without_source_version_does_not_overwrite_newer(services, clock):
    old = PutRequest(key="order:1", url=URL, payload={"task_status": "pendente"})
    services.spool.append(old, received_at=clock.now_ms())
    clock.advance(1)
    services.repo.put(PutRequest(key="order:1", url=URL, payload={"task_status": "entregue"}))
    report = consolidate(services)
    assert report.stale == 1 and report.applied == 0
    got = services.repo.get("order:1")
    assert got["payload"] == {"task_status": "entregue"} and got["revision"] == 1
    [item] = services.repo.list_ignored(services.repo.ignored_conditions())["items"]
    assert item["reason"] == "spool_stale"


def test_older_source_version_from_spool_is_rejected_and_reported(client, services, clock):
    services.spool.append(
        PutRequest(key="order:1", url=URL, payload={"s": "a"}, source_version=1),
        received_at=clock.now_ms(),
    )
    services.repo.put(PutRequest(key="order:1", url=URL, payload={"s": "b"}, source_version=2))
    report = consolidate(services)
    assert report.rejected == 1
    assert services.repo.get("order:1")["source_version"] == 2
    # Fica no banco principal (visível de qualquer réplica), com motivo e opção de liberar.
    [item] = client.get("/v1/ignored?reason=spool_conflict").json()["items"]
    assert item["key"] == "order:1" and "source_version" in item["detail"]
    alerts = {a["id"] for a in client.get("/v1/alerts").json()["alerts"]}
    assert "spool_ignored" in alerts
    r = client.post(f"/v1/ignored/{item['id']}/release").json()
    assert (r["status"], r["revision"]) == ("released", 2)
    got = services.repo.get("order:1")
    assert got["payload"] == {"s": "a"} and got["source_version"] == 2  # não regride


def test_reapplying_an_entry_after_a_crash_is_a_noop(services, clock):
    req = PutRequest(key="order:1", url=URL, payload={"s": "a"}, source_version=3)
    services.spool.append(req, received_at=clock.now_ms())
    # Simula queda entre o commit no banco principal e a remoção da entrada do spool.
    services.repo.put(req)
    report = consolidate(services)
    assert (report.unchanged, report.applied, report.rejected) == (1, 0, 0)
    assert services.repo.get("order:1")["revision"] == 1


def test_orphan_spool_from_dead_process_is_drained(services, clock):
    dead = Spool(services.spool.dir, services.repo.box, clock)
    dead.append(PutRequest(key="order:9", url=URL, payload={"s": "x"}), clock.now_ms())
    assert dead._own is not None
    # Processo morre: o lock é liberado, o arquivo fica.
    dead._own.conn.close()
    dead._own.lock.close()
    orphan_path = dead._own.path
    assert orphan_path.exists()
    report = consolidate(services)
    assert report.applied == 1 and report.orphans_removed == 1
    assert services.repo.get("order:9")["status"] == "pending"
    assert not orphan_path.exists()


def test_live_process_spool_is_not_touched(services, clock):
    other = Spool(services.spool.dir, services.repo.box, clock)
    other.append(PutRequest(key="order:5", url=URL, payload={"s": "x"}), clock.now_ms())
    report = consolidate(services)
    assert report.total == 0
    assert other.pending == 1
    other.close()


def test_client_secret_is_encrypted_in_spool(client, services, monkeypatch):
    secret = "whsec_" + "A" * 43 + "="
    monkeypatch.setattr(services.repo, "put_many", db_down)
    r = client.put("/v1/webhooks/order:1", json=body("pendente", secret=secret))
    assert r.status_code == 202
    raw = b"".join(p.read_bytes() for p in services.spool.dir.glob("spool-*.db*"))
    assert secret.encode() not in raw
    monkeypatch.undo()
    consolidate(services)
    assert client.get("/v1/webhooks/order:1/secret").json()["secret"] == secret


def test_full_spool_returns_503(client, services, monkeypatch):
    monkeypatch.setattr(services.repo, "put_many", db_down)
    services.spool.max_bytes = 10
    r = client.put("/v1/webhooks/order:1", json=body("pendente"))
    assert r.status_code == 503
    assert r.json()["error"] == "unavailable"


def test_validation_errors_are_never_spooled(client, services, monkeypatch):
    monkeypatch.setattr(services.repo, "put_many", db_down)
    r = client.put("/v1/webhooks/order:1", json={"url": "ftp://x", "payload": {}})
    assert r.status_code in (400, 422)
    assert services.spool.pending == 0


def test_database_down_ready_is_degraded_and_alerts_explain(client, services, monkeypatch):
    monkeypatch.setattr(services.db, "ping", db_down)
    monkeypatch.setattr(services.repo, "put_many", db_down)
    r = client.get("/ready")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    monkeypatch.setattr(services.alerts, "evaluate", db_down)
    client.put("/v1/webhooks/order:1", json=body("pendente"))
    payload = client.get("/v1/alerts").json()
    assert payload["status"] == "critical"
    assert payload["alerts"][0]["id"] == "database_unavailable"
    monkeypatch.setattr(services.repo, "get", db_down)
    r = client.get("/v1/webhooks/order:1")
    assert r.status_code == 503 and r.json()["error"] == "database_unavailable"


@pytest.mark.parametrize("managed", [False, True])
def test_real_lock_on_database_sends_put_to_spool(client, services, backend, tmp_path, managed):
    """Lock de verdade no banco principal (outra conexão): o PUT não espera para sempre."""
    headers = {}
    if managed:
        sid = client.post("/v1/sources", json={"name": "Loja", "slug": "loja"}).json()["id"]
        token = client.post(f"/v1/sources/{sid}/tokens", json={"name": "Fila"}).json()["token"]
        headers = {"authorization": "Bearer " + token}
    held = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        if backend == "sqlite":
            conn = sqlite3.connect(tmp_path / "test.db", isolation_level=None)
            conn.execute("BEGIN EXCLUSIVE")
            held.set()
            release.wait(10)
            conn.execute("ROLLBACK")
            conn.close()
        else:
            engine = create_engine(PG_URL)
            with engine.connect() as conn:
                conn.execute(text("LOCK TABLE webhooks IN ACCESS EXCLUSIVE MODE"))
                held.set()
                release.wait(10)
                conn.rollback()
            engine.dispose()

    t = threading.Thread(target=hold_lock)
    t.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        r = client.put("/v1/webhooks/order:1", json=body("pendente"), headers=headers)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        t.join()
    assert r.status_code == 202, r.text
    assert elapsed < 3
    report = consolidate(services)
    assert report.applied == 1
    assert client.get("/v1/webhooks/order:1", headers=headers).json()["status"] == "pending"
    if managed:
        assert client.get("/v1/webhooks/order:1").status_code == 404


def test_background_consolidator_applies_with_backoff(services, monkeypatch):
    services.settings.spool_consolidate_interval = 0.05
    real_many = services.repo.put_many
    calls = {"n": 0}

    def flaky_many(reqs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= 2:  # duas tentativas da consolidação falham
            db_down()
        return real_many(reqs)

    monkeypatch.setattr(services.repo, "put", db_down)  # o PUT original vai para o spool
    monkeypatch.setattr(services.repo, "put_many", flaky_many)
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        assert c.put("/v1/webhooks/order:1", json=body("pendente")).status_code == 202
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and services.spool.pending:
            time.sleep(0.05)
        assert services.spool.pending == 0
        assert c.get("/v1/webhooks/order:1").json()["status"] == "pending"
    assert calls["n"] >= 3


def test_conflict_in_the_middle_of_a_batch_does_not_block_the_rest(services, clock):
    services.repo.put(PutRequest(key="b", url=URL, payload={"s": 2}, source_version=2))
    for key, sv in (("a", 1), ("b", 1), ("c", 1)):
        services.spool.append(
            PutRequest(key=key, url=URL, payload={"s": sv}, source_version=sv), clock.now_ms()
        )
    report = consolidate(services)
    assert (report.applied, report.rejected) == (2, 1)
    assert services.repo.get("a")["status"] == "pending"
    assert services.repo.get("c")["status"] == "pending"
    assert services.repo.get("b")["source_version"] == 2
