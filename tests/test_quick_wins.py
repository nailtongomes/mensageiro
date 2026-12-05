"""Token só de leitura, CSV, ignorados em lote, métricas, auditoria da CLI e texto do relatório."""

import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from mensageiro import cli
from mensageiro.api.app import create_app
from mensageiro.repository import AttemptResult

from .conftest import TOKEN

DAY = 86_400
URL = "https://api.cliente.com/hooks/pedidos"
RO = "token-so-leitura"


def body(status, **extra):
    return {"url": URL, "payload": {"order_id": "123", "status": status}, **extra}


def parse_csv(text):
    assert text.startswith("﻿")
    return list(csv.DictReader(io.StringIO(text[1:])))


@pytest.fixture
def ro_client(services):
    services.settings.api_readonly_tokens = [RO]
    with TestClient(create_app(services), headers={"authorization": f"Bearer {RO}"}) as c:
        yield c


# ---------------------------------------------------------------- token só de leitura
def test_readonly_token_reads_but_cannot_act(client, ro_client):
    client.put("/v1/webhooks/42:1", json=body("pago", user_id="42"))
    for path in (
        "/v1/webhooks",
        "/v1/webhooks/42:1",
        "/v1/stats/summary",
        "/v1/stats/groups",
        "/v1/alerts",
        "/v1/ignored",
        "/v1/audit",
        "/v1/reports/failures?since=0",
        "/metrics",
    ):
        assert ro_client.get(path).status_code == 200, path

    denied = [
        ("put", "/v1/webhooks/42:2", {"json": body("x")}),
        ("post", "/v1/webhooks/42:1/retry", {}),
        ("post", "/v1/webhooks/42:1/replay", {}),
        ("delete", "/v1/webhooks/42:1", {}),
        ("post", "/v1/bulk/retry?user_id=42", {}),
        ("post", "/v1/bulk/abort?user_id=42&dry_run=true", {}),
        ("get", "/v1/export?user_id=42", {}),
        ("post", "/v1/export/handoff?user_id=42", {}),
        ("get", "/v1/webhooks/42:1/secret", {}),
        ("post", "/v1/webhooks/42:1/secret/rotate", {}),
        ("post", "/v1/ignored/1/release", {}),
        ("post", "/v1/ignored/1/dismiss", {}),
        ("post", "/v1/ignored/release?user_id=42", {}),
        ("post", "/v1/ignored/dismiss?user_id=42", {}),
    ]
    for method, path, kw in denied:
        r = getattr(ro_client, method)(path, **kw)
        assert r.status_code == 403, (method, path, r.status_code)
    assert client.get("/v1/webhooks/42:1").json()["status"] == "pending"


def test_whoami_reports_role(client, ro_client):
    me = client.get("/v1/whoami").json()
    assert me["role"] == "admin" and me["can_write"] is True
    assert me["actor"].startswith("token:")
    ro = ro_client.get("/v1/whoami").json()
    assert ro == {**ro, "role": "read", "can_write": False}
    assert ro_client.get("/v1/whoami", headers={"authorization": "Bearer x"}).status_code == 401


def test_token_cannot_be_admin_and_readonly(tmp_path):
    from .conftest import make_settings

    with pytest.raises(ValueError, match="api_readonly_tokens"):
        make_settings("sqlite", tmp_path, api_readonly_tokens=[TOKEN])


# ---------------------------------------------------------------- CSV
def test_list_webhooks_csv_with_cursor_and_formula_guard(client):
    for i in range(3):
        client.put(f"/v1/webhooks/42:{i}", json=body("a", user_id="42", event="=cmd()"))
    r = client.get("/v1/webhooks?format=csv&limit=2&user_id=42")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "webhooks.csv" in r.headers["content-disposition"]
    rows = parse_csv(r.text)
    assert len(rows) == 2 and r.headers["x-next-cursor"]
    assert rows[0]["user_id"] == "42" and rows[0]["event"] == "'=cmd()"
    assert rows[0]["created_at"].endswith("Z") and "T" in rows[0]["created_at"]
    nxt = client.get(f"/v1/webhooks?format=csv&limit=2&cursor={r.headers['x-next-cursor']}")
    assert len(parse_csv(nxt.text)) == 1 and "x-next-cursor" not in nxt.headers
    semi = client.get("/v1/webhooks?format=csv&sep=;").text
    assert semi.splitlines()[0].startswith("﻿key;user_id;")
    # JSON continua limitado a 500 por página; CSV vai até 5.000.
    assert client.get("/v1/webhooks?limit=501").status_code == 400
    assert client.get("/v1/webhooks?format=csv&limit=5000").status_code == 200
    assert client.get("/v1/webhooks?format=xml").status_code == 422


def test_ignored_audit_and_report_csv(client, repo, clock):
    since = clock.now_ms()
    client.put("/v1/webhooks/42:1", json=body("pago", user_id="42", terminal=True))
    client.put("/v1/webhooks/42:1", json=body("tarde", user_id="42"))
    rows = parse_csv(client.get("/v1/ignored?format=csv").text)
    assert rows[0]["reason"] == "terminal" and rows[0]["key"] == "42:1"

    client.post("/v1/bulk/abort?user_id=nada")
    client.post("/v1/webhooks/42:1/retry")
    audit = parse_csv(client.get("/v1/audit?format=csv").text)
    assert {"retry", "bulk_abort"} & {a["action"] for a in audit}

    report = parse_csv(client.get(f"/v1/reports/failures?since={since}&format=csv").text)
    assert report[0]["kind"] == "ignored" and report[0]["user_id"] == "42"


# ---------------------------------------------------------------- ignorados em lote
def _ignore_many(client, user, n):
    for i in range(n):
        k = f"/v1/webhooks/{user}:{i}"
        client.put(k, json=body("entregue", user_id=user, terminal=True))
        client.put(k, json=body("atrasado", user_id=user))


def test_bulk_release_ignored_by_user(client, repo):
    _ignore_many(client, "42", 3)
    _ignore_many(client, "7", 1)
    assert client.post("/v1/ignored/release").status_code == 400  # sem filtro
    assert client.post("/v1/ignored/release?status=ignored").status_code == 400
    dry = client.post("/v1/ignored/release?user_id=42&dry_run=true").json()
    assert dry == {"dry_run": True, "matched": 3}
    assert client.get("/v1/ignored?status=ignored&include_total=true").json()["total"] == 4

    r = client.post("/v1/ignored/release?user_id=42", json={"note": "falso positivo"}).json()
    assert r == {"dry_run": False, "released": 3, "changed": 3}
    for i in range(3):
        assert repo.get(f"42:{i}")["payload"]["status"] == "atrasado"
    assert repo.get("7:0")["payload"]["status"] == "entregue"
    left = client.get("/v1/ignored?status=ignored").json()["items"]
    assert [x["user_id"] for x in left] == ["7"]
    # Já liberados não entram de novo.
    assert client.post("/v1/ignored/release?user_id=42").json()["released"] == 0

    entry = client.get("/v1/audit?action=bulk_release_ignored").json()["items"][0]
    assert entry["count"] == 3 and entry["note"] == "falso positivo"
    assert json.loads(entry["target"]) == {"user_id": "42"}


def test_bulk_release_applies_oldest_first(client, repo):
    k = "/v1/webhooks/42:1"
    client.put(k, json=body("entregue", user_id="42", terminal=True))
    client.put(k, json=body("v1", user_id="42"))
    client.put(k, json=body("v2", user_id="42"))
    r = client.post("/v1/ignored/release?key_prefix=42:").json()
    assert r["released"] == 2
    assert repo.get("42:1")["payload"]["status"] == "v2"


def test_bulk_dismiss_ignored_by_reason(client):
    _ignore_many(client, "42", 2)
    assert client.post("/v1/ignored/dismiss?status=released").status_code == 400
    r = client.post("/v1/ignored/dismiss?reason=terminal").json()
    assert r == {"dry_run": False, "dismissed": 2}
    statuses = {x["status"] for x in client.get("/v1/ignored").json()["items"]}
    assert statuses == {"dismissed"}
    assert client.get("/v1/audit?action=bulk_dismiss_ignored").json()["items"][0]["count"] == 2


# ---------------------------------------------------------------- métricas
def test_metrics_ignored_awaiting_review_and_admin_actions(client):
    _ignore_many(client, "42", 2)
    client.post("/v1/ignored/dismiss?user_id=42&limit=1")
    text = client.get("/metrics").text
    assert 'mensageiro_ignored_awaiting_review{reason="terminal"} 1.0' in text
    assert 'mensageiro_admin_actions_total{action="bulk_dismiss_ignored"} 1.0' in text
    assert 'mensageiro_admin_items_total{action="bulk_dismiss_ignored"} 1.0' in text


# ---------------------------------------------------------------- CLI
def test_cli_maintenance_is_audited_as_cli(services, monkeypatch, capsys):
    s = services.settings
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ",".join(s.encryption_keys))
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    cli.main(["maintenance"])
    cli.main(["reencrypt-secrets"])
    capsys.readouterr()
    items = services.repo.list_audit(actor="cli")["items"]
    assert [i["action"] for i in items] == ["reencrypt_secrets", "maintenance"]
    assert json.loads(items[1]["note"])["expired"] == 0


# ---------------------------------------------------------------- texto do relatório
def test_failures_report_summary_text_per_user(client, services, repo, clock):
    since = clock.now_ms()
    client.put("/v1/webhooks/42:1", json=body("a", user_id="42", event="pedido.pago"))
    for c in repo.claim(10):
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 503, False, error="HTTP 503"))
    clock.advance(7 * DAY + 1)
    services.maintenance.expire_due()
    client.put("/v1/webhooks/42:2", json=body("entregue", user_id="42", terminal=True))
    client.put("/v1/webhooks/42:2", json=body("atrasado", user_id="42"))

    r = client.get(f"/v1/reports/failures?since={since}&kinds=expired,ignored").json()
    assert r["tz_offset_minutes"] == -180
    text = r["users"][0]["summary_text"]
    assert "(UTC-03:00)" in text and "2 notificações tiveram problema" in text
    assert "1 não entregue" in text and "1 atualização ignorada" in text
    assert "42:1 (pedido.pago): não confirmado pelo seu endpoint após 1 tentativa" in text
    assert "(última resposta HTTP 503)" in text
    assert "42:2: atualização chegou depois de um estado final" in text
    assert "payload" not in text and "order_id" not in text

    utc = client.get(f"/v1/reports/failures?since={since}&tz_offset_minutes=0").json()
    assert "(UTC+00:00)" in utc["users"][0]["summary_text"]


def test_summary_text_truncates_long_lists():
    from mensageiro.stats import SUMMARY_TEXT_MAX_ITEMS, summary_text

    items = [
        {"kind": "aborted", "key": f"1:{i}", "event": None, "at": 0}
        for i in range(SUMMARY_TEXT_MAX_ITEMS + 5)
    ]
    group = {"total": len(items), "counts": {"aborted": len(items)}, "items": items}
    text = summary_text(group, 0, 1, -180)
    assert text.count("\n- 31/12 21:00 · 1:") == SUMMARY_TEXT_MAX_ITEMS
    assert text.endswith("- e mais 5.")
