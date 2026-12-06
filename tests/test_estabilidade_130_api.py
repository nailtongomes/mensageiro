"""Estabilidade 1.3.0, frente da API: banimento com memória limitada, /health e /ready que não
esperam leituras lentas, alertas sem tempestade, consultas do resumo com índice, cache curto,
worker supervisionado no serve, desligamento dentro do prazo, spool fechado com segurança,
partida esperando o banco e validação de URL, surrogate e corpo lento."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace
from typing import Any

import anyio.to_thread
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError, ProgrammingError

from mensageiro import alerts as alerts_mod
from mensageiro import services as services_mod
from mensageiro.alerts import Alert
from mensageiro.api.app import create_app
from mensageiro.bans import WATCH_MAX_IPS, Bans
from mensageiro.clock import FakeClock
from mensageiro.config import Settings
from mensageiro.db import Database
from mensageiro.repository import PutRequest
from mensageiro.services import wait_and_migrate
from mensageiro.stats import TtlCache
from mensageiro.worker import Worker

from .conftest import ENC_KEY, TOKEN, make_settings, put

PROXY = ("172.18.0.4", 50000)
BODY = {"url": "https://example.com/cb", "payload": {"a": 1}}


def bare_bans(**overrides: Any) -> tuple[Bans, FakeClock]:
    clock = FakeClock()
    settings = Settings(api_tokens=["x" * 30], **overrides)
    return Bans(SimpleNamespace(clock=clock), settings), clock  # type: ignore[arg-type]


# ---------------------------------------------------------------- B1 observação limitada
def test_observation_has_a_bounded_number_of_ips_and_memory():
    bans, clock = bare_bans()
    tracemalloc.start()
    try:
        t0 = time.perf_counter()
        for i in range(3 * WATCH_MAX_IPS):
            clock.advance(0.001)
            bans.count_failure(
                f"2001:db8::{i:x}", "GET /v1/webhooks/{key}", "Mozilla/5.0 " + "x" * 200
            )
        elapsed = time.perf_counter() - t0
        current, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert bans.watching_count == WATCH_MAX_IPS
    assert current < 40 * 1024**2  # antes: ~107 MB a 100 mil IPs, sem teto
    assert elapsed / (3 * WATCH_MAX_IPS) < 0.001  # custo constante (antes: dicionários refeitos)
    ips = {w["ip"] for w in bans.watching()}
    assert "2001:db8::0" not in ips  # o mais antigo saiu
    assert f"2001:db8::{3 * WATCH_MAX_IPS - 1:x}" in ips
    t0 = time.perf_counter()
    bans.watching()
    assert time.perf_counter() - t0 < 0.5


def test_exempt_ip_keeps_a_bounded_history_and_counts_everything():
    bans, clock = bare_bans()
    for _ in range(20_000):
        clock.current += 50
        bans.count_failure("172.18.0.2", "GET /v1/whoami", "x")
    watch = bans._watch["172.18.0.2"]
    assert len(watch.hits) <= bans.max_failures  # antes: as 20 mil tentativas
    [w] = bans.watching()
    assert w["failures"] == 20_000 and w["exempt"] and w["ban_at"] is None


def test_ban_still_triggers_at_the_threshold_and_respects_the_window():
    bans, clock = bare_bans()
    for _ in range(49):
        assert bans.count_failure("203.0.113.5") is None
    assert bans.count_failure("203.0.113.5") == 50
    assert bans.is_banned("203.0.113.5")

    # 50 tentativas, mas nunca 50 dentro da mesma janela de 24 h: não bane.
    for _ in range(60):
        clock.advance(86_400 / 40)
        assert bans.count_failure("203.0.113.6") is None
    assert not bans.is_banned("203.0.113.6")


def test_old_observations_leave_without_rebuilding_everything():
    bans, clock = bare_bans()
    for i in range(100):
        bans.count_failure(f"203.0.113.{i}")
    clock.advance(86_400 + 1)
    bans.count_failure("198.51.100.1")
    assert bans.watching_count == 1


# ---------------------------------------------------------------- B5 banimento sempre vale
def test_manual_ban_blocks_with_automatic_ban_disabled(backend, tmp_path):
    from .conftest import _reset_pg

    if backend == "postgres":
        _reset_pg()
    svc = services_mod.build_services(
        make_settings(
            backend,
            tmp_path,
            auth_ban_max_failures=0,
            auth_ban_refresh_seconds=0.5,
            client_ip_header="cf-connecting-ip",
        )
    )
    try:
        with TestClient(create_app(svc), client=PROXY) as c:
            admin = {"authorization": f"Bearer {TOKEN}"}
            assert c.post("/v1/bans/203.0.113.50", headers=admin).status_code == 201
            r = c.get("/v1/webhooks", headers={**admin, "cf-connecting-ip": "203.0.113.50"})
            assert r.status_code == 403 and r.json()["error"] == "ip_banned"
            # Banido por outro processo (ou pela CLI): o refresher roda mesmo com 0.
            other = Bans(svc.repo, svc.settings)
            other.ban("203.0.113.51", "cli")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                r = c.get("/v1/webhooks", headers={**admin, "cf-connecting-ip": "203.0.113.51"})
                if r.status_code == 403:
                    break
                time.sleep(0.1)
            assert r.status_code == 403
    finally:
        svc.db.dispose()


def test_auto_ban_not_saved_survives_refresh_and_is_saved_later(services, monkeypatch):
    bans = services.bans
    real_write = bans._write_ban
    calls = {"n": 0}

    def flaky_write(*args: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("INSERT", {}, Exception("banco fora"))
        real_write(*args)

    monkeypatch.setattr(bans, "_write_ban", flaky_write)
    total = None
    for _ in range(50):
        total = bans.count_failure("203.0.113.60", "PUT /v1/webhooks/{key}", "t/1") or total
    assert total == 50
    bans.persist("203.0.113.60", total, "PUT /v1/webhooks/{key}", "t/1")  # falha: banco fora
    assert bans.is_banned("203.0.113.60") and not bans.list()
    bans.refresh()  # o banco voltou: regrava e continua banido (antes: sumia aqui)
    assert bans.is_banned("203.0.113.60")
    assert [b["ip"] for b in bans.list()] == ["203.0.113.60"]
    bans.refresh()
    assert bans.is_banned("203.0.113.60") and calls["n"] == 2


# ---------------------------------------------------------------- B2 /health e /ready
def test_health_and_ready_do_not_wait_behind_slow_reads(services, monkeypatch):
    original = services.stats.summary

    def slow(*args: Any, **kwargs: Any) -> Any:
        time.sleep(2)
        return original(*args, **kwargs)

    monkeypatch.setattr(services.stats, "summary", slow)
    app = create_app(services)

    async def main() -> tuple[float, float, dict[str, Any]]:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 8
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            auth = {"authorization": f"Bearer {TOKEN}"}
            slow_reqs = [
                asyncio.create_task(c.get("/v1/stats/summary", headers=auth)) for _ in range(10)
            ]
            await asyncio.sleep(0.3)
            t0 = time.perf_counter()
            assert (await c.get("/health")).status_code == 200
            health = time.perf_counter() - t0
            t0 = time.perf_counter()
            r = await c.get("/ready")
            ready = time.perf_counter() - t0
            await asyncio.gather(*slow_reqs)
            return health, ready, r.json()

    health, ready, body = asyncio.run(main())
    assert health < 0.5  # antes: 2,7 s atrás das leituras
    assert ready < 1.0
    assert body["status"] == "ready"
    assert "spool_pending" in body and "ingest_db_failure_at" in body
    assert "worker" not in body  # modo api: sem worker no processo


def test_ready_reports_ingest_failure_and_stays_ready_when_spooled(client, services, monkeypatch):
    def locked(*args: Any, **kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    monkeypatch.setattr(services.repo, "put_many", locked)
    r = client.put("/v1/webhooks/k:1", json=BODY)
    assert r.status_code == 202  # spool (D-04)
    body = client.get("/ready").json()
    assert body["status"] == "ready"  # travado não é indisponível
    assert body["ingest_db_failure_at"] is not None and body["spool_pending"] >= 1


# ---------------------------------------------------------------- B3 alertas sem tempestade
def collect(monkeypatch, services) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    sent: list[dict[str, Any]] = []

    def fake_post(url: str, **kw: Any) -> httpx.Response:
        sent.append(json.loads(kw["content"]))
        return httpx.Response(200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", fake_post)
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    return sent


def test_flapping_alerts_do_not_storm(services, clock, monkeypatch):
    sent = collect(monkeypatch, services)
    cycle = {"n": 0}

    def flapping() -> list[Alert]:
        cycle["n"] += 1
        out = []
        if cycle["n"] % 2:
            out.append(Alert("failure_rate", "warning", "Taxa", "oscilando"))
        level = "critical" if cycle["n"] % 2 else "warning"
        out.append(Alert("disk_low", level, "Disco", "perto de 5%"))
        return out

    monkeypatch.setattr(services.alerts, "evaluate", flapping)
    for _ in range(20):  # 10 minutos de rodadas
        services.alerts.sync_and_notify()
        clock.advance(30)
    # Antes: 30 notificações (cada volta era "disparou" e cada saída "resolvido").
    assert [(m["status"], m["alert"]["id"]) for m in sent] == [
        ("firing", "disk_low"),
        ("firing", "failure_rate"),
    ]


def test_resolved_only_after_hold_and_return_is_same_incident(services, clock, monkeypatch):
    sent = collect(monkeypatch, services)
    present = {"on": True}
    monkeypatch.setattr(
        services.alerts,
        "evaluate",
        lambda: [Alert("backlog_due", "warning", "Backlog", "x")] if present["on"] else [],
    )
    services.alerts.sync_and_notify()
    first_since = clock.now_ms()
    present["on"] = False
    clock.advance(60)
    assert services.alerts.sync_and_notify()["resolved"] == 0  # pode voltar: espera
    present["on"] = True
    clock.advance(60)
    services.alerts.sync_and_notify()
    assert len(sent) == 1  # voltou: mesmo incidente, sem novo "disparou"
    present["on"] = False
    clock.advance(services.settings.alert_resolve_seconds - 1)
    assert services.alerts.sync_and_notify()["resolved"] == 0
    clock.advance(2)
    assert services.alerts.sync_and_notify()["resolved"] == 1
    assert sent[-1]["status"] == "resolved" and sent[-1]["alert"]["since"] == first_since
    assert services.alerts.sync_and_notify()["resolved"] == 0  # uma vez só


def test_escalation_notifies_only_above_what_was_notified(services, clock, monkeypatch):
    sent = collect(monkeypatch, services)
    level = {"v": "warning"}
    monkeypatch.setattr(
        services.alerts, "evaluate", lambda: [Alert("disk_low", level["v"], "Disco", level["v"])]
    )
    services.alerts.sync_and_notify()
    for v in ("critical", "warning", "critical", "warning", "critical"):
        level["v"] = v
        clock.advance(30)
        services.alerts.sync_and_notify()
    assert [m["alert"]["severity"] for m in sent] == ["warning", "critical"]
    clock.advance(services.settings.alert_repeat_seconds)
    services.alerts.sync_and_notify()
    assert len(sent) == 3  # repetição normal depois de ALERT_REPEAT_SECONDS


def test_dead_alert_webhook_does_not_hold_the_round(services, clock, monkeypatch):
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    calls = {"n": 0}

    def blackhole(url: str, **kw: Any) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectTimeout("sem resposta")

    monkeypatch.setattr("mensageiro.alerts.httpx.post", blackhole)
    many = [Alert(f"destination_failing:h{i}", "warning", "Destino", "x") for i in range(30)]
    monkeypatch.setattr(services.alerts, "evaluate", lambda: list(many))
    out = services.alerts.sync_and_notify()
    assert calls["n"] == 1 and out["notified"] == 0  # para no primeiro erro de rede

    ok: list[str] = []

    def good(url: str, **kw: Any) -> httpx.Response:
        ok.append(json.loads(kw["content"])["alert"]["id"])
        return httpx.Response(200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", good)
    clock.advance(30)
    assert services.alerts.sync_and_notify()["notified"] == alerts_mod.NOTIFY_MAX_PER_ROUND
    clock.advance(30)
    services.alerts.sync_and_notify()
    clock.advance(30)
    services.alerts.sync_and_notify()
    assert sorted(ok) == sorted(a.id for a in many)  # o resto saiu nas rodadas seguintes
    clock.advance(30)
    assert services.alerts.sync_and_notify()["notified"] == 0


def test_round_has_a_total_deadline(services, monkeypatch):
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    monkeypatch.setattr(alerts_mod, "NOTIFY_ROUND_SECONDS", 1.5)
    timeouts: list[float] = []

    def slow(url: str, **kw: Any) -> httpx.Response:
        timeouts.append(kw["timeout"])
        time.sleep(0.4)
        return httpx.Response(200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", slow)
    many = [Alert(f"client_failing:{i}", "warning", "Cliente", "x") for i in range(10)]
    monkeypatch.setattr(services.alerts, "evaluate", lambda: list(many))
    t0 = time.perf_counter()
    out = services.alerts.sync_and_notify()
    assert time.perf_counter() - t0 < 2.5
    assert 0 < out["notified"] < 10 and all(t <= 1.5 for t in timeouts)


def test_refused_notification_does_not_block_the_others(services, monkeypatch):
    services.settings.alert_webhook_url = "https://hooks.example/alert"
    seen: list[str] = []

    def picky(url: str, **kw: Any) -> httpx.Response:
        alert_id = json.loads(kw["content"])["alert"]["id"]
        seen.append(alert_id)
        return httpx.Response(400 if alert_id == "a_poison" else 200)

    monkeypatch.setattr("mensageiro.alerts.httpx.post", picky)
    monkeypatch.setattr(
        services.alerts,
        "evaluate",
        lambda: [Alert("a_poison", "critical", "x", "x"), Alert("b_ok", "warning", "y", "y")],
    )
    assert services.alerts.sync_and_notify()["notified"] == 1
    assert seen == ["a_poison", "b_ok"]


# ---------------------------------------------------------------- B4 índices e cache
def captured_sql(services, fn) -> list[tuple[str, Any]]:  # type: ignore[no-untyped-def]
    statements: list[tuple[str, Any]] = []

    def grab(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        statements.append((statement, parameters))

    event.listen(services.db.engine, "before_cursor_execute", grab)
    try:
        fn()
    finally:
        event.remove(services.db.engine, "before_cursor_execute", grab)
    return statements


def plan_of(services, statement: str, parameters: Any) -> str:  # type: ignore[no-untyped-def]
    with services.db.engine.connect() as conn:
        if services.db.is_sqlite:
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            return "\n".join(str(r[-1]) for r in rows)
        conn.exec_driver_sql("SET enable_seqscan = off")  # tabela vazia: força o uso possível
        rows = conn.exec_driver_sql("EXPLAIN " + statement, parameters).all()
        return "\n".join(str(r[0]) for r in rows)


def test_summary_and_alert_queries_use_indexes(services, repo):
    put(repo)
    statements = captured_sql(services, lambda: services.stats.summary(3600))
    durations = [s for s in statements if "duration_ms" in s[0] and "ORDER BY" in s[0]]
    created = [
        s
        for s in statements
        if "revision_created_at >=" in s[0] and "count(" in s[0].lower() and "GROUP BY" not in s[0]
    ]
    assert durations and created
    assert "ix_attempts_started" in plan_of(services, *durations[0])
    assert "ix_webhooks_revision_created" in plan_of(services, *created[0])

    statements = captured_sql(services, lambda: services.alerts._count_expired_since(0, "t"))
    assert "ix_webhooks_finished" in plan_of(services, *statements[-1])


def test_expired_count_ignores_other_statuses(services, repo, clock):
    from sqlalchemy import update

    from mensageiro.schema import webhooks

    put(repo, key="a")
    put(repo, key="b")
    with services.db.write() as conn:
        conn.execute(
            update(webhooks).where(webhooks.c.key == "a").values(status="expired", finished_at=1)
        )
        conn.execute(
            update(webhooks).where(webhooks.c.key == "b").values(status="delivered", finished_at=1)
        )
    assert services.alerts._count_expired_since(0) == 1


def test_ttl_cache():
    cache = TtlCache(0.3)
    calls = {"n": 0}

    def compute() -> int:
        calls["n"] += 1
        return calls["n"]

    assert cache.get("k", compute) == 1 and cache.get("k", compute) == 1
    time.sleep(0.35)
    assert cache.get("k", compute) == 2
    assert TtlCache(0).get("k", compute) == 3  # 0 desliga

    def boom() -> int:
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        cache.get("e", boom)
    assert cache.get("e", compute) == 4  # falha não fica em cache


def test_summary_and_alerts_are_cached_for_a_few_seconds(services, monkeypatch):
    services.settings.stats_cache_seconds = 5
    counts = {"summary": 0, "alerts": 0}
    summary, evaluate = services.stats.summary, services.alerts.evaluate

    def counted_summary(*a: Any, **k: Any) -> Any:
        counts["summary"] += 1
        return summary(*a, **k)

    def counted_evaluate(*a: Any, **k: Any) -> Any:
        counts["alerts"] += 1
        return evaluate(*a, **k)

    monkeypatch.setattr(services.stats, "summary", counted_summary)
    monkeypatch.setattr(services.alerts, "evaluate", counted_evaluate)
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        for _ in range(5):
            assert "spool" in c.get("/v1/stats/summary").json()
            assert c.get("/v1/alerts").status_code == 200
        c.get("/v1/stats/summary?window=600")
    assert counts == {"summary": 1 + 1 + 1, "alerts": 1}  # janela diferente: outra entrada
    # (o 1 extra do resumo vem do evaluate dos alertas, que calcula o próprio resumo)


# ---------------------------------------------------------------- B6 worker supervisionado
def test_serve_restarts_a_crashed_worker_and_ready_reports_it(services, monkeypatch):
    runs = {"n": 0}

    async def flaky_run(self: Worker) -> None:
        runs["n"] += 1
        if runs["n"] == 1:
            raise RuntimeError("falha de programação")
        await self._stop.wait()

    monkeypatch.setattr(Worker, "run", flaky_run)
    with TestClient(create_app(services, run_worker=True)) as c:
        r = c.get("/ready")
        assert r.status_code == 503, r.text
        body = r.json()
        assert body["reason"] == "worker_down" and "falha de programação" in body["worker"]["error"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and c.get("/ready").status_code != 200:
            time.sleep(0.1)
        body = c.get("/ready").json()
        assert body["worker"] == {"state": "running", "crashes": 1}
        metrics = c.get("/metrics", headers={"authorization": f"Bearer {TOKEN}"}).text
        assert "mensageiro_worker_crashes_total 1.0" in metrics
        assert "mensageiro_worker_running 1.0" in metrics
    assert runs["n"] == 2


def test_shutdown_cleans_up_even_if_the_worker_fails_on_stop(services, monkeypatch):
    async def bad_stop(self: Worker) -> None:
        await self._stop.wait()
        raise RuntimeError("falha ao parar")

    monkeypatch.setattr(Worker, "run", bad_stop)
    spool = services.spool
    assert spool is not None
    with TestClient(create_app(services, run_worker=True)) as c:
        assert c.get("/health").status_code == 200
        spool.append(PutRequest(key="k", url="https://example.com/a", payload={}), 1)
        assert spool._own is not None
    assert spool._own is None  # o spool foi fechado mesmo com a falha do worker


# ---------------------------------------------------------------- B7 desligamento
def test_signal_hook_stops_the_worker_before_http_drain(services):
    from mensageiro.cli import _server_class

    called: list[int] = []
    server = _server_class()(SimpleNamespace(), lambda: called.append(1))
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit and called == [1]

    app = create_app(services, run_worker=True)
    with TestClient(app) as c:
        assert c.get("/ready").json()["worker"]["state"] == "running"
        app.state.begin_shutdown()  # o que o sinal faz
        deadline = time.monotonic() + 3
        state = None
        while time.monotonic() < deadline:
            state = c.get("/ready").json()["worker"]["state"]
            if state == "stopped":
                break
            time.sleep(0.05)
        assert state == "stopped"  # parou ainda com a API atendendo


def test_uvicorn_budget_and_header_limit(tmp_path, monkeypatch):
    from mensageiro import cli

    seen: dict[str, Any] = {}

    def fake_run(server, sockets=None):  # type: ignore[no-untyped-def]
        seen.update(vars(server.config), on_exit=server.on_exit)
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", fake_run)
    # Sem reciclagem (D-71): um processo só, sem o supervisor.
    settings = make_settings("sqlite", tmp_path, max_requests=0, max_rss_mib=0, gc_freeze=False)
    cli._run_http(settings, True)
    assert seen["timeout_graceful_shutdown"] == 20  # antes: 25, e o worker só drenava depois
    assert seen["h11_max_incomplete_event_size"] == cli.HEADER_MAX_BYTES
    assert seen["on_exit"] is not None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_serve_shutdown_runs_http_and_worker_drain_together(tmp_path):
    """Processo real: um envio em voo (test://delay) e uma conexão HTTP presa. A espera das
    duas corre junta, dentro de SHUTDOWN_GRACE_SECONDS. Antes: grace + 5 para o HTTP e, só
    depois, até grace para o worker."""
    port = free_port()
    env = {
        **os.environ,
        "MENSAGEIRO_DATABASE_URL": f"sqlite:///{tmp_path / 'm.db'}",
        "MENSAGEIRO_DATA_DIR": str(tmp_path),
        "MENSAGEIRO_API_TOKENS": TOKEN,
        "MENSAGEIRO_ENCRYPTION_KEYS": ENC_KEY,
        "MENSAGEIRO_PORT": str(port),
        "MENSAGEIRO_HOST": "127.0.0.1",
        "MENSAGEIRO_SHUTDOWN_GRACE_SECONDS": "3",
        "MENSAGEIRO_POLL_INTERVAL": "0.1",
        "MENSAGEIRO_BACKUP_INTERVAL_SECONDS": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "mensageiro", "serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        auth = {"authorization": f"Bearer {TOKEN}"}
        r = httpx.put(
            f"{base}/v1/webhooks/k:1",
            json={"url": "test://delay/30000", "payload": {}, "delivery": {"timeout_seconds": 60}},
            headers=auth,
        )
        assert r.status_code == 201, r.text
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if httpx.get(f"{base}/v1/webhooks/k:1", headers=auth).json()["in_flight"]:
                break
            time.sleep(0.1)
        # Conexão presa: cabeçalhos com Content-Length e corpo que não chega.
        stuck = socket.create_connection(("127.0.0.1", port))
        stuck.sendall(
            b"PUT /v1/webhooks/k:2 HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Authorization: Bearer " + TOKEN.encode() + b"\r\nContent-Length: 100\r\n\r\n{"
        )
        time.sleep(0.3)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        took = time.monotonic() - t0
        stuck.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    # O uvicorn devolve o sinal a si mesmo no fim (sai com 143 no Docker, como antes).
    assert proc.returncode in (0, -signal.SIGTERM), out
    assert took < 3 + 3, out  # antes: ~(3 + 5) + 3
    assert "o worker para de reservar" in out
    assert re.search(r"worker \S+ finalizado", out)


# ---------------------------------------------------------------- B8 spool
def test_spool_close_waits_for_a_running_consolidation(services):
    spool = services.spool
    assert spool is not None
    spool.append(PutRequest(key="k", url="https://example.com/a", payload={}), 1)
    spool._consolidate_lock.acquire()
    assert spool.close(timeout=0.1) is False and spool._own is not None  # não fecha no meio

    threading.Timer(0.3, spool._consolidate_lock.release).start()
    t0 = time.perf_counter()
    assert spool.close(timeout=3) is True
    assert time.perf_counter() - t0 >= 0.25 and spool._own is None


def test_spool_consolidation_uses_its_own_executor(services, monkeypatch):
    spool = services.spool
    assert spool is not None
    names: list[str] = []
    original = spool.consolidate

    def spy(*a: Any, **k: Any) -> Any:
        names.append(threading.current_thread().name)
        return original(*a, **k)

    monkeypatch.setattr(spool, "consolidate", spy)
    with TestClient(create_app(services)):
        deadline = time.monotonic() + 3
        while not names and time.monotonic() < deadline:
            time.sleep(0.05)
    assert names and names[0].startswith("mensageiro-spool")


# ---------------------------------------------------------------- B9 partida espera o banco
def test_startup_retries_while_the_database_is_down(tmp_path, monkeypatch):
    settings = make_settings("sqlite", tmp_path, startup_db_wait_seconds=60)
    db = Database(settings)
    calls = {"n": 0}
    real = services_mod.migrate

    def flaky(database: Database) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise OperationalError("connect", {}, Exception("connection refused"))
        real(database)

    monkeypatch.setattr(services_mod, "migrate", flaky)
    sleeps: list[float] = []
    wait_and_migrate(db, settings, sleep=sleeps.append)
    assert calls["n"] == 3 and sleeps == [1.0, 2.0]
    db.dispose()


def test_startup_gives_up_after_the_deadline_and_on_real_errors(tmp_path, monkeypatch):
    settings = make_settings("sqlite", tmp_path, startup_db_wait_seconds=0)
    db = Database(settings)

    def down(database: Database) -> None:
        raise OperationalError("connect", {}, Exception("connection refused"))

    monkeypatch.setattr(services_mod, "migrate", down)
    with pytest.raises(OperationalError):
        wait_and_migrate(db, settings, sleep=lambda s: None)

    calls = {"n": 0}

    def broken(database: Database) -> None:
        calls["n"] += 1
        raise ProgrammingError("ALTER", {}, Exception("erro da migration"))

    settings.startup_db_wait_seconds = 60
    monkeypatch.setattr(services_mod, "migrate", broken)
    with pytest.raises(ProgrammingError):
        wait_and_migrate(db, settings, sleep=lambda s: None)
    assert calls["n"] == 1  # erro que esperar não resolve: sai na hora
    db.dispose()


def test_startup_with_postgres_unreachable_waits_then_exits(tmp_path, caplog):
    settings = make_settings(
        "sqlite",
        tmp_path,
        database_url="postgresql+psycopg://x:y@127.0.0.1:1/nada",
        startup_db_wait_seconds=2,
        db_connect_timeout_seconds=1,
    )
    t0 = time.monotonic()
    with pytest.raises(OperationalError):
        services_mod.build_services(settings)
    assert 1.5 < time.monotonic() - t0 < 10
    assert "banco indisponível na partida (tentativa 1" in caplog.text


# ---------------------------------------------------------------- B10 URL com controle/espaço
BAD_URLS = [
    "https://x.example/a\r\nX: 1",
    "https://x.example/a b",
    "https://x.example/\x7f",
    "https://x.example/\t",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_url_with_control_char_or_space_is_rejected(client, repo, url):
    r = client.put("/v1/webhooks/k:1", json={"url": url, "payload": {}})
    assert r.status_code == 422, r.text
    assert "caractere de controle" in r.text
    r = client.post(
        "/v1/webhooks:batch", json={"items": [{"key": "k:2", "url": url, "payload": {}}]}
    )
    assert r.json()["results"][0]["status_code"] == 422
    r = client.post("/v1/smoke", json={"url": url})
    assert r.status_code == 422
    assert client.get("/v1/webhooks").json()["items"] == []


@pytest.fixture
def ingest_client(backend, tmp_path):  # type: ignore[no-untyped-def]
    from .conftest import _reset_pg

    if backend == "postgres":
        _reset_pg()
    svc = services_mod.build_services(
        make_settings(backend, tmp_path, ingest_tokens=["i" * 20], http_body_timeout_seconds=0.3)
    )
    with TestClient(create_app(svc)) as c:
        yield svc, c
    svc.db.dispose()


def test_ingest_records_url_with_control_chars_as_invalid(ingest_client):
    _, c = ingest_client
    items = [{"key": "k:1", "url": BAD_URLS[0], "payload": {}}]
    r = c.post("/v1/ingest/" + "i" * 20, json={"items": items})
    assert r.status_code == 200
    assert r.json()["results"][0]["outcome"] == "invalid"


# ---------------------------------------------------------------- B11 surrogate isolado
def test_lone_surrogate_has_a_clean_message(client):
    raw = b'{"url": "https://x.example/a", "payload": {"a": "\\ud800"}}'
    r = client.put("/v1/webhooks/k:1", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 400
    message = r.json()["message"]
    assert "codec" not in message and "surrogate" not in message
    assert "UTF-8" in message


# ---------------------------------------------------------------- B12 corpo lento
def test_slow_body_gets_408(ingest_client):
    svc, _ = ingest_client
    app = create_app(svc)
    sent: list[dict[str, Any]] = []

    async def main() -> None:
        first = True

        async def receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b'{"url":', "more_body": True}
            await asyncio.sleep(3600)  # o resto nunca chega
            raise AssertionError

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "PUT",
            "scheme": "http",
            "path": "/v1/webhooks/k:1",
            "raw_path": b"/v1/webhooks/k:1",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"authorization", f"Bearer {TOKEN}".encode()),
                (b"content-type", b"application/json"),
                (b"content-length", b"100"),
            ],
            "client": ("127.0.0.1", 1),
            "server": ("t", 80),
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=5)

    t0 = time.perf_counter()
    asyncio.run(main())
    assert time.perf_counter() - t0 < 2
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 408
    body = json.loads(
        b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    )
    assert body["error"] == "request_timeout"


def test_fast_body_is_unaffected(ingest_client):
    _, c = ingest_client
    r = c.put("/v1/webhooks/k:1", json=BODY, headers={"authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 201
