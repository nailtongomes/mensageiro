"""Link de painel compartilhado por cliente (D-44) e testes em produção com test:// (D-45)."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mensageiro import cli
from mensageiro.api.app import create_app
from mensageiro.schema import share_links
from mensageiro.shares import AccessLogFilter, redact_share_path
from mensageiro.testrun import check_test_url
from mensageiro.worker import Worker

from .conftest import ENC_KEY, TOKEN, make_settings

RO = "ro-token"
URL = "https://cliente.example/hook"


@pytest.fixture
def settings_overrides():
    return {"poll_interval": 0.02, "maintenance_interval": 3600}


@pytest.fixture
def ro_client(services):
    services.settings.api_readonly_tokens = [RO]
    with TestClient(create_app(services), headers={"authorization": f"Bearer {RO}"}) as c:
        yield c


@pytest.fixture
def anon(services):
    """Sem Authorization: como o iframe do cliente."""
    with TestClient(create_app(services)) as c:
        yield c


def put(client, key, user_id, **extra):
    body = {"url": URL, "payload": {"pedido": key, "cpf": "123.456.789-00"}, "user_id": user_id}
    r = client.put(f"/v1/webhooks/{key}", json={**body, **extra})
    assert r.status_code in (200, 201), r.text
    return r


def share(client, user_id="42"):
    r = client.post(f"/v1/shares/{user_id}")
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- link compartilhado
def test_share_link_shows_only_that_user(client, anon):
    put(client, "42:1", "42")
    put(client, "42:2", "42", event="order.pago")
    put(client, "43:1", "43")
    link = share(client, "42")
    assert link["token"].startswith("shr_") and link["replaced"] is False
    assert link["path"] == f"/share/{link['token']}"
    assert link["url"] == f"http://testserver/share/{link['token']}"

    page = anon.get(link["path"])
    assert page.status_code == 200 and "Entregas de webhooks" in page.text
    assert "frame-ancestors *" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"
    assert "noindex" in page.headers["x-robots-tag"]

    data = anon.get(link["path"] + "/data")
    assert data.status_code == 200
    d = data.json()
    assert d["user_id"] == "42"
    assert {x["key"] for x in d["recent"]} == {"42:1", "42:2"}
    assert d["by_status"]["pending"] == 2 and d["pending"]["total"] == 2
    # Sem payload, sem URL completa, sem secrets: só o host do destino.
    text = data.text
    for leaked in ("123.456.789-00", "/hook", "payload", "secret", URL):
        assert leaked not in text
    assert d["recent"][0]["host"] == "cliente.example"


def test_replacing_link_invalidates_the_old_one(client, anon):
    first = share(client)
    second = share(client)
    assert second["replaced"] is True and second["token"] != first["token"]
    assert anon.get(first["path"]).status_code == 404
    assert anon.get(first["path"] + "/data").status_code == 404
    assert anon.get(second["path"] + "/data").status_code == 200
    assert [x["user_id"] for x in client.get("/v1/shares").json()["items"]] == ["42"]


def test_revoke(client, anon):
    link = share(client)
    assert client.delete("/v1/shares/42").status_code == 204
    assert anon.get(link["path"] + "/data").status_code == 404
    assert client.delete("/v1/shares/42").status_code == 404
    assert client.get("/v1/shares").json()["items"] == []


@pytest.mark.parametrize(
    "token", ["shr_naoexiste", "semprefixo", "shr_" + "x" * 200, "..%2F..%2Fdashboard"]
)
def test_unknown_tokens_are_404(client, anon, token):
    share(client)
    assert anon.get(f"/share/{token}").status_code == 404
    assert anon.get(f"/share/{token}/data").status_code == 404


def test_only_the_hash_is_stored_and_audit_has_no_token(client, services):
    link = share(client)
    share(client)  # substitui
    client.delete("/v1/shares/42")
    link2 = share(client)
    with services.db.read() as conn:
        stored = conn.execute(select(share_links.c.token_hash)).scalars().all()
    assert stored and link2["token"] not in stored[0] and len(stored[0]) == 64
    audit = client.get("/v1/audit").json()["items"]
    actions = [a["action"] for a in audit if a["action"].startswith("share_")]
    assert actions == ["share_create", "share_revoke", "share_replace", "share_create"]
    assert all(a["target"] == "42" for a in audit if a["action"].startswith("share_"))
    dumped = json.dumps(audit) + client.get("/v1/shares").text
    assert link["token"] not in dumped and link2["token"] not in dumped


def test_readonly_token_lists_but_cannot_manage(client, ro_client):
    share(client)
    assert ro_client.get("/v1/shares").status_code == 200
    assert ro_client.post("/v1/shares/42").status_code == 403
    assert ro_client.delete("/v1/shares/42").status_code == 403


def test_share_needs_full_token(anon):
    assert anon.post("/v1/shares/42").status_code == 401
    assert anon.get("/v1/shares").status_code == 401


def test_attention_lists_retrying_and_expired(client, anon, services):
    put(client, "42:ok", "42")
    put(client, "42:falha", "42")
    with services.db.write() as conn:
        from mensageiro.schema import webhooks

        conn.execute(
            webhooks.update()
            .where(webhooks.c.key == "42:falha")
            .values(attempts=3, last_status_code=500, last_error="HTTP 500")
        )
    d = anon.get(share(client)["path"] + "/data").json()
    assert [x["key"] for x in d["attention"]] == ["42:falha"]
    assert d["attention"][0]["situation"] == "retrying"
    assert d["attention"][0]["last_error"] == "HTTP 500"
    assert d["pending"]["retrying"] == 1


def test_last_used_is_written_at_most_every_five_minutes(client, anon, services, clock):
    link = share(client)

    def last_used():
        return client.get("/v1/shares").json()["items"][0]["last_used_at"]

    assert last_used() is None
    anon.get(link["path"] + "/data")
    first = last_used()
    assert first == clock.now_ms()
    clock.advance(60)
    anon.get(link["path"] + "/data")
    assert last_used() == first
    clock.advance(300)
    anon.get(link["path"] + "/data")
    assert last_used() == clock.now_ms()


def test_frame_ancestors_and_public_url_are_configurable(services, client):
    services.settings.share_frame_ancestors = "https://painel.cliente.com"
    services.settings.public_url = "https://mensageiro.exemplo.com"
    with TestClient(
        create_app(services), headers={"authorization": f"Bearer {TOKEN}"}
    ) as configured:
        link = share(configured)
        assert link["url"] == f"https://mensageiro.exemplo.com/share/{link['token']}"
        csp = configured.get(link["path"]).headers["content-security-policy"]
        assert csp.endswith("frame-ancestors https://painel.cliente.com")


@pytest.mark.parametrize("bad", ["*; script-src *", "a,b", 'x"y', "  "])
def test_frame_ancestors_rejects_header_injection(tmp_path, bad):
    with pytest.raises(ValueError, match="share_frame_ancestors"):
        make_settings("sqlite", tmp_path, share_frame_ancestors=bad)


def test_frame_ancestors_line_breaks_become_spaces(tmp_path):
    s = make_settings("sqlite", tmp_path, share_frame_ancestors="https://a.com\r\n https://b.com")
    assert s.share_frame_ancestors == "https://a.com https://b.com"


def test_access_log_does_not_keep_the_token():
    assert redact_share_path("/share/shr_abc/data?x=1") == "/share/***/data?x=1"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/share/shr_segredo", "1.1", 200),
        None,
    )
    assert AccessLogFilter().filter(record)
    assert "shr_segredo" not in record.getMessage()


# ---------------------------------------------------------------- testes em produção
@pytest.mark.parametrize(
    "url, ok",
    [
        ("test://ok", True),
        ("test://status/500", True),
        ("test://flaky/2", True),
        ("test://flaky", True),
        ("test://timeout", True),
        ("test://status/abc", False),
        ("test://status/99", False),
        ("test://qualquer", False),
    ],
)
def test_test_urls(url, ok):
    assert (check_test_url(url) is None) is ok


def test_put_accepts_test_urls_only_when_enabled(client, services):
    r = client.put("/v1/webhooks/t:1", json={"url": "test://ok", "payload": {}})
    assert r.status_code == 201
    r = client.put("/v1/webhooks/t:2", json={"url": "test://nada", "payload": {}})
    assert r.status_code == 400 and "destino de teste" in r.json()["message"]
    services.settings.test_destinations = False
    with TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"}) as off:
        r = off.put("/v1/webhooks/t:3", json={"url": "test://ok", "payload": {}})
        assert r.status_code == 400 and "esquema" in r.json()["message"]
        assert off.post("/v1/test-run").status_code == 404


def test_test_run_needs_full_token(ro_client):
    assert ro_client.post("/v1/test-run").status_code == 403


def run_until(services, condition, step=None, timeout=10.0):
    """Roda o worker até ``condition()``; ``step()`` pode avançar o relógio entre checagens."""
    network: list[httpx.Request] = []

    def no_network(request):
        network.append(request)
        return httpx.Response(599)

    worker = Worker(
        services.repo,
        services.maintenance,
        services.metrics,
        transport=httpx.MockTransport(no_network),
        run_maintenance=False,
    )

    async def main():
        task = asyncio.create_task(worker.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        done = False
        while loop.time() < deadline:
            done = await asyncio.to_thread(condition)
            if done:
                break
            if step is not None:
                step()
            worker.notify()
            await asyncio.sleep(0.03)
        worker.stop()
        await task
        assert done, "condição não atingida a tempo"

    asyncio.run(main())
    assert network == [], "destino de teste não pode usar a rede"


def test_test_run_scenarios_end_to_end(client, services, clock):
    r = client.post("/v1/test-run", json={"user_id": "teste-x"})
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["user_id"] == "teste-x" and len(run["keys"]) == 5
    keys = {k.split(":")[1].rsplit("-", 1)[0]: k for k in run["keys"]}
    repo = services.repo

    def done():
        g = {name: repo.get(key) for name, key in keys.items()}
        return (
            g["ok"]["status"] == "delivered"
            and g["terminal"]["status"] == "delivered"
            and g["instavel"]["status"] == "delivered"
            and g["erro"]["status"] == "expired"
            and g["timeout"]["status"] == "expired"
        )

    def step():
        clock.advance(11)  # próximo degrau do backoff (5 s / 10 s)
        services.maintenance.run_once()  # expira o que passou do prazo (60 s)

    run_until(services, done, step=step)
    ok = repo.get(keys["ok"])
    assert ok["attempts"] == 1
    flaky = repo.get(keys["instavel"])
    assert flaky["attempts"] == 3
    log = sorted(flaky["attempt_log"], key=lambda a: a["attempt"])
    assert [a["status_code"] for a in log] == [503, 503, 200]
    erro = repo.get(keys["erro"])
    assert erro["last_error"].startswith("HTTP 500")
    timeout = repo.get(keys["timeout"])
    assert timeout["last_error"].startswith("timeout após 2s")
    # O aviso atrasado depois do estado final virou ignorado.
    ignored = client.get("/v1/ignored", params={"user_id": "teste-x"}).json()["items"]
    assert [i["key"] for i in ignored] == [keys["terminal"]]
    audit = client.get("/v1/audit", params={"action": "test_run"}).json()["items"]
    assert audit[0]["target"] == "teste-x" and audit[0]["count"] == 6


def test_test_run_shared_view(client, anon):
    client.post("/v1/test-run")
    d = anon.get(share(client, "teste-mensageiro")["path"] + "/data").json()
    assert d["user_id"] == "teste-mensageiro" and d["pending"]["total"] == 5
    assert {x["host"] for x in d["recent"]} == {"ok", "flaky", "status", "timeout"}


def test_cli_test_run(services, monkeypatch, capsys):
    s = services.settings
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ENC_KEY)
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    cli.main(["test-run", "--user-id", "teste-cli"])
    out = json.loads(capsys.readouterr().out)
    assert out["user_id"] == "teste-cli" and len(out["keys"]) == 5
    for key in out["keys"]:
        assert services.repo.get(key)["user_id"] == "teste-cli"
    audit = services.repo.list_audit(action="test_run")["items"]
    assert audit[0]["actor"] == "cli"
