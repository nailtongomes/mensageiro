"""Contrato da análise, privacidade, paginação e validação sem efeitos (D-76/77)."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mensageiro.api.app import create_app
from mensageiro.repository import AttemptResult
from mensageiro.schema import attempts

from .test_analise_170 import SECRET_BITS, link, seed


@pytest.fixture
def settings_overrides():
    return {"analysis_link": True, "analysis_cache_seconds": 0, "api_readonly_tokens": ["readonly"]}


@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as client:
        yield client


def test_contract_evidence_samples_and_privacy(client, anon, services, clock):
    seed(client, services, clock)
    path = link(client)["path"]
    summary = anon.get(path + "/resumo.json?dias=1").json()
    assert summary["schema_version"] == 1
    assert summary["totais"]["falhas"]["atual"] == 3
    assert summary["totais"]["falhas"]["anterior"] == 0
    assert summary["totais"]["falhas"]["variacao_percentual"] is None
    assert summary["cobertura"]["completa"] is None
    assert summary["cobertura"]["primeira_tentativa_disponivel"]
    assert summary["cobertura"]["retencao_tentativas_s"] > 0
    good = next(d for d in summary["destinos"] if d["entregues"])
    assert good["atraso_ate_entrega_s"]["amostras"] == 3
    assert good["denominadores"]["acerto_na_primeira"] == {"numerador": 3, "denominador": 3}
    bad = next(d for d in summary["destinos"] if d["falhas"])
    assert bad["duracao_envio_ms"]["amostras"] == 3
    assert bad["atraso_ate_entrega_s"]["p95"] is None
    finding = summary["achados"][0]
    assert finding["destino"] == bad["destino"]
    assert finding["evidencia"]["falhas"] == 3
    assert finding["evidencia"]["classes"] == {"http_5xx": 3}
    schema = anon.get(path + "/schema.json")
    assert schema.json()["schema_version"] == 1
    assert "amostras" in schema.json()["percentis"]
    compact = anon.get(path + "/compacto.md?dias=1")
    assert bad["destino"] in compact.text and "/resumo.json" in compact.text
    panel = anon.get(path + "/painel")
    assert panel.status_code == 200 and '<html lang="pt-BR">' in panel.text
    assert "frame-ancestors 'none'" in panel.headers["content-security-policy"]
    for response in (schema, compact, panel):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
    assert not any(secret in json.dumps(summary) + compact.text for secret in SECRET_BITS)
    client.post("/v1/analysis-link/rotate")
    for suffix in ("/painel", "/compacto.md", "/schema.json"):
        assert anon.get(path + suffix).status_code == 404


@pytest.mark.parametrize("kind", ["tentativas", "revisoes", "chaves"])
def test_filtered_pagination_preserves_cutoff_and_aliases(client, anon, services, clock, kind):
    seed(client, services, clock)
    path = link(client)["path"]
    bad = next(d for d in services.analysis.summary(1)["destinos"] if d["falhas"])
    first = anon.get(path + f"/eventos.json?tipo={kind}&dias=1&limite=1&destino={bad['destino']}")
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["itens"]) == 1
    item = page["itens"][0]
    filters = {"destino": item["destino"], "cliente": item["cliente"], "chave": item["chave"]}
    for name, value in filters.items():
        result = anon.get(path + f"/eventos.json?tipo={kind}&{name}={value}").json()
        assert result["itens"] and all(i[name] == value for i in result["itens"])
    if kind == "tentativas":
        params = parse_qs(urlsplit(page["proximo"]).query)
        assert params["corte"] == [str(page["corte"])]
        assert params["destino"] == [item["destino"]]
        clock.advance(3600)
        claims = services.repo.claim(50)
        services.repo.record_attempts(
            [(c, AttemptResult(clock.now_ms(), 10, 503, False, "HTTP 503")) for c in claims]
        )
        seen = page["itens"]
        while page["proximo"]:
            page = anon.get(page["proximo"]).json()
            seen += page["itens"]
        assert len(seen) == 3
        assert all(i["inicio"] < int(params["corte"][0]) for i in seen)
    empty = anon.get(path + f"/eventos.json?tipo={kind}&destino=destino-00000000").json()
    assert empty["itens"] == [] and empty["proximo"] is None


def test_error_class_filters_and_invalid_arguments(client, anon, services, clock):
    seed(client, services, clock)
    path = link(client)["path"] + "/eventos.json"
    result = anon.get(path + "?classe=http_5xx").json()
    assert len(result["itens"]) == 3
    assert all(i["classe"] == "http_5xx" for i in result["itens"])
    assert anon.get(path + "?classe=dns").json()["itens"] == []
    for query in (
        "classe=segredo",
        "tipo=chaves&classe=dns",
        "destino=loja.example",
        "corte=-1",
        f"corte={clock.now_ms() + 60000}",
    ):
        response = anon.get(path + "?" + query)
        assert response.status_code == 422, response.text
        assert response.json()["retryable"] is False


def test_empty_and_comparison_with_previous_window(client, anon, services, clock):
    path = link(client)["path"]
    empty = anon.get(path + "/resumo.json?dias=1").json()
    assert empty["achados"] == [] and empty["destinos"] == []
    assert empty["cobertura"]["primeira_tentativa_disponivel"] is None
    seed(client, services, clock)
    clock.advance(86400)
    summary = services.analysis.summary(1)
    assert summary["totais"]["entregues"]["atual"] == 0
    assert summary["totais"]["entregues"]["anterior"] == 3
    assert summary["totais"]["entregues"]["variacao_percentual"] == -100
    comparison = summary["comparacao"]["latencia_por_destino"]
    assert comparison and all(row["atual"] is None for row in comparison)
    assert any(row["anterior"]["amostras"] == 3 for row in comparison)


def test_validation_uses_put_rules_and_has_no_effects(client, anon, services):
    payload = {
        "url": "https://loja.example/hook",
        "payload": {"cpf": "123"},
        "delivery": {"max_attempts": 3},
        "sensitive_paths": ["cpf"],
    }
    route = "/v1/webhooks/pedido:validar/validate"
    before = services.analysis.summary(1)
    response = client.post(route, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["valid"] is True
    assert response.json()["delivery"]["max_attempts"] == 3
    assert response.json()["delivery"]["ttl_seconds"] == services.settings.ttl_seconds
    assert "cpf" not in response.text
    assert client.get("/v1/webhooks/pedido:validar").status_code == 404
    after = services.analysis.summary(1)
    assert before["totais"] == after["totais"]
    assert anon.post(route, json=payload).status_code == 401
    assert (
        anon.post(route, json=payload, headers={"Authorization": "Bearer readonly"}).status_code
        == 403
    )
    for invalid in (
        {"url": "http://127.0.0.1/private", "payload": {}},
        {"url": "https://loja.example", "payload": {}, "delivery": {"ttl_seconds": 999999999}},
        {"url": "bad"},
    ):
        a = client.post(route, json=invalid)
        b = client.put("/v1/webhooks/pedido:validar", json=invalid)
        assert a.status_code == b.status_code
        assert a.json()["error"] == b.json()["error"]
        assert a.json()["retryable"] is False


def test_guide_discovery_and_recovery(client, anon):
    guide = anon.get("/agents.md")
    assert guide.status_code == 200 and "source_version" in guide.text
    info = client.get("/v1/info").json()
    assert info["agent_guide"] == "/agents.md" and info["analysis_schema_version"] == 1
    assert info["validation_path"] in anon.get("/openapi.json").json()["paths"]
    error = anon.get("/v1/info")
    assert error.status_code == 401 and error.json()["retryable"] is False
    assert "Authorization" in error.json()["next_action"]


def test_superseded_attempts_have_explicit_denominator(client, anon, services, clock):
    seed(client, services, clock)
    with services.db.write() as conn:
        row_id = conn.execute(select(attempts.c.id).where(attempts.c.success.is_(False))).scalar()
        conn.execute(attempts.update().where(attempts.c.id == row_id).values(outcome="superseded"))
    summary = services.analysis.summary(1)
    bad = next(d for d in summary["destinos"] if d["falhas"])
    assert bad["tentativas"] == 3 and bad["falhas"] == 2
    assert bad["taxa_falha"] == round(2 / 3, 4)
    assert bad["denominadores"]["taxa_falha"]["denominador"] == 3
    assert summary["comparacao"]["taxas"]["atual"]["denominador"] == 6
