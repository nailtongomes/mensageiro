"""Quick wins da 1.2.1: dado que o banco recusa (D-60), cabeçalho de proxy (D-61) e o resto."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from sqlalchemy.exc import DataError, OperationalError

from mensageiro.config import Settings
from mensageiro.headers import delivery_headers
from mensageiro.ingest import Ingestor
from mensageiro.repository import AttemptResult, PutRequest, ServiceError
from mensageiro.worker import Worker, _text

from .conftest import TOKEN, make_settings
from .test_release_v1 import claim_for

ROOT = Path(__file__).resolve().parents[1]
URL = "https://cliente.example/cb"


@pytest.fixture
def settings_overrides() -> dict[str, object]:
    return {"spool_consolidate_interval": 3600}


def data_error(*_args, **_kwargs):  # type: ignore[no-untyped-def]
    raise DataError("INSERT", {}, Exception("A string literal cannot contain NUL (0x00)"))


def db_down(*_args, **_kwargs):  # type: ignore[no-untyped-def]
    raise OperationalError("SELECT 1", {}, Exception("connection refused"))


# ---------------------------------------------------------------- D-60 validação no PUT
@pytest.mark.parametrize(
    "extra",
    [
        {"user_id": "7\u0000"},
        {"labels": {"origem": "a\u0000b"}},
        {"url": "https://cliente.example/c\u0000b"},
        {"event": "pedido.concluído"},
        {"event": "linha\nnova"},
    ],
)
def test_put_refuses_text_the_database_or_headers_cannot_carry(client, extra):
    r = client.put("/v1/webhooks/k:1", json={"url": URL, "payload": {}, **extra})
    assert r.status_code == 422, r.text
    assert client.get("/v1/spool").json()["pending"] == 0


def test_put_accepts_ascii_event_and_nul_inside_payload(client):
    # No payload o NUL vira \\u0000 no JSON guardado: não é problema para o banco.
    r = client.put(
        "/v1/webhooks/k:1",
        json={"url": URL, "payload": {"x": "a\u0000b"}, "event": "pedido.concluido v2"},
    )
    assert r.status_code == 201, r.text
    assert client.get("/v1/webhooks/k:1").json()["payload"] == {"x": "a\u0000b"}


def test_batch_and_ingest_items_use_the_same_rules(client):
    r = client.post(
        "/v1/webhooks:batch",
        json={"items": [{"key": "k:1", "url": URL, "payload": {}, "user_id": "\u0000"}]},
    )
    assert r.status_code == 200
    assert r.json()["results"][0]["status_code"] == 422


# ---------------------------------------------------------------- D-60 dado recusado pelo banco
def make_ingestor(services) -> Ingestor:  # type: ignore[no-untyped-def]
    return Ingestor(services.repo, services.spool, services.metrics, max_batch=64, writers=1)


def test_data_error_is_a_bad_request_not_an_outage(services, monkeypatch):
    monkeypatch.setattr(services.repo, "put_many", data_error)
    out = make_ingestor(services).apply([(PutRequest(key="k:1", url=URL, payload={}), 0)])
    assert isinstance(out[0], ServiceError) and out[0].status_code == 400
    assert "recusado pelo banco" in out[0].message
    assert services.spool.pending == 0  # não foi para o spool


def test_data_error_in_a_batch_only_fails_that_item(services, monkeypatch):
    real = services.repo.put_many

    def picky(reqs):  # type: ignore[no-untyped-def]
        if any(r.key == "k:ruim" for r in reqs):
            data_error()
        return real(reqs)

    monkeypatch.setattr(services.repo, "put_many", picky)
    items = [(PutRequest(key=k, url=URL, payload={}), 0) for k in ("k:1", "k:ruim", "k:2")]
    out = make_ingestor(services).apply(items)
    assert [type(o).__name__ for o in out] == ["PutResult", "ServiceError", "PutResult"]
    assert services.spool.pending == 0


def test_outage_still_goes_to_the_spool(services, monkeypatch):
    monkeypatch.setattr(services.repo, "put_many", db_down)
    out = make_ingestor(services).apply([(PutRequest(key="k:1", url=URL, payload={}), 0)])
    assert type(out[0]).__name__ == "Spooled" and services.spool.pending == 1


def test_real_nul_on_the_database(services, backend):
    """Sem a validação da API: o banco de verdade (no PostgreSQL, DataError) não trava nada."""
    out = make_ingestor(services).apply(
        [
            (PutRequest(key="k:1", url=URL, payload={}, user_id="7\x00"), 0),
            (PutRequest(key="k:2", url=URL, payload={}), 0),
        ]
    )
    assert type(out[1]).__name__ == "PutResult"
    if backend == "postgres":
        assert isinstance(out[0], ServiceError)
    assert services.spool.pending == 0


def test_spool_moves_a_poisoned_entry_aside(client, services, monkeypatch):
    real = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    for key in ("k:1", "k:ruim", "k:2"):
        assert (
            client.put(f"/v1/webhooks/{key}", json={"url": URL, "payload": {}}).status_code == 202
        )

    def picky(reqs):  # type: ignore[no-untyped-def]
        if any(r.key == "k:ruim" for r in reqs):
            data_error()
        return real(reqs)

    monkeypatch.setattr(services.repo, "put_many", picky)
    report = services.spool.consolidate(services.repo.put_many)
    assert (report.applied, report.rejected) == (2, 1)
    assert services.spool.pending == 0
    rejected = services.spool.rejected()
    assert [r["key"] for r in rejected] == ["k:ruim"] and "DataError" in rejected[0]["reason"]
    # O próximo PUT vai direto para o banco: a fila destravou.
    assert client.put("/v1/webhooks/k:3", json={"url": URL, "payload": {}}).status_code == 201


def test_spool_entry_that_cannot_be_read_is_moved_aside(client, services, monkeypatch):
    real = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    body = {"url": URL, "payload": {}, "secret": "whsec_" + "A" * 44}
    assert client.put("/v1/webhooks/k:1", json=body).status_code == 202
    assert client.put("/v1/webhooks/k:2", json={"url": URL, "payload": {}}).status_code == 202
    # Chave de cifra removida depois do aceite: a entrada com secret não abre mais.
    monkeypatch.setattr(services.spool.box, "decrypt", lambda _v: data_error())
    monkeypatch.setattr(services.repo, "put_many", real)
    report = services.spool.consolidate(services.repo.put_many)
    assert (report.applied, report.rejected) == (1, 1)
    assert services.spool.pending == 0


def test_spool_outage_still_raises_for_backoff(client, services, monkeypatch):
    monkeypatch.setattr(services.repo, "put_many", db_down)
    assert client.put("/v1/webhooks/k:1", json={"url": URL, "payload": {}}).status_code == 202
    with pytest.raises(OperationalError):
        services.spool.consolidate(services.repo.put_many)
    assert services.spool.pending == 1


# ---------------------------------------------------------------- D-60 resultado da tentativa
def test_attempt_text_never_carries_nul():
    assert _text("a\x00b") == "a�b"
    assert _text(None) is None and _text("ok") == "ok"


def test_worker_asks_for_uncompressed_responses(services):
    seen: list[httpx.Request] = []

    def receiver(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(500, content=b"erro\x00bin")

    worker = Worker(
        services.repo, services.maintenance, services.metrics,
        transport=httpx.MockTransport(receiver), run_maintenance=False,
    )  # fmt: skip
    put_res = services.repo.put(PutRequest(key="k:1", url=URL, payload={}))
    assert put_res.created

    async def main() -> None:
        task = asyncio.create_task(worker.run())
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.02)
        worker.stop()
        await task

    asyncio.run(main())
    assert seen and seen[0].headers["accept-encoding"] == "identity"
    log = services.repo.get("k:1")["attempt_log"]
    assert log and "\x00" not in (log[0]["response_excerpt"] or "")


def test_a_result_the_database_refuses_does_not_hold_the_others(services, monkeypatch):
    worker = Worker(services.repo, services.maintenance, services.metrics)
    real = services.repo.record_attempts
    calls: list[int] = []

    def picky(items):  # type: ignore[no-untyped-def]
        calls.append(len(items))
        if any(c.key == "ruim" for c, _ in items):
            data_error()
        return real(items)

    monkeypatch.setattr(services.repo, "record_attempts", picky)
    monkeypatch.setattr("mensageiro.worker.backoff_delay", lambda *_a: 0)
    good, bad = claim_for(services, URL), claim_for(services, URL)
    bad.key = "ruim"
    result = AttemptResult(
        started_at=0, duration_ms=1, status_code=200, success=True, error=None,
        response_excerpt=None,
    )  # fmt: skip

    async def go() -> tuple[object, object]:
        loop = asyncio.get_running_loop()
        f1, f2 = loop.create_future(), loop.create_future()
        out = await worker._write_with_backoff([(good, result, f1), (bad, result, f2)])
        assert out is None
        return f1.result(), f2.exception()

    ok, err = asyncio.run(go())
    assert isinstance(ok, str)  # o resultado bom foi gravado (superseded: reserva fictícia)
    assert isinstance(err, DataError)
    assert calls[0] == 2 and calls[1] == 1  # lote, depois um a um


# ---------------------------------------------------------------- D-60 cabeçalho do evento
def test_old_event_with_accent_is_percent_encoded():
    h = delivery_headers(
        secrets=["whsec_" + "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="],
        message_id="m", timestamp=1, body=b"{}", key="k", revision=1, attempt=1,
        source_version=None, replay_of_revision=None, event="pedido.concluído 100%",
    )  # fmt: skip
    assert h["x-mensageiro-event"] == "pedido.conclu%C3%ADdo 100%25"
    httpx.Request("POST", URL, headers=h)  # não levanta UnicodeEncodeError


# ---------------------------------------------------------------- D-61 X-Forwarded-For
def test_forwarded_allow_ips_defaults_to_private_networks(tmp_path):
    s = Settings(database_url="sqlite://", data_dir=tmp_path, api_tokens=[TOKEN])
    assert "*" not in s.forwarded_allow_ips and "172.16.0.0/12" in s.forwarded_allow_ips
    assert Settings(
        database_url="sqlite://", data_dir=tmp_path, api_tokens=[TOKEN], forwarded_allow_ips="*"
    ).forwarded_allow_ips == ["*"]
    with pytest.raises(ValueError, match="forwarded_allow_ips"):
        Settings(
            database_url="sqlite://", data_dir=tmp_path, api_tokens=[TOKEN],
            forwarded_allow_ips="proxy.local",
        )  # fmt: skip


def test_uvicorn_only_trusts_the_configured_proxies(tmp_path, monkeypatch):
    from mensageiro import cli

    seen: dict[str, object] = {}

    def fake_run(server, sockets=None):  # type: ignore[no-untyped-def]
        # 1.3.0: o serve usa o Server do uvicorn direto (com o aviso de desligamento).
        seen.update(vars(server.config))
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", fake_run)
    # Sem reciclagem (D-71): um processo só, sem trocar para o supervisor.
    settings = make_settings(
        "sqlite",
        tmp_path,
        forwarded_allow_ips="10.0.0.0/8",
        max_requests=0,
        max_rss_mib=0,
        gc_freeze=False,
    )
    cli._run_http(settings, True)
    assert seen["forwarded_allow_ips"] == "10.0.0.0/8" and seen["proxy_headers"] is True


def test_forged_forwarded_for_from_a_public_peer_is_ignored():
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    got: dict[str, object] = {}

    async def app(scope, _r, _s):  # type: ignore[no-untyped-def]
        got["client"] = scope["client"]

    s = Settings(database_url="sqlite://", api_tokens=[TOKEN])
    mw = ProxyHeadersMiddleware(app, trusted_hosts=",".join(s.forwarded_allow_ips))

    def call(peer: str) -> object:
        scope = {
            "type": "http",
            "scheme": "http",
            "client": (peer, 1),
            "headers": [(b"x-forwarded-for", b"10.1.1.1")],
        }
        asyncio.run(mw(scope, None, None))  # type: ignore[arg-type]
        return got["client"][0]  # type: ignore[index]

    assert call("203.0.113.9") == "203.0.113.9"  # direto, de IP público: cabeçalho ignorado
    assert call("172.18.0.3") == "10.1.1.1"  # do Caddy na rede do Docker


# ---------------------------------------------------------------- compose do PostgreSQL
def test_postgres_compose_requires_the_shared_encryption_key():
    text = (ROOT / "deploy" / "compose.postgres.yml").read_text()
    assert "MENSAGEIRO_ENCRYPTION_KEYS: ${MENSAGEIRO_ENCRYPTION_KEYS:?" in text
    api = text.split("\n  api:\n")[1].split("\n  worker:\n")[0]
    assert "stop_grace_period: 60s" in api  # 1.3.0: o desligamento inteiro cabe (C3)
    for service in ("caddy", "cloudflared"):
        block = text.split(f"\n  {service}:\n")[1].split("\n\n")[0]
        assert "limits:" in block, service


def test_env_example_pins_the_compose_file():
    assert "\nCOMPOSE_FILE=compose.sqlite.yml\n" in (ROOT / "deploy" / ".env.example").read_text()


# ---------------------------------------------------------------- alertas
def collect_alerts(monkeypatch, services) -> list[dict[str, object]]:  # type: ignore[no-untyped-def]
    sent: list[dict[str, object]] = []

    def fake_post(url, **kw):  # type: ignore[no-untyped-def]
        sent.append(json.loads(kw["content"]))
        return httpx.Response(200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", fake_post)
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    return sent


def test_database_outage_is_notified_without_the_database(services, clock, monkeypatch):
    sent = collect_alerts(monkeypatch, services)
    alerts = services.alerts
    exc = OperationalError("SELECT 1", {}, Exception("connection refused"))
    assert alerts.database_unreachable(exc) is False  # uma piscada não acorda ninguém
    clock.advance(30)
    assert alerts.database_unreachable(exc) is False
    clock.advance(31)
    assert alerts.database_unreachable(exc) is True
    assert sent[-1]["status"] == "firing"
    assert sent[-1]["alert"]["id"] == "database_unavailable"  # type: ignore[index]
    clock.advance(60)
    assert alerts.database_unreachable(exc) is False  # não repete antes de ALERT_REPEAT_SECONDS
    clock.advance(services.settings.alert_repeat_seconds)
    assert alerts.database_unreachable(exc) is True
    alerts.sync_and_notify()  # o banco voltou
    mine = [m["status"] for m in sent if m["alert"]["id"] == "database_unavailable"]  # type: ignore[index]
    assert mine == ["firing", "firing", "resolved"]
    n = len(mine)
    alerts.sync_and_notify()
    mine = [m for m in sent if m["alert"]["id"] == "database_unavailable"]  # type: ignore[index]
    assert len(mine) == n  # o "resolvido" sai uma vez só


def test_short_outage_has_no_resolved_message(services, clock, monkeypatch):
    sent = collect_alerts(monkeypatch, services)
    services.alerts.database_unreachable(OperationalError("x", {}, Exception("y")))
    clock.advance(10)
    services.alerts.sync_and_notify()
    assert not [m for m in sent if m["alert"]["id"] == "database_unavailable"]  # type: ignore[index]


def test_worker_reports_outage_from_the_maintenance_loop(services, monkeypatch):
    seen: list[BaseException] = []
    worker = Worker(
        services.repo, services.maintenance, services.metrics, run_maintenance=True,
        alerts_sync=lambda: None, alerts_outage=seen.append,
    )  # fmt: skip
    monkeypatch.setattr(services.maintenance, "run_once", db_down)
    calls = 0

    async def one_round(_seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:  # depois da primeira volta do laço
            raise asyncio.CancelledError

    monkeypatch.setattr("mensageiro.worker.asyncio.sleep", one_round)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker._maintenance_loop())
    assert seen and isinstance(seen[0], OperationalError)


def test_alert_that_gets_worse_is_notified_now(services, clock, monkeypatch):
    sent = collect_alerts(monkeypatch, services)
    from mensageiro.alerts import Alert

    level = {"value": "warning"}
    monkeypatch.setattr(
        services.alerts,
        "evaluate",
        lambda: [Alert("disk_low", level["value"], "Disco", f"disco {level['value']}")],
    )
    services.alerts.sync_and_notify()
    clock.advance(60)
    services.alerts.sync_and_notify()
    assert len(sent) == 1  # repetido só depois de ALERT_REPEAT_SECONDS
    level["value"] = "critical"
    clock.advance(60)
    services.alerts.sync_and_notify()
    assert len(sent) == 2 and sent[-1]["alert"]["severity"] == "critical"  # type: ignore[index]
    level["value"] = "warning"  # melhorar não notifica de novo
    clock.advance(60)
    services.alerts.sync_and_notify()
    assert len(sent) == 2


# ---------------------------------------------------------------- números fora da faixa
@pytest.mark.parametrize(
    "path",
    [
        "/v1/webhooks?cursor=99999999999999999999",
        "/v1/webhooks?cursor=%C2%B2",
        "/v1/webhooks?created_after=99999999999999999999",
        "/v1/ignored/99999999999999999999",
    ],
)
def test_huge_numbers_are_a_bad_request(client, path):
    r = client.get(path)
    assert r.status_code in (400, 422), (r.status_code, r.text)
    assert "Retry-After" not in r.headers


# ---------------------------------------------------------------- corpo sem Content-Length
def test_chunked_body_over_the_limit_is_cut(services):
    from fastapi.testclient import TestClient

    from mensageiro.api.app import create_app

    services.settings.max_body_bytes = 1000
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:

        def chunks():  # type: ignore[no-untyped-def]
            yield b'{"url": "https://cliente.example/cb", "payload": {"x": "'
            for _ in range(10):
                yield b"a" * 500
            yield b'"}}'

        r = c.put(
            "/v1/webhooks/k:1", content=chunks(), headers={"content-type": "application/json"}
        )
        assert r.status_code == 413, r.text
        assert r.json()["error"] == "payload_too_large"
        small = c.put("/v1/webhooks/k:1", json={"url": URL, "payload": {}})
        assert small.status_code == 201


# ---------------------------------------------------------------- /share por IP real
def test_share_limit_uses_the_real_client_ip(tmp_path, backend):
    from fastapi.testclient import TestClient

    from mensageiro.api.app import create_app
    from mensageiro.services import build_services

    svc = build_services(
        make_settings(
            backend, tmp_path, client_ip_header="cf-connecting-ip", share_rate_limit_per_minute=2
        )
    )
    try:
        with TestClient(create_app(svc), client=("127.0.0.1", 5000)) as c:
            codes = [
                c.get("/share/naoexiste", headers={"cf-connecting-ip": f"8.8.8.{i}"}).status_code
                for i in range(5)
            ]
            assert 429 not in codes  # cada IP tem a sua cota
            same = [
                c.get("/share/naoexiste", headers={"cf-connecting-ip": "8.8.4.4"}).status_code
                for _ in range(3)
            ]
            assert same[-1] == 429
    finally:
        svc.db.dispose()


# ---------------------------------------------------------------- IPs normalizados
def test_ip_spelling_does_not_matter(services):
    from mensageiro.bans import normalize_ip

    assert normalize_ip("2001:DB8::1") == "2001:db8::1"
    assert normalize_ip("::ffff:10.0.0.1") == "10.0.0.1"
    assert normalize_ip("não é ip") == "não é ip"
    bans = services.bans
    bans.ban("2001:DB8::1", "admin")
    assert bans.is_banned("2001:db8::1")
    assert bans.unban("2001:0db8:0:0:0:0:0:1", "admin")
    assert not bans.is_banned("2001:db8::1")
    assert bans.exempt("::ffff:10.0.0.1")
    with pytest.raises(ValueError, match="AUTH_BAN_ALLOWLIST"):
        bans.ban("::ffff:192.168.0.9", "admin")


def test_client_ip_is_normalized():
    from mensageiro.bans import client_ip

    scope = {"client": ("::ffff:203.0.113.5", 1), "headers": []}
    assert client_ip(scope, None) == "203.0.113.5"
    scope = {"client": ("10.0.0.2", 1), "headers": [(b"cf-connecting-ip", b"2001:DB8::7")]}
    assert client_ip(scope, b"cf-connecting-ip") == "2001:db8::7"


# ---------------------------------------------------------------- backup que falha
def test_failed_backup_leaves_no_partial_file(services, tmp_path, backend, monkeypatch):
    if backend != "sqlite":
        pytest.skip("backup online só para SQLite")
    from mensageiro import backup

    source = services.db.sqlite_path()
    dest = tmp_path / "copias" / "auto-1.db"

    class Boom(sqlite3.Connection):
        def backup(self, *a, **kw):  # type: ignore[no-untyped-def,override]
            raise sqlite3.OperationalError("database or disk is full")

    real = sqlite3.connect
    monkeypatch.setattr(backup.sqlite3, "connect", lambda *a, **kw: real(*a, **kw, factory=Boom))
    with pytest.raises(sqlite3.OperationalError):
        backup.backup_sqlite(source, dest)
    assert list(dest.parent.glob("*.parcial")) == []


def test_rotate_removes_stale_partials(tmp_path):
    import os
    import time

    from mensageiro.backup import rotate

    old = tmp_path / "auto-20260101-000000.db.parcial"
    fresh = tmp_path / "auto-20260102-000000.db.parcial"
    old.write_bytes(b"x")
    fresh.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    assert rotate(tmp_path, "auto-", 5) == [old.name]
    assert fresh.exists()  # pode ser uma cópia em andamento


# ---------------------------------------------------------------- D-62 ordem com cancelamento
def in_flight(repo, key):  # type: ignore[no-untyped-def]
    [claim] = [c for c in repo.claim(10) if c.key == key]
    return claim


def ok_result() -> AttemptResult:
    return AttemptResult(
        started_at=0, duration_ms=1, status_code=200, success=True, error=None,
        response_excerpt=None,
    )  # fmt: skip


@pytest.mark.parametrize("how", ["cancel", "abort", "export"])
def test_new_revision_waits_for_the_send_in_flight(repo, how):
    from mensageiro.repository import Filters

    repo.put(PutRequest(key="k:1", url=URL, payload={"s": 1}))
    first = in_flight(repo, "k:1")
    if how == "cancel":
        repo.cancel("k:1")
    elif how == "abort":
        assert repo.abort_bulk(Filters(key_prefix="k:"), 10).done == 1
    else:
        repo.export(Filters(key_prefix="k:"), 10, handoff=True)
    assert repo.get("k:1")["status"] == "cancelled"
    repo.put(PutRequest(key="k:1", url=URL, payload={"s": 2}))
    assert [c for c in repo.claim(10) if c.key == "k:1"] == []  # a 1 ainda está em voo
    assert repo.record_attempts([(first, ok_result())]) == ["superseded"]
    second = in_flight(repo, "k:1")
    assert second.revision == 2


def test_retry_after_cancel_does_not_send_twice(repo):
    repo.put(PutRequest(key="k:1", url=URL, payload={"s": 1}))
    first = in_flight(repo, "k:1")
    repo.cancel("k:1")
    repo.retry("k:1")
    assert [c for c in repo.claim(10) if c.key == "k:1"] == []  # mesmo message_id em voo
    # O envio em voo era da mesma mensagem (mesmo message_id): o sucesso dele vale para o retry.
    assert repo.record_attempts([(first, ok_result())]) == ["delivered"]
    assert repo.get("k:1")["status"] == "delivered"
    assert [c for c in repo.claim(10) if c.key == "k:1"] == []


# ---------------------------------------------------------------- versão da imagem nos docs
def test_image_tag_matches_version():
    """A tag da imagem nos compose, no .env.example e nos docs acompanha a versão (release.md)."""
    import re

    from mensageiro import __version__

    files = [ROOT / "README.md", ROOT / "compose.yaml", *(ROOT / "deploy").glob("*.y*ml")]
    files += [ROOT / "deploy" / ".env.example", *(ROOT / "docs").glob("*.md")]
    stale = []
    for path in files:
        for tag in re.findall(
            r"ghcr\.io/nailtongomes/mensageiro:(\d+\.\d+\.\d+)", path.read_text()
        ):
            if tag != __version__:
                stale.append(f"{path.relative_to(ROOT)}: {tag}")
    assert not stale, f"tag da imagem diferente de {__version__}: {stale}"
