"""Correções da 1.7.1 (D-75): erros da API em português, plural dos alertas, painel compartilhado,
favicon, datas do painel e mensagens do backtest."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import resources

import pytest
from fastapi.testclient import TestClient

from mensageiro.api.app import create_app
from mensageiro.api.errors import error_text, http_message, translate, validation_message
from mensageiro.repository import AttemptResult
from mensageiro.texts import plural

from .test_analise_170 import _backtest, link

ENGLISH = ("Field required", "Input should", "Method Not Allowed", "Not Found", "Value error")


def no_english(text: str) -> None:
    for word in ENGLISH:
        assert word not in text, word


# ---------------------------------------------------------------- erros da API
def test_405_and_404_in_portuguese_same_shape(client):
    r = client.post("/v1/shares")
    assert r.status_code == 405
    body = r.json()
    assert body["error"] == "method_not_allowed"
    assert body["message"] == body["detail"] == "método não permitido nesta rota"
    assert "allow" in r.headers
    r = client.get("/v1/nao-existe")
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    no_english(r.text)
    # Mensagem própria do mensageiro continua como estava.
    r = client.get("/v1/ignored/999999")
    assert r.status_code == 404 and r.json()["message"] != "não encontrado"


def test_422_has_error_message_and_translated_detail(client):
    r = client.get("/v1/reports/failures?format=csv")
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "validation_error"
    assert body["message"] == "parâmetro since: campo obrigatório"
    # detail: a lista do FastAPI, mesma estrutura, msg em português (D-53)
    assert body["detail"][0]["type"] == "missing"
    assert body["detail"][0]["loc"] == ["query", "since"]
    assert body["detail"][0]["msg"] == "campo obrigatório"

    r = client.get("/v1/webhooks?limit=abc")
    assert r.json()["message"] == "parâmetro limit: deve ser um número inteiro"
    no_english(r.text)


def test_422_body_errors(client):
    r = client.put(
        "/v1/webhooks/a:1", json={"url": 5, "payload": "x", "labels": {"nome ruim": "x"}}
    )
    body = r.json()
    assert r.status_code == 422 and body["error"] == "validation_error"
    assert "url: deve ser texto" in body["message"]
    assert "payload: deve ser um objeto JSON" in body["message"]
    assert "labels: nome de label inválido" in body["message"]
    no_english(r.text)

    # Validação própria que já cita o campo não repete o nome.
    r = client.put(
        "/v1/webhooks/a:1",
        json={"url": "https://x.example/h", "payload": {}, "source_version": "2026-01-01T00:00"},
    )
    assert r.json()["message"].startswith("source_version: use um inteiro")
    assert "source_version: source_version" not in r.text

    r = client.put(
        "/v1/webhooks/a:1", content=b"{bad", headers={"content-type": "application/json"}
    )
    body = r.json()
    assert body["message"] == "corpo: JSON inválido"
    assert body["detail"][0]["ctx"]["error"] == "nome de campo entre aspas duplas esperado"
    assert "Expecting" not in r.text


def test_batch_item_422_has_message(client):
    bad = {"key": "a:1", "url": 5, "payload": {}, "secret": "whsec_curto"}
    r = client.post("/v1/webhooks:batch", json={"items": [bad]})
    item = r.json()["results"][0]
    assert item["status_code"] == 422 and item["error"] == "validation_error"
    assert "url: deve ser texto" in item["message"]
    assert item["detail"][0]["msg"] == "deve ser texto"
    assert "whsec_curto" not in r.text
    no_english(r.text)


def test_error_texts_unit():
    assert error_text({"type": "nunca_visto", "msg": "Something"}) == "valor inválido (nunca_visto)"
    assert error_text({"type": "literal_error", "ctx": {"expected": "'a' or 'b'"}}) == (
        "valor não aceito; use 'a' ou 'b'"
    )
    assert error_text({"type": "less_than_equal", "ctx": {"le": 500}}) == (
        "deve ser menor ou igual a 500"
    )
    assert error_text({"type": "less_than_equal"}) == "valor fora da faixa"
    assert error_text({"type": "string_too_long"}) == "texto longo demais"
    assert http_message(404, "link inválido ou revogado") == "link inválido ou revogado"
    assert http_message(405, "Method Not Allowed") == "método não permitido nesta rota"
    assert http_message(499, None) == "erro HTTP 499"
    many = [{"type": "missing", "loc": ("query", f"c{i}")} for i in range(7)]
    assert validation_message(many).endswith("; e mais 2")
    assert translate([{"type": "missing", "loc": ("body", "url"), "msg": "Field required"}]) == [
        {"type": "missing", "loc": ("body", "url"), "msg": "campo obrigatório"}
    ]


# ---------------------------------------------------------------- plural dos alertas
def test_plural():
    assert plural(1, "webhook expirou", "webhooks expiraram") == "1 webhook expirou"
    assert plural(0, "webhook expirou", "webhooks expiraram") == "0 webhooks expiraram"
    assert plural(2, "webhook expirou", "webhooks expiraram") == "2 webhooks expiraram"


@pytest.fixture
def settings_overrides():
    return {"max_attempts": 1, "analysis_link": True, "analysis_cache_seconds": 0}


def test_alert_singular_when_one_expired(client, services, clock):
    client.put("/v1/webhooks/o:1", json={"url": "https://down.example/h", "payload": {"a": 1}})
    for c in services.repo.claim(10):
        services.repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 500, False, "HTTP 500"))
    services.maintenance.expire_due()
    services.maintenance.heartbeat("w1", "serve", 0, clock.now_ms())
    alerts = {a["id"]: a for a in client.get("/v1/alerts").json()["alerts"]}
    assert alerts["expired_recently"]["message"].startswith("1 webhook expirou sem confirmação")


# ---------------------------------------------------------------- link de análise
@pytest.fixture
def anon(services):
    with TestClient(create_app(services)) as c:
        yield c


def test_events_carry_generated_at_and_doc_explains_cache(client, anon):
    path = link(client)["path"]
    events = anon.get(path + "/eventos.json?tipo=tentativas").json()
    assert "gerado_em" in events and events["gerado_em"].endswith("Z")
    doc = anon.get(path).text
    assert "O resumo fica em cache por até 1 min" in doc and "`gerado_em`" in doc


# ---------------------------------------------------------------- painel compartilhado e ícone
def test_invalid_share_page_is_styled_portuguese(anon):
    r = anon.get("/share/nao-existe")
    assert r.status_code == 404
    assert '<html lang="pt-BR">' in r.text and "<style>" in r.text and 'rel="icon"' in r.text
    assert "substituído ou revogado" in r.text
    assert r.headers["cache-control"] == "no-store"


def test_favicon(anon):
    r = anon.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert r.text.startswith("<svg")


def test_dashboards_use_fixed_portuguese_dates_and_labels():
    files = resources.files("mensageiro").joinpath("dashboard")
    for name in ("index.html", "share.html"):
        html = files.joinpath(name).read_text(encoding="utf-8")
        assert 'rel="icon"' in html
        # Sem data no idioma do navegador: o texto é fixo em português (D-75).
        assert "toLocaleString()" not in html and "toLocaleTimeString()" not in html
        assert "(undefined," not in html
        assert 'Intl.DateTimeFormat("pt-BR"' in html
    index = files.joinpath("index.html").read_text(encoding="utf-8")
    assert "SEV[x.severity]" in index and "OUTCOME[a.outcome]" in index
    assert "overflow-wrap: anywhere" in index


# ---------------------------------------------------------------- backtest
def test_backtest_friendly_errors(tmp_path, capsys):
    bt = _backtest()
    assert bt.main([str(tmp_path / "nao-existe")]) == 1
    err = capsys.readouterr().err
    assert err.startswith("erro: ") and "Traceback" not in err and "link de hoje" in err

    (tmp_path / "resumo.json").write_text("{}")
    assert bt.main([str(tmp_path)]) == 1
    assert "faltam arquivos" in capsys.readouterr().err

    for name in ("tentativas", "revisoes", "chaves"):
        (tmp_path / f"{name}.json").write_text("[")
    assert bt.main([str(tmp_path)]) == 1
    assert "não é JSON válido" in capsys.readouterr().err


class _Status(BaseHTTPRequestHandler):
    code = 404

    def do_GET(self) -> None:
        self.send_response(self.code)
        self.end_headers()
        self.wfile.write(b"<html>nada</html>" if self.code == 200 else b"")

    def log_message(self, *args: object) -> None:
        pass


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (404, "não vale mais"),
        (429, "espere um minuto"),
        (422, "--dias vai de 1 a 15"),
        (500, "HTTP 500"),
        (200, "não é JSON"),
    ],
)
def test_backtest_link_errors(code, expected, capsys):
    bt = _backtest()
    handler = type("H", (_Status,), {"code": code})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/analysis/anl_x"
        assert bt.main([url]) == 1
    finally:
        server.shutdown()
        server.server_close()
    err = capsys.readouterr().err
    assert expected in err and "Traceback" not in err


def test_backtest_connection_refused(capsys):
    bt = _backtest()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert bt.main([f"http://127.0.0.1:{port}/analysis/anl_x"]) == 1
    assert "conexão recusada" in capsys.readouterr().err


def test_json_helpers_roundtrip():
    # O detail traduzido continua serializável (o handler usa jsonable_encoder).
    assert json.loads(json.dumps(translate([{"type": "missing", "loc": ["query", "x"]}])))
