"""1.4.0, memória: reciclagem do processo (requisições, entregas, RSS) e gc.freeze (D-71)."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mensageiro import recycle
from mensageiro.api.app import create_app
from mensageiro.cli import _server_class
from mensageiro.config import Settings
from mensageiro.metrics import Metrics
from mensageiro.repository import PutRequest
from mensageiro.worker import Worker

from .conftest import ENC_KEY, TOKEN, make_settings, put

LINUX = Path("/proc/self/statm").exists()


@pytest.fixture
def settings_overrides() -> dict[str, object]:
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


# ---------------------------------------------------------------- configuração
def test_defaults_and_validation(tmp_path):
    s = make_settings("sqlite", tmp_path)
    assert (s.max_requests, s.max_requests_jitter) == (50_000, 10_000)
    assert (s.worker_max_deliveries, s.worker_max_deliveries_jitter) == (50_000, 10_000)
    assert s.max_rss_mib == 200 and s.gc_freeze is True
    assert recycle.enabled(s)
    off = make_settings("sqlite", tmp_path, max_requests=0, max_rss_mib=0)
    assert not recycle.enabled(off)
    assert recycle.enabled(make_settings("sqlite", tmp_path, max_requests=0))  # só o RSS
    for bad in ({"max_rss_mib": 10}, {"max_requests": -1}, {"worker_max_deliveries_jitter": -5}):
        with pytest.raises(ValidationError):
            make_settings("sqlite", tmp_path, **bad)


def test_settings_from_environment(monkeypatch):
    for name, value in {
        "MENSAGEIRO_MAX_REQUESTS": "200",
        "MENSAGEIRO_MAX_REQUESTS_JITTER": "50",
        "MENSAGEIRO_WORKER_MAX_DELIVERIES": "0",
        "MENSAGEIRO_MAX_RSS_MIB": "0",
        "MENSAGEIRO_GC_FREEZE": "false",
    }.items():
        monkeypatch.setenv(name, value)
    s = Settings()
    assert (s.max_requests, s.max_requests_jitter, s.worker_max_deliveries) == (200, 50, 0)
    assert s.max_rss_mib == 0 and s.gc_freeze is False


def test_jitter_range():
    assert recycle.with_jitter(0, 10_000) is None  # 0 desliga
    assert recycle.with_jitter(100, 0) == 100
    rng = random.Random(7)
    values = {recycle.with_jitter(100, 5, rng) for _ in range(500)}
    assert values == set(range(100, 106))  # de N a N + JITTER, os dois extremos incluídos


# ---------------------------------------------------------------- RSS
@pytest.mark.skipif(not LINUX, reason="/proc só no Linux")
def test_rss_reader_matches_proc_status():
    rss = recycle.read_rss_bytes()
    status = Path("/proc/self/status").read_text()
    vm_rss = int(re.search(r"VmRSS:\s+(\d+) kB", status).group(1)) * 1024  # type: ignore[union-attr]
    assert rss is not None and rss > 10 * 1024**2
    assert abs(rss - vm_rss) < 20 * 1024**2
    text = Metrics().registry.get_sample_value("mensageiro_process_rss_bytes")
    assert text is not None and text > 10 * 1024**2


def test_rss_reader_off_linux(monkeypatch):
    def no_proc(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("/proc/self/statm")

    monkeypatch.setattr("builtins.open", no_proc)
    assert recycle.read_rss_bytes() is None


class Triggered:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


def test_recycler_triggers_once_and_counts(tmp_path, caplog):
    metrics = Metrics()
    trigger = Triggered()
    rec = recycle.Recycler(make_settings("sqlite", tmp_path), metrics, trigger)
    with caplog.at_level(logging.INFO, logger="mensageiro.recycle"):
        assert rec.request("requests", "reciclando o processo após 10 requisições")
        assert not rec.request("rss", "de novo")  # já reciclando: nada
    assert trigger.calls == 1 and rec.reason == "requests"
    assert "reciclando o processo após 10 requisições" in caplog.text
    value = metrics.registry.get_sample_value("mensageiro_recycles_total", {"reason": "requests"})
    assert value == 1.0


def test_recycler_waits_while_blocked(tmp_path, caplog):
    trigger = Triggered()
    blocked: list[str | None] = ["banco fora"]
    rec = recycle.Recycler(make_settings("sqlite", tmp_path), None, trigger, lambda: blocked[0])
    with caplog.at_level(logging.WARNING, logger="mensageiro.recycle"):
        for _ in range(5):
            assert not rec.request("requests", "x")
    assert trigger.calls == 0 and rec.reason is None
    assert caplog.text.count("reciclagem adiada (requests): banco fora") == 1  # sem repetir
    blocked[0] = None
    assert rec.request("requests", "x") and trigger.calls == 1


def test_rss_ceiling(tmp_path, monkeypatch, caplog):
    trigger = Triggered()
    metrics = Metrics()
    rec = recycle.Recycler(make_settings("sqlite", tmp_path, max_rss_mib=100), metrics, trigger)
    rss = {"value": 90 * 1024**2}
    monkeypatch.setattr(recycle, "read_rss_bytes", lambda: rss["value"])
    rec.started -= recycle.RSS_MIN_UPTIME_SECONDS + 1
    assert not rec.check_rss()  # abaixo do teto
    rss["value"] = 150 * 1024**2
    rec.started = time.monotonic()
    assert not rec.check_rss()  # acabou de subir: espera RSS_MIN_UPTIME_SECONDS
    rec.started -= recycle.RSS_MIN_UPTIME_SECONDS + 1
    with caplog.at_level(logging.WARNING, logger="mensageiro.recycle"):
        assert rec.check_rss()
    assert trigger.calls == 1 and rec.reason == "rss"
    assert "RSS de 150 MiB acima de MAX_RSS_MIB (100 MiB)" in caplog.text
    assert metrics.registry.get_sample_value("mensageiro_recycles_total", {"reason": "rss"}) == 1

    off = recycle.Recycler(make_settings("sqlite", tmp_path, max_rss_mib=0), None, trigger)
    off.started -= 10_000
    assert not off.check_rss() and trigger.calls == 1


def test_rss_watch_thread(tmp_path, monkeypatch):
    trigger = Triggered()
    monkeypatch.setattr(recycle, "read_rss_bytes", lambda: 500 * 1024**2)
    monkeypatch.setattr(recycle, "RSS_MIN_UPTIME_SECONDS", 0.0)
    rec = recycle.Recycler(make_settings("sqlite", tmp_path, max_rss_mib=100), None, trigger)
    rec.start_rss_watch(interval=0.02)
    deadline = time.monotonic() + 3
    while trigger.calls == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert trigger.calls == 1 and rec.reason == "rss"
    assert rec._watch is not None
    rec._watch.join(timeout=1)
    assert not rec._watch.is_alive()  # a thread termina depois de disparar

    # Fora do Linux (sem /proc), não sobe thread nenhuma.
    monkeypatch.setattr(recycle, "read_rss_bytes", lambda: None)
    other = recycle.Recycler(make_settings("sqlite", tmp_path, max_rss_mib=100), None, trigger)
    other.start_rss_watch(interval=0.02)
    assert other._watch is None


# ---------------------------------------------------------------- servidor HTTP (filho)
class FakeAsyncServer:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def recycling_server(tmp_path: Path, hook: Any, max_requests: int) -> Any:
    config = uvicorn.Config(app=lambda *a: None)
    server = _server_class()(config, hook)
    server.servers = [FakeAsyncServer()]
    server.app_state = SimpleNamespace(close_connections=False)
    server.max_requests = max_requests
    server.recycler = recycle.Recycler(
        make_settings("sqlite", tmp_path), Metrics(), server.begin_recycle
    )
    return server


def test_server_recycles_after_max_requests_and_drains_connections(tmp_path, monkeypatch, caplog):
    from mensageiro import cli

    monkeypatch.setattr(cli, "RECYCLE_DRAIN_SECONDS", 0.2)
    hook_calls: list[int] = []
    server = recycling_server(tmp_path, lambda: hook_calls.append(1), max_requests=3)

    async def scenario() -> None:
        server.server_state.total_requests = 2
        assert await server.on_tick(1) is False and not hook_calls
        server.server_state.total_requests = 3
        server.server_state.connections.add(object())  # cliente com conexão aberta
        with caplog.at_level(logging.INFO, logger="mensageiro.recycle"):
            assert await server.on_tick(2) is False  # drenando: espera a conexão
        assert hook_calls == [1]  # o worker para de reservar já
        assert server.servers[0].closed  # não aceita mais (a porta fica com o pai)
        assert server.app_state.close_connections  # respostas com Connection: close
        server.server_state.connections.clear()  # o cliente fechou
        assert await server.on_tick(3) is True and server.should_exit
        # Conexão ociosa que não fecha: sai depois de RECYCLE_DRAIN_SECONDS.
        other = recycling_server(tmp_path, None, max_requests=1)
        other.server_state.total_requests = 1
        other.server_state.connections.add(object())
        assert await other.on_tick(1) is False
        await asyncio.sleep(0.25)
        assert await other.on_tick(2) is True

    asyncio.run(scenario())
    assert "reciclando o processo após 3 requisições" in caplog.text
    assert server.recycler.reason == "requests"


def test_server_signal_path_is_unchanged(tmp_path):
    hook_calls: list[int] = []
    server = recycling_server(tmp_path, lambda: hook_calls.append(1), max_requests=1000)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit and hook_calls == [1]

    async def tick() -> bool:
        return bool(await server.on_tick(1))

    assert asyncio.run(tick()) is True
    assert server.recycler.reason is None  # sinal não conta como reciclagem
    assert not server.servers[0].closed  # quem fecha é o shutdown do uvicorn, como antes


def test_connection_close_while_recycling(services):
    app = create_app(services)
    with TestClient(app, headers={"authorization": f"Bearer {TOKEN}"}) as c:
        assert "close" not in c.get("/health").headers.get("connection", "")
        app.state.close_connections = True
        r = c.put("/v1/webhooks/k:1", json={"url": "https://example.com/a", "payload": {}})
        assert r.status_code == 201 and r.headers["connection"] == "close"
        assert c.get("/health").headers["connection"] == "close"


def test_recycle_waits_for_the_database(services):
    app = create_app(services)
    blocker = app.state.recycle_blocker
    assert blocker() is None
    spool = services.spool
    assert spool is not None
    spool.append(PutRequest(key="k", url="https://example.com/a", payload={}), 1)
    assert "spool" in (blocker() or "")


def test_recycle_waits_after_an_ingest_failure(services, clock, monkeypatch):
    from mensageiro.spool import DatabaseUnavailable

    app = create_app(services)

    def down(*a: Any, **k: Any) -> Any:
        raise DatabaseUnavailable("travado")

    monkeypatch.setattr(services.repo, "put_many", down)
    spool = services.spool
    assert spool is not None
    with TestClient(app, headers={"authorization": f"Bearer {TOKEN}"}) as c:
        r = c.put("/v1/webhooks/k:1", json={"url": "https://example.com/a", "payload": {}})
        assert r.status_code == 202  # foi para o spool (D-04)
        assert "spool" in (app.state.recycle_blocker() or "")
        monkeypatch.setattr(type(spool), "pending", property(lambda self: 0))
        assert "ingestão" in (app.state.recycle_blocker() or "")
        clock.advance(61)
        assert app.state.recycle_blocker() is None


# ---------------------------------------------------------------- worker
def test_worker_recycles_after_max_deliveries_without_losing_results(services, repo, tmp_path):
    for i in range(6):
        put(repo, key=f"k:{i}")
    calls: list[int] = []
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        run_maintenance=False,
        max_deliveries=3,
    )
    worker.recycler = recycle.Recycler(
        make_settings("sqlite", tmp_path),
        services.metrics,
        lambda: (calls.append(1), worker.stop()),
    )

    async def main() -> None:
        await asyncio.wait_for(worker.run(), timeout=10)  # para sozinho

    asyncio.run(main())
    assert calls == [1] and worker.recycler.reason == "deliveries"
    assert worker.attempts_recorded >= 3
    # Nada se perdeu: o que foi enviado está gravado; o resto continua pendente.
    statuses = [repo.get(f"k:{i}")["status"] for i in range(6)]
    assert statuses.count("delivered") == worker.attempts_recorded
    assert all(s in ("delivered", "pending") for s in statuses)
    value = services.metrics.registry.get_sample_value(
        "mensageiro_recycles_total", {"reason": "deliveries"}
    )
    assert value == 1.0


def test_worker_in_serve_mode_does_not_count(services, repo):
    worker = Worker(services.repo, services.maintenance, services.metrics, mode="serve")
    assert worker.max_deliveries is None and worker.recycler is None


# ---------------------------------------------------------------- processos reais
def base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        **os.environ,
        "MENSAGEIRO_DATABASE_URL": f"sqlite:///{tmp_path / 'm.db'}",
        "MENSAGEIRO_DATA_DIR": str(tmp_path),
        "MENSAGEIRO_API_TOKENS": TOKEN,
        "MENSAGEIRO_ENCRYPTION_KEYS": ENC_KEY,
        "MENSAGEIRO_HOST": "127.0.0.1",
        "MENSAGEIRO_POLL_INTERVAL": "0.1",
        "MENSAGEIRO_BACKUP_INTERVAL_SECONDS": "0",
        "MENSAGEIRO_SHUTDOWN_GRACE_SECONDS": "3",
        **{f"MENSAGEIRO_{k}": v for k, v in extra.items()},
    }


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_supervisor_respawns_only_after_the_child_exits(tmp_path):
    """O filho novo só nasce depois que o anterior saiu; falha na partida encerra o supervisor."""
    log = tmp_path / "log"
    child = tmp_path / "child.py"
    child.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            from pathlib import Path
            log = Path({str(log)!r})
            runs = len(log.read_text().splitlines()) if log.exists() else 0
            with log.open("a") as f:
                f.write(f"start {{os.getpid()}}\\n")
            time.sleep(0.2)
            with log.open("a") as f:
                f.write(f"end {{os.getpid()}}\\n")
            sys.exit(0 if runs < 4 else 3)
            """
        )
    )
    code = recycle.supervise([sys.executable, str(child)])
    assert code == 3
    lines = [line.split() for line in log.read_text().splitlines()]
    assert [w[0] for w in lines] == ["start", "end"] * 3
    for (_, pid_a), (_, pid_b) in zip(lines[::2], lines[1::2], strict=True):
        assert pid_a == pid_b  # cada filho termina antes de o próximo começar
    assert len({w[1] for w in lines}) == 3


def test_supervisor_process_is_light_and_forwards_sigterm(tmp_path):
    """O supervisor real (``exec`` da CLI) fica leve e repassa o SIGTERM ao filho (D-69)."""
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "mensageiro", "serve"],
        env=base_env(tmp_path, PORT=str(port)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        status = Path(f"/proc/{proc.pid}/status")
        if status.exists():
            text = status.read_text()
            rss_kib = int(re.search(r"VmRSS:\s+(\d+) kB", text).group(1))  # type: ignore[union-attr]
            assert rss_kib < 25 * 1024, text  # sem pydantic, uvicorn nem a app
            cmdline = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
            assert b"mensageiro.recycle" in cmdline  # mesmo PID, agora o supervisor
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, out
    assert re.search(r"worker \S+ finalizado", out)
    assert "subindo outro" not in out


def test_serve_recycles_without_failed_requests(tmp_path):
    """Processo real: MAX_REQUESTS baixo, PUTs e GETs pela mesma porta durante as trocas.
    Nenhuma requisição falha (as novas esperam na fila do kernel) e tudo é entregue."""
    port = free_port()
    env = base_env(tmp_path, PORT=str(port), MAX_REQUESTS="25", MAX_REQUESTS_JITTER="5")
    proc = subprocess.Popen(
        [sys.executable, "-m", "mensageiro", "serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    auth = {"authorization": f"Bearer {TOKEN}"}
    statuses: list[int] = []
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        with httpx.Client(base_url=base, headers=auth, timeout=30) as c:
            for i in range(60):
                r = c.put(f"/v1/webhooks/k:{i}", json={"url": "test://ok", "payload": {"i": i}})
                statuses.append(r.status_code)
                statuses.append(c.get(f"/v1/webhooks/k:{i}").status_code)
                # O uvicorn confere o limite a cada ~0,1 s: sem pausa, uma rajada passa de 70
                # requisições por filho e as 3 reciclagens dependiam da velocidade da máquina.
                time.sleep(0.02)
            deadline = time.monotonic() + 20
            pending = None
            while time.monotonic() < deadline:
                pending = c.get("/v1/stats/summary").json()["pending"]["total"]
                if pending == 0:
                    break
                time.sleep(0.2)
            delivered = [c.get(f"/v1/webhooks/k:{i}").json()["status"] for i in range(60)]
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert set(statuses) <= {200, 201}, statuses
    assert pending == 0 and delivered == ["delivered"] * 60
    recycles = re.findall(r"reciclando o processo após \d+ requisições", out)
    assert len(recycles) >= 3, out
    assert len(re.findall(r"processo filho \[\d+\] reciclado; subindo outro", out)) >= 3
    assert proc.returncode == 0, out


def test_worker_mode_exits_cleanly_after_max_deliveries(tmp_path):
    from mensageiro.services import build_services

    settings = make_settings("sqlite", tmp_path, database_url=f"sqlite:///{tmp_path / 'm.db'}")
    services = build_services(settings)
    for i in range(8):
        put(services.repo, key=f"k:{i}", url="test://ok")
    services.db.dispose()
    env = base_env(tmp_path, WORKER_MAX_DELIVERIES="3", WORKER_MAX_DELIVERIES_JITTER="0")
    proc = subprocess.run(
        [sys.executable, "-m", "mensageiro", "worker"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out  # o Docker sobe outro (restart: unless-stopped)
    assert re.search(r"reciclando o processo após [3-9] entregas", out), out
    assert re.search(r"worker \S+ finalizado", out)


def test_demo_runs_without_recycling(monkeypatch, tmp_path):
    """A demo não vira supervisor (D-71): o exec levaria junto a thread que popula os dados."""
    from mensageiro import cli, demo

    seen: dict[str, object] = {}

    def fake_run_http(settings, run_worker):
        seen["max_requests"] = settings.max_requests
        seen["max_rss_mib"] = settings.max_rss_mib

    import os

    monkeypatch.setattr(os, "environ", os.environ.copy())  # a demo grava no ambiente
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MENSAGEIRO_MAX_REQUESTS", "50000")
    monkeypatch.setattr(cli, "_run_http", fake_run_http)
    monkeypatch.setattr(
        demo.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda self: None})()
    )
    demo.run_demo()
    assert seen == {"max_requests": 0, "max_rss_mib": 0}
