"""Falhas de verdade contra o serviço de verdade (D-86): processo morto, processo travado, disco
cheio, banco corrompido e destino fora do ar. Sem simulação: um ``mensageiro serve`` com o seu
supervisor, SQLite em arquivo e um destino HTTP local.

O disco cheio precisa de um volume pequeno: ``MENSAGEIRO_TEST_SMALL_DISK`` aponta para um já
montado (o CI monta um tmpfs); como root, o teste monta o seu.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from .conftest import BACKENDS, ENC_KEY

pytestmark = pytest.mark.skipif("sqlite" not in BACKENDS, reason="roda com o SQLite")
TOKEN = "t" * 40


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def until(check: Callable[[], Any], seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = check()
        except httpx.HTTPError:
            value = None
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"não aconteceu em {seconds:g}s")


class Receiver:
    """Destino: guarda a chave de cada entrega e responde ``status``."""

    def __init__(self) -> None:
        self.got: list[str] = []
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["content-length"]))
                status = outer.status
                if status == 200:
                    outer.got.append(self.headers["x-mensageiro-key"])
                self.send_response(status)
                self.send_header("content-length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/w"


class Service:
    def __init__(self, folder: Path, log: Path | None = None, **env: Any) -> None:
        self.folder = folder
        self.db = folder / "m.db"
        self.port = free_port()
        self.log = log or folder.parent / "servico.log"
        self.env = {
            "PATH": os.environ["PATH"],
            "MENSAGEIRO_API_TOKENS": TOKEN,
            "MENSAGEIRO_ENCRYPTION_KEYS": ENC_KEY,
            "MENSAGEIRO_DATA_DIR": str(folder),
            "MENSAGEIRO_DATABASE_URL": f"sqlite:///{self.db}",
            "MENSAGEIRO_HOST": "127.0.0.1",
            "MENSAGEIRO_PORT": str(self.port),
            "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS": "false",
            "MENSAGEIRO_WATCHDOG_SECONDS": "2",
            "MENSAGEIRO_STATS_CACHE_SECONDS": "0",
            "MENSAGEIRO_INGEST_DB_TIMEOUT_MS": "300",
            **{f"MENSAGEIRO_{k}": str(v) for k, v in env.items()},
        }
        self.process = self.start()

    def start(self) -> subprocess.Popen[bytes]:
        with self.log.open("ab") as out:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "mensageiro", "serve"],
                env=self.env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        until(lambda: self.get("/ready").status_code == 200)
        return self.process

    def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return httpx.request(
            method,
            f"http://127.0.0.1:{self.port}{path}",
            headers={"authorization": f"Bearer {TOKEN}"},
            timeout=10,
            trust_env=False,
            **kw,
        )

    def get(self, path: str) -> httpx.Response:
        return self.request("GET", path)

    def put(self, key: str, url: str, size: int = 1) -> int:
        """Código da resposta; 0 se a conexão caiu."""
        body = {"url": url, "payload": {"n": "x" * size}}
        try:
            return self.request("PUT", f"/v1/webhooks/{key}", json=body).status_code
        except httpx.HTTPError:
            return 0

    def child(self) -> int:
        path = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children")
        return int(until(lambda: path.read_text().split())[0])

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mensageiro", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def stop(self) -> int:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        try:
            return self.process.wait(40)
        except subprocess.TimeoutExpired:
            self.process.kill()
            raise


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    r = Receiver()
    yield r
    r.server.shutdown()


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Callable[..., Service]]:
    running: list[Service] = []

    def make(folder: Path | None = None, **env: Any) -> Service:
        folder = folder or tmp_path / "data"
        folder.mkdir(exist_ok=True)
        running.append(Service(folder, **env))
        return running[-1]

    yield make
    for s in running:
        s.stop()


def restarts(s: Service) -> list[str]:
    items = s.get("/v1/audit?action=process_restart").json()["items"]
    return [i["note"] for i in items]


def test_killed_process_loses_nothing(service, receiver):
    s = service()
    accepted: list[str] = []
    stop = threading.Event()

    def send(n: int) -> None:
        i = 0
        while not stop.is_set():
            key = f"k{n}:{i}"
            if s.put(key, receiver.url) in (200, 201, 202):
                accepted.append(key)
            i += 1

    threads = [threading.Thread(target=send, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    until(lambda: len(accepted) > 100)
    first = s.child()
    os.kill(first, signal.SIGKILL)
    until(lambda: s.get("/ready").status_code == 200 and s.child() != first)
    before = len(accepted)
    until(lambda: len(accepted) > before + 50)
    stop.set()
    for t in threads:
        t.join()
    # As reservadas pelo processo morto voltam quando a reserva vence (timeout + margem).
    until(lambda: set(accepted) <= set(receiver.got), 60)
    assert restarts(s) == ["código -9"]


def test_frozen_process_is_replaced(service, receiver):
    """Na 1.16.0, 45 s depois de travar o serviço continuava sem responder."""
    s = service()
    frozen = s.child()
    os.kill(frozen, signal.SIGSTOP)
    started = time.monotonic()
    until(lambda: s.child() != frozen and s.get("/ready").status_code == 200, 40)
    assert time.monotonic() - started < 20
    assert not Path(f"/proc/{frozen}").exists()
    assert restarts(s) == ["travado"]
    assert s.put("depois", receiver.url) == 201
    until(lambda: "depois" in receiver.got)
    assert s.stop() == 0  # e o desligamento normal continua limpo


def test_idle_and_busy_process_is_not_mistaken_for_frozen(service, receiver):
    s = service()
    child = s.child()
    deadline = time.monotonic() + 5  # mais que o dobro do limite do vigia
    n = 0
    while time.monotonic() < deadline:
        s.put(f"b:{n}", receiver.url, size=50_000)
        n += 1
        if n > 40:
            time.sleep(0.2)
    assert s.child() == child and restarts(s) == []


@pytest.fixture
def small_disk(tmp_path: Path) -> Iterator[Path]:
    given = os.environ.get("MENSAGEIRO_TEST_SMALL_DISK")
    if given:
        folder = Path(given) / "teste"
        folder.mkdir()
        yield folder
        shutil.rmtree(folder)
        return
    if os.geteuid() != 0:
        pytest.skip("sem volume pequeno (MENSAGEIRO_TEST_SMALL_DISK) e sem root para montar um")
    mount = tmp_path / "disco"
    mount.mkdir()
    done = subprocess.run(
        ["mount", "-t", "tmpfs", "-o", "size=16m", "tmpfs", str(mount)],
        capture_output=True,
        check=False,
    )
    if done.returncode:
        pytest.skip("não foi possível montar o volume pequeno")
    try:
        yield mount
    finally:
        subprocess.run(["umount", str(mount)], check=True)


def test_full_disk_refuses_clearly_and_recovers(small_disk, tmp_path, receiver):
    """Na 1.16.0: erro 500 e, mesmo com espaço de novo, o spool só voltava ao reiniciar."""
    folder = small_disk / "data"
    folder.mkdir()
    s = Service(folder, log=tmp_path / "servico.log")
    try:
        assert s.put("antes", receiver.url) == 201
        until(lambda: "antes" in receiver.got)
        filler = small_disk / "lixo"
        with filler.open("wb", buffering=0) as f:
            try:
                while True:
                    f.write(b"0" * 4096)
            except OSError:
                pass
        codes = [s.put(f"cheio:{i}", receiver.url, size=20_000) for i in range(8)]
        assert codes[-1] == 503 and set(codes) <= {201, 202, 503}, codes
        refused = s.request(
            "PUT", "/v1/webhooks/x", json={"url": receiver.url, "payload": {"n": "x" * 20_000}}
        )
        assert refused.json()["retryable"] is True and refused.headers["retry-after"]
        assert "disk_low" in {a["id"] for a in s.get("/v1/alerts").json()["alerts"]}

        filler.unlink()
        until(lambda: s.put("depois", receiver.url) in (200, 201))
        # O spool também voltou: com o banco travado por outro processo, os pedidos entram nele.
        lock = sqlite3.connect(s.db, isolation_level=None)
        lock.execute("BEGIN IMMEDIATE")
        assert [s.put(f"spool:{i}", receiver.url) for i in range(3)] == [202] * 3
        lock.execute("ROLLBACK")
        lock.close()
        accepted = {f"cheio:{i}" for i, c in enumerate(codes) if c != 503}
        want = accepted | {"depois", "spool:0", "spool:1", "spool:2"}
        until(lambda: want <= set(receiver.got), 60)
        assert restarts(s) == []  # sem reiniciar
    finally:
        s.stop()


def test_corrupted_database_is_reported_and_restored(service, receiver):
    s = service(BACKUP_INTERVAL_SECONDS=86_400)
    receiver.status = 503
    for i in range(40):
        assert s.put(f"k:{i}", receiver.url, size=3000) == 201
    s.stop()
    backup = s.cli("backup", str(s.folder / "backup" / "mensageiro-20991231-000000.db"))
    assert backup.returncode == 0, backup.stderr

    conn = sqlite3.connect(s.db)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # sem isto o -wal ainda teria tudo
    conn.close()
    data = bytearray(s.db.read_bytes())
    data[8192:] = b"\xa5" * (len(data) - 8192)
    s.db.write_bytes(data)
    refused = subprocess.run(
        [sys.executable, "-m", "mensageiro", "serve"],
        env=s.env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    said = refused.stdout + refused.stderr
    assert refused.returncode, said
    assert "corrompido" in said and "mensageiro restore" in said and "Traceback" not in said

    done = s.cli("restore", "--sim")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["webhooks"] == 40
    s.start()
    receiver.status = 200
    assert s.request("POST", "/v1/bulk/retry?status=pending").status_code == 200
    until(lambda: {f"k:{i}" for i in range(40)} <= set(receiver.got), 60)


def test_deliveries_resume_when_the_destination_returns(service, receiver):
    """Queda longa: as chaves já marcaram a próxima tentativa para horas depois."""
    s = service()
    receiver.status = 503
    for i in range(30):
        assert s.put(f"k:{i}", receiver.url) == 201
    until(lambda: s.get("/v1/webhooks/k:0").json()["explanation"]["code"] == "destination_failing")
    with sqlite3.connect(s.db, timeout=10) as conn:
        conn.execute(
            "UPDATE webhooks SET attempts = 5, last_status_code = 503, last_error = 'HTTP 503', "
            "next_attempt_at = next_attempt_at + 21600000"
        )
    conn.close()
    receiver.status = 200
    assert s.put("nova", receiver.url) == 201
    s.request("POST", "/v1/webhooks/nova/retry")
    until(lambda: {f"k:{i}" for i in range(30)} <= set(receiver.got), 40)
    assert "voltou" in s.log.read_text()
