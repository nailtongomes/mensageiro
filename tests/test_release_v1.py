"""Issue #15 e preparação para produção: ingestão de filas legadas (D-49), test://delay e
adequação (D-50), banimento de IP (D-51), smoke (D-52), demo e versão (D-53)."""

from __future__ import annotations

import asyncio
import re
import time
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mensageiro import __version__, cli
from mensageiro.adequacy import Adequacy
from mensageiro.api.app import create_app
from mensageiro.bans import Bans
from mensageiro.policy import resolve
from mensageiro.repository import Claim
from mensageiro.sensitive import MASK
from mensageiro.services import build_services
from mensageiro.shares import redact_share_path
from mensageiro.testrun import check_test_url, delay_seconds, simulate

from .conftest import ENC_KEY, TOKEN, make_settings

ROOT = Path(__file__).resolve().parents[1]
INGEST = "ingest-token-0123456789"
READ = "read-token-0123456789"
URL = "https://cliente.example/cb"


@pytest.fixture
def settings_overrides() -> dict[str, object]:
    return {
        "ingest_tokens": [INGEST],
        "api_readonly_tokens": [READ],
        "client_ip_header": "x-test-ip",
        "version_tie": "replace",
        # Limite baixo para testar o mecanismo (o padrão, 50 em 24 h, em test_issue18.py).
        "auth_ban_max_failures": 3,
        "auth_ban_window_seconds": 600,
    }


# A conexão vem do proxy (o cabeçalho de IP só vale assim, D-58).
PROXY = ("127.0.0.1", 50000)


def item(key: str, status: str, version: str, terminal: bool = False, **extra: object) -> dict:
    return {
        "key": key,
        "url": URL,
        "user_id": "42",
        "source_version": version,
        "terminal": terminal,
        "event": f"order.{status}",
        "sensitive_paths": ["verify_code"],
        "payload": {"verify_code": "vc-secreto", "data": {"task_status": status}},
        **extra,
    }


T1, T2, T3 = (f"2026-12-05T10:00:0{n}-03:00" for n in (1, 2, 3))


def ingest(anon: TestClient, items: object, token: str = INGEST, ip: str = "198.51.100.10"):  # type: ignore[no-untyped-def]
    body = {"items": items} if isinstance(items, list) else items
    return anon.post(f"/v1/ingest/{token}", json=body, headers={"x-test-ip": ip})


@pytest.fixture
def anon(services):  # type: ignore[no-untyped-def]
    with TestClient(create_app(services), client=PROXY) as c:
        yield c


# ---------------------------------------------------------------- D-49 ingestão de filas legadas
def test_ingest_resolves_everything_with_200(anon, client):
    first = ingest(anon, [item("42:1", "executando", T2), item("42:2", "entregue", T2, True)])
    assert first.status_code == 200
    assert [r["outcome"] for r in first.json()["results"]] == ["applied", "applied"]

    again = ingest(
        anon,
        [
            item("42:1", "executando", T2),  # repetição
            item("42:1", "pendente", T1),  # versão menor
            item("42:2", "executando", T3),  # chave fechada
            {"key": "42:3", "user_id": "42", "payload": {"verify_code": "vc-secreto"}},
            "nem é objeto",
        ],
    )
    assert again.status_code == 200
    body = again.json()
    assert [r["outcome"] for r in body["results"]] == [
        "unchanged",
        "stale",
        "ignored",
        "invalid",
        "invalid",
    ]
    assert body["resolved"] == 5 and body["counts"]["invalid"] == 2
    assert "url" in body["results"][3]["message"]
    assert "vc-secreto" not in again.text

    listed = client.get("/v1/ignored", params={"reason": "invalid"}).json()["items"]
    assert {i["key"] for i in listed} == {"42:3", "?"}
    detail = client.get(f"/v1/ignored/{body['results'][3]['ignored_id']}").json()
    assert detail["payload"] == {"verify_code": "vc-secreto"}  # sem sensitive_paths: sem máscara
    audit = client.get("/v1/audit", params={"action": "ingest_invalid"}).json()["items"]
    assert audit and audit[0]["actor"].startswith("ingest:")


def test_ingest_invalid_item_masks_declared_sensitive_paths_and_counts_repeats(anon, client):
    bad = item("42:9", "x", T1)
    bad["url"] = "ftp://nao-permitido"
    for _ in range(2):
        r = ingest(anon, [bad])
        assert r.json()["results"][0]["outcome"] == "invalid"
    [row] = client.get("/v1/ignored", params={"reason": "invalid"}).json()["items"]
    assert row["repeat_count"] == 2 and "esquema" in row["detail"]
    full = client.get(f"/v1/ignored/{row['id']}").json()
    assert full["payload"]["verify_code"] == MASK
    # Inválido nunca é liberável; o lote de liberação o pula.
    r = client.post(f"/v1/ignored/{row['id']}/release")
    assert r.status_code == 400 and "não pode ser liberado" in r.json()["message"]
    bulk = client.post("/v1/ignored/release", params={"all": "true"}).json()
    assert bulk["released"] == 0
    assert client.post(f"/v1/ignored/{row['id']}/dismiss").status_code == 200


def test_ingest_invalid_body_is_recorded(anon, client):
    for body in ({"nada": 1}, {"items": []}, [1, 2]):
        r = anon.post(f"/v1/ingest/{INGEST}", json=body)
        assert r.status_code == 200 and r.json()["invalid_body"] is True
    r = anon.post(f"/v1/ingest/{INGEST}", content=b"{quebrado", headers={"x-test-ip": "1.2.3.4"})
    assert r.status_code == 200
    rows = client.get("/v1/ignored", params={"reason": "invalid"}).json()["items"]
    assert len(rows) == 4 and all(r["detail"].startswith("corpo inválido") for r in rows)


def test_ingest_wrong_token_is_401_and_api_token_is_not_accepted(anon):
    assert ingest(anon, [item("42:1", "x", T1)], token="errado").status_code == 401
    assert ingest(anon, [item("42:1", "x", T1)], token=TOKEN).status_code == 401
    assert anon.get(f"/v1/webhooks/42:1?token={INGEST}").status_code == 401


def test_ingest_goes_to_spool_with_database_down(anon, services, monkeypatch):
    from .test_spool import consolidate, db_down

    real = services.repo.put_many
    monkeypatch.setattr(services.repo, "put_many", db_down)
    r = ingest(anon, [item("42:1", "executando", T1)])
    assert r.status_code == 200 and r.json()["results"][0]["outcome"] == "queued"
    monkeypatch.setattr(services.repo, "put_many", real)
    assert consolidate(services).applied == 1
    assert services.repo.get("42:1")["event"] == "order.executando"


def test_ingest_without_spool_and_database_down_is_503(services, monkeypatch):
    from .test_spool import db_down

    services.spool = None
    monkeypatch.setattr(services.repo, "put_many", db_down)
    with TestClient(create_app(services), client=PROXY) as anon:
        r = ingest(anon, [item("42:1", "executando", T1)])
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    assert r.json()["results"][0]["outcome"] == "temporary"


def test_ingest_token_is_masked_in_access_log():
    line = f'1.2.3.4 - "POST /v1/ingest/{INGEST} HTTP/1.1" 200'
    assert redact_share_path(line) == '1.2.3.4 - "POST /v1/ingest/*** HTTP/1.1" 200'
    assert redact_share_path("GET /share/shr_x/data") == "GET /share/***/data"


def test_ingest_tokens_are_validated():
    with pytest.raises(ValueError, match="16 caracteres"):
        make_settings("sqlite", Path("/tmp"), ingest_tokens=["curto"])
    with pytest.raises(ValueError, match="não pode ser também"):
        make_settings("sqlite", Path("/tmp"), ingest_tokens=[TOKEN * 3], api_tokens=[TOKEN * 3])


def test_ingest_invalid_alert_ignores_test_user(anon, services):
    services.settings.alert_failure_rate_min_attempts = 10**6
    ingest(anon, [{"key": "teste-mensageiro:x", "user_id": services.settings.test_user_id}])
    assert "ingest_invalid" not in {a.id for a in services.alerts.evaluate()}
    ingest(anon, [{"key": "42:x", "user_id": "42"}])
    alerts = {a.id: a for a in services.alerts.evaluate()}
    assert alerts["ingest_invalid"].value == 1


# ---------------------------------------------------------------- D-51 banimento de IP
def test_wrong_tokens_ban_the_ip_until_removed(services, anon, client, clock):
    bad = {"authorization": "Bearer chave-errada", "x-test-ip": "203.0.113.7"}
    good = {"authorization": f"Bearer {TOKEN}", "x-test-ip": "203.0.113.7"}
    for _ in range(2):
        assert anon.put("/v1/webhooks/42:1", json={}, headers=bad).status_code == 401
    assert anon.get("/v1/webhooks", headers=good).status_code == 200  # ainda não
    assert anon.put("/v1/webhooks/42:1", json={}, headers=bad).status_code == 401  # 3ª: bane
    blocked = anon.get("/v1/webhooks", headers=good)
    assert blocked.status_code == 403 and blocked.json()["error"] == "ip_banned"
    assert anon.get("/health", headers=good).status_code == 200  # saúde continua aberta
    assert anon.get("/ready", headers=good).status_code == 200

    other = {"x-test-ip": "198.51.100.1"}
    [ban] = client.get("/v1/bans", headers=other).json()["items"]
    assert ban["ip"] == "203.0.113.7" and ban["failures"] == 3
    assert "ip_banned" in {a.id for a in services.alerts.evaluate()}
    clock.advance(3600)  # não expira sozinho
    assert anon.get("/v1/webhooks", headers=good).status_code == 403

    assert client.delete("/v1/bans/203.0.113.7", headers=other).status_code == 204
    assert client.delete("/v1/bans/203.0.113.7", headers=other).status_code == 404  # nem observado
    assert anon.get("/v1/webhooks", headers=good).status_code == 200
    audit = client.get("/v1/audit", headers=other).json()["items"]
    assert {"ip_banned", "ip_unbanned"} <= {a["action"] for a in audit}


def test_ban_window_missing_token_and_private_networks(services, anon, clock):
    def bad(ip: str, auth: str | None = "Bearer errada") -> int:
        headers = {"x-test-ip": ip, **({"authorization": auth} if auth else {})}
        return anon.post("/v1/webhooks:batch", json={"items": []}, headers=headers).status_code

    for _ in range(2):
        bad("203.0.113.8")
    clock.advance(services.settings.auth_ban_window_seconds + 1)
    bad("203.0.113.8")  # as duas antigas saíram da janela
    assert not services.bans.is_banned("203.0.113.8")
    for _ in range(5):
        bad("203.0.113.9", auth=None)  # sem token: não é adivinhação
        bad("10.1.2.3")  # rede privada: nunca banida (proxy interno)
        bad("::1")
    assert not services.bans.list()


def test_wrong_ingest_token_and_readonly_routes_count(services, anon):
    for _ in range(2):
        ingest(anon, [], token="errado-errado-errado", ip="203.0.113.20")
    anon.get("/v1/whoami", headers={"authorization": "Bearer x", "x-test-ip": "203.0.113.20"})
    [ban] = services.bans.list()
    assert ban["ip"] == "203.0.113.20" and ban["last_route"] == "GET /v1/whoami"
    r = ingest(anon, [item("42:1", "x", T1)], ip="203.0.113.20")  # token certo, IP banido
    assert r.status_code == 403


def test_bans_survive_restart_and_cli_unban(services, anon, backend, monkeypatch, capsys):
    for _ in range(3):
        anon.get("/v1/alerts", headers={"authorization": "Bearer x", "x-test-ip": "203.0.113.30"})
    fresh = Bans(services.repo, services.settings)
    assert not fresh.is_banned("203.0.113.30")
    fresh.refresh()
    assert fresh.is_banned("203.0.113.30")

    s = services.settings
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ENC_KEY)
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    cli.main(["bans"])
    assert "203.0.113.30" in capsys.readouterr().out
    cli.main(["unban", "203.0.113.30"])
    assert "removido" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="não está banido"):
        cli.main(["unban", "203.0.113.30"])
    services.bans.refresh()
    assert not services.bans.is_banned("203.0.113.30")


def test_ban_can_be_disabled(services):
    services.settings.auth_ban_max_failures = 0
    bans = Bans(services.repo, services.settings)
    assert all(bans.count_failure("203.0.113.40") is None for _ in range(10))


# ---------------------------------------------------------------- D-50 test://delay
def claim_for(services, url: str, timeout: float = 10.0) -> Claim:  # type: ignore[no-untyped-def]
    s = services.settings.model_copy(update={"timeout_seconds": timeout})
    return Claim(
        id=1,
        key="k",
        revision=1,
        url=url,
        url_host="",
        body=b"{}",
        message_id="m",
        lease_token="t",
        attempts=0,
        policy=resolve(None, s),
        secrets=[],
        source_version=None,
        replay_of_revision=None,
        expires_at=None,
        event=None,
    )


def test_delay_destination_validation():
    assert check_test_url("test://delay/2000") is None
    assert check_test_url("test://delay/0") is None
    assert "milissegundos" in (check_test_url("test://delay/60001") or "")
    assert "milissegundos" in (check_test_url("test://delay/abc") or "")
    assert delay_seconds("test://delay/1500") == 1.5 and delay_seconds("test://ok") == 0


def test_delay_destination_result(services):
    ok = simulate(claim_for(services, "test://delay/1500"), 0)
    assert ok.success and ok.status_code == 200 and ok.duration_ms == 1500
    late = simulate(claim_for(services, "test://delay/3000", timeout=2), 0)
    assert not late.success and "timeout após 2s" in (late.error or "")


def test_delay_destination_really_waits(services):
    from mensageiro.worker import Worker

    worker = Worker(services.repo, services.maintenance, services.metrics)
    t0 = time.perf_counter()
    result = asyncio.run(worker.send(None, claim_for(services, "test://delay/200")))  # type: ignore[arg-type]
    assert result.success and time.perf_counter() - t0 >= 0.19


# ---------------------------------------------------------------- /v1/info e /v1/smoke
def test_info_for_integrations(client, anon):
    info = client.get("/v1/info").json()
    assert info["version"] == __version__ and info["version_tie"] == "replace"
    assert info["ingest_enabled"] and info["auth_ban"]["max_failures"] == 3
    assert info["test_user_id"] == "teste-mensageiro" and not info["demo"]
    assert INGEST not in str(info) and TOKEN not in str(info)
    assert anon.get("/v1/info", headers={"authorization": f"Bearer {READ}"}).status_code == 200


@pytest.fixture
def live(backend, tmp_path):  # type: ignore[no-untyped-def]
    """Serviço com worker e relógio real (entregas de verdade, sem rede)."""
    from .conftest import _reset_pg

    if backend == "postgres":
        _reset_pg()
    svc = build_services(
        make_settings(
            backend,
            tmp_path,
            ingest_tokens=[INGEST],
            version_tie="replace",
            success_status_codes=[200, 201, 202, 204],
            poll_interval=0.05,
        )
    )
    with TestClient(
        create_app(svc, run_worker=True),
        headers={"authorization": f"Bearer {TOKEN}"},
        client=PROXY,
    ) as c:
        yield svc, c
    svc.db.dispose()


def test_smoke_end_to_end(live):
    _, c = live
    r = c.post("/v1/smoke")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["status"] == "delivered" and body["attempts"] == 1
    assert body["key"].startswith("teste-mensageiro:smoke-")
    bad = c.post("/v1/smoke", json={"url": "test://status/500", "timeout_seconds": 1})
    assert bad.status_code == 503 and bad.json()["failed"] == "destination"


def test_smoke_reports_stopped_worker(client):
    r = client.post("/v1/smoke", json={"timeout_seconds": 1})
    assert r.status_code == 503 and r.json()["failed"] == "worker"


def test_smoke_real_url_needs_full_token(anon):
    h = {"authorization": f"Bearer {READ}"}
    assert anon.post("/v1/smoke", json={"url": URL}, headers=h).status_code == 403


# ---------------------------------------------------------------- D-50 roteiro de adequação
def test_adequacy_passes_against_the_service(live):
    _, c = live
    report = Adequacy(c, TOKEN, ingest_token=INGEST, check_bad_token=True, wait_seconds=20)
    report.run_all()
    failed = [(x.id, x.detail) for x in report.report.checks if x.ok is not True]
    assert not failed, report.report.text()
    assert report.report.warnings == []
    assert len(report.report.checks) == 12


def test_adequacy_warns_about_server_config(services, client):
    adequacy = Adequacy(client, TOKEN)
    adequacy.check_server()
    assert "SUCCESS_STATUS_CODES" not in " ".join(adequacy.report.warnings)  # 2xx atende (D-88)
    services.settings.version_tie = "reject"
    services.settings.success_status_codes = [200]
    adequacy.check_server()
    text = " ".join(adequacy.report.warnings)
    assert "VERSION_TIE=reject" in text and "SUCCESS_STATUS_CODES" in text


# ---------------------------------------------------------------- demo e versão (D-53)
def test_demo_seeder_populates_everything(live, monkeypatch):
    from mensageiro import demo

    svc, c = live
    svc.bans.header = b"x-demo-client-ip"
    seeder = demo.Seeder("http://testserver", TOKEN)
    seeder.http = c
    monkeypatch.setattr(demo.time, "sleep", lambda _s: None)
    out = seeder.seed()
    assert "/share/shr_" in out["share"]
    users = {w["user_id"] for w in c.get("/v1/webhooks", params={"limit": 200}).json()["items"]}
    assert {"101", "102", "103", "104", "105"} <= users
    assert [b["ip"] for b in svc.bans.list()] == ["198.51.100.23"]  # banido à mão
    assert [w["ip"] for w in svc.bans.watching()] == ["203.0.113.7"]  # em observação


def test_version_is_consistent_and_in_changelog():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__
    changelog = (ROOT / "CHANGELOG.md").read_text()
    top = re.search(r"^## \[(\d+\.\d+\.\d+[^\]]*)\]", changelog, re.MULTILINE)
    assert top and top.group(1) == __version__


def test_dockerfile_pins_base_images():
    text = (ROOT / "Dockerfile").read_text()
    # Só linhas FROM com a imagem escrita: é o que o Dependabot sabe atualizar (D-56).
    assert not re.search(r"^ARG ", text.split("\nFROM", 1)[0], re.MULTILINE)
    assert "${" not in "".join(re.findall(r"^FROM .*", text, re.MULTILINE))
    images = re.findall(r"^FROM (\S+)", text, re.MULTILINE)
    assert set(re.findall(r"--from=(\S+)", text)) <= {"uv", "build"}
    assert len(images) >= 3
    for image in images:
        assert re.search(r":\d+\.\d+\.\d+", image), f"imagem sem versão exata: {image}"


def test_compose_files_pin_versions_and_limit_resources():
    for name in ("compose.yaml", "deploy/compose.sqlite.yml", "deploy/compose.postgres.yml"):
        text = (ROOT / name).read_text()
        assert ":latest" not in text, name
        assert "cpus:" in text and "memory:" in text, name
