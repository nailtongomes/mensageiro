"""Benchmark reproduzível do mensageiro.

Sobe o serviço real (subprocesso ``mensageiro``), um receptor controlado e um gerador de
carga, tudo em loopback. Cada cenário começa com banco limpo.

    uv run python -m bench.run --backend sqlite --profile smoke --out resultado.json
    uv run python -m bench.run --backend postgres --profile full --out pg.json
    uv run python -m bench.run --profile soak --soak-minutes 30 --out soak.json   # memória

Limites de segurança: só aceita alvos em 127.0.0.1, cada cenário tem teto de requisições
e de duração, e o processo aborta o cenário que estourar o prazo.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil
from cryptography.fernet import Fernet

from bench.rawhttp import RawConnection

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "bench-token"
API_PORT = 18500
RX_PORT = 18501
FAST = f"http://127.0.0.1:{RX_PORT}/fast"
MAX_REQUESTS_PER_SCENARIO = 200_000
MAX_SCENARIO_SECONDS = 900
# Soak de memória (D-71): amostra do RSS do serviço a cada 10 s; os 2 primeiros minutos são
# aquecimento (caches, pool, páginas do SQLite) e ficam fora da inclinação.
SOAK_SAMPLE_SECONDS = 10.0
SOAK_WARMUP_SECONDS = 120.0


@dataclass(frozen=True)
class Profile:
    concurrency: int
    ingest: int
    overwrite_total: int
    overwrite_keys: int
    backlog: int
    slow_keys: int
    fast_keys: int
    slow_delay: float
    error_keys: int
    error_seconds: float
    outage_keys: int
    prune_requests: int
    restart_keys: int
    locked_requests: int
    lock_seconds: float
    burst: int
    burst_concurrency: int


PROFILES = {
    "smoke": Profile(
        concurrency=32,
        ingest=2_000,
        overwrite_total=2_000,
        overwrite_keys=20,
        backlog=2_000,
        slow_keys=40,
        fast_keys=300,
        slow_delay=2.0,
        error_keys=50,
        error_seconds=15,
        outage_keys=500,
        prune_requests=3_000,
        restart_keys=300,
        locked_requests=3_000,
        lock_seconds=5,
        burst=1_000,
        burst_concurrency=256,
    ),
    "full": Profile(
        concurrency=64,
        ingest=20_000,
        overwrite_total=20_000,
        overwrite_keys=100,
        backlog=20_000,
        slow_keys=200,
        fast_keys=3_000,
        slow_delay=2.0,
        error_keys=500,
        error_seconds=60,
        outage_keys=5_000,
        prune_requests=30_000,
        restart_keys=2_000,
        locked_requests=20_000,
        lock_seconds=10,
        burst=5_000,
        burst_concurrency=512,
    ),
}


# Soak: só o cenário soak_memory (fora do smoke do CI); os outros campos não são usados.
PROFILES["soak"] = PROFILES["smoke"]


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, max(0, round(p * (len(values) - 1))))]


def summary(values: list[float], scale: float = 1.0) -> dict[str, float | None]:
    def f(v: float | None) -> float | None:
        return None if v is None else round(v * scale, 2)

    return {
        "p50": f(pct(values, 0.5)),
        "p95": f(pct(values, 0.95)),
        "p99": f(pct(values, 0.99)),
        "max": f(max(values) if values else None),
    }


class Sampler:
    """CPU e RSS dos processos durante o cenário.

    CPU = tempo de CPU acumulado (user + system, do kernel) de cada processo e seus filhos,
    dividido pelo tempo de parede em que foi observado: robusto, ao contrário de amostrar
    percentuais curtos. 100% = um núcleo inteiro.
    """

    def __init__(self, interval: float = 0.5) -> None:
        self.interval = interval
        self.pids: dict[str, list[int]] = {}
        self.no_children: set[str] = set()
        self.rss: dict[str, list[float]] = {}
        # PSS (Linux): com o supervisor da 1.4.0 (D-71), pai e filho dividem as páginas do fork;
        # somar o RSS dos dois conta essas páginas duas vezes. Só para o serviço.
        self.pss: dict[str, list[float]] = {}
        # pid -> (nome, cpu inicial, instante inicial, cpu final, instante final)
        self._cpu: dict[int, list[Any]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def watch(self, name: str, pids: list[int], children: bool = True) -> None:
        self.pids[name] = pids
        if not children:
            self.no_children.add(name)

    def start(self) -> None:
        self.rss = {}
        self.pss = {}
        self._cpu = {}
        self._stop.clear()

        def cpu_seconds(proc: psutil.Process) -> float:
            t = proc.cpu_times()
            return float(t.user + t.system)

        def sample() -> None:
            now = time.monotonic()
            for name, pids in list(self.pids.items()):
                rss = pss = 0.0
                seen: set[int] = set()
                for pid in pids:
                    try:
                        root = psutil.Process(pid)
                        group = [root]
                        if name not in self.no_children:
                            group += root.children(recursive=True)
                    except psutil.Error:
                        continue
                    for proc in group:
                        if proc.pid in seen:
                            continue
                        seen.add(proc.pid)
                        with contextlib.suppress(psutil.Error):
                            used = cpu_seconds(proc)
                            rss += proc.memory_info().rss
                            if name == "service":
                                with contextlib.suppress(psutil.Error, AttributeError):
                                    pss += proc.memory_full_info().pss
                            entry = self._cpu.get(proc.pid)
                            if entry is None:
                                self._cpu[proc.pid] = [name, used, now, used, now]
                            else:
                                entry[3], entry[4] = used, now
                if seen:
                    self.rss.setdefault(name, []).append(rss / 1024**2)
                    if pss:
                        self.pss.setdefault(name, []).append(pss / 1024**2)

        def loop() -> None:
            sample()
            while not self._stop.wait(self.interval):
                sample()
            sample()

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        self._t0 = time.monotonic()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join()
        wall = max(time.monotonic() - self._t0, 1e-6)
        cpu: dict[str, float] = {}
        for name, first, _t1, last, _t2 in self._cpu.values():
            cpu[name] = cpu.get(name, 0.0) + (last - first)
        names = set(self.rss) | set(cpu)
        return {
            name: {
                "cpu_avg_pct": round(cpu.get(name, 0.0) / wall * 100, 1),
                "rss_max_mib": round(max(self.rss[name]), 1) if self.rss.get(name) else None,
                **({"pss_max_mib": round(max(self.pss[name]), 1)} if self.pss.get(name) else {}),
            }
            for name in names
        }


class Bench:
    def __init__(
        self,
        backend: str,
        profile: Profile,
        pg_url: str,
        workdir: Path,
        topology: str = "serve",
        api_workers: int = 3,
        workers: int = 2,
        soak_minutes: float | None = None,
        soak_rate: float = 20.0,
    ) -> None:
        self.backend = backend
        self.soak_minutes = soak_minutes
        self.soak_rate = soak_rate
        self.topology = topology
        self.api_workers = api_workers
        self.workers = workers
        self.procs: list[subprocess.Popen[bytes]] = []
        self.profile = profile
        self.pg_url = pg_url
        self.workdir = workdir
        self.enc_key = Fernet.generate_key().decode()
        self.service: subprocess.Popen[bytes] | None = None
        self.receiver: subprocess.Popen[bytes] | None = None
        self.sampler = Sampler()
        self.sampler.watch("load_generator", [os.getpid()], children=False)

    # -------------------------------------------------------------- processos
    @property
    def db_url(self) -> str:
        if self.backend == "sqlite":
            return f"sqlite:///{self.workdir / 'bench.db'}"
        return self.pg_url

    def reset_db(self) -> None:
        for f in (self.workdir / "spool").glob("spool-*"):
            f.unlink(missing_ok=True)
        if self.backend == "sqlite":
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    (self.workdir / f"bench.db{suffix}").unlink()
            return
        from sqlalchemy import create_engine, text

        engine = create_engine(self.pg_url)
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        engine.dispose()

    def db_size(self) -> int:
        if self.backend == "sqlite":
            return sum(
                (self.workdir / f"bench.db{s}").stat().st_size
                for s in ("", "-wal", "-shm")
                if (self.workdir / f"bench.db{s}").exists()
            )
        from sqlalchemy import create_engine, text

        engine = create_engine(self.pg_url)
        with engine.connect() as conn:
            size = int(
                conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            )
        engine.dispose()
        return size

    def _env(self, **env: Any) -> dict[str, str]:
        full_env = {
            **os.environ,
            "MENSAGEIRO_DATABASE_URL": self.db_url,
            "MENSAGEIRO_DATA_DIR": str(self.workdir),
            "MENSAGEIRO_API_TOKENS": TOKEN,
            "MENSAGEIRO_ENCRYPTION_KEYS": self.enc_key,
            "MENSAGEIRO_HOST": "127.0.0.1",
            "MENSAGEIRO_PORT": str(API_PORT),
            "MENSAGEIRO_LOG_LEVEL": "warning",
            "MENSAGEIRO_CONCURRENCY": "64",
            "MENSAGEIRO_PER_HOST_CONCURRENCY": "32",
            "MENSAGEIRO_POLL_INTERVAL": "0.2",
            "MENSAGEIRO_DB_POOL_SIZE": "20",
            "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS": "false",  # receptor em 127.0.0.1 (D-57)
            # O fim da drenagem é medido consultando /v1/stats/summary: com o cache (1.3.0), a
            # medida atrasaria até 5 s. Versões sem a opção ignoram a variável.
            "MENSAGEIRO_STATS_CACHE_SECONDS": "0",
        }
        full_env.update({f"MENSAGEIRO_{k.upper()}": str(v) for k, v in env.items()})
        return full_env

    def _spawn(self, mode: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
        # Sessão própria: parar ou matar o grupo inteiro inclui os processos filhos da API
        # multiprocesso (senão eles sobrevivem segurando a porta e o cenário mede o processo
        # errado).
        proc = subprocess.Popen(
            [sys.executable, "-m", "mensageiro", mode],
            env=env,
            cwd=self.workdir,
            start_new_session=True,
        )
        self.procs.append(proc)
        return proc

    @staticmethod
    def _port_in_use(port: int) -> bool:
        import socket

        with socket.socket() as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def start_service(self, mode: str = "serve", **env: Any) -> None:
        """mode: serve | api. Na topologia split, "serve" vira API multiprocesso + workers."""
        if self._port_in_use(API_PORT):
            raise RuntimeError(f"porta {API_PORT} ocupada por outro processo: abortando")
        self.procs = []
        if mode == "serve" and self.topology == "split":
            api_env = self._env(api_workers=self.api_workers, **env)
            self._spawn("api", api_env)
            self._wait_http(f"http://127.0.0.1:{API_PORT}/ready", "serviço")
            for _ in range(self.workers):
                self._spawn("worker", self._env(**env))
        else:
            self._spawn(mode, self._env(**env))
            self._wait_http(f"http://127.0.0.1:{API_PORT}/ready", "serviço")
        self.service = self.procs[0]
        self.sampler.watch("service", [p.pid for p in self.procs])

    def stop_service(self, kill: bool = False) -> None:
        sig = signal.SIGKILL if kill else signal.SIGTERM
        for proc in self.procs:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, sig)
        for proc in self.procs:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            # Garante que nenhum filho do grupo sobreviveu.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        deadline = time.time() + 15
        while self._port_in_use(API_PORT) and time.time() < deadline:
            time.sleep(0.1)
        self.procs = []
        self.service = None

    def start_receiver(self) -> None:
        self.receiver = subprocess.Popen(
            [sys.executable, "-m", "bench.receiver", "--port", str(RX_PORT)], cwd=ROOT
        )
        self.sampler.watch("receiver", [self.receiver.pid])
        self._wait_http(f"http://127.0.0.1:{RX_PORT}/__count", "receptor")

    def stop_receiver(self) -> None:
        if self.receiver:
            self.receiver.terminate()
            try:
                self.receiver.wait(timeout=3)
            except subprocess.TimeoutExpired:  # conexões /hang seguram o desligamento
                self.receiver.kill()
                self.receiver.wait()
            self.receiver = None

    def _wait_http(self, url: str, what: str) -> None:
        deadline = time.time() + 60
        while time.time() < deadline:
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(url, timeout=2).status_code == 200:
                    return
            time.sleep(0.2)
        raise RuntimeError(f"{what} não respondeu")

    # -------------------------------------------------------------- consultas
    def api(self, method: str, path: str, **kw: Any) -> Any:
        r = httpx.request(
            method,
            f"http://127.0.0.1:{API_PORT}{path}",
            headers={"authorization": f"Bearer {TOKEN}"},
            timeout=30,
            **kw,
        )
        r.raise_for_status()
        return r.json()

    def rx(self, path: str) -> Any:
        return httpx.get(f"http://127.0.0.1:{RX_PORT}{path}", timeout=60).json()

    def wait_drained(self, timeout: float, expect_pending: int = 0) -> float | None:
        start = time.time()
        while time.time() - start < timeout:
            s = self.api("GET", "/v1/stats/summary")
            if s["pending"]["total"] <= expect_pending:
                return time.time() - start
            time.sleep(0.25)
        return None

    # -------------------------------------------------------------- carga
    async def load(
        self,
        n: int,
        make: Callable[[int], tuple[str, dict[str, Any]]],
        concurrency: int | None = None,
        ordered_per_key: bool = False,
    ) -> dict[str, Any]:
        """Envia ``n`` PUTs com um cliente HTTP enxuto (o gerador não pode ser o gargalo).

        ``ordered_per_key``: a versão seguinte de uma chave só é enviada depois da resposta da
        anterior, como faz um cliente real que publica versões em ordem. Sem isso, com muitos
        clientes simultâneos, a versão N+1 pode chegar antes da N e a N é recusada (409), o
        comportamento correto, mas que mede a corrida do gerador e não o serviço.
        """
        if n > MAX_REQUESTS_PER_SCENARIO:
            raise ValueError("limite de segurança de requisições excedido")
        concurrency = concurrency or self.profile.concurrency
        latencies: list[float] = []
        errors: dict[str, int] = {}
        acks: dict[str, tuple[int, float]] = {}
        changed = 0
        spooled = 0
        counter = iter(range(n))
        last_sent: dict[str, asyncio.Future[None]] = {}

        async def worker() -> None:
            conn = RawConnection("127.0.0.1", API_PORT, {"authorization": f"Bearer {TOKEN}"})
            try:
                for i in counter:
                    key, body = make(i)
                    done: asyncio.Future[None] | None = None
                    if ordered_per_key:
                        prev = last_sent.get(key)
                        done = asyncio.get_running_loop().create_future()
                        last_sent[key] = done
                        if prev is not None:
                            await prev
                    try:
                        await send(conn, key, body)
                    finally:
                        if done is not None:
                            done.set_result(None)
            finally:
                await conn.close()

        async def send(conn: RawConnection, key: str, body: dict[str, Any]) -> None:
            nonlocal changed, spooled
            sent_at = time.time()
            t0 = time.perf_counter()
            try:
                status, data = await conn.request("PUT", f"/v1/webhooks/{key}", body)
            except (OSError, asyncio.IncompleteReadError) as exc:
                errors[type(exc).__name__] = errors.get(type(exc).__name__, 0) + 1
                return
            latencies.append(time.perf_counter() - t0)
            if status in (200, 201):
                if data["changed"]:
                    changed += 1
                    prev = acks.get(key)
                    if prev is None or data["revision"] > prev[0]:
                        acks[key] = (data["revision"], sent_at)
            elif status == 202:  # aceito pelo spool local (banco principal indisponível)
                spooled += 1
            else:
                errors[str(status)] = errors.get(str(status), 0) + 1

        t0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - t0
        return {
            "requests": n,
            "seconds": round(elapsed, 2),
            "requests_per_second": round(n / elapsed, 1),
            "latency_ms": summary(latencies, 1000),
            "errors": errors,
            "changed": changed,
            "spooled": spooled,
            "_acks": acks,
        }

    def delivery_lags(self, acks: dict[str, tuple[int, float]]) -> dict[str, Any]:
        """Atraso entre o envio do PUT e a primeira chegada 200 da revisão final de cada chave.

        Medido a partir do envio (e não da resposta) porque a entrega pode chegar ao destino
        antes de a resposta do PUT chegar ao cliente.
        """
        stats = self.rx("/__stats")
        first_ok: dict[tuple[str, int], float] = {}
        per_message: dict[str, int] = {}
        for key, rev, msg, ts, status in stats["arrivals"]:
            if status == 200:
                first_ok.setdefault((key, rev), ts)
                per_message[msg] = per_message.get(msg, 0) + 1
        lags = [first_ok[(k, rev)] - t for k, (rev, t) in acks.items() if (k, rev) in first_ok]
        return {
            "delivered_keys": len(lags),
            "receiver_requests": len(stats["arrivals"]),
            "duplicate_messages": sum(1 for c in per_message.values() if c > 1),
            "lag_ms": summary(lags, 1000),
            "counts": stats["counts"],
        }

    # -------------------------------------------------------------- cenários
    def fresh(self, mode: str = "serve", **env: Any) -> None:
        self.stop_service()
        self.reset_db()
        self.rx("/__reset") if self.receiver else None
        self.start_service(mode, **env)

    async def scenario(
        self, name: str, fn: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        print(f"[{self.backend}] cenário {name}...", flush=True)
        if self.receiver is None:
            self.start_receiver()
        size0 = None
        self.sampler.start()
        t0 = time.time()
        try:
            limit = MAX_SCENARIO_SECONDS
            if self.soak_minutes is not None:
                limit = max(limit, self.soak_minutes * 60 + 600)
            result = await asyncio.wait_for(fn(), timeout=limit)
        except TimeoutError:
            result = {"error": "cenário excedeu o tempo máximo"}
        resources = self.sampler.stop()
        result["resources"] = resources
        result["wall_seconds"] = round(time.time() - t0, 1)
        with contextlib.suppress(Exception):
            size0 = self.db_size()
        result["db_size_mib"] = round(size0 / 1024**2, 2) if size0 is not None else None
        result.pop("_acks", None)
        if "ingest" in result:
            result["ingest"].pop("_acks", None)
        print(
            json.dumps({k: v for k, v in result.items() if k != "resources"}, default=str)[:400],
            flush=True,
        )
        return result

    async def s_supervision(self) -> dict[str, Any]:
        return await self.s_ingest(supervise=True)

    async def s_ingest(self, supervise: bool = False) -> dict[str, Any]:
        self.fresh()
        size_before = self.db_size()
        statuses: dict[str, int] = {}
        durations: list[float] = []
        if supervise:
            key = self.api("POST", "/v1/supervisors", json={"name": "bench", "source_id": 1})[
                "token"
            ]
        load = asyncio.create_task(
            self.load(
                self.profile.ingest,
                lambda i: (
                    f"ing:{i}",
                    {
                        "url": FAST,
                        "payload": {"order_id": i, "task_status": "pendente"},
                        "source_version": 1,
                        "labels": {"user_id": str(i % 100)},
                    },
                ),
            )
        )
        if supervise:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{API_PORT}",
                headers={"authorization": f"Bearer {key}"},
                timeout=15,
                trust_env=False,
            ) as client:
                while not load.done():
                    start = time.perf_counter()
                    try:
                        response = await client.get("/v1/operations/applications/1")
                        status = str(response.status_code)
                    except httpx.HTTPError:
                        status = "network_error"
                    durations.append(time.perf_counter() - start)
                    statuses[status] = statuses.get(status, 0) + 1
                    await asyncio.wait({load}, timeout=2)
        ing = await load
        if supervise:
            ing["supervision"] = {"statuses": statuses, "latency_ms": summary(durations, 1000)}
        drain = self.wait_drained(300)
        out = {
            "ingest": ing,
            "drain_after_ingest_seconds": drain,
            "db_growth_mib": round((self.db_size() - size_before) / 1024**2, 2),
        }
        out.update(self.delivery_lags(ing.pop("_acks")))
        return out

    async def s_overwrite(self) -> dict[str, Any]:
        self.fresh()
        k = self.profile.overwrite_keys
        statuses = ["pendente", "executando", "falha", "executando", "entregue"]
        ing = await self.load(
            self.profile.overwrite_total,
            lambda i: (
                f"ow:{i % k}",
                {
                    "url": FAST,
                    "payload": {
                        "order_id": i % k,
                        "task_status": statuses[(i // k) % 5],
                        "seq": i // k,
                    },
                    "source_version": i // k + 1,
                },
            ),
            ordered_per_key=True,
        )
        drain = self.wait_drained(300)
        out = {"ingest": ing, "drain_seconds": drain}
        lag = self.delivery_lags(ing.pop("_acks"))
        out.update(lag)
        out["revisions_created"] = ing["changed"]
        out["sent_per_revision"] = round(lag["receiver_requests"] / max(1, ing["changed"]), 3)
        # todas as chaves devem terminar na revisão final
        final_ok = 0
        for i in range(k):
            s = self.api("GET", f"/v1/webhooks/ow:{i}", params={"attempts": 0})
            final_ok += int(
                s["status"] == "delivered"
                and s["source_version"] == (self.profile.overwrite_total - 1 - i) // k + 1
            )
        out["keys_final_state_delivered"] = f"{final_ok}/{k}"
        return out

    async def s_delivery_fast(self) -> dict[str, Any]:
        self.fresh(mode="api")
        ing = await self.load(
            self.profile.backlog,
            lambda i: (
                f"bk:{i}",
                {"url": FAST, "payload": {"order_id": i, "task_status": "entregue"}},
            ),
        )
        self.stop_service()
        self.rx("/__reset")
        t0 = time.time()
        self.start_service("serve")
        ready = time.time()
        drain = self.wait_drained(600)
        total = time.time() - ready if drain is not None else None
        n = self.profile.backlog
        out: dict[str, Any] = {
            "backlog": n,
            "ingest_requests_per_second": ing["requests_per_second"],
            "startup_seconds": round(ready - t0, 2),
            "drain_seconds": round(total, 2) if total else None,
            "deliveries_per_second": round(n / total, 1) if total else None,
        }
        lag = self.delivery_lags({})
        out["receiver_requests"] = lag["receiver_requests"]
        out["duplicate_messages"] = lag["duplicate_messages"]
        return out

    async def s_slow(self) -> dict[str, Any]:
        self.fresh(per_host_concurrency=8)
        slow_url = f"http://localhost:{RX_PORT}/slow?d={self.profile.slow_delay}"
        p = self.profile
        slow = await self.load(
            p.slow_keys, lambda i: (f"slow:{i}", {"url": slow_url, "payload": {"i": i}})
        )
        t_fast = time.time()
        fast = await self.load(
            p.fast_keys, lambda i: (f"fast:{i}", {"url": FAST, "payload": {"i": i}})
        )
        # espera só os rápidos
        while self.rx("/__count")["ok_keys"] < p.fast_keys and time.time() - t_fast < 120:
            await asyncio.sleep(0.1)
        fast_done = time.time() - t_fast
        drain = self.wait_drained(600)
        lag_fast = self.delivery_lags(fast.pop("_acks"))
        lag_slow = self.delivery_lags(slow.pop("_acks"))
        return {
            "slow_keys": p.slow_keys,
            "slow_delay_seconds": p.slow_delay,
            "per_host_concurrency": 8,
            "fast_keys": p.fast_keys,
            "fast_all_delivered_seconds": round(fast_done, 2),
            "fast_lag_ms": lag_fast["lag_ms"],
            "slow_lag_ms": lag_slow["lag_ms"],
            "slow_expected_drain_seconds": round(p.slow_keys / 8 * p.slow_delay, 1),
            "total_drain_seconds": drain,
        }

    async def s_errors(self) -> dict[str, Any]:
        self.fresh()
        p = self.profile
        policy = {"timeout_seconds": 1, "retry_schedule": [2]}
        await self.load(
            p.error_keys,
            lambda i: (
                f"err:{i}",
                {"url": f"http://127.0.0.1:{RX_PORT}/err", "payload": {"i": i}, "delivery": policy},
            ),
        )
        await self.load(
            p.error_keys,
            lambda i: (
                f"hang:{i}",
                {
                    "url": f"http://127.0.0.1:{RX_PORT}/hang",
                    "payload": {"i": i},
                    "delivery": policy,
                },
            ),
        )
        await asyncio.sleep(p.error_seconds / 2)
        # Tráfego saudável para OUTRO destino no meio da tempestade de erros: mede o isolamento
        # entre destinos (o limite por destino segura os envios que travam em 127.0.0.1).
        healthy = f"http://localhost:{RX_PORT}/fast"
        probe = await self.load(
            500, lambda i: (f"probe:{i}", {"url": healthy, "payload": {"i": i}})
        )
        while self.rx("/__count")["ok_keys"] < 500:
            await asyncio.sleep(0.1)
        await asyncio.sleep(p.error_seconds / 2)
        s = self.api("GET", "/v1/stats/summary", params={"window": 3600})
        lag = self.delivery_lags(probe.pop("_acks"))
        alerts = self.api("GET", "/v1/alerts")
        return {
            "failing_keys": 2 * p.error_keys,
            "observed_seconds": p.error_seconds,
            "attempts": s["window"]["attempts"],
            "attempts_failed": s["window"]["attempts_failed"],
            "pending_after": s["pending"]["total"],
            "max_attempts_per_key": s["pending"]["max_attempts"],
            "healthy_probe_put_latency_ms": probe["latency_ms"],
            "healthy_probe_lag_ms": lag["lag_ms"],
            "alerts": [a["id"] for a in alerts["alerts"]],
        }

    async def s_outage(self) -> dict[str, Any]:
        self.fresh()
        self.stop_receiver()
        n = self.profile.outage_keys
        await self.load(n, lambda i: (f"out:{i}", {"url": FAST, "payload": {"i": i}}))
        t0 = time.time()
        # Desde a D-72, o destino fora recebe um envio por vez: a primeira falha o degrada e as
        # outras chaves esperam o recuo dele, sem gastar tentativa.
        while time.time() - t0 < 120:
            s = self.api("GET", "/v1/stats/summary")
            if s["pending"]["retrying"] >= 1:
                break
            await asyncio.sleep(0.25)
        first_fail_seconds = time.time() - t0
        self.start_receiver()
        t_up = time.time()
        bulk = self.api("POST", "/v1/bulk/retry", params={"host": "127.0.0.1"})
        drain = self.wait_drained(600)
        return {
            "keys": n,
            "first_failure_seconds": round(first_fail_seconds, 2),
            "bulk_retry_updated": bulk["updated"],
            "drain_after_recovery_seconds": round(time.time() - t_up, 2) if drain else None,
            "deliveries_per_second_after_recovery": round(n / (time.time() - t_up), 1)
            if drain
            else None,
            "note": "sem bulk retry, a drenagem natural espera o próximo degrau do backoff",
        }

    async def s_prune(self) -> dict[str, Any]:
        self.fresh(
            terminal_retention_seconds=2,  # nome antigo (base anterior a 0002)
            retention_delivered_seconds=2,
            retention_failed_seconds=2,
            attempt_retention_seconds=2,
            dedup_window_seconds=5,
            maintenance_interval=1,
            sqlite_checkpoint_interval=5,
        )
        sizes: list[float] = []
        stop = asyncio.Event()

        async def watch_size() -> None:
            while not stop.is_set():
                sizes.append(self.db_size() / 1024**2)
                await asyncio.sleep(1)

        watcher = asyncio.create_task(watch_size())
        ing = await self.load(
            self.profile.prune_requests,
            lambda i: (f"pr:{i}", {"url": FAST, "payload": {"i": i, "blob": "x" * 2000}}),
        )
        self.wait_drained(300)
        await asyncio.sleep(8)
        stop.set()
        await watcher
        s = self.api("GET", "/v1/stats/summary")
        ing.pop("_acks")
        return {
            "ingest": ing,
            "retention": "terminal 2s, dedup 5s, manutenção a cada 1s",
            "rows_remaining": sum(s["by_status"].values()),
            "db_size_during_mib": {
                "peak": round(max(sizes), 2) if sizes else None,
                "end": round(sizes[-1], 2) if sizes else None,
            },
        }

    async def s_restart(self) -> dict[str, Any]:
        self.fresh(lease_margin_seconds=2)
        n = self.profile.restart_keys
        url = f"http://127.0.0.1:{RX_PORT}/slow?d=0.5"
        await self.load(
            n,
            lambda i: (
                f"rs:{i}",
                {"url": url, "payload": {"i": i}, "delivery": {"timeout_seconds": 3}},
            ),
        )
        await asyncio.sleep(1.0)
        in_flight = self.api("GET", "/v1/stats/summary")["pending"]["in_flight"]
        self.stop_service(kill=True)
        t0 = time.time()
        self.start_service("serve", lease_margin_seconds=2)
        drain = self.wait_drained(600)
        lag = self.delivery_lags({})
        return {
            "keys": n,
            "in_flight_when_killed": in_flight,
            "lease_seconds": 3 + 2,
            "recovery_seconds": round(time.time() - t0, 2) if drain is not None else None,
            "receiver_requests": lag["receiver_requests"],
            "duplicate_messages": lag["duplicate_messages"],
            "note": "entregas em trânsito no kill -9 são reenviadas com o mesmo webhook-id",
        }

    async def s_db_locked(self) -> dict[str, Any]:
        """Banco principal travado no meio da ingestão: nenhum pedido pode ser recusado."""
        self.fresh(ingest_db_timeout_ms=500)
        p = self.profile
        window: dict[str, float] = {}
        started = threading.Event()

        def hold_lock() -> None:
            started.wait(60)
            time.sleep(1.0)
            if self.backend == "sqlite":
                conn = sqlite3.connect(self.workdir / "bench.db", isolation_level=None, timeout=30)
                conn.execute("BEGIN EXCLUSIVE")
                window["locked_at"] = time.time()
                time.sleep(p.lock_seconds)
                conn.execute("ROLLBACK")
                conn.close()
            else:
                from sqlalchemy import create_engine, text

                engine = create_engine(self.pg_url)
                with engine.connect() as conn:
                    conn.execute(text("LOCK TABLE webhooks IN ACCESS EXCLUSIVE MODE"))
                    window["locked_at"] = time.time()
                    time.sleep(p.lock_seconds)
                    conn.rollback()
                engine.dispose()
            window["released_at"] = time.time()

        locker = threading.Thread(target=hold_lock, daemon=True)
        locker.start()

        def make(i: int) -> tuple[str, dict[str, Any]]:
            started.set()
            return f"lk:{i}", {
                "url": FAST,
                "payload": {"order_id": i, "task_status": "pendente"},
                "source_version": 1,
            }

        ing = await self.load(p.locked_requests, make)
        locker.join()
        while self.api("GET", "/v1/spool")["pending"] and time.time() - window["released_at"] < 300:
            await asyncio.sleep(0.05)
        spool_drained_at = time.time()
        while self.rx("/__count")["ok_keys"] < p.locked_requests:
            if time.time() - window["released_at"] > 300:
                break
            await asyncio.sleep(0.1)
        all_delivered_at = time.time()
        lag = self.delivery_lags({})
        ing.pop("_acks")
        return {
            "ingest": ing,
            "lock_seconds": p.lock_seconds,
            "ingest_db_timeout_ms": 500,
            "accepted": ing["changed"] + ing["spooled"],
            "spooled": ing["spooled"],
            "refused": sum(ing["errors"].values()),
            "delivered_keys": self.rx("/__count")["ok_keys"],
            "spool_drained_after_release_seconds": round(
                spool_drained_at - window["released_at"], 2
            ),
            "all_delivered_after_release_seconds": round(
                all_delivered_at - window["released_at"], 2
            ),
            "receiver_requests": lag["receiver_requests"],
            "duplicate_messages": lag["duplicate_messages"],
        }

    async def s_burst(self) -> dict[str, Any]:
        """Rajada do caso FlaskHub (issue #10): pausar centenas de pedidos de uma vez.

        Mede o PUT unitário com muitas conexões simultâneas (chaves novas, depois as mesmas
        chaves com versão nova) e a rota de lote com 500 itens por chamada.
        """
        self.fresh()
        n, conc = self.profile.burst, self.profile.burst_concurrency

        def flaskhub(i: int, status: str, version: int) -> dict[str, Any]:
            return {
                "url": FAST,
                "user_id": str(i % 40),
                "source_version": version,
                "terminal": False,
                "event": f"order.{status}",
                "labels": {"court": "TJRN-1G-PJE"},
                "delivery": {"success_status_codes": [200, 201, 202, 204]},
                "sensitive_paths": ["verify_code", "data.signer_adv_cpf"],
                "payload": {
                    "status": "success",
                    "message": f"Petição {status}.",
                    "verify_code": "segredo-do-cliente",
                    "data": {
                        "id": i,
                        "task_status": status,
                        "cnj_number": "0801513-93.2022.8.20.5133",
                        "signer_adv_cpf": "000.000.000-00",
                        "status_version": version,
                    },
                },
            }

        new = await self.load(
            n, lambda i: (f"{i % 40}:{i}", flaskhub(i, "pendente", 1)), concurrency=conc
        )
        paused = await self.load(
            n, lambda i: (f"{i % 40}:{i}", flaskhub(i, "pausado", 2)), concurrency=conc
        )
        batch_lat: list[float] = []
        batch_errors: dict[str, int] = {}
        conn = RawConnection("127.0.0.1", API_PORT, {"authorization": f"Bearer {TOKEN}"})
        try:
            for round_ in range(5):
                items = [
                    {"key": f"lote:{i}", **flaskhub(i, "pausado", round_ + 1)} for i in range(500)
                ]
                t0 = time.perf_counter()
                status, data = await conn.request("POST", "/v1/webhooks:batch", {"items": items})
                batch_lat.append(time.perf_counter() - t0)
                if status != 200 or data["counts"] != {"201" if round_ == 0 else "200": 500}:
                    batch_errors[str(status)] = batch_errors.get(str(status), 0) + 1
        finally:
            await conn.close()
        drain = self.wait_drained(300)
        for part in (new, paused):
            part.pop("_acks", None)
        return {
            "ingest": new,
            "overwrite": paused,
            "batch_500": {"latency_ms": summary(batch_lat, 1000), "errors": batch_errors},
            "drain_seconds": drain,
            # Qualquer resposta que não seja 2xx numa rajada é pedido recusado.
            "failed_requests": sum(new["errors"].values())
            + sum(paused["errors"].values())
            + sum(batch_errors.values()),
        }

    async def s_soak(self) -> dict[str, Any]:
        """Memória sob carga mista sustentada (D-71): PUTs novos e sobrescritas (entregues no
        receptor rápido), um destino que sempre falha (retentativas) e as leituras do painel
        (resumo, alertas, listas) a cada 2 s. O RSS do serviço (pai e filhos) é amostrado a cada
        10 s; a inclinação (MiB/h) é a regressão linear depois do aquecimento.

        As variáveis do serviço vêm do ambiente de quem roda o benchmark (ex.: MALLOC_ARENA_MAX,
        MENSAGEIRO_GC_FREEZE, MENSAGEIRO_MAX_REQUESTS)."""
        assert self.soak_minutes is not None
        self.fresh()
        deadline = time.monotonic() + self.soak_minutes * 60
        rate = self.soak_rate
        statuses: dict[str, int] = {}
        reads: dict[str, int] = {}
        samples: list[dict[str, Any]] = []
        child_pids: set[int] = set()
        seq = iter(range(10**9))

        def count(where: dict[str, int], name: str) -> None:
            where[name] = where.get(name, 0) + 1

        def make(i: int) -> tuple[str, dict[str, Any]]:
            kind = i % 10
            if kind == 0:  # destino que sempre falha: retentativas e erros no painel
                return f"soak-err:{i % 200}", {"url": f"http://127.0.0.1:{RX_PORT}/err"}
            if kind < 4:  # sobrescrita de chaves existentes
                return f"soak-ow:{i % 500}", {"url": FAST}
            return f"soak:{i}", {"url": FAST}

        async def writer(n: int, writers: int) -> None:
            conn = RawConnection("127.0.0.1", API_PORT, {"authorization": f"Bearer {TOKEN}"})
            interval = writers / rate
            next_at = time.monotonic() + n / rate
            try:
                while time.monotonic() < deadline:
                    await asyncio.sleep(max(0.0, next_at - time.monotonic()))
                    next_at += interval
                    i = next(seq)
                    key, body = make(i)
                    body.update(
                        payload={"i": i, "status": "andamento", "texto": "x" * (i % 2000)},
                        labels={"tenant": str(i % 7)},
                    )
                    try:
                        status, _ = await conn.request("PUT", f"/v1/webhooks/{key}", body)
                    except (OSError, asyncio.IncompleteReadError) as exc:
                        count(statuses, type(exc).__name__)
                        continue
                    count(statuses, str(status))
            finally:
                await conn.close()

        async def dashboard() -> None:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{API_PORT}",
                headers={"authorization": f"Bearer {TOKEN}"},
                timeout=30,
            ) as client:
                while time.monotonic() < deadline:
                    for path in (
                        "/v1/stats/summary",
                        "/v1/alerts",
                        "/v1/webhooks?limit=50",
                        "/v1/webhooks?limit=50&situation=retrying",
                    ):
                        try:
                            r = await client.get(path)
                            count(reads, str(r.status_code))
                        except httpx.HTTPError as exc:
                            count(reads, type(exc).__name__)
                    await asyncio.sleep(2)

        def sample(t0: float) -> None:
            assert self.service is not None
            try:
                root = psutil.Process(self.service.pid)
                group = [root, *root.children(recursive=True)]
            except psutil.Error:
                return
            rss = pss = biggest = 0.0
            for proc in group:
                with contextlib.suppress(psutil.Error):
                    one = float(proc.memory_info().rss)
                    rss += one
                    biggest = max(biggest, one)
                    with contextlib.suppress(psutil.Error, AttributeError):
                        pss += proc.memory_full_info().pss
                    if proc.pid != root.pid:
                        child_pids.add(proc.pid)
            samples.append(
                {
                    "t": round(time.monotonic() - t0, 1),
                    "rss_mib": round(rss / 1024**2, 1),
                    "pss_mib": round(pss / 1024**2, 1) if pss else None,
                    "largest_process_rss_mib": round(biggest / 1024**2, 1),
                    "processes": len(group),
                }
            )

        async def sampler() -> None:
            t0 = time.monotonic()
            while time.monotonic() < deadline:
                sample(t0)
                await asyncio.sleep(SOAK_SAMPLE_SECONDS)
            sample(t0)

        writers = 4
        await asyncio.gather(sampler(), dashboard(), *(writer(n, writers) for n in range(writers)))
        # As do destino que falha continuam pendentes (retentativas): até 200 chaves.
        drain = self.wait_drained(120, expect_pending=200)
        return {
            "minutes": self.soak_minutes,
            "put_rate_target": rate,
            "puts": statuses,
            "reads": reads,
            "failed_requests": sum(v for k, v in statuses.items() if k not in ("200", "201"))
            + sum(v for k, v in reads.items() if k != "200"),
            "recycles_observed": max(0, len(child_pids) - 1),
            "memory": {
                name: soak_memory(samples, name)
                for name in ("rss_mib", "pss_mib", "largest_process_rss_mib")
            },
            "drain_seconds": drain,
            "samples": samples,
        }

    async def run(self, only: list[str] | None) -> dict[str, Any]:
        scenarios = {
            "ingest_new_keys": self.s_ingest,
            "overwrite_same_keys": self.s_overwrite,
            "delivery_fast_receiver": self.s_delivery_fast,
            "slow_receiver_isolation": self.s_slow,
            "errors_and_timeouts": self.s_errors,
            "outage_and_recovery": self.s_outage,
            "prune_during_load": self.s_prune,
            "restart_during_processing": self.s_restart,
            "database_locked_during_ingest": self.s_db_locked,
            "burst_flaskhub": self.s_burst,
        }
        if only and "supervision" in only:
            scenarios["supervision"] = self.s_supervision
        if self.soak_minutes is not None:  # perfil soak: só a medida de memória
            scenarios = {"soak_memory": self.s_soak}
        results = {}
        try:
            for name, fn in scenarios.items():
                if only and name not in only:
                    continue
                results[name] = await self.scenario(name, fn)
        finally:
            self.stop_service()
            self.stop_receiver()
        return results


SERVICE_MEMORY_ENV = (
    "MALLOC_ARENA_MAX",
    "MENSAGEIRO_GC_FREEZE",
    "MENSAGEIRO_MAX_REQUESTS",
    "MENSAGEIRO_MAX_RSS_MIB",
)


def soak_memory(samples: list[dict[str, Any]], field: str) -> dict[str, Any]:
    """Início, pico, fim e inclinação (MiB/h, regressão linear depois do aquecimento)."""
    points = [(s["t"], s[field]) for s in samples if s.get(field) is not None]
    if not points:
        return {}
    steady = [p for p in points if p[0] >= SOAK_WARMUP_SECONDS] or points
    slope = None
    if len(steady) >= 3:
        n = len(steady)
        mean_t = sum(t for t, _ in steady) / n
        mean_v = sum(v for _, v in steady) / n
        var = sum((t - mean_t) ** 2 for t, _ in steady)
        if var:
            cov = sum((t - mean_t) * (v - mean_v) for t, v in steady)
            slope = round(cov / var * 3600, 1)
    return {
        "start": points[0][1],
        "after_warmup": steady[0][1],
        "peak": max(v for _, v in points),
        "end": points[-1][1],
        "slope_mib_per_hour": slope,
    }


def environment(backend: str, pg_url: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu_model": _cpu_model(),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory_gib": round(psutil.virtual_memory().total / 1024**3, 1),
        "sqlite": sqlite3.sqlite_version,
    }
    with contextlib.suppress(Exception):
        info["commit"] = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            text=True,
        ).strip()
    if backend == "postgres":
        from sqlalchemy import create_engine, text

        engine = create_engine(pg_url)
        with engine.connect() as conn:
            info["postgres"] = conn.execute(text("SHOW server_version")).scalar_one()
        engine.dispose()
    return info


def _cpu_model() -> str:
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    return platform.processor() or "desconhecido"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--backend", choices=["sqlite", "postgres"], default="sqlite")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="smoke")
    parser.add_argument("--only", nargs="*", help="rodar só estes cenários")
    parser.add_argument(
        "--topology",
        choices=["serve", "split"],
        default="serve",
        help="serve: um processo (API+worker). split: API multiprocesso + workers separados",
    )
    parser.add_argument("--api-workers", type=int, default=3)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--soak-minutes",
        type=float,
        default=30.0,
        help="perfil soak: duração da carga sustentada (padrão: 30 min)",
    )
    parser.add_argument(
        "--soak-rate", type=float, default=20.0, help="perfil soak: PUTs por segundo"
    )
    parser.add_argument(
        "--pg-url",
        default=os.environ.get(
            "MENSAGEIRO_BENCH_PG_URL",
            "postgresql+psycopg://mensageiro:mensageiro@localhost/mensageiro_test",
        ),
    )
    args = parser.parse_args()
    if (
        args.backend == "postgres"
        and "@localhost" not in args.pg_url
        and "@127.0.0.1" not in args.pg_url
    ):
        raise SystemExit("por segurança o benchmark só usa PostgreSQL local (o banco é apagado)")
    profile = PROFILES[args.profile]
    with tempfile.TemporaryDirectory(prefix="mensageiro-bench-") as tmp:
        bench = Bench(
            args.backend,
            profile,
            args.pg_url,
            Path(tmp),
            topology=args.topology,
            api_workers=args.api_workers,
            workers=args.workers,
            soak_minutes=args.soak_minutes if args.profile == "soak" else None,
            soak_rate=args.soak_rate,
        )
        results = asyncio.run(bench.run(args.only))
    report = {
        "backend": args.backend,
        "profile": args.profile,
        "profile_values": asdict(profile),
        "service_config": {
            "topology": args.topology,
            "mode": "serve (API + worker num processo)"
            if args.topology == "serve"
            else f"api com {args.api_workers} processos + {args.workers} workers",
            "concurrency": 64,
            "per_host_concurrency": 32,
            "poll_interval": 0.2,
            "db_pool_size": 20,
        },
        "environment": {
            **environment(args.backend, args.pg_url),
            # Variáveis que mudam a memória do serviço (herdadas por ele).
            "service_env": {k: v for k, v in os.environ.items() if k in SERVICE_MEMORY_ENV},
        },
        "scenarios": results,
    }
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"resultado em {args.out}")


if __name__ == "__main__":
    main()
