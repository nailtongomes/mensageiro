"""1.15.0 (D-84): link por destino, pausa em lote, lotes até o fim e leituras mais leves."""

from __future__ import annotations

import itertools
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select, update

from mensageiro import maintenance
from mensageiro.api.app import create_app
from mensageiro.destination_rules import matcher, normalize_pattern, url_conditions
from mensageiro.hashing import normalize_url
from mensageiro.repository import Filters
from mensageiro.schema import destination_shares, sources, webhooks

from .conftest import put
from .test_destinos_114 import DAY, HOST, KEY, URL, create, deliver, fail, settings_overrides, state
from .test_otimizacoes_1141 import plans, sqlite_only

__all__ = ["settings_overrides"]
SHARES = "/v1/destination-shares"


@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as c:
        yield c


def share(client, pattern=HOST):
    r = client.post(SHARES, json={"pattern": pattern})
    assert r.status_code == 201, r.text
    return r.json()


def bulk(client, action, code=200, **body):
    r = client.post(f"/v1/bulk/destinations/{action}", json=body)
    assert r.status_code == code, r.text
    return r.json()


# ------------------------------------------------------------------ padrão: porta e acento


@pytest.mark.parametrize(
    ("pattern", "url", "hit"),
    [
        # A URL gravada não traz a porta padrão.
        ("cliente.com.br:443", "https://cliente.com.br/a", True),
        ("cliente.com.br:443", "http://cliente.com.br/a", False),
        ("cliente.com.br:80", "http://cliente.com.br/a", True),
        ("cliente.com.br:8443", "https://cliente.com.br/a", False),
        ("cliente.com.br:*", "https://cliente.com.br/a", True),
        ("cliente.com.br:*", "https://cliente.com.br:8443/a", True),
        # O mesmo domínio com acento e em punycode.
        ("café.com.br", "https://xn--caf-dma.com.br/a", True),
        ("xn--caf-dma.com.br", "https://café.com.br/a", True),
        ("CAFÉ.com.br", "https://café.com.br/a", True),
        ("*.café.com.br", "https://api.xn--caf-dma.com.br/a", True),
        ("café.com.br", "https://cafe.com.br/a", False),
        ("xn--.com.br", "https://xn--.com.br/a", True),  # punycode inválido: compara como veio
    ],
)
def test_default_port_and_accents(pattern, url, hit):
    assert matcher(normalize_pattern(pattern)).matches(normalize_url(url)) is hit


def test_old_registration_with_port_starts_working(client, services):
    """Cadastro como ``host:443``: a pausa e os cabeçalhos eram ignorados em silêncio."""
    out = create(client, f"{HOST}:443")
    put(services.repo, "a", url=URL)
    assert client.post(f"/v1/destinations/{out['id']}/pause").json()["paused_pending"] == 1
    assert services.repo.claim(10) == []
    client.post(f"/v1/destinations/{out['id']}/resume")
    (claim,) = services.repo.claim(10)
    assert claim.extra_headers == {"X-Api-Key": "abc123"}


def test_accented_pause_holds_the_queue(client, services):
    put(services.repo, "a", url="https://xn--caf-dma.com.br/a")
    out = create(client, "café.com.br")
    assert client.post(f"/v1/destinations/{out['id']}/pause").json()["paused_pending"] == 1
    put(services.repo, "b", url="https://xn--caf-dma.com.br/b")
    assert services.repo.claim(10) == []
    services.maintenance.destinations.tick()
    services.maintenance.destinations.tick()  # só procura o que falta segurar
    assert state(services.repo, "b")["paused_left_ms"]


# ------------------------------------------------------------------ link por destino


def test_sql_filter_equals_the_matcher(services):
    """O link mostra exatamente o que a pausa e os cabeçalhos do mesmo padrão alcançam."""
    repo = services.repo
    hosts = ["x.com", "a.x.com", "x.com:8443", "ax.com", "café.com", "xn--caf-dma.com", "[::1]"]
    hosts += ["u:s@x.com", "u@a.x.com:81"]
    paths = ["/", "/api/v1", "/api/v1?t=1", "/a%20b/c+d", "/a.b", "/aXb", "/api/", "/a@b", "/%"]
    urls = {
        normalize_url(f"{s}://{h}{p}")
        for s, h, p in itertools.product(("http", "https", "test"), hosts, paths)
    }
    with repo.db.write() as conn:
        for i, url in enumerate(sorted(urls)):
            conn.execute(
                insert(webhooks).values(
                    **{
                        c.name: 0
                        for c in webhooks.c
                        if not c.nullable and c.name != "id" and c.server_default is None
                    }
                    | {"key": str(i), "url": url, "source_id": 1}
                    | {"url_host": repo_host(url), "status": "delivered"}
                )
            )
    names = ["x.com", "*.x.com", "*x.com", "*", "x.com:443", "x.com:80", "x.com:8443", "x.com:*"]
    names += ["*:443", "café.com", "xn--caf-dma.com", "caf*", "[::1]", "[::1]:443", "*1", "a*.com"]
    ends = ["", "/api/*", "/api/v1", "/*", "/*b", "/a.b", "/*?t=1", "/api/v1?*", "/a%20b/c+d", "/%"]
    ends += ["/*a*1*", "/**/v1", "/*v*1?t=*", "/{0}*"]
    checked = 0
    with repo.db.read() as conn:
        for scheme, name, end in itertools.product(
            ("", "https://", "http://", "test://"), names, ends
        ):
            pattern = normalize_pattern(scheme + name + end)
            conds = url_conditions(conn, 1, pattern)
            found = set(conn.execute(select(webhooks.c.url).where(*conds)).scalars())
            expected = {u for u in urls if matcher(pattern).matches(u)}
            assert found == expected, (pattern, found ^ expected)
            checked += bool(expected)
    assert checked > 200


def test_pattern_with_many_wildcards_is_fast(services):
    put(services.repo, "a", url=f"https://{HOST}/" + "a" * 1_500)
    pattern = f"{HOST}/" + "*a" * 60 + "*b"
    began = time.perf_counter()
    with services.repo.db.read() as conn:
        conds = url_conditions(conn, 1, pattern)
        assert conn.execute(select(webhooks.c.key).where(*conds)).all() == []
    assert time.perf_counter() - began < 5


def repo_host(url):
    from mensageiro.hashing import url_host

    return url_host(url)


def test_share_by_destination(client, anon, services):
    repo = services.repo
    put(repo, "a", url=URL + "?token=segredo", user_id="42")
    put(repo, "b", url=f"https://{HOST}/outra", user_id="7")
    put(repo, "fora", url="https://example.com/x", user_id="42")
    fail(repo, 403)
    link = share(client, f" {HOST.upper()}/ ")
    assert link["pattern"] == HOST and link["replaced"] is False and link["path"] in link["url"]
    assert "destino" in anon.get(link["path"]).text
    page = anon.get(link["path"] + "/data")
    data = page.json()
    assert data["destination"] == HOST and "user_id" not in data
    assert {x["key"] for x in data["recent"]} == {"a", "b"}  # todos os clientes do destino
    assert {x["key"] for x in data["attention"]} == {"a", "b"}
    assert data["by_status"]["pending"] == 2 and data["pending"]["retrying"] == 2
    assert data["window"]["attempts"] == 2 and data["window"]["attempts_failed"] == 2
    assert "segredo" not in page.text and "payload" not in page.text and "/outra" not in page.text

    listed = client.get("/v1/shares").json()
    assert listed["items"] == [] and link["token"] not in str(listed)
    (item,) = listed["destinations"]
    assert item["pattern"] == HOST and item["last_used_at"]

    again = share(client)
    assert again["replaced"] is True and anon.get(link["path"]).status_code == 404
    assert client.delete(f"{SHARES}/{again['id']}").status_code == 204
    assert anon.get(again["path"] + "/data").status_code == 404
    assert client.delete(f"{SHARES}/{again['id']}").status_code == 404
    actions = {(a["action"], a["target"]) for a in client.get("/v1/audit").json()["items"]}
    assert {(f"share_{x}", HOST) for x in ("create", "replace", "revoke")} <= actions


def test_share_by_destination_counts_ignored_and_hides_query(client, anon, services):
    repo = services.repo
    put(repo, "a", url=URL + "?t=1", terminal=True)
    deliver(services, lambda request: __import__("httpx").Response(200))
    put(repo, "a", {"s": "b"}, url=URL + "?t=1")  # fechada por estado terminal: vira ignorado
    data = anon.get(share(client, URL + "?t=*")["path"] + "/data").json()
    assert data["destination"] == URL and data["ignored_awaiting_review"] == 1
    assert data["window"]["delivered"] == 1
    other = anon.get(share(client, f"{HOST}/nada/*")["path"] + "/data").json()
    assert other["recent"] == [] and other["ignored_awaiting_review"] == 0


def test_share_by_destination_permissions_and_errors(client, anon, services):
    assert anon.post(SHARES, json={"pattern": HOST}).status_code == 401
    assert client.post(SHARES, json={"pattern": "a b"}).status_code == 400
    assert client.post(SHARES, json={}).status_code == 422
    services.settings.api_readonly_tokens = ["so-leitura"]
    with TestClient(create_app(services), headers={"authorization": "Bearer so-leitura"}) as ro:
        assert ro.post(SHARES, json={"pattern": HOST}).status_code == 403
        assert ro.delete(f"{SHARES}/1").status_code == 403


def test_share_by_destination_stays_in_the_application(client, anon, services):
    with services.repo.db.write() as conn:
        conn.execute(insert(sources).values(id=2, slug="dois", name="Dois", enabled=1))
    put(services.repo, "a", url=URL)
    put(services.repo, "b", url=URL, source_id=2)
    two = {"x-mensageiro-source-id": "2"}
    one, other = share(client), client.post(SHARES, json={"pattern": HOST}, headers=two).json()
    for link, key in ((one, "a"), (other, "b")):
        assert [x["key"] for x in anon.get(link["path"] + "/data").json()["recent"]] == [key]
    assert client.delete(f"{SHARES}/{one['id']}", headers=two).status_code == 404
    assert len(client.get("/v1/shares", headers=two).json()["destinations"]) == 1


def test_share_links_do_not_store_the_token(client, services):
    token = share(client)["token"]
    with services.repo.db.read() as conn:
        (row,) = conn.execute(select(destination_shares)).all()
    assert token not in str(row)


# ------------------------------------------------------------------ pausa e retomada em lote


def test_bulk_pause_and_resume(client, services, clock):
    repo = services.repo
    first = create(client)
    put(repo, "a", url=URL)
    put(repo, "b", url="https://dois.com/x")
    put(repo, "c", url="https://tres.com/x")
    until = clock.now_ms() + DAY * 1000
    body = {"ids": [first["id"]], "patterns": ["Dois.com", "dois.com"], "reason": "troca"}
    items = bulk(client, "pause", **body, until=until)["items"]
    assert [(i["pattern"], i["paused"], i["pause_reason"], i["paused_until"]) for i in items] == [
        ("dois.com", True, "troca", until),
        (HOST, True, "troca", until),
    ]
    assert [i["paused_pending"] for i in items] == [1, 1]
    assert items[1]["headers"] == [KEY]  # pausar não mexe nos cabeçalhos
    assert [c.key for c in repo.claim(10)] == ["c"]
    audit = [a["action"] for a in client.get("/v1/audit").json()["items"]]
    assert audit.count("destination_pause") == 2 and audit.count("destination_create") == 2

    ids = [i["id"] for i in items]
    items = bulk(client, "resume", ids=ids[:1], patterns=[HOST])["items"]
    assert [i["paused"] for i in items] == [False, False]
    assert {c.key for c in repo.claim(10)} == {"a", "b"}
    assert len(client.get("/v1/destinations").json()["items"]) == 2


def test_bulk_pause_is_all_or_nothing(client, services, clock):
    out = create(client)
    bulk(client, "pause", 404, ids=[out["id"], 999], patterns=["novo.com"])
    bulk(client, "pause", 400, ids=[out["id"]], until=clock.now_ms() - 1)
    bulk(client, "pause", 422)
    bulk(client, "pause", 422, patterns=["a b"])
    (only,) = client.get("/v1/destinations").json()["items"]
    assert only["paused"] is False
    client.post(f"/v1/destinations/{out['id']}/pause")
    err = bulk(client, "resume", 404, ids=[out["id"]], patterns=["nunca.com"])
    assert "nunca.com" in str(err)
    assert client.get("/v1/destinations").json()["items"][0]["paused"] is True


# ------------------------------------------------------------------ ações em lote até o fim


def test_bulk_reports_the_real_total_and_continues(client, services):
    repo = services.repo
    services.settings.prune_batch = 2
    for i in range(7):
        put(repo, f"k{i}", url=URL)
    q = {"host": HOST, "limit": 3}
    dry = client.post("/v1/bulk/abort", params=q | {"dry_run": True}).json()
    assert dry == {"dry_run": True, "matched": 3, "total": 7}
    seen, cursor = [], None
    while True:
        params = q | ({"cursor": cursor} if cursor else {})
        r = client.post("/v1/bulk/abort", params=params).json()
        seen.append((r["aborted"], r["remaining"]))
        cursor = r["next_cursor"]
        if cursor is None:
            break
    assert seen == [(3, 4), (3, 1), (1, 0)]
    assert repo.list(Filters(status=["cancelled"]), 1, None, True)["total"] == 7


def test_bulk_retry_does_not_repeat_what_failed_again(client, services):
    """Com o cursor, continuar o lote não volta às que já tentaram e falharam de novo."""
    repo = services.repo
    for i in range(4):
        put(repo, f"k{i}", url=URL)
    fail(repo)
    q = {"host": HOST, "limit": 2}
    first = client.post("/v1/bulk/retry", params=q).json()
    assert (first["updated"], first["remaining"]) == (2, 2)
    fail(repo)  # as duas antecipadas falham antes de o lote continuar
    last = client.post("/v1/bulk/retry", params=q | {"cursor": first["next_cursor"]}).json()
    assert last == {"updated": 2, "paused": 0, "remaining": 0, "next_cursor": None}
    assert {state(repo, f"k{i}")["attempts"] for i in (0, 1)} == {2}
    assert {state(repo, f"k{i}")["attempts"] for i in (2, 3)} == {1}


def test_bulk_retry_pending_and_expired_together(client, services, clock):
    repo = services.repo
    put(repo, "velha", url=URL)
    clock.advance(8 * DAY)
    services.maintenance.run_once()
    put(repo, "nova", url=URL)
    fail(repo)
    r = client.post("/v1/bulk/retry", params={"status": "pending,expired", "host": HOST}).json()
    assert r["updated"] == 2
    assert {c.key for c in repo.claim(10)} == {"velha", "nova"}
    audit = {a["action"]: a["count"] for a in client.get("/v1/audit").json()["items"]}
    assert audit["bulk_retry"] == 1 and audit["bulk_reopen"] == 1


def test_bulk_retry_tells_about_paused(client, services):
    for key in ("a", "b"):
        put(services.repo, key, url=URL)
    put(services.repo, "c", url="https://example.com/c")
    fail(services.repo)
    client.post(f"/v1/destinations/{create(client)['id']}/pause")
    for params in ({"host": HOST}, {"host": HOST, "dry_run": True}):
        r = client.post("/v1/bulk/retry", params=params).json()
        assert r["paused"] == 2 and not r.get("updated")
    assert client.post("/v1/bulk/retry").json()["updated"] == 1


# ------------------------------------------------------------------ limpeza


def finished(repo, key, at, **kw):
    put(repo, key, url=URL, **kw)
    with repo.db.write() as conn:
        conn.execute(
            update(webhooks)
            .where(webhooks.c.key == key)
            .values(status="delivered", finished_at=at, next_attempt_at=None)
        )


def test_prune_looks_only_at_what_is_newly_due(services, clock, monkeypatch):
    repo, m = services.repo, services.maintenance
    now = clock.now_ms()
    finished(repo, "vencida", now - 8 * DAY * 1000)
    finished(repo, "vence-logo", now - 7 * DAY * 1000 + 30_000)
    assert m.prune()["compacted"] == 1
    clock.advance(60)
    assert m.prune()["compacted"] == 1
    # Com data anterior ao último corte (ex.: restaurada de um backup): só a procura inteira vê.
    finished(repo, "antiga", now - 9 * DAY * 1000)
    clock.advance(60)
    assert m.prune()["compacted"] == 0
    clock.advance(maintenance.FULL_PRUNE_MS / 1000)
    assert m.prune()["compacted"] == 1
    assert state(repo, "antiga")["compacted"] == 1


def test_prune_that_stops_halfway_starts_over(services, clock, monkeypatch):
    repo, m = services.repo, services.maintenance
    services.settings.prune_batch = 2
    for i in range(5):
        finished(repo, f"k{i}", clock.now_ms() - 8 * DAY * 1000)
    monkeypatch.setattr(m, "_max_batches", lambda: 1)
    assert [m.prune()["compacted"] for _ in range(4)] == [2, 2, 1, 0]


def test_idle_prune_does_not_reread_the_table(services, clock):
    sqlite_only(services.repo)
    finished(services.repo, "a", clock.now_ms() - 8 * DAY * 1000)
    services.maintenance.prune()
    found = plans(services.repo.db, services.maintenance.prune)
    compact = [p for sql, p in found if "compacted = " in sql and "finished_at >= " in sql]
    assert compact and all("finished_at>? AND finished_at<?" in p for p in compact)
    test_user = [p for sql, p in found if "webhooks.user_id = " in sql]
    assert test_user and all("ix_webhooks_finished" not in p for p in test_user)


# ------------------------------------------------------------------ grupos


@pytest.mark.parametrize("by", ["situation", "host", "user_id", "event", "error_class"])
def test_groups_without_filter_scan_once(services, by):
    sqlite_only(services.repo)
    put(services.repo, "a", url=URL, user_id="42")
    fail(services.repo)
    found = plans(services.repo.db, lambda: services.stats.groups(by, Filters()))
    (plan,) = [p for sql, p in found if "GROUP BY anon_1.g" in sql]
    assert "SCAN webhooks" in plan and "USING INDEX" not in plan


def test_groups_stay_separate_by_application(services):
    repo, stats = services.repo, services.stats
    put(repo, "a", url=URL)
    assert stats.groups("host", Filters())["items"][0]["total"] == 1
    with repo.db.write() as conn:
        conn.execute(insert(sources).values(id=2, slug="dois", name="Dois", enabled=1))
    put(repo, "b", url=URL, source_id=2)
    assert stats.groups("host", Filters())["items"][0]["total"] == 1
    with repo.db.write() as conn:
        conn.execute(delete(webhooks).where(webhooks.c.source_id == 1))
    assert stats.groups("host", Filters())["items"] == []
