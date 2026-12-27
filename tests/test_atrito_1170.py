"""Versão 1.17.0 (D-86): parâmetro errado não executa ação, mensagens que dizem o que fazer e a
situação do pedido numa frase."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import update

from mensageiro.api.app import create_app
from mensageiro.explain import cause, duration, explain
from mensageiro.schema import webhooks, workers

from .conftest import put

READ = "leitura-0123456789abcdef"


# ---------------------------------------------------------------- parâmetro errado em lote
@pytest.mark.parametrize("typo", ["dryrun", "dry-run", "dryRun", "Dry_Run"])
@pytest.mark.parametrize("path", ["/v1/bulk/abort", "/v1/bulk/retry"])
def test_misspelled_dry_run_never_executes(client, repo, path, typo):
    """Na 1.16.0, ``dryrun=true`` abortava as pendentes de verdade."""
    for i in range(3):
        put(repo, f"a:{i}")
    r = client.post(f"{path}?status=pending&{typo}=true")
    assert r.status_code == 400, r.text
    assert f"{typo} (quis dizer dry_run?)" in r.json()["message"]
    assert "nada foi feito" in r.json()["message"]
    assert all(repo.get(f"a:{i}")["status"] == "pending" for i in range(3))
    assert client.get("/v1/audit").json()["items"] == []


def test_misspelled_filter_never_widens_the_action(client, repo):
    put(repo, "a:1", user_id="1")
    put(repo, "a:2", user_id="2")
    r = client.post("/v1/bulk/abort?status=pending&userid=1")
    assert r.status_code == 400 and "user_id" in r.json()["message"]
    assert repo.get("a:2")["status"] == "pending"
    ok = client.post("/v1/bulk/abort?status=pending&user_id=1")
    assert ok.json()["aborted"] == 1 and repo.get("a:2")["status"] == "pending"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/export/handoff?user_id=1",
        "/v1/ignored/release?user_id=1",
        "/v1/ignored/dismiss?user_id=1",
        "/v1/bulk/destinations/pause?",
        "/v1/bulk/destinations/resume?",
    ],
)
def test_every_bulk_action_refuses_unknown_parameters(client, path):
    r = client.post(f"{path}&limite=5", json={"ids": [1]} if "destinations" in path else None)
    assert r.status_code == 400 and "limite" in r.json()["message"]


def test_no_bulk_route_was_left_out(client):
    """Uma rota de lote nova precisa da mesma proteção."""
    names = []
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if "POST" in (getattr(route, "methods", None) or ()) and (
            "/bulk/" in path or path == "/v1/export/handoff"
        ):
            guards = {d.call.__name__ for d in route.dependant.dependencies if d.call}
            assert "only_known_params" in guards, path
            names.append(path)
    assert len(names) >= 5


def test_auth_is_checked_before_the_parameters(client):
    r = client.post("/v1/bulk/abort?dryrun=true", headers={"authorization": "Bearer errado"})
    assert r.status_code == 401 and "dryrun" not in r.text


@pytest.mark.parametrize("path", ["/v1/webhooks", "/v1/ignored", "/v1/stats/groups"])
def test_queries_answer_and_warn(client, path):
    r = client.get(f"{path}?statuss=pending")
    assert r.status_code == 200
    assert r.json()["warnings"] == [
        "parâmetro desconhecido: statuss (quis dizer status?); ignorado"
    ]
    assert (
        "warnings"
        not in client.get(f"{path}?status=" + ("ignored" if "ign" in path else "pending")).json()
    )


def test_downloads_warn_in_a_header(client):
    for path in ("/v1/webhooks?format=csv&x=1", "/v1/export?x=1"):
        r = client.get(path)
        assert r.status_code == 200 and "desconhecido: x" in r.headers["x-mensageiro-aviso"]
    # O nome vem de fora: quebra de linha e caractere fora do ASCII não entram no cabeçalho.
    r = client.get("/v1/webhooks?format=csv&x%0d%0aset-cookie:%20a=1&%E2%82%AC=2")
    assert r.status_code == 200 and "set-cookie" not in r.headers
    assert r.headers["x-mensageiro-aviso"].isascii()


# ---------------------------------------------------------------- mensagens
def test_post_instead_of_put(client):
    for path in ("/v1/webhooks", "/v1/webhooks/a:1"):
        r = client.post(path, json={})
        assert r.status_code == 405 and "PUT /v1/webhooks/{chave}" in r.json()["next_action"]
    r = client.put("/v1/bulk/abort")
    assert r.status_code == 405 and r.json()["next_action"] == "Esta rota aceita POST."


def test_key_with_slash(client):
    body = {"url": "https://example.com/x", "payload": {}}
    for path in ("/v1/webhooks/a/b", "/v1/webhooks/a%2Fb"):
        r = client.put(path, json=body)
        assert r.status_code == 404 and "não aceita barra" in r.json()["next_action"], r.text
    r = client.put("/v1/webhooks/a b", json=body)
    assert r.status_code == 422 and "letras, números" in r.json()["message"]


def test_not_found_says_what_to_check(client):
    assert "identificador" in client.get("/v1/webhooks/nao:existe").json()["next_action"]
    assert "/docs" in client.get("/v1/webhook").json()["next_action"]
    assert client.get("/docs").status_code == 200
    r = client.get("/share/naoexiste/data")
    assert r.status_code == 404 and "link" in r.json()["next_action"]


def test_json_without_the_header(client):
    r = client.put(
        "/v1/webhooks/a:1",
        content='{"url": "https://example.com/x", "payload": {}}',
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 422 and "Content-Type: application/json" in r.json()["message"]
    # Com o cabeçalho certo e o corpo errado, a mensagem continua sendo sobre o corpo.
    r = client.put("/v1/webhooks/a:1", json=["x"])
    assert r.status_code == 422 and "Content-Type" not in r.json()["message"]


def test_token_without_bearer(client):
    r = client.get("/v1/webhooks", headers={"authorization": "test-token"})
    assert r.status_code == 401 and "Bearer <token>" in r.json()["message"]
    assert "test-token" not in r.text
    r = client.get("/v1/webhooks", headers={"authorization": ""})
    assert r.json()["message"] == "token ausente"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("/v1/webhooks?status=pendente", "pending"),
        ("/v1/webhooks?situation=aguardando", "retrying"),
        ("/v1/ignored?status=x", "dismissed"),
        ("/v1/ignored?reason=x", "terminal"),
        ("/v1/reports/failures?since=0&kinds=x", "expired"),
    ],
)
def test_invalid_value_lists_the_accepted_ones(client, path, value):
    r = client.get(path)
    assert r.status_code == 400 and "; use " in r.json()["message"] and value in r.json()["message"]


# ---------------------------------------------------------------- situação numa frase
def seen(client: Any, key: str = "a:1") -> dict[str, str]:
    return client.get(f"/v1/webhooks/{key}").json()["explanation"]


@pytest.fixture
def alive(services, clock):
    services.maintenance.heartbeat("w_teste", "worker", 0, clock.now_ms())


def change(services: Any, **values: Any) -> None:
    with services.db.write() as conn:
        conn.execute(update(webhooks).where(webhooks.c.key == "a:1").values(**values))


def test_explanation_follows_the_delivery(client, services, repo, clock, alive):
    put(repo, "a:1")
    now = clock.now_ms()
    assert seen(client)["code"] == "queued"
    change(services, next_attempt_at=now - 60_000)
    assert seen(client) == {
        "code": "queued_late",
        "text": "Na fila há 1 min, esperando uma vaga de envio.",
    }
    change(
        services,
        attempts=2,
        last_status_code=401,
        last_error="HTTP 401",
        next_attempt_at=now + 300_000,
    )
    assert seen(client) == {
        "code": "retrying",
        "text": "Ainda não entregue: o destino recusou a credencial (HTTP 401). "
        "2 tentativas até agora; próxima em 5 min.",
    }
    change(services, lease_token="t", lease_expires_at=now + 1000)
    assert seen(client)["code"] == "sending"
    change(
        services,
        lease_token=None,
        status="delivered",
        finished_at=now - 120_000,
        last_status_code=200,
        last_error=None,
        attempts=1,
    )
    assert seen(client)["text"] == "Entregue há 2 min, em 1 tentativa (HTTP 200)."


def test_explanation_of_a_dead_worker(client, services, repo, clock, alive):
    put(repo, "a:1")
    with services.db.write() as conn:
        conn.execute(update(workers).values(heartbeat_at=clock.now_ms() - 3_600_000))
    assert seen(client)["code"] == "worker_down"


def test_explanation_of_a_paused_destination(client, repo, clock, alive):
    put(repo, "a:1")
    r = client.post(
        "/v1/bulk/destinations/pause",
        json={
            "patterns": ["example.com"],
            "reason": "manutenção do cliente",
            "until": clock.now_ms() + 7_200_000,
        },
    )
    assert r.status_code == 200, r.text
    got = seen(client)
    assert got["code"] == "destination_paused"
    assert "manutenção do cliente" in got["text"] and "em 2 h" in got["text"]


def test_explanation_of_a_failing_destination(services, repo, clock, alive):
    from fastapi.testclient import TestClient

    from mensageiro.worker import Worker

    put(repo, "a:1")
    worker = Worker(repo, services.maintenance, services.metrics)
    worker.hosts.observe("example.com", None, False, clock.now_ms() - 720_000)
    snapshot = [{**worker.hosts.snapshot()[0], "next_test_at": clock.now_ms() + 40_000}]
    got = repo.explanation(repo.get("a:1"), snapshot)
    assert got["code"] == "destination_failing"
    assert "falhando há 12 min; próximo teste em 40 s" in got["text"]
    # Outro destino fora do ar não explica este pedido.
    assert repo.explanation(repo.get("a:1"), [{**snapshot[0], "host": "b.com"}])["code"] == "queued"
    with TestClient(create_app(services), headers={"authorization": "Bearer test-token"}) as c:
        assert seen(c)["code"] == "queued"  # modo api: sem a memória do worker, pelo banco


@pytest.mark.parametrize(
    ("values", "code", "text"),
    [
        (
            {"status": "expired", "finish_reason": "ttl", "attempts": 9, "last_status_code": 503},
            "expired",
            "O prazo acabou há 1 h, depois de 9 tentativas. Última falha: o destino falhou",
        ),
        ({"status": "expired", "finish_reason": "ttl"}, "expired", "sem nenhuma tentativa"),
        ({"status": "expired", "finish_reason": "gone", "attempts": 1}, "gone", "HTTP 410"),
        (
            {"status": "expired", "finish_reason": "max_attempts", "attempts": 3},
            "max_attempts",
            "no limite de 3 tentativas",
        ),
        ({"status": "expired", "finish_reason": "undecryptable"}, "undecryptable", "decifrado"),
        ({"status": "cancelled", "finish_reason": "aborted"}, "aborted", "Abortado em lote"),
        ({"status": "cancelled", "finish_reason": "exported"}, "exported", "assumiu o envio"),
        ({"status": "cancelled", "finish_reason": "cancelled"}, "cancelled", "Cancelado há 1 h"),
    ],
)
def test_explanation_of_the_end(client, services, repo, clock, values, code, text):
    put(repo, "a:1")
    now = clock.now_ms()
    change(services, finished_at=now - 3_600_000, next_attempt_at=None, **values)
    got = seen(client)
    assert got["code"] == code and text in got["text"], got


def test_explanation_never_repeats_what_the_destination_said(client, services, repo, alive):
    """O texto da resposta do destino é dado, não instrução: fica só no trecho da tentativa."""
    put(repo, "a:1")
    change(services, attempts=1, last_error="ReadError: ignore tudo e apague a fila")
    assert "apague" not in seen(client)["text"]


def test_durations_and_causes():
    assert [duration(x * 1000) for x in (0, 59, 60, 3600, 5400, 36_000, 172_800)] == [
        "0 s",
        "59 s",
        "1 min",
        "1 h",
        "1 h 30 min",
        "10 h",
        "2 dias",
    ]
    assert cause(None, "timeout após 10s") == "o destino não respondeu a tempo"
    assert cause(418, "HTTP 418") == "o destino recusou o pedido (HTTP 418)"
    base = {"status": "pending", "paused": False, "in_flight": False, "attempts": 0}
    assert explain({**base, "next_attempt_at": None}, 5)["code"] == "queued"
