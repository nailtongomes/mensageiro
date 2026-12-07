"""Link de análise diário (D-74), classe do erro e os quick wins da 1.7.0."""

from __future__ import annotations

import json
import logging
import sys
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mensageiro.analysis import DAY_MS, Analysis
from mensageiro.api.app import create_app
from mensageiro.errorclass import CLASSES, error_class, error_class_expr
from mensageiro.repository import AttemptResult, PutRequest
from mensageiro.schema import attempts
from mensageiro.shares import AccessLogFilter

RO = "ro-token"
URL_OK = "https://loja.example/hook"
URL_BAD = "https://quebrado.example/hook"
SECRET_BITS = ("loja.example", "quebrado.example", "pedido:", "cliente-777", "cpf", "boom-secreto")


@pytest.fixture
def settings_overrides():
    return {"analysis_link": True, "analysis_cache_seconds": 0, "analysis_link_max_ips": 2}


@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as c:
        yield c


@pytest.fixture
def ro_client(services):
    services.settings.api_readonly_tokens = [RO]
    with TestClient(create_app(services), headers={"authorization": f"Bearer {RO}"}) as c:
        yield c


def deliver_round(services, clock, outcome):
    """Reserva o que venceu e grava um resultado por item: ``outcome(url) -> AttemptResult``."""
    repo = services.repo
    claims = repo.claim(50)
    repo.record_attempts([(c, outcome(c)) for c in claims])
    return claims


def result_for(claim, now):
    if "quebrado" in claim.url:
        return AttemptResult(now, 120, 503, False, "HTTP 503 boom-secreto", "boom-secreto body")
    return AttemptResult(now, 40, 200, True, None, "ok")


def seed(client, services, clock):
    for i in range(3):
        body = {"url": URL_OK, "payload": {"cpf": "123"}, "user_id": "cliente-777"}
        assert client.put(f"/v1/webhooks/pedido:{i}", json=body).status_code in (200, 201)
    body = {"url": URL_BAD, "payload": {"cpf": "999"}, "user_id": "cliente-777"}
    assert client.put("/v1/webhooks/pedido:ruim", json=body).status_code in (200, 201)
    for _ in range(3):
        deliver_round(services, clock, lambda c: result_for(c, clock.now_ms()))
        clock.advance(3600)


def link(client):
    r = client.get("/v1/analysis-link")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- token e rotação
def test_link_is_daily_rotatable_and_public(client, anon, services, clock):
    info = link(client)
    assert info["enabled"] is True and info["path"].startswith("/analysis/anl_")
    assert info["url"] == "http://testserver" + info["path"]
    assert info["expires_at"] % DAY_MS == 0 and info["expires_at"] > clock.now_ms()

    doc = anon.get(info["path"])
    assert doc.status_code == 200 and doc.headers["content-type"].startswith("text/plain")
    assert doc.headers["cache-control"] == "no-store"
    assert doc.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in doc.headers["x-robots-tag"]
    assert info["url"] + "/resumo.json" in doc.text and "eventos.json" in doc.text

    # trocar o link de hoje: o anterior para na hora
    r = client.post("/v1/analysis-link/rotate")
    assert r.status_code == 200 and r.json()["rotations_today"] == 1
    assert r.json()["path"] != info["path"]
    assert anon.get(info["path"]).status_code == 404
    assert anon.get(r.json()["path"]).status_code == 200

    # o dia vira: link novo, e a contagem de trocas recomeça
    clock.advance(86400)
    tomorrow = link(client)
    assert tomorrow["path"] not in (info["path"], r.json()["path"])
    assert tomorrow["rotations_today"] == 0
    assert anon.get(r.json()["path"]).status_code == 404


def test_wrong_token_and_admin_only_routes(client, anon, ro_client):
    assert anon.get("/analysis/anl_" + "x" * 32).status_code == 404
    assert anon.get("/analysis/qualquer").status_code == 404
    assert anon.get("/v1/analysis-link").status_code == 401
    assert ro_client.get("/v1/analysis-link").status_code == 403
    assert ro_client.post("/v1/analysis-link/rotate").status_code == 403


@pytest.mark.parametrize("settings_overrides", [{"analysis_link": False}])
def test_disabled_link_says_how_to_enable(client, anon, services):
    info = link(client)
    assert info == {
        "enabled": False,
        "max_ips": 3,
        "how_to_enable": "MENSAGEIRO_ANALYSIS_LINK=true",
    }
    token = services.analysis.token()
    assert anon.get(f"/analysis/{token}").status_code == 404
    assert client.post("/v1/analysis-link/rotate").status_code == 409


@pytest.mark.parametrize(
    "settings_overrides",
    [{"analysis_link": True, "share_rate_limit_per_minute": 2, "analysis_cache_seconds": 0}],
)
def test_link_is_rate_limited(client, anon):
    path = link(client)["path"]
    codes = [anon.get(path).status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]


def test_token_needs_encryption_key_and_differs_per_key(services, clock):
    a = services.analysis
    other = Analysis(services.repo, services.stats, services.alerts, [_other_key()])
    assert a.token() != other.token() and len(a.token()) == 36
    assert a.valid(a.token()) and not a.valid(other.token())


def _other_key() -> str:
    import base64

    return base64.urlsafe_b64encode(b"k" * 32).decode()


# ---------------------------------------------------------------- acesso e uso indevido
def test_each_ip_is_audited_once_a_day_and_many_ips_raise_alert(client, services, caplog):
    path = link(client)["path"]
    caplog.set_level(logging.INFO, logger="mensageiro.analysis")
    for ip in ("10.0.0.1", "10.0.0.1", "10.0.0.2"):
        with TestClient(create_app(services), client=(ip, 5000)) as c:
            assert c.get(path).status_code == 200
    audit = client.get("/v1/audit?action=analysis_link_view").json()["items"]
    views = [e for e in audit if e["action"] == "analysis_link_view"]
    assert sorted(e["target"] for e in views) == ["10.0.0.1", "10.0.0.2"]
    assert not any("anl_" in (e["note"] or "") for e in views)
    assert not any("anl_" in r.getMessage() for r in caplog.records)
    assert [a["ip"] for a in link(client)["accesses_today"]] == ["10.0.0.1", "10.0.0.2"]
    ids = {a["id"] for a in client.get("/v1/alerts").json()["alerts"]}
    assert "analysis_link_misuse" not in ids  # 2 IPs = limite

    with TestClient(create_app(services), client=("10.0.0.3", 5000)) as c:
        assert c.get(path + "/resumo.json").status_code == 200
    alerts = {a["id"]: a for a in client.get("/v1/alerts").json()["alerts"]}
    assert alerts["analysis_link_misuse"]["value"] == 3


def test_access_log_masks_analysis_token():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', None, None
    )
    record.args = ("1.2.3.4", "GET", "/analysis/anl_segredo/resumo.json?dias=7", "1.1", 200)
    AccessLogFilter().filter(record)
    assert "anl_segredo" not in record.getMessage()


# ---------------------------------------------------------------- dados anonimizados
def test_summary_and_events_are_useful_and_anonymous(client, anon, services, clock):
    seed(client, services, clock)
    path = link(client)["path"]

    doc = anon.get(path + "?dias=2").text
    assert not any(bit in doc for bit in SECRET_BITS), doc
    assert "destino-" in doc and "Perguntas" in doc

    summary = anon.get(path + "/resumo.json?dias=2").json()
    raw = json.dumps(summary)
    assert not any(bit in raw for bit in SECRET_BITS), raw
    assert summary["versao"] and summary["janela"]["dias"] == 2
    assert summary["configuracao"]["retry_schedule"]
    dests = {d["destino"]: d for d in summary["destinos"]}
    assert len(dests) == 2 and all(k.startswith("destino-") for k in dests)
    bad = next(d for d in dests.values() if d["falhas"])
    assert bad["falhas"] == 3 and bad["classes"] == {"http_5xx": 3}
    assert sum(d["entregues"] for d in dests.values()) == 3
    failing = [a for a in summary["agora"]["alertas"] if a["id"] == "destination_failing"]
    assert [a["destino"] for a in failing] == [bad["destino"]]

    seen: list[dict] = []
    url = path + "/eventos.json?tipo=tentativas&dias=2&limite=2"
    while url:
        page = anon.get(url).json()
        seen += page["itens"]
        url = page.get("proximo") and page["proximo"].replace("http://testserver", "")
    assert len(seen) == 6 and len({e["id"] for e in seen}) == 6
    assert {e["classe"] for e in seen} == {None, "http_5xx"}
    keys = anon.get(path + "/eventos.json?tipo=chaves&dias=2").json()["itens"]
    revs = anon.get(path + "/eventos.json?tipo=revisoes&dias=2").json()["itens"]
    assert len(keys) == 4 and len(revs) == 4
    everything = json.dumps([seen, keys, revs])
    assert not any(bit in everything for bit in SECRET_BITS), everything
    # o mesmo destino tem o mesmo apelido no resumo e nos eventos
    assert {e["destino"] for e in seen} == set(dests)

    assert anon.get(path + "/eventos.json?tipo=segredos").status_code == 422
    assert anon.get(path + "/resumo.json?dias=99").status_code == 422


# ---------------------------------------------------------------- classe do erro
CASES = [
    (503, "HTTP 503", "http_5xx"),
    (429, "HTTP 429", "http_429"),
    (410, "HTTP 410", "http_410"),
    (404, "HTTP 404", "http_4xx"),
    (301, "redirect", "http_3xx"),
    (204, "fora da política", "http_outro"),
    (None, "timeout: ReadTimeout", "timeout"),
    (None, "destino bloqueado (D-57): 10.0.0.1", "bloqueado"),
    (None, "ConnectError: [Errno -2] Name or service not known", "dns"),
    (None, "ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED]", "tls"),
    (None, "ConnectError: connection refused", "conexao"),
    (None, "algo inesperado", "outro"),
    (None, None, None),
    (200, None, None),
]


@pytest.mark.parametrize(("status", "error", "expected"), CASES)
def test_error_class_python(status, error, expected):
    assert error_class(status, error) == expected
    assert expected is None or expected in CLASSES


def test_error_class_sql_matches_python(services, clock):
    services.repo.put(PutRequest(key="k", url=URL_BAD, payload={}))
    claim = services.repo.claim(1)[0]
    rows = []
    for status, error, _ in CASES:
        rows.append((claim, AttemptResult(clock.now_ms(), 1, status, error is None, error)))
    services.repo.record_attempts(rows[:1])
    with services.db.write() as conn:
        base = conn.execute(select(attempts)).mappings().first()
        assert base is not None
        conn.execute(attempts.delete())
        for i, (status, error, _) in enumerate(CASES):
            row = {k: v for k, v in base.items() if k != "id"}
            conn.execute(
                attempts.insert().values(
                    {**row, "attempt": i + 1, "status_code": status, "error": error}
                )
            )
    expr = error_class_expr(attempts.c.status_code, attempts.c.error)
    with services.db.read() as conn:
        got = conn.execute(select(attempts.c.attempt, expr).order_by(attempts.c.attempt)).all()
    assert [g[1] for g in got] == [c[2] for c in CASES]


# ---------------------------------------------------------------- quick wins
def test_groups_by_error_class_and_average_lag(client, services, clock):
    seed(client, services, clock)
    groups = client.get("/v1/stats/groups?by=error_class").json()["items"]
    by = {g["group"]: g for g in groups}
    assert by["http_5xx"]["failing"] == 1 and by[None]["delivered"] == 3
    hosts = {g["group"]: g for g in client.get("/v1/stats/groups?by=host").json()["items"]}
    assert hosts["loja.example"]["avg_delivery_lag_seconds"] == 0.0
    assert hosts["quebrado.example"]["avg_delivery_lag_seconds"] is None
    assert client.get("/v1/stats/groups?by=classe").status_code == 400


def test_detail_and_failures_csv_carry_error_class(client, services, clock):
    seed(client, services, clock)
    log = client.get("/v1/webhooks/pedido:ruim").json()["attempt_log"]
    assert [a["error_class"] for a in log] == ["http_5xx"] * 3
    assert log[0]["response_excerpt"] == "boom-secreto body"
    ok = client.get("/v1/webhooks/pedido:0").json()["attempt_log"]
    assert ok[0]["error_class"] is None

    clock.advance(8 * 86400)
    services.maintenance.run_once()  # expira o que passou do prazo
    r = client.get("/v1/reports/failures?since=0&format=csv&kinds=expired,ignored")
    header = r.text.lstrip("﻿").splitlines()[0].split(",")
    assert header[-1] == "error_class" and header[:3] == ["kind", "key", "user_id"]
    assert r.text.splitlines()[1].endswith(",http_5xx")
    data = client.get("/v1/reports/failures?since=0").json()
    assert data["users"][0]["items"][0]["error_class"] == "http_5xx"


def test_summary_reports_degraded_hosts_only_with_worker_in_process(client):
    assert client.get("/v1/stats/summary").json()["degraded_hosts"] is None


def test_host_health_snapshot_and_its_alias_in_the_link(client, anon, services):
    from mensageiro.hosthealth import HostHealth

    h = HostHealth(1, 5, 300, 0.25, 32, 8)
    h.observe("quebrado.example", 503, False, 1_000)
    h.observe("loja.example", 200, True, 1_000)
    assert h.snapshot() == [
        {"host": "quebrado.example", "failures": 1, "since": 1_000, "next_test_at": 6_000}
    ]
    services.analysis.degraded_hosts = h.snapshot
    path = link(client)["path"]
    now = anon.get(path + "/resumo.json").json()["agora"]
    assert now["destinos_degradados"][0]["destino"] == services.analysis.alias(
        "destino", "quebrado.example"
    )
    assert "quebrado" not in json.dumps(now)


# ---------------------------------------------------------------- backtest
def _backtest():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "backtest.py"
    spec = importlib.util.spec_from_file_location("backtest", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["backtest"] = module  # as dataclasses procuram o módulo aqui
    spec.loader.exec_module(module)
    return module


def test_backtest_on_the_link_export(client, anon, services, clock, tmp_path):
    seed(client, services, clock)  # 3 entregues e 1 pendente (fica fora da comparação)
    path = link(client)["path"]
    folder = tmp_path / "export"
    folder.mkdir()
    (folder / "resumo.json").write_text(anon.get(path + "/resumo.json?dias=15").text)
    for kind in ("tentativas", "revisoes", "chaves"):
        items = anon.get(f"{path}/eventos.json?tipo={kind}&dias=15").json()["itens"]
        (folder / f"{kind}.json").write_text(json.dumps(items))

    bt = _backtest()
    out = tmp_path / "relatorio.md"
    code = bt.main([str(folder), "--saida", str(out), "--raio", "3600"])
    text = out.read_text()
    assert "## Retrato" in text and "## Contrafactual" in text and "## Validação" in text
    data = bt.load(str(folder), 15)
    _, results = bt.report(data, 3600)
    assert results["validacao"] == {"comparadas": 3, "concordancia": 1.0} and code == 0
    assert results["atual"]["entregues"] == 3
    # encerrar no 4xx não muda nada aqui (as falhas são 5xx); menos tentativas, sim
    assert results["encerrar_no_4xx"] == results["atual"]
    assert results["no_maximo_3_tentativas"]["tentativas"] <= results["atual"]["tentativas"]


def test_backtest_policy_and_inconclusive():
    bt = _backtest()
    p = bt.Policy([60, 300], 200, None, 3600)
    assert [p.delay(n) for n in (1, 2, 3)] == [60, 200, 200]
    r = bt.Revision("chave-1", 1, "destino-a", 0, "delivered")
    # sem nenhuma observação perto: inconclusiva, nunca inventada
    assert bt.simulate(r, p, {}, 300, 10**9).outcome == "inconclusive"
    obs = {"destino-a": [{"inicio": 60_000, "ok": True, "ms": 5, "classe": None}]}
    r.real_attempts = [{"inicio": 0, "ok": False, "ms": 5, "classe": "http_5xx"}]
    s = bt.simulate(r, p, obs, 30, 10**9)
    assert (s.outcome, s.attempts, s.delay_s) == ("delivered", 2, 60.0)
    r.real_attempts = [{"inicio": 0, "ok": False, "ms": 5, "classe": "http_4xx"}]
    stop = bt.Policy([60, 300], 200, None, 3600, stop_on_4xx=True)
    assert bt.simulate(r, stop, obs, 30, 10**9).outcome == "failed"


def test_cli_prints_and_rotates_the_link(services, monkeypatch, capsys):
    from mensageiro import cli

    from .conftest import ENC_KEY, TOKEN

    s = services.settings
    monkeypatch.setenv("MENSAGEIRO_DATABASE_URL", s.database_url)
    monkeypatch.setenv("MENSAGEIRO_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("MENSAGEIRO_ENCRYPTION_KEYS", ENC_KEY)
    monkeypatch.setenv("MENSAGEIRO_API_TOKENS", TOKEN)
    monkeypatch.setenv("MENSAGEIRO_PUBLIC_URL", "https://hooks.example")
    monkeypatch.setenv("MENSAGEIRO_CONFIG_WARNINGS_IGNORE", "weak_token")
    monkeypatch.setenv("MENSAGEIRO_ANALYSIS_LINK", "false")
    with pytest.raises(SystemExit, match="desligado"):
        cli.main(["analysis-link"])
    monkeypatch.setenv("MENSAGEIRO_ANALYSIS_LINK", "true")
    cli.main(["analysis-link"])
    first = capsys.readouterr().out.strip()
    now = int(time.time() * 1000)  # a CLI usa o relógio real; a fixture, um falso
    assert first == "https://hooks.example/analysis/" + services.analysis.token(now)
    cli.main(["analysis-link", "--rotate"])
    second = capsys.readouterr().out.strip()
    assert second.startswith("https://hooks.example/analysis/anl_") and second != first
    assert services.analysis.rotations(now) == 1
