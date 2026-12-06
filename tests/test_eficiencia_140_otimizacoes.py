"""Eficiência 1.4.0: worker parado sem transação de escrita, política resolvida uma vez por
reserva, reserva só com as colunas usadas, PRAGMAs de leitura do SQLite, instantâneo único dos
alertas e keep-alive do uvicorn acima do proxy.

Nenhuma destas mudanças altera contrato: os testes conferem que o resultado é o mesmo.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import generate_latest
from sqlalchemy import select, update

from mensageiro.api.app import create_app
from mensageiro.policy import DeliveryOverrides, resolve
from mensageiro.repository import Claim
from mensageiro.schema import webhooks
from mensageiro.worker import Worker

from .conftest import TOKEN, make_settings, put

ROOT = Path(__file__).resolve().parents[1]


def run_worker(services: Any, until: Callable[[], bool], seconds: float = 5.0, **kw: Any) -> Worker:
    """Roda um worker (sem manutenção, sem rede: destinos respondem 200) até ``until``."""
    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        run_maintenance=False,
        **kw,
    )

    async def main() -> None:
        task = asyncio.create_task(worker.run())
        deadline = asyncio.get_running_loop().time() + seconds
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
            if await asyncio.to_thread(until):
                break
        worker.stop()
        await task

    asyncio.run(main())
    return worker


def count_calls(monkeypatch: pytest.MonkeyPatch, obj: Any, name: str) -> list[int]:
    calls = [0]
    original = getattr(obj, name)

    def counted(*a: Any, **k: Any) -> Any:
        calls[0] += 1
        return original(*a, **k)

    monkeypatch.setattr(obj, name, counted)
    return calls


# ---------------------------------------------------------------- O6 worker parado
def test_idle_worker_opens_no_write_transaction(services, repo, monkeypatch):
    services.settings.poll_interval = 0.02
    put(repo, key="futura")
    with services.db.write() as conn:  # retentativa daqui a 1 h: nada vencido
        conn.execute(update(webhooks).values(next_attempt_at=repo.clock.now_ms() + 3_600_000))
    claims = count_calls(monkeypatch, repo, "claim")
    checks = count_calls(monkeypatch, repo, "has_due")
    writes = count_calls(monkeypatch, services.db, "write")
    run_worker(services, lambda: checks[0] >= 15)
    assert checks[0] >= 15
    assert claims[0] == 1  # só a primeira volta reserva direto; as outras leem antes
    # o heartbeat (a cada 10 s) e a reserva inicial; nenhuma escrita por volta do laço
    assert writes[0] <= 3


def test_put_still_wakes_an_idle_worker_at_once(services, repo):
    services.settings.poll_interval = 30  # sem o aviso, a entrega esperaria 30 s
    worker = Worker(
        repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        run_maintenance=False,
    )
    checks: list[int] = []
    original = repo.has_due

    def counted(*a: Any, **k: Any) -> bool:
        checks.append(1)
        return bool(original(*a, **k))

    repo.has_due = counted  # type: ignore[method-assign]

    async def main() -> float:
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.3)  # primeira reserva vazia: worker parado esperando
        await asyncio.to_thread(put, repo, "nova")
        t0 = loop.time()
        worker.notify()  # o que a API faz depois do PUT
        while loop.time() - t0 < 5:
            if (await asyncio.to_thread(repo.get, "nova"))["status"] == "delivered":
                break
            await asyncio.sleep(0.01)
        took = loop.time() - t0
        worker.stop()
        await task
        return took

    took = asyncio.run(main())
    assert repo.get("nova")["status"] == "delivered"
    assert took < 2
    assert checks  # passou pela leitura e mesmo assim reservou na hora


def test_expired_lease_is_claimed_again_by_an_idle_worker(services, repo, clock):
    services.settings.poll_interval = 0.02
    put(repo, key="presa")
    [claim] = repo.claim(1)  # outro worker reservou e caiu
    assert repo.has_due() is False
    clock.advance(claim.policy.timeout_seconds + services.settings.lease_margin_seconds + 1)
    assert repo.has_due() is True
    run_worker(services, lambda: repo.get("presa")["status"] == "delivered")
    assert repo.get("presa")["status"] == "delivered"


def test_has_due_uses_the_same_conditions_as_claim(services, repo, clock):
    assert repo.has_due() is False
    put(repo, key="a", url="https://um.example/cb")
    assert repo.has_due() is True
    assert repo.has_due(exclude_hosts={"um.example"}) is False
    with services.db.read() as conn:
        row_id = conn.execute(select(webhooks.c.id)).scalar_one()
    assert repo.has_due(exclude_ids={row_id}) is False
    with services.db.write() as conn:
        conn.execute(update(webhooks).values(expires_at=clock.now_ms()))  # vencida pelo prazo
    assert repo.has_due() is False and repo.claim(10) == []


# ---------------------------------------------------------------- O7 + O8 reserva
def _claims_by_key(claims: list[Claim]) -> dict[str, Claim]:
    return {c.key: c for c in claims}


def test_claim_resolves_each_policy_once_and_correctly(services, repo, monkeypatch):
    overrides = {
        "padrao": None,
        "curta": DeliveryOverrides(timeout_seconds=3, retry_schedule=[10, 20]),
        "codigos": DeliveryOverrides(success_status_codes=[200, 202], ordered=False),
    }
    for i in range(12):
        name = list(overrides)[i % 3]
        put(repo, key=f"{name}:{i}", delivery=overrides[name])
    calls = count_calls(monkeypatch, __import__("mensageiro.repository").repository, "resolve")
    claims = repo.claim(50)
    assert len(claims) == 12
    assert calls[0] == 3  # uma vez por texto de política, não por linha
    with services.db.read() as conn:
        stored = dict(conn.execute(select(webhooks.c.key, webhooks.c.policy)).all())
    for c in claims:
        assert c.policy == resolve(stored[c.key], services.settings)
    curtas = [c.policy for c in claims if c.key.startswith("curta:")]
    assert all(p is curtas[0] for p in curtas)  # o mesmo objeto (imutável)
    assert curtas[0].timeout_seconds == 3 and curtas[0].retry_schedule == (10, 20)
    assert next(c for c in claims if c.key.startswith("codigos:")).policy.ordered is False
    # A configuração vale a cada reserva: mudou, a próxima reserva já usa a nova.
    services.settings.timeout_seconds = 7
    repo.release_many(claims)
    again = _claims_by_key(repo.claim(50))
    assert again["padrao:0"].policy.timeout_seconds == 7
    assert again["curta:1"].policy.timeout_seconds == 3


def test_claim_builds_the_same_claim_as_before(services, repo, clock):
    """Reserva só com as colunas usadas: o Claim é o mesmo de antes (corpo com os valores
    protegidos de volta, secret anterior no período de troca, campos da revisão)."""
    payload = {"pedido": 7, "cliente": {"cpf": "123", "nome": "Ana"}, "itens": [1, 2]}
    put(
        repo,
        key="sensivel",
        payload=payload,
        sensitive_paths=["cliente.cpf"],
        event="pedido.pago",
        source_version=42,
    )
    put(repo, key="simples", payload={"a": 1}, url="https://outro.example/x?y=1")
    old = repo.get_secret("simples")["secret"]
    new = repo.rotate_secret("simples", None, grace_seconds=3600)["secret"]
    with services.db.read() as conn:
        rows = {r["key"]: r for r in conn.execute(select(webhooks)).mappings().all()}
    assert rows["sensivel"]["sensitive_enc"] and "123" not in rows["sensivel"]["payload"]
    claims = _claims_by_key(repo.claim(10))
    c = claims["sensivel"]
    assert json.loads(c.body) == payload  # o destino recebe o valor real
    assert c.secrets == [repo.get_secret("sensivel")["secret"]]
    r = rows["sensivel"]
    assert (c.id, c.revision, c.message_id, c.url, c.url_host) == (
        r["id"],
        r["revision"],
        r["message_id"],
        r["url"],
        r["url_host"],
    )
    assert (c.attempts, c.source_version, c.replay_of_revision, c.expires_at, c.event) == (
        r["attempts"],
        42,
        None,
        r["expires_at"],
        "pedido.pago",
    )
    s = claims["simples"]
    assert s.secrets == [new, old]  # anterior ainda no período de troca
    assert json.loads(s.body) == {"a": 1} and s.url_host == "outro.example"
    assert s.policy == resolve(None, services.settings)
    assert s.lease_expires_at > clock.now_ms() and s.lease_token
    # Depois do período de troca, só o atual.
    repo.release_many(list(claims.values()))
    clock.advance(3601)
    assert _claims_by_key(repo.claim(10))["simples"].secrets == [new]


# ---------------------------------------------------------------- O12 instantâneo dos alertas
def test_maintenance_metrics_and_alerts_share_one_snapshot(services, monkeypatch):
    services.settings.stats_cache_seconds = 5
    evaluations = count_calls(monkeypatch, services.alerts, "evaluate")
    summaries = count_calls(monkeypatch, services.stats, "summary")
    put(services.repo, key="x")
    services.alerts.sync_and_notify()  # rodada da manutenção
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        metrics = c.get("/metrics").text
        alerts = c.get("/v1/alerts").json()
    assert "mensageiro_alerts_firing" in metrics and "alerts" in alerts
    assert evaluations[0] == 1 and summaries[0] == 1  # antes: 3 avaliações e 3 resumos


def test_snapshot_off_and_copies(services, monkeypatch):
    evaluations = count_calls(monkeypatch, services.alerts, "evaluate")
    services.alerts.snapshot()
    services.alerts.snapshot()
    assert evaluations[0] == 2  # STATS_CACHE_SECONDS=0 (testes): sem cache
    services.settings.stats_cache_seconds = 5
    services.settings.alert_worker_stale_seconds = 1  # sem worker: worker_down
    first = services.alerts.snapshot()
    assert first
    first[0].since = 123  # quem recebe altera a própria cópia
    first[0].labels["x"] = "y"
    second = services.alerts.snapshot()
    assert second[0].since != 123 and "x" not in second[0].labels


def test_metrics_scrape_reports_db_down_without_the_snapshot(services, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def down() -> Any:
        raise OperationalError("SELECT 1", {}, Exception("fora"))

    monkeypatch.setattr(services.alerts, "summary_snapshot", down)
    text = generate_latest(services.metrics.registry).decode()
    assert "mensageiro_db_up 0.0" in text


# ---------------------------------------------------------------- O11 keep-alive
def test_uvicorn_keepalive_is_above_the_caddy_upstream_idle(tmp_path, monkeypatch):
    from mensageiro import cli

    seen: dict[str, Any] = {}

    def fake_run(server, sockets=None):  # type: ignore[no-untyped-def]
        seen.update(vars(server.config))
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", fake_run)
    settings = make_settings("sqlite", tmp_path, max_requests=0, max_rss_mib=0, gc_freeze=False)
    cli._run_http(settings, True)
    assert seen["timeout_keep_alive"] == settings.http_keepalive_seconds == 75
    for name in ("deploy/Caddyfile", "deploy/Caddyfile.postgres"):
        block = (ROOT / name).read_text().split("reverse_proxy ", 1)[1]
        idle = re.search(r"transport http \{[^}]*\bkeepalive\s+(\d+)s\b", block)
        assert idle, name
        assert int(idle.group(1)) < settings.http_keepalive_seconds


# ---------------------------------------------------------------- O10 painel
@pytest.mark.parametrize("page", ["index.html", "share.html"])
def test_dashboard_pauses_in_hidden_tabs_and_refreshes_on_return(page):
    html = (ROOT / "src" / "mensageiro" / "dashboard" / page).read_text()
    interval = html[html.index("setInterval(") :].split("\n", 1)[0]
    assert "document.hidden" in interval
    assert 'addEventListener("visibilitychange"' in html
