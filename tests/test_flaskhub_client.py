"""O cliente de exemplo do FlaskHub (examples/flaskhub) contra a API real.

Garante que o contrato descrito na issue #10 continua valendo de ponta a ponta: o PUT que o
FlaskHub monta é aceito, a decisão por resposta (concluir, outbox, alertar) está certa, e o
fallback nunca regride um pedido.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mensageiro.api.app import create_app

from .conftest import TOKEN
from .test_delivery import Receiver, run_worker

_PATH = Path(__file__).resolve().parents[1] / "examples" / "flaskhub" / "mensageiro_client.py"
_spec = importlib.util.spec_from_file_location("flaskhub_mensageiro_client", _PATH)
assert _spec is not None and _spec.loader is not None
fh = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = fh
_spec.loader.exec_module(fh)

VERIFY = "codigo-do-cliente"


@pytest.fixture
def settings_overrides():
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


def make_order(order_id: int = 123, status: str = "pendente", version: int = 1, **kw: Any):
    order = {
        "id": order_id,
        "user_id": 42,
        "task_status": status,
        "status_version": version,
        "integration_id": "abc",
        "court_acronym": "TJRN-1G-PJE",
        "cnj_number": "0801513-93.2022.8.20.5133",
        "signer_adv_cpf": "000.000.000-00",
        "img_confirm_url": "https://img/ok.png",
        "img_error_url": "https://img/erro.png",
        "last_result_msg": None,
        "client_prefs": {
            "webhook_url": "https://cliente.exemplo/callback",
            "webhook_verify_code": VERIFY,
        },
    }
    order.update(kw)
    return order


class Outbox:
    def __init__(self) -> None:
        self.entries: dict[str, Any] = {}
        self.alerts: list[Any] = []

    def save(self, key: str, body: dict[str, Any], error: str) -> None:
        # unique_key = 'mensageiro:{user_id}:{order_id}': uma linha por pedido, a mais nova vence.
        current = self.entries.get(key)
        if current is None or body["source_version"] >= current.body["source_version"]:
            self.entries[key] = fh.OutboxEntry(key, body, last_error=error)

    def alert(self, decision: Any) -> None:
        self.alerts.append(decision)


def flaskhub(http: httpx.Client, outbox: Outbox, **kw: Any):
    # TestClient não aceita timeout por requisição; em produção os padrões (1 s/3 s) valem.
    kw.setdefault("timeout", None)
    kw.setdefault("batch_timeout", None)
    return fh.MensageiroClient(http=http, save_outbox=outbox.save, alert=outbox.alert, **kw)


@pytest.fixture
def outbox() -> Outbox:
    return Outbox()


def down_client(calls: list[int]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("mensageiro fora do ar", request=request)

    return httpx.Client(base_url="http://mensageiro", transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------- caminho feliz
def test_publish_lifecycle_and_legacy_payload_reaches_client(client, services, repo, outbox):
    hub = flaskhub(client, outbox)
    for version, status in enumerate(["pendente", "executando", "entregue"], start=1):
        d = hub.publish(make_order(status=status, version=version))
        assert d.action is fh.Action.DONE and d.status_code in (200, 201)
    assert outbox.entries == {} and outbox.alerts == []

    rx = Receiver([204])  # o cliente responde 204: conta como sucesso
    run_worker(services, rx, lambda: repo.get("42:123")["status"] == "delivered")
    body = json.loads(rx.requests[0].content)
    assert body == {
        "status": "success",
        "message": "Petição entregue com sucesso.",
        "verify_code": VERIFY,
        "data": {
            "id": 123,
            "integration_id": "abc",
            "task_status": "entregue",
            "court_acronym": "TJRN-1G-PJE",
            "cnj_number": "0801513-93.2022.8.20.5133",
            "signer_adv_cpf": "000.000.000-00",
            "img_url": "https://img/ok.png",
            "status_version": 3,
        },
    }
    # No painel e na API, o código do cliente e o CPF aparecem mascarados.
    got = repo.get("42:123")
    assert got["payload"]["verify_code"] == "***" and got["terminal"] is True

    # Reenvio atrasado de um estado anterior: ignorado (guardado com motivo), nada no outbox.
    late = hub.publish(make_order(status="executando", version=2))
    assert late.action is fh.Action.DONE and outbox.entries == {}


def test_order_without_webhook_url_is_not_published(client, repo, outbox):
    hub = flaskhub(client, outbox)
    assert hub.publish(make_order(client_prefs={})) is None
    assert hub.publish(make_order(client_prefs={"webhook_url": "  "})) is None
    assert client.get("/v1/webhooks").json()["items"] == []


def test_payload_is_a_pure_function_of_the_persisted_state(client, outbox):
    hub = flaskhub(client, outbox)
    failed = make_order(status="falhou", version=4, last_result_msg="Tribunal fora do ar.")
    _, first = fh.build_put(failed)
    _, second = fh.build_put(dict(failed))
    assert first == second
    assert first["payload"]["message"].endswith("Tribunal fora do ar.")
    assert first["payload"]["data"]["img_url"] == "https://img/erro.png"
    assert first["terminal"] is False  # falhou volta com "restaurar"
    # Publicar duas vezes a mesma versão (PUT imediato + job): repetição sem efeito.
    assert hub.publish(failed).status_code == 201
    again = hub.publish(failed)
    assert again.action is fh.Action.DONE and again.status_code == 200


# ---------------------------------------------------------------- mensageiro fora do ar
def test_outage_goes_to_outbox_without_raising_and_breaker_opens(outbox):
    calls: list[int] = []
    now = [1000.0]
    breaker = fh.CircuitBreaker(threshold=3, cooldown=60, clock=lambda: now[0])
    hub = flaskhub(down_client(calls), outbox, breaker=breaker)

    for i in range(5):
        d = hub.publish(make_order(order_id=i))
        assert d.action is fh.Action.OUTBOX
    # Três tentativas reais; depois o circuito abre e as rotas nem tentam (sem timeout).
    assert len(calls) == 3
    assert set(outbox.entries) == {f"42:{i}" for i in range(5)}
    assert outbox.entries["42:4"].last_error == "circuit breaker aberto"

    now[0] += 61  # passou o cooldown: tenta de novo
    hub.publish(make_order(order_id=9))
    assert len(calls) == 4


def test_outbox_keeps_only_the_latest_version_per_order(outbox):
    hub = flaskhub(down_client([]), outbox, breaker=fh.CircuitBreaker(threshold=100))
    hub.publish(make_order(status="pendente", version=1))
    hub.publish(make_order(status="executando", version=2))
    hub.publish(make_order(status="pendente", version=1))  # chamada atrasada
    assert outbox.entries["42:123"].body["source_version"] == 2


def test_drain_outbox_delivers_when_mensageiro_returns(client, repo, outbox):
    # Fora do ar: três pedidos vão para o outbox.
    offline = flaskhub(down_client([]), outbox, breaker=fh.CircuitBreaker(threshold=100))
    offline.publish(make_order(order_id=1, status="executando", version=2))
    offline.publish(make_order(order_id=2, status="entregue", version=3))
    offline.publish(make_order(order_id=3, status="pendente", version=1))

    # Enquanto isso, o pedido 3 avançou e o PUT imediato da versão 2 passou.
    online = flaskhub(client, outbox)
    online.publish(make_order(order_id=3, status="executando", version=2))

    deleted: list[str] = []
    counts = fh.drain_outbox(
        online,
        list(outbox.entries.values()),
        delete=deleted.append,
        update=lambda e: None,
    )
    # 1 e 2 aplicados; 3 recebeu 409 com versão maior: também sai (nada a reenviar).
    assert counts == {"done": 3, "kept": 0, "alert": 0}
    assert sorted(deleted) == ["42:1", "42:2", "42:3"]
    assert repo.get("42:3")["source_version"] == 2  # o registro velho não regrediu nada
    assert repo.get("42:2")["terminal"] is True


def test_drain_respects_503_retry_after(services, outbox, monkeypatch):
    from .test_spool import db_down

    services.spool = None  # sem spool, banco fora: 503 com Retry-After
    monkeypatch.setattr(services.repo, "put_many", db_down)
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        hub = flaskhub(c, outbox)
        d = hub.publish(make_order(order_id=1))
        assert d.action is fh.Action.OUTBOX and d.status_code == 503 and d.retry_after == 5.0
        entries = [
            fh.OutboxEntry(f"42:{i}", fh.build_put(make_order(order_id=i))[1]) for i in (1, 2)
        ]
        updated: list[Any] = []
        counts = fh.drain_outbox(hub, entries, delete=lambda k: None, update=updated.append)
    assert counts == {"done": 0, "kept": 1, "alert": 0}  # parou no primeiro 503
    assert updated[0].attempts == 1 and updated[0].last_error == "HTTP 503"


# ---------------------------------------------------------------- erros do FlaskHub
def test_flaskhub_bugs_are_alerted_not_retried(client, outbox):
    hub = flaskhub(client, outbox)
    hub.publish(make_order(status="executando", version=5))

    # Mudou o conteúdo sem subir status_version: 409 com a mesma versão → alerta.
    bug = hub.publish(make_order(status="suporte", version=5))
    assert bug.action is fh.Action.ALERT and bug.status_code == 409

    # URL inválida para o mensageiro (esquema não permitido) → 400 → alerta, sem outbox.
    bad = hub.publish(make_order(order_id=2, client_prefs={"webhook_url": "ftp://x/y"}))
    assert bad.action is fh.Action.ALERT and bad.status_code == 400
    assert outbox.entries == {} and len(outbox.alerts) == 2

    # Token sem permissão de escrita: temporário do ponto de vista do FlaskHub (outbox).
    ro = httpx.Client(transport=client._transport, base_url=str(client.base_url))
    forbidden = flaskhub(ro, outbox).publish(make_order(order_id=3))
    assert forbidden.action is fh.Action.OUTBOX and forbidden.status_code == 401


# ---------------------------------------------------------------- lote
def test_publish_many_for_mass_pause(client, repo, outbox):
    hub = flaskhub(client, outbox)
    orders = [make_order(order_id=i, status="pendente", version=1) for i in range(150)]
    assert {d.status_code for d in hub.publish_many(orders)} == {201}

    paused = [make_order(order_id=i, status="pausado", version=2) for i in range(150)]
    paused.append(make_order(order_id=999, client_prefs={}))  # sem webhook: fica de fora
    paused.append(make_order(order_id=7, status="pendente", version=1))  # atrasado: 409
    decisions = hub.publish_many(paused)
    assert len(decisions) == 151
    assert all(d.action is fh.Action.DONE for d in decisions)
    assert decisions[-1].status_code == 409
    assert repo.get("42:149")["payload"]["data"]["task_status"] == "pausado"
    assert outbox.entries == {}


def test_publish_many_with_mensageiro_down_fills_outbox(outbox):
    hub = flaskhub(down_client([]), outbox)
    decisions = hub.publish_many([make_order(order_id=i) for i in range(10)])
    assert {d.action for d in decisions} == {fh.Action.OUTBOX}
    assert len(outbox.entries) == 10
