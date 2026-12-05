"""Caso de uso principal (issue #10): o FlaskHub delega ao mensageiro os avisos de mudança de
estado das petições (``Order``) e não espera retorno.

Contrato testado aqui (docs/integracao-flask.md):

- chave ``{user_id}:{order_id}``, ``source_version = status_version`` (sobe a cada mudança),
  ``terminal`` só em ``entregue`` e ``cancelado`` (``falhou`` é reversível);
- payload legado (``status``, ``message``, ``verify_code``, ``data``) + ``data.status_version``;
- sucesso com 200, 201, 202 ou 204; ``verify_code`` e CPF como campos protegidos (D-36);
- fallback do FlaskHub (outbox) reenviando o mesmo PUT: repetição sem efeito ou 409 com a versão
  atual, nunca regressão;
- transições em massa (pausar por tribunal, cancelar, restaurar) pela rota de lote (D-37).
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mensageiro import cli
from mensageiro.api.app import create_app
from mensageiro.schema import ignored, webhooks
from mensageiro.sensitive import MASK

from .conftest import TOKEN
from .test_delivery import Receiver, run_worker

CLIENT_URL = "https://cliente.exemplo/callback"
VERIFY = "segredo-do-cliente-8f3a"
CPF = "123.456.789-09"
SENSITIVE = ["verify_code", "data.signer_adv_cpf"]
MESSAGES = {
    "pendente": "Petição na fila.",
    "executando": "Petição em execução.",
    "suporte": "Petição em análise pelo suporte.",
    "pausado": "Petição pausada.",
    "falhou": "Falha ao protocolar a petição.",
    "entregue": "Petição entregue com sucesso.",
    "cancelado": "Petição cancelada.",
}


@pytest.fixture
def settings_overrides():
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


def order(
    order_id: int,
    status: str,
    version: int,
    *,
    user: str = "42",
    url: str = CLIENT_URL,
    img_url: str = "",
    with_key: bool = False,
) -> dict[str, Any]:
    """Corpo do PUT montado como o FlaskHub monta: função pura do estado persistido."""
    body: dict[str, Any] = {
        "url": url,
        "user_id": user,
        "source_version": version,
        "terminal": status in ("entregue", "cancelado"),
        "event": f"order.{status}",
        "labels": {"court": "TJRN-1G-PJE"},
        "delivery": {"success_status_codes": [200, 201, 202, 204]},
        "sensitive_paths": SENSITIVE,
        "payload": {
            "status": "success",
            "message": MESSAGES[status],
            "verify_code": VERIFY,
            "data": {
                "id": order_id,
                "integration_id": f"int-{order_id}",
                "task_status": status,
                "court_acronym": "TJRN-1G-PJE",
                "cnj_number": "0801513-93.2022.8.20.5133",
                "signer_adv_cpf": CPF,
                "img_url": img_url,
                "status_version": version,
            },
        },
    }
    if with_key:
        body["key"] = f"{user}:{order_id}"
    return body


def key(order_id: int, user: str = "42") -> str:
    return f"/v1/webhooks/{user}:{order_id}"


def delivered_payloads(rx: Receiver) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in rx.requests]


# ---------------------------------------------------------------- ciclo de vida de um pedido
def test_lifecycle_delivers_only_latest_state_with_legacy_payload(client, services, repo):
    """pendente → executando → falhou → (restaurar) pendente → executando → entregue."""
    steps = ["pendente", "executando", "falhou", "pendente", "executando", "entregue"]
    for version, status in enumerate(steps, start=1):
        r = client.put(key(123), json=order(123, status, version))
        assert r.status_code == (201 if version == 1 else 200), r.text
        assert r.json()["changed"] is True and r.json()["source_version"] == version

    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:123")["status"] == "delivered")
    # Só o último estado chega (D-01): os intermediários ainda não enviados foram descartados.
    [body] = delivered_payloads(rx)
    assert body == order(123, "entregue", 6)["payload"]  # verify_code e CPF reais no destino
    [req] = rx.requests
    assert req.headers["x-mensageiro-source-version"] == "6"
    assert req.headers["x-mensageiro-event"] == "order.entregue"
    # Corpo idêntico ao JSON que o FlaskHub montou (ordem das chaves preservada).
    assert req.content == json.dumps(
        order(123, "entregue", 6)["payload"], separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")

    # Um "executando" atrasado (ex.: fallback antigo) nunca chega depois de "entregue".
    late = client.put(key(123), json=order(123, "executando", 5))
    assert late.status_code == 200
    assert late.json()["ignored"] is True and late.json()["reason"] == "terminal"
    # Mesmo com versão maior: entregue é terminal.
    later = client.put(key(123), json=order(123, "executando", 9))
    assert later.json()["ignored"] is True
    run_worker(services, rx, lambda: True, timeout=0.3)
    assert len(rx.requests) == 1


def test_falhou_is_not_terminal_and_restore_sends_a_new_notice(client, services, repo):
    client.put(key(7), json=order(7, "pendente", 1))
    client.put(key(7), json=order(7, "falhou", 2))
    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:7")["status"] == "delivered")
    assert delivered_payloads(rx)[-1]["data"]["task_status"] == "falhou"
    assert repo.get("42:7")["terminal"] is False

    # /orders/requeue-failed devolve o pedido para pendente: aviso novo.
    r = client.put(key(7), json=order(7, "pendente", 3))
    assert r.status_code == 200 and r.json()["changed"] and not r.json()["ignored"]
    run_worker(
        services, rx, lambda: repo.get("42:7")["status"] == "delivered" and len(rx.requests) == 2
    )
    assert delivered_payloads(rx)[-1]["data"] == {
        **order(7, "pendente", 3)["payload"]["data"],
    }
    assert rx.requests[0].headers["webhook-id"] != rx.requests[1].headers["webhook-id"]


@pytest.mark.parametrize("code", [200, 201, 202, 204])
def test_client_success_codes_confirm_delivery(client, services, repo, code):
    client.put(key(1), json=order(1, "pendente", 1))
    run_worker(services, Receiver([code]), lambda: repo.get("42:1")["status"] == "delivered")
    assert repo.get("42:1")["attempts"] == 1


def test_client_error_keeps_retrying_and_shows_cause(client, services, repo):
    client.put(key(1), json=order(1, "pendente", 1))
    run_worker(services, Receiver([500]), lambda: repo.get("42:1")["attempts"] == 1)
    got = repo.get("42:1")
    assert got["status"] == "pending" and got["last_error"] == "HTTP 500"
    assert got["situation"] == "retrying"


def test_redirect_is_not_followed_and_cause_is_explicit(client, services, repo):
    """http:// que redireciona para https:// falha com a causa visível no painel (D-07)."""
    client.put(key(1), json=order(1, "pendente", 1, url="http://cliente.exemplo/callback"))

    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://cliente.exemplo/callback"})

    run_worker(services, redirect, lambda: repo.get("42:1")["attempts"] == 1)
    got = repo.get("42:1")
    assert got["status"] == "pending"
    assert got["last_error"] == (
        "HTTP 301: redirecionamento não seguido (D-07) para https://cliente.exemplo/callback"
    )


# ---------------------------------------------------------------- fallback (outbox) do FlaskHub
def test_outbox_resend_never_regresses(client, services, repo):
    """O job do FlaskHub repete PUTs guardados; a decisão é sempre pela source_version."""
    first = client.put(key(5), json=order(5, "pendente", 1))
    assert first.status_code == 201
    client.put(key(5), json=order(5, "executando", 2))

    # Mesmo PUT de novo (outbox reenviando o que já entrou): repetição sem efeito.
    again = client.put(key(5), json=order(5, "executando", 2))
    assert again.status_code == 200
    assert again.json()["changed"] is False and again.json()["revision"] == 2

    # Registro velho do outbox: 409 com a versão atual >= a dele → o FlaskHub apaga o registro.
    old = client.put(key(5), json=order(5, "pendente", 1))
    assert old.status_code == 409
    assert old.json()["error"] == "conflict"
    assert old.json()["current_source_version"] == 2

    # Mesma versão com conteúdo diferente: bug no FlaskHub (mudou sem subir status_version).
    bug = client.put(key(5), json=order(5, "suporte", 2))
    assert bug.status_code == 409 and bug.json()["current_source_version"] == 2

    # Nada disso virou ignorado (D-14) nem mudou a chave.
    assert client.get("/v1/ignored").json()["items"] == []
    got = repo.get("42:5")
    assert got["revision"] == 2 and got["payload"]["data"]["task_status"] == "executando"


def test_invalid_requests_are_rejected_and_never_spooled(client, services, monkeypatch):
    """400/422: o FlaskHub não enfileira no fallback (URL ou corpo inválido)."""
    bad_url = order(1, "pendente", 1, url="ftp://cliente.exemplo/x")
    assert client.put(key(1), json=bad_url).status_code == 400
    missing = order(1, "pendente", 1)
    del missing["payload"]
    assert client.put(key(1), json=missing).status_code == 422
    assert client.put(key(1), json={**order(1, "pendente", 1), "extra": 1}).status_code == 422
    assert services.spool.pending == 0


def test_put_requires_write_token(client, services):
    services.settings.api_readonly_tokens = ["painel"]
    with TestClient(create_app(services), headers={"authorization": "Bearer painel"}) as ro:
        assert ro.put(key(1), json=order(1, "pendente", 1)).status_code == 403
        assert (
            ro.post("/v1/webhooks:batch", json={"items": [order(1, "pendente", 1)]}).status_code
            == 403
        )
    assert (
        client.put(key(1), json=order(1, "pendente", 1), headers={"authorization": ""}).status_code
        == 401
    )


# ---------------------------------------------------------------- transições em massa (lote)
def test_mass_pause_by_court_in_one_batch_call(client, services, repo):
    n = 300
    created = client.post(
        "/v1/webhooks:batch",
        json={"items": [order(i, "pendente", 1, user=str(i % 7), with_key=True) for i in range(n)]},
    ).json()
    assert created["total"] == n and created["counts"] == {"201": n}

    # Pausar por tribunal: um UPDATE em massa no FlaskHub, uma chamada aqui.
    paused = client.post(
        "/v1/webhooks:batch",
        json={"items": [order(i, "pausado", 2, user=str(i % 7), with_key=True) for i in range(n)]},
    ).json()
    assert paused["counts"] == {"200": n}
    assert [r["index"] for r in paused["results"]] == list(range(n))
    assert all(r["changed"] and r["revision"] == 2 for r in paused["results"])
    assert repo.get("3:10")["payload"]["data"]["task_status"] == "pausado"
    summary = client.get("/v1/stats/groups?by=user_id").json()
    assert sum(g["total"] for g in summary["items"]) == n and len(summary["items"]) == 7

    # Retomar com a mesma chamada repetida (outbox): nada muda.
    again = client.post(
        "/v1/webhooks:batch",
        json={"items": [order(i, "pausado", 2, user=str(i % 7), with_key=True) for i in range(n)]},
    ).json()
    assert again["counts"] == {"200": n}
    assert not any(r["changed"] for r in again["results"])


def test_batch_results_are_per_item(client, repo):
    client.put(key(3), json=order(3, "executando", 5))
    bad_body = order(4, "pendente", 1, with_key=True)
    bad_body["payload"] = "não é objeto"
    items = [
        order(1, "pendente", 1, with_key=True),  # 201
        order(2, "pendente", 1, url="ftp://x/y", with_key=True),  # 400
        bad_body,  # 422
        order(3, "pendente", 4, with_key=True),  # 409: versão menor que a atual
        {**order(5, "pendente", 1), "key": "chave inválida!"},  # 422
        order(6, "cancelado", 1, with_key=True),  # 201, terminal
        order(6, "pendente", 2, with_key=True),  # 200 ignorado (cancelado é terminal)
    ]
    r = client.post("/v1/webhooks:batch", json={"items": items})
    assert r.status_code == 200
    res = r.json()["results"]
    assert [x["status_code"] for x in res] == [201, 400, 422, 409, 422, 201, 200]
    assert res[1]["error"] == "bad_request" and "esquema" in res[1]["message"]
    assert res[2]["error"] == "validation_error" and res[2]["key"] == "42:4"
    # O detalhe da validação não ecoa o corpo (pode ter verify_code e CPF).
    assert VERIFY not in json.dumps(res) and CPF not in json.dumps(res)
    assert res[3]["error"] == "conflict" and res[3]["current_source_version"] == 5
    assert res[5]["key"] == "42:6" and res[5]["revision"] == 1
    assert res[6]["ignored"] is True and res[6]["reason"] == "terminal"
    assert r.json()["counts"] == {"201": 2, "400": 1, "422": 2, "409": 1, "200": 1}
    assert repo.get("42:1")["status"] == "pending"
    assert repo.get("42:3")["source_version"] == 5


def test_batch_item_with_custom_validator_error_is_422_not_500(client):
    bad_label = {**order(1, "pendente", 1, with_key=True), "labels": {"nome inválido": "x"}}
    bad_path = {**order(2, "pendente", 1, with_key=True), "sensitive_paths": ["a..b"]}
    bad_secret = {**order(3, "pendente", 1, with_key=True), "secret": "whsec_curto"}
    r = client.post("/v1/webhooks:batch", json={"items": [bad_label, bad_path, bad_secret]})
    assert r.status_code == 200
    res = r.json()["results"]
    assert [x["status_code"] for x in res] == [422, 422, 422]
    assert "label" in res[0]["detail"][0]["msg"]
    assert "whsec_curto" not in r.text


def test_batch_applies_same_key_in_order(client, repo):
    items = [
        order(9, s, v, with_key=True) for v, s in enumerate(["pendente", "executando", "falhou"], 1)
    ]
    r = client.post("/v1/webhooks:batch", json={"items": items}).json()
    assert [x["status_code"] for x in r["results"]] == [201, 200, 200]
    assert [x["revision"] for x in r["results"]] == [1, 2, 3]
    assert repo.get("42:9")["payload"]["data"]["task_status"] == "falhou"
    # Ordem inversa dentro do lote: o mais velho depois do mais novo vira 409.
    r = client.post(
        "/v1/webhooks:batch",
        json={
            "items": [
                order(9, "pendente", 5, with_key=True),
                order(9, "executando", 4, with_key=True),
            ]
        },
    ).json()
    assert [x["status_code"] for x in r["results"]] == [200, 409]


def test_batch_limits(client, services):
    assert client.post("/v1/webhooks:batch", json={"items": []}).status_code == 422
    assert client.post("/v1/webhooks:batch", json=[order(1, "pendente", 1)]).status_code == 422
    assert (
        client.post("/v1/webhooks:batch", json={"items": [1]}).json()["results"][0]["status_code"]
        == 422
    )
    services.settings.max_batch_items = 2
    many = [order(i, "pendente", 1, with_key=True) for i in range(3)]
    r = client.post("/v1/webhooks:batch", json={"items": many})
    assert r.status_code == 400 and "no máximo 2" in r.json()["message"]


def test_batch_goes_to_spool_when_database_is_down(client, services, monkeypatch):
    from .test_spool import consolidate, db_down

    real = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    items = [order(i, "pendente", 1, with_key=True) for i in range(20)]
    items += [order(0, "executando", 2, with_key=True)]
    r = client.post("/v1/webhooks:batch", json={"items": items}).json()
    assert r["counts"] == {"202": 21}
    assert all(x["spooled"] and x["status"] == "queued" for x in r["results"])
    # Nem o spool guarda verify_code e CPF em texto puro (D-36).
    raw = b"".join(p.read_bytes() for p in services.spool.dir.glob("spool-*.db*"))
    assert VERIFY.encode() not in raw and CPF.encode() not in raw

    monkeypatch.setattr(services.repo, "put_many", real)
    report = consolidate(services)
    assert report.applied == 21
    got = client.get("/v1/webhooks/42:0").json()
    assert got["revision"] == 2 and got["payload"]["data"]["task_status"] == "executando"
    assert got["payload"]["verify_code"] == MASK


def test_batch_without_spool_and_database_down_returns_503_per_item(services, monkeypatch):
    from .test_spool import db_down

    services.spool = None
    monkeypatch.setattr(services.repo, "put_many", db_down)
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        r = c.post("/v1/webhooks:batch", json={"items": [order(1, "pendente", 1, with_key=True)]})
        assert r.json()["results"][0]["status_code"] == 503
        single = c.put(key(1), json=order(1, "pendente", 1))
        assert single.status_code == 503 and single.headers["retry-after"] == "5"


# ---------------------------------------------------------------- campos protegidos (D-36)
def test_sensitive_fields_are_masked_in_every_read(client, services, repo):
    client.put(key(1), json=order(1, "pendente", 1))
    got = client.get("/v1/webhooks/42:1").json()
    assert got["payload"]["verify_code"] == MASK
    assert got["payload"]["data"]["signer_adv_cpf"] == MASK
    assert got["payload"]["data"]["cnj_number"] == "0801513-93.2022.8.20.5133"
    assert got["sensitive_paths"] == sorted(SENSITIVE)
    # Hash do conteúdo não sai na API: com o resto do payload, um CPF seria adivinhável.
    assert "content_hash" not in got and all("content_hash" not in r for r in got["revisions"])

    texts = [
        client.get("/v1/webhooks").text,
        client.get("/v1/webhooks?format=csv").text,
        client.get("/v1/reports/failures?since=0&include_payload=true").text,
        json.dumps(got),
    ]
    for text in texts:
        assert VERIFY not in text and CPF not in text

    # No banco: payload mascarado e valores reais só cifrados.
    with services.db.read() as conn:
        row = conn.execute(select(webhooks).where(webhooks.c.key == "42:1")).mappings().one()
    assert VERIFY not in row["payload"] and CPF not in row["payload"]
    assert VERIFY not in row["sensitive_enc"]

    # Exportar (D-17) entrega o corpo real, com assinatura válida para o corpo real.
    exported = client.get("/v1/export?user_id=42&format=json").json()["items"][0]
    assert json.loads(exported["body"]) == order(1, "pendente", 1)["payload"]

    # Entrega com valores reais.
    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:1")["status"] == "delivered")
    assert delivered_payloads(rx) == [order(1, "pendente", 1)["payload"]]


def test_sensitive_fields_in_ignored_requests_and_release(client, services, repo):
    client.put(key(1), json=order(1, "entregue", 3))
    late = client.put(key(1), json=order(1, "falhou", 2)).json()
    assert late["ignored"]
    detail = client.get(f"/v1/ignored/{late['ignored_id']}").json()
    assert detail["payload"]["verify_code"] == MASK and detail["sensitive_paths"] == sorted(
        SENSITIVE
    )
    assert VERIFY not in client.get("/v1/ignored?format=csv").text
    with services.db.read() as conn:
        row = conn.execute(select(ignored)).mappings().one()
    assert VERIFY not in row["payload"] and row["sensitive_enc"]

    # Falso positivo: liberar entrega o pedido guardado com os valores reais.
    client.post(f"/v1/ignored/{late['ignored_id']}/release")
    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:1")["status"] == "delivered")
    assert delivered_payloads(rx)[-1] == order(1, "falhou", 2)["payload"]
    assert repo.get("42:1")["payload"]["verify_code"] == MASK


def test_sensitive_paths_are_kept_when_omitted_and_updated_on_repeat(client, repo):
    plain = order(1, "pendente", 1)
    del plain["sensitive_paths"]
    client.put(key(1), json=plain)
    assert repo.get("42:1")["payload"]["verify_code"] == VERIFY  # nada protegido ainda

    # Mesmo conteúdo, agora com a lista: só a máscara muda, sem revisão nova nem reenvio.
    r = client.put(key(1), json=order(1, "pendente", 1)).json()
    assert r["changed"] is False and r["revision"] == 1
    assert repo.get("42:1")["payload"]["verify_code"] == MASK

    # Revisão nova sem a lista: mantém os caminhos da chave.
    nxt = order(1, "executando", 2)
    del nxt["sensitive_paths"]
    client.put(key(1), json=nxt)
    got = repo.get("42:1")
    assert got["revision"] == 2 and got["payload"]["data"]["signer_adv_cpf"] == MASK

    # Lista vazia explícita: deixa de proteger.
    client.put(key(1), json={**order(1, "suporte", 3), "sensitive_paths": []})
    assert repo.get("42:1")["payload"]["verify_code"] == VERIFY


def test_sensitive_paths_validation(client):
    for bad in (["a..b"], [""], ["com espaço"], [".a"]):
        r = client.put(key(1), json={**order(1, "pendente", 1), "sensitive_paths": bad})
        assert r.status_code == 422, bad
    too_many = [f"c{i}" for i in range(33)]
    r = client.put(key(1), json={**order(1, "pendente", 1), "sensitive_paths": too_many})
    assert r.status_code == 400
    # Caminho ausente no payload não é erro (o campo pode não existir em todo estado).
    r = client.put(key(1), json={**order(1, "pendente", 1), "sensitive_paths": ["nao.existe"]})
    assert r.status_code == 201


def test_sensitive_values_follow_key_rotation(client, services, monkeypatch, capsys):
    from cryptography.fernet import Fernet

    client.put(key(1), json=order(1, "pendente", 1))
    client.put(key(1), json=order(1, "entregue", 2))
    client.put(key(1), json=order(1, "falhou", 3))  # ignorado, com valores cifrados

    s = services.settings
    new_key = Fernet.generate_key().decode()
    keys = [new_key, *s.encryption_keys]
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ",".join(keys))
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    cli.main(["reencrypt-secrets"])
    capsys.readouterr()

    # Só a chave nova: tudo (secrets e campos protegidos, inclusive de ignorados) ainda abre.
    only_new = Fernet(new_key.encode())
    with services.db.read() as conn:
        wrow = conn.execute(select(webhooks)).mappings().one()
        irow = conn.execute(select(ignored)).mappings().one()
    for token in (wrow["sensitive_enc"], irow["sensitive_enc"]):
        assert VERIFY in only_new.decrypt(token.encode()).decode()


# ---------------------------------------------------------------- complemento do terminal (D-39)
def test_terminal_state_accepts_a_complement_of_the_same_state(client, services, repo):
    client.put(key(1), json=order(1, "entregue", 6))
    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:1")["status"] == "delivered")

    # O recibo em PDF chegou depois: mesmo estado final, versão maior → aviso novo.
    receipt = order(1, "entregue", 7, img_url="https://flaskhub/recibo-1.pdf")
    r = client.put(key(1), json=receipt).json()
    assert r["changed"] and not r["ignored"] and r["revision"] == 2
    run_worker(
        services, rx, lambda: repo.get("42:1")["status"] == "delivered" and len(rx.requests) == 2
    )
    assert delivered_payloads(rx)[-1]["data"]["img_url"] == "https://flaskhub/recibo-1.pdf"

    # Não são complemento: outro estado, versão menor ou igual, ou sem terminal.
    other = client.put(key(1), json=order(1, "cancelado", 8)).json()
    assert other["ignored"] and other["reason"] == "terminal"
    older = order(1, "entregue", 5, img_url="https://flaskhub/antigo.pdf")
    assert client.put(key(1), json=older).json()["ignored"]
    not_terminal = {**order(1, "entregue", 9, img_url="x"), "terminal": False}
    assert client.put(key(1), json=not_terminal).json()["ignored"]
    no_version = {**order(1, "entregue", 9, img_url="y")}
    del no_version["source_version"]
    assert client.put(key(1), json=no_version).json()["ignored"]
    assert repo.get("42:1")["revision"] == 2


# ---------------------------------------------------------------- User-Agent (D-38)
@pytest.mark.parametrize(
    ("configured", "expected"),
    [("Worker-Pet-N3/v1.0", "Worker-Pet-N3/v1.0"), ("Worker-Pet-N3", "Worker-Pet-N3/")],
)
def test_user_agent_is_exact_when_it_has_a_version(client, services, repo, configured, expected):
    services.settings.user_agent = configured
    client.put(key(1), json=order(1, "pendente", 1))
    rx = Receiver()
    run_worker(services, rx, lambda: repo.get("42:1")["status"] == "delivered")
    ua = rx.requests[0].headers["user-agent"]
    if expected.endswith("/"):
        from mensageiro import __version__

        assert ua == expected + __version__
    else:
        assert ua == expected


# ---------------------------------------------------------------- rajadas (D-35)
def _concurrent_puts(services, bodies: list[tuple[str, dict[str, Any]]]) -> list[httpx.Response]:
    app = create_app(services)

    async def main() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=transport,
                base_url="http://t",
                headers={"authorization": f"Bearer {TOKEN}"},
            ) as c,
        ):
            return list(await asyncio.gather(*(c.put(p, json=b) for p, b in bodies)))

    return asyncio.run(main())


def _batches(services) -> tuple[float, float]:
    count = sum_ = 0.0
    for metric in services.metrics.registry.collect():
        if metric.name == "mensageiro_ingest_batch_size":
            for sample in metric.samples:
                if sample.name.endswith("_count"):
                    count = sample.value
                elif sample.name.endswith("_sum"):
                    sum_ = sample.value
    return count, sum_


def test_burst_of_concurrent_puts_is_grouped_into_few_transactions(services, repo):
    n = 200
    responses = _concurrent_puts(
        services,
        [(key(i, user=str(i % 9)), order(i, "pausado", 1, user=str(i % 9))) for i in range(n)],
    )
    assert [r.status_code for r in responses] == [201] * n
    for i in (0, 57, 199):
        assert repo.get(f"{i % 9}:{i}")["payload"]["data"]["task_status"] == "pausado"
    transactions, items = _batches(services)
    assert items == n
    # Commit em grupo: bem menos transações que PUTs (o primeiro lote pode ter um só).
    assert transactions < n / 2, transactions


def test_burst_with_repeated_keys_keeps_last_version(services, repo):
    """Rajada com a mesma chave e versões fora de ordem: a maior vence, as menores dão 409."""
    statuses = ["pendente", "executando", "falhou", "pendente", "executando", "entregue"]
    bodies = [(key(1), order(1, s, v)) for v, s in enumerate(statuses, 1)]
    bodies = bodies[::-1] + bodies  # a versão final chega primeiro, as velhas depois
    responses = _concurrent_puts(services, bodies)
    assert all(r.status_code in (200, 201, 409) for r in responses)
    got = repo.get("42:1")
    assert got["source_version"] == 6 and got["payload"]["data"]["task_status"] == "entregue"
    assert got["revision"] <= 6


def test_metrics_expose_ingest_batches_and_queue(client):
    client.put(key(1), json=order(1, "pendente", 1))
    text = client.get("/metrics").text
    assert "mensageiro_ingest_batch_size_count" in text
    assert "mensageiro_ingest_queue" in text
    assert 'mensageiro_puts_total{result="created"} 1.0' in text


# ---------------------------------------------------------------- payload como função do estado
def test_same_version_from_two_publishers_is_idempotent(client):
    """PUT imediato e job de fallback publicando a mesma versão: um aplica, o outro repete."""
    body = order(77, "executando", 4)
    first = client.put(key(77), json=body)
    second = client.put(key(77), json=copy.deepcopy(body))
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["changed"] is False
    assert first.json()["message_id"] == second.json()["message_id"]
