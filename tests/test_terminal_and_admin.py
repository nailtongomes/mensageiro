"""Estado terminal, pedidos ignorados, ações administrativas, exportação, retenção e relatórios."""

import json

from standardwebhooks.webhooks import Webhook

from mensageiro.repository import AttemptResult, Filters

from .conftest import put

DAY = 86_400
URL = "https://api.cliente.com/hooks/pedidos"


def body(status, **extra):
    return {"url": URL, "payload": {"order_id": "123", "status": status}, **extra}


def deliver(repo, clock):
    for c in repo.claim(100):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200, True))


def fail_all(repo, clock):
    for c in repo.claim(100):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 500, False, error="HTTP 500"))


# ---------------------------------------------------------------- terminal
def test_terminal_closes_key_and_late_retries_are_ignored_with_reason(client, repo, clock):
    k = "/v1/webhooks/42:123"
    assert client.put(k, json=body("pago", user_id="42", terminal=True)).status_code == 201
    deliver(repo, clock)

    # A origem falhou antes e agora reenvia um estado anterior: ignorado, não reenviado.
    r = client.put(k, json=body("falha_pagamento", user_id="42"))
    assert r.status_code == 200
    data = r.json()
    assert (data["status"], data["ignored"], data["reason"]) == ("ignored", True, "terminal")
    assert data["changed"] is False and data["revision"] == 1
    state = client.get(k).json()
    assert state["payload"]["status"] == "pago" and state["status"] == "delivered"
    assert state["terminal"] is True

    # A mesma repetição não cria outro registro: incrementa o contador.
    again = client.put(k, json=body("falha_pagamento", user_id="42")).json()
    assert again["ignored_id"] == data["ignored_id"]
    item = client.get(f"/v1/ignored/{data['ignored_id']}").json()
    assert item["repeat_count"] == 2 and item["reason"] == "terminal"
    assert item["payload"]["status"] == "falha_pagamento" and item["user_id"] == "42"
    assert "terminal" in item["detail"]

    # Repetir o próprio estado terminal continua sendo repetição sem efeito.
    same = client.put(k, json=body("pago", user_id="42", terminal=True)).json()
    assert (same["changed"], same["ignored"], same["status"]) == (False, False, "delivered")


def test_terminal_ignores_even_with_higher_or_lower_source_version(client):
    k = "/v1/webhooks/42:9"
    client.put(k, json=body("pendente", source_version=1))
    client.put(k, json=body("cancelado", source_version=5, terminal=True))
    for sv in (3, 6):  # menor daria 409; terminal tem precedência e registra
        r = client.put(k, json=body(f"x{sv}", source_version=sv))
        assert r.status_code == 200 and r.json()["reason"] == "terminal"
    assert client.get(k).json()["source_version"] == 5


def test_terminal_still_pending_also_closes_key(client, repo):
    k = "/v1/webhooks/42:1"
    client.put(k, json=body("entregue", terminal=True))
    r = client.put(k, json=body("executando")).json()
    assert r["ignored"] is True
    assert repo.get("42:1")["payload"]["status"] == "entregue"


def test_same_content_can_turn_key_terminal(client):
    k = "/v1/webhooks/42:2"
    client.put(k, json=body("pago"))
    r = client.put(k, json=body("pago", terminal=True)).json()
    assert r["changed"] is False
    assert client.get(k).json()["terminal"] is True
    assert client.put(k, json=body("estorno")).json()["ignored"] is True


def test_release_false_positive_applies_as_new_revision_and_is_audited(client, repo, clock):
    k = "/v1/webhooks/42:3"
    client.put(k, json=body("entregue", terminal=True, source_version=10))
    deliver(repo, clock)
    ig = client.put(k, json=body("corrigido", source_version=11)).json()
    assert ig["ignored"]

    r = client.post(f"/v1/ignored/{ig['ignored_id']}/release", json={"note": "correção"})
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["revision"], r.json()["changed"]) == ("released", 2, True)
    state = client.get(k).json()
    assert (state["status"], state["payload"]["status"]) == ("pending", "corrigido")
    assert state["source_version"] == 11 and state["terminal"] is False
    # já resolvido: não libera duas vezes
    assert client.post(f"/v1/ignored/{ig['ignored_id']}/release").status_code == 409
    listed = client.get("/v1/ignored?status=released").json()["items"]
    assert listed[0]["release_revision"] == 2 and listed[0]["resolved_by"].startswith("token:")
    [entry] = client.get("/v1/audit?action=release_ignored").json()["items"]
    assert entry["note"] == "correção" and entry["count"] == 1


def test_dismiss_and_ignored_filters(client):
    client.put("/v1/webhooks/7:1", json=body("pago", user_id="7", terminal=True))
    client.put("/v1/webhooks/8:1", json=body("pago", user_id="8", terminal=True))
    a = client.put("/v1/webhooks/7:1", json=body("falha", user_id="7")).json()["ignored_id"]
    client.put("/v1/webhooks/8:1", json=body("falha", user_id="8"))
    assert client.post(f"/v1/ignored/{a}/dismiss").json()["status"] == "dismissed"
    r = client.get("/v1/ignored?status=ignored&include_total=true").json()
    assert r["total"] == 1 and r["items"][0]["user_id"] == "8"
    assert client.get("/v1/ignored?user_id=7").json()["items"][0]["status"] == "dismissed"
    assert client.get("/v1/ignored?reason=bogus").status_code == 400
    summary = client.get("/v1/stats/summary").json()["ignored"]
    assert summary["awaiting_review"] == 1 and summary["by_reason"] == {"terminal": 1}


def test_spooled_request_keeps_user_id_and_terminal(services, clock):
    from mensageiro.repository import PutRequest

    services.spool.append(
        PutRequest(key="42:5", url=URL, payload={"s": "fim"}, user_id="42", terminal=True),
        received_at=clock.now_ms(),
    )
    services.spool.consolidate(services.repo.put_many)
    got = services.repo.get("42:5")
    assert (got["user_id"], got["terminal"]) == ("42", True)


# ---------------------------------------------------------------- filtros e grupos
def seed(client, repo, clock):
    client.put("/v1/webhooks/42:1", json={**body("a"), "user_id": "42"})
    client.put(
        "/v1/webhooks/42:2",
        json={"url": "https://outro.com/x", "payload": {"a": 1}, "user_id": "42"},
    )
    client.put("/v1/webhooks/7:1", json={**body("a"), "user_id": "7"})
    [c] = [c for c in repo.claim(10) if c.key == "7:1"]
    repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 503, False, error="HTTP 503"))
    repo.release_many([c for c in repo.claim(10)])


def test_filters_by_user_url_prefix_and_situation(client, repo, clock):
    seed(client, repo, clock)
    keys = lambda q: sorted(i["key"] for i in client.get("/v1/webhooks?" + q).json()["items"])  # noqa: E731
    assert keys("user_id=42") == ["42:1", "42:2"]
    assert keys("url_prefix=https://API.cliente.com/hooks") == ["42:1", "7:1"]
    assert keys("url_prefix=https://api.cliente.com/outra") == []
    assert keys("situation=retrying") == ["7:1"]
    assert keys("situation=pending&user_id=42") == ["42:1", "42:2"]
    assert client.get("/v1/webhooks?situation=bogus").status_code == 400
    item = client.get("/v1/webhooks?user_id=7").json()["items"][0]
    assert (item["situation"], item["user_id"]) == ("retrying", "7")


def test_groups_by_situation_user_and_status_code(client, repo, clock):
    seed(client, repo, clock)
    g = {x["group"]: x for x in client.get("/v1/stats/groups?by=situation").json()["items"]}
    assert g["pending"]["total"] == 2 and g["retrying"]["total"] == 1
    g = {x["group"]: x for x in client.get("/v1/stats/groups?by=user_id").json()["items"]}
    assert g["42"]["pending"] == 2 and g["7"]["failing"] == 1
    g = {x["group"]: x for x in client.get("/v1/stats/groups?by=status_code").json()["items"]}
    assert g[503]["total"] == 1


# ---------------------------------------------------------------- abortar em lote
def test_bulk_abort_by_user_requires_scope_counts_and_audits(client, repo, clock):
    seed(client, repo, clock)
    assert client.post("/v1/bulk/abort").status_code == 400  # sem filtro: recusa
    r = client.post("/v1/bulk/abort?user_id=42&dry_run=true").json()
    assert r == {"dry_run": True, "matched": 2, "total": 2}
    assert client.get("/v1/webhooks/42:1").json()["status"] == "pending"

    r = client.post("/v1/bulk/abort?user_id=42", json={"note": "cliente pediu"}).json()
    assert r == {"dry_run": False, "aborted": 2, "remaining": 0, "next_cursor": None}
    state = client.get("/v1/webhooks/42:1").json()
    assert (state["status"], state["finish_reason"], state["situation"]) == (
        "cancelled",
        "aborted",
        "aborted",
    )
    assert state["revisions"][0]["outcome"] == "cancelled"
    assert repo.claim(10) == [] or all(c.key == "7:1" for c in repo.claim(10))
    [entry] = client.get("/v1/audit?action=bulk_abort").json()["items"]
    assert entry["count"] == 2 and json.loads(entry["target"]) == {"user_id": "42"}
    assert entry["note"] == "cliente pediu"

    # reativar um abortado enquanto o payload existe
    r = client.post("/v1/webhooks/42:1/retry").json()
    assert (r["status"], r["revision"]) == ("pending", 1)


def test_bulk_abort_by_url_prefix(client, repo, clock):
    seed(client, repo, clock)
    r = client.post("/v1/bulk/abort?url_prefix=https://api.cliente.com/hooks").json()
    assert r["aborted"] == 2
    assert client.get("/v1/webhooks/42:2").json()["status"] == "pending"


# ---------------------------------------------------------------- exportação
def test_export_returns_signed_requests_without_changing_state(client, repo):
    client.put("/v1/webhooks/42:1", json={**body("a"), "user_id": "42", "event": "pedido"})
    client.put("/v1/webhooks/7:1", json={**body("b"), "user_id": "7"})
    r = client.get("/v1/export?user_id=42")
    assert r.headers["content-type"].startswith("application/x-ndjson")
    [line] = r.text.strip().splitlines()
    item = json.loads(line)
    assert (item["method"], item["url"], item["user_id"]) == ("POST", URL, "42")
    assert "secret" not in item
    secret = client.get("/v1/webhooks/42:1/secret").json()["secret"]
    Webhook(secret).verify(item["body"], item["headers"])  # assinatura válida
    assert item["headers"]["webhook-id"] == item["message_id"]
    assert item["headers"]["x-mensageiro-event"] == "pedido"
    assert client.get("/v1/webhooks/42:1").json()["status"] == "pending"
    with_secret = client.get("/v1/export?user_id=42&format=json&include_secret=true").json()
    assert with_secret["items"][0]["secret"] == secret
    assert client.get("/v1/audit?action=export_with_secret").json()["items"][0]["count"] == 1


def test_export_pagination(client):
    for i in range(5):
        client.put(f"/v1/webhooks/1:{i}", json={**body(str(i)), "user_id": "1"})
    first = client.get("/v1/export?user_id=1&limit=2")
    cursor = first.headers["x-next-cursor"]
    second = client.get(f"/v1/export?user_id=1&limit=2&cursor={cursor}")
    keys = [json.loads(x)["key"] for x in (first.text + second.text).splitlines()]
    assert keys == ["1:4", "1:3", "1:2", "1:1"]


def test_export_handoff_transfers_responsibility(client, repo):
    client.put("/v1/webhooks/42:1", json={**body("a"), "user_id": "42"})
    client.put("/v1/webhooks/7:1", json={**body("b"), "user_id": "7"})
    assert client.post("/v1/export/handoff").status_code == 400  # exige escopo
    r = client.post("/v1/export/handoff?user_id=42&format=json").json()
    assert r["handoff"] is True and [i["key"] for i in r["items"]] == ["42:1"]
    state = client.get("/v1/webhooks/42:1").json()
    assert (state["status"], state["situation"]) == ("cancelled", "exported")
    assert [c.key for c in repo.claim(10)] == ["7:1"]  # o worker não envia mais
    assert client.get("/v1/audit?action=export_handoff").json()["items"][0]["count"] == 1
    # segunda chamada: nada mais a transferir
    assert client.post("/v1/export/handoff?user_id=42&format=json").json()["items"] == []


# ---------------------------------------------------------------- retenção
def test_retention_delivered_7_days_failures_15_days(services, repo, clock):
    put(repo, key="ok", payload={"s": "ok"})
    deliver(repo, clock)
    put(repo, key="falhou", payload={"s": "x"}, delivery=None)
    fail_all(repo, clock)
    clock.advance(7 * DAY + 1)
    services.maintenance.expire_due()
    assert repo.get("falhou")["status"] == "expired"
    services.maintenance.prune()
    assert repo.get("ok")["compacted"] is True  # entregue: 7 dias
    assert repo.get("falhou")["compacted"] is False
    assert repo.get("falhou")["attempt_log"]  # detalhe ainda disponível para prestar contas
    clock.advance(15 * DAY + 1)
    services.maintenance.prune()
    assert repo.get("falhou")["compacted"] is True


def test_retention_of_ignored_and_audit(client, services, clock):
    client.put("/v1/webhooks/1:1", json=body("pago", terminal=True))
    ig = client.put("/v1/webhooks/1:1", json=body("falha")).json()["ignored_id"]
    client.post("/v1/bulk/abort?user_id=nobody")
    clock.advance(14 * DAY)
    client.put("/v1/webhooks/1:1", json=body("falha"))  # repetição renova o prazo
    clock.advance(2 * DAY)
    out = services.maintenance.prune()
    assert out["ignored_deleted"] == 0
    assert client.get(f"/v1/ignored/{ig}").status_code == 200
    clock.advance(15 * DAY)
    out = services.maintenance.prune()
    assert out["ignored_deleted"] == 1
    assert client.get(f"/v1/ignored/{ig}").status_code == 404
    clock.advance(90 * DAY)
    assert services.maintenance.prune()["audit_deleted"] == 1


def test_retention_is_configurable_and_validated(tmp_path):
    import pytest

    from .conftest import make_settings

    s = make_settings("sqlite", tmp_path, retention_delivered_seconds=60)
    assert s.retention_delivered_seconds == 60
    with pytest.raises(ValueError):
        make_settings("sqlite", tmp_path, retention_failed_seconds=40 * DAY)


# ---------------------------------------------------------------- relatório
def test_failures_report_grouped_by_user(client, repo, clock):
    since = clock.now_ms()
    client.put("/v1/webhooks/42:1", json={**body("a"), "user_id": "42"})
    client.put("/v1/webhooks/42:2", json={**body("b"), "user_id": "42", "terminal": True})
    client.put("/v1/webhooks/7:1", json={**body("c"), "user_id": "7"})
    for c in repo.claim(10):
        ok = c.key == "42:2"
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200 if ok else 500, ok))
    client.put("/v1/webhooks/42:2", json={**body("tarde"), "user_id": "42"})  # ignorado
    # pendentes em retentativa ainda não são falha; o ignorado já é
    r = client.get(f"/v1/reports/failures?since={since}").json()
    assert r["total"] == 1
    assert r["users"][0]["user_id"] == "42" and r["users"][0]["counts"] == {"ignored": 1}


def test_failures_report_includes_expired(client, services, repo, clock):
    since = clock.now_ms()
    client.put("/v1/webhooks/42:1", json={**body("a"), "user_id": "42"})
    client.put("/v1/webhooks/7:1", json={**body("c"), "user_id": "7"})
    fail_all(repo, clock)
    clock.advance(7 * DAY + 1)
    services.maintenance.expire_due()
    r = client.get(f"/v1/reports/failures?since={since}&include_payload=true").json()
    assert {g["user_id"]: g["counts"] for g in r["users"]} == {
        "42": {"expired": 1},
        "7": {"expired": 1},
    }
    item = r["users"][0]["items"][0]
    assert item["detail"] == "HTTP 500" and item["payload"]["order_id"] == "123"
    only = client.get(f"/v1/reports/failures?since={since}&user_id=7").json()
    assert [g["user_id"] for g in only["users"]] == ["7"]
    assert client.get(f"/v1/reports/failures?since={since}&kinds=bogus").status_code == 400


def test_bulk_filters_json_only_lists_set_fields():
    from mensageiro.repository import filters_json

    assert json.loads(filters_json(Filters(user_id="1", status=["pending"]))) == {
        "status": ["pending"],
        "user_id": "1",
    }
