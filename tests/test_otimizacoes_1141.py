"""1.14.1 (D-83): consultas que liam o banco inteiro e correções da pausa de destinos."""

from __future__ import annotations

import pytest
from sqlalchemy import event, insert, update

from mensageiro.destinations import FULL_SYNC_MS
from mensageiro.repository import AttemptResult, Filters
from mensageiro.schema import destinations, sources, webhooks

from .conftest import put
from .test_destinos_114 import DAY, HOST, KEY, URL, create, deliver, fail, settings_overrides

__all__ = ["settings_overrides"]


def plans(db, run):
    """Executa ``run`` e devolve (SQL, plano) de cada consulta, no SQLite."""
    seen = []

    def before(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", before)
    try:
        run()
    finally:
        event.remove(db.engine, "before_cursor_execute", before)
    out = []
    with db.read() as conn:
        for sql, params in seen:
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
            out.append((sql, " | ".join(r[3] for r in rows)))
    return out


def sqlite_only(repo):
    if not repo.db.is_sqlite:
        pytest.skip("plano de consulta do SQLite")


# ------------------------------------------------------------------ consultas


def test_window_queries_do_not_walk_every_webhook(services):
    repo, stats = services.repo, services.stats
    sqlite_only(repo)
    put(repo, "a", url=URL)
    fail(repo)
    found = plans(
        repo.db, lambda: (stats.summary(3600, scoped=True), stats.groups("host", Filters()))
    )
    windows = [plan for sql, plan in found if "FROM delivery_attempts" in sql]
    assert len(windows) == 3
    for plan in windows:
        assert "ix_attempts_started" in plan and "ix_attempts_webhook" not in plan


def test_list_follows_the_id_order(services):
    sqlite_only(services.repo)
    put(services.repo, "a", url=URL)
    f = Filters(status_code=[403])
    found = plans(services.repo.db, lambda: services.repo.list(f, limit=25))
    (plan,) = [plan for sql, plan in found if "ORDER BY webhooks.id DESC" in sql]
    assert "TEMP B-TREE" not in plan


def test_client_alert_reads_only_pending(services):
    sqlite_only(services.repo)
    found = plans(services.repo.db, lambda: services.alerts.client_alerts(10**15, None))
    (plan,) = [plan for _, plan in found]
    assert "ix_webhooks_revision_created" not in plan and "SCAN" not in plan


def test_scoped_numbers_stay_separate(services, clock):
    """Os atalhos de uma aplicação só não misturam as contas quando existe outra."""
    repo, stats = services.repo, services.stats
    put(repo, "a", url=URL)
    fail(repo)
    alone = stats.summary(3600, scoped=True)
    assert alone["by_status"]["pending"] == 1 and alone["window"]["attempts"] == 1
    with repo.db.write() as conn:
        conn.execute(insert(sources).values(id=2, slug="dois", name="Dois", enabled=1))
    put(repo, "a", url=URL, source_id=2)
    put(repo, "b", url=URL, source_id=2)
    fail(repo)
    mine = stats.summary(3600, scoped=True)
    assert mine["by_status"]["pending"] == 1 and mine["window"]["attempts"] == 1
    (host,) = stats.groups("host", Filters())["items"]
    assert (host["total"], host["recent"]["attempts"]) == (1, 1)
    assert [i["key"] for i in repo.list(Filters(), include_total=True)["items"]] == ["a"]
    assert repo.list(Filters(), include_total=True)["total"] == 1
    assert stats.summary(3600)["window"]["attempts"] == 3


# ------------------------------------------------------------------ pausa


def test_paused_never_counts_as_late(client, services, clock):
    repo = services.repo
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    put(repo, "a", url=URL)
    put(repo, "livre", url="https://example.com/cb")
    pending = client.get("/v1/stats/summary").json()["pending"]
    assert (pending["due"], pending["paused"], pending["retrying"]) == (1, 1, 0)
    data = repo.get("a")
    assert data["situation"] == "paused" and data["next_attempt_at"] is None
    groups = client.get("/v1/stats/groups", params={"by": "situation"}).json()["items"]
    assert {g["group"]: g["total"] for g in groups} == {"paused": 1, "pending": 1}
    for name, keys in (("paused", ["a"]), ("pending", ["livre"]), ("retrying", [])):
        items = client.get("/v1/webhooks", params={"situation": name}).json()["items"]
        assert [i["key"] for i in items] == keys
    client.post(f"/v1/destinations/{ident}/resume")
    assert repo.get("a")["situation"] == "pending"
    assert repo.get("a")["expires_at"] == clock.now_ms() + 7 * DAY * 1000


def test_batch_is_held_on_arrival(client, services):
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    items = [{"key": f"k{i}", "url": URL, "payload": {"i": i}} for i in range(3)]
    client.post("/v1/webhooks:batch", json={"items": items})
    assert all(services.repo.get(f"k{i}")["paused"] for i in range(3))


def test_actions_answer_paused(client, services, clock):
    repo = services.repo
    put(repo, "cancelada", url=URL)
    client.delete("/v1/webhooks/cancelada")
    put(repo, "expirada", url=URL)
    clock.advance(8 * DAY)
    services.maintenance.run_once()
    put(repo, "entregue", url=URL)
    (claim,) = repo.claim(10)
    repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 200, True, None))
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    for key, action in (("entregue", "replay"), ("cancelada", "retry")):
        r = client.post(f"/v1/webhooks/{key}/{action}").json()
        assert r["paused"] is True and r["next_attempt_at"] is None, key
    q = {"status": "expired", "host": HOST}
    assert client.post("/v1/bulk/retry", params=q).json() == {"updated": 1}
    assert repo.get("expirada")["paused"] is True
    assert repo.claim(10) == []
    client.post(f"/v1/destinations/{ident}/resume")
    assert len(repo.claim(10)) == 3


def test_reopening_during_a_send_waits_for_its_result(client, services, clock):
    repo = services.repo
    put(repo, "a", url=URL)
    (claim,) = repo.claim(10)
    client.delete("/v1/webhooks/a")
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    client.post("/v1/webhooks/a/retry")
    repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 503, False, "HTTP 503"))
    clock.advance(DAY)
    assert repo.claim(10) == [] and repo.get("a")["paused"]
    client.post(f"/v1/destinations/{ident}/resume")
    assert len(repo.claim(10)) == 1


def test_maintenance_rereads_the_queue_only_when_needed(client, services, clock):
    repo, registry = services.repo, services.maintenance.destinations
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    put(repo, "a", url=URL)
    registry.tick()

    def loose(paused_left_ms, next_attempt_at):
        with repo.db.write() as conn:
            conn.execute(
                update(webhooks).values(
                    paused_left_ms=paused_left_ms,
                    next_attempt_at=next_attempt_at,
                    expires_at=next_attempt_at,
                )
            )

    # O que falta segurar é achado em toda rodada.
    loose(None, clock.now_ms() + 90_000)
    assert registry.tick() == 1 and repo.get("a")["paused"]
    # Pausa que mudou sem acerto (queda no meio): a rodada seguinte relê tudo e solta.
    clock.advance(1)
    with repo.db.write() as conn:
        conn.execute(
            update(destinations).values(pattern="outro.example", updated_at=clock.now_ms())
        )
    assert registry.tick() == 1 and not repo.get("a")["paused"]
    # Sem mudança nenhuma, uma segurada a mais ainda é solta na releitura periódica.
    loose(60_000, None)
    assert registry.tick() == 0
    clock.advance(FULL_SYNC_MS / 1000)
    assert registry.tick() == 1 and not repo.get("a")["paused"]


def test_held_rows_are_released_without_any_pause(client, services):
    """Sem destino pausado, nada fica preso esperando a releitura periódica."""
    repo, registry = services.repo, services.maintenance.destinations
    ident = create(client, headers=[])["id"]
    client.post(f"/v1/destinations/{ident}/pause")
    put(repo, "a", url=URL)
    registry.tick()
    with repo.db.write() as conn:
        conn.execute(update(destinations).values(paused_at=None))
    assert registry.tick() == 1 and not repo.get("a")["paused"]


# ------------------------------------------------------------------ cabeçalhos


@pytest.mark.parametrize("name", ["Content-Length", "transfer-encoding"])
def test_framing_headers_are_refused(client, name):
    body = {"pattern": HOST, "headers": [{"name": name, "value": "3"}]}
    r = client.post("/v1/destinations", json=body)
    assert r.status_code == 422 and "calculado a cada envio" in r.text


def test_framing_header_registered_before_is_not_sent(client, services):
    import httpx

    create(client)
    old = '[{"name": "Content-Length", "value": "3"}, {"name": "X-Api-Key", "value": "abc123"}]'
    with services.repo.db.write() as conn:
        conn.execute(update(destinations).values(headers=old))
    put(services.repo, "a", url=URL)
    got = []
    deliver(services, lambda r: got.append(r) or httpx.Response(200))
    assert got[0].headers["x-api-key"] == KEY["value"]
    assert got[0].headers["content-length"] == str(len(got[0].content)) != "3"
    assert services.repo.get("a")["status"] == "delivered"
