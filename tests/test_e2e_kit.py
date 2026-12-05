"""Kit do teste de ponta a ponta em produção (FlaskHub → mensageiro → n8n).

- O fluxo do n8n (``examples/n8n``) está em dia com os .js, e o receptor roda no Node conferindo
  assinaturas feitas pelo próprio mensageiro (sem Node, esses testes são pulados).
- ``examples/flaskhub/e2e.py`` roda contra a API real, com o worker entregando a um "n8n" de
  teste que segue as mesmas regras do receptor (assinatura, ``?falhar``, ``?status``,
  ``?verify_code``).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from mensageiro.api.app import create_app
from mensageiro.crypto import generate_secret, sign
from mensageiro.hashing import encode_payload
from mensageiro.headers import delivery_headers
from mensageiro.worker import Worker

from .conftest import TOKEN

ROOT = Path(__file__).resolve().parents[1]
N8N = ROOT / "examples" / "n8n"
sys.path.insert(0, str(ROOT / "examples" / "flaskhub"))
_spec = importlib.util.spec_from_file_location("flaskhub_e2e", ROOT / "examples/flaskhub/e2e.py")
assert _spec is not None and _spec.loader is not None
e2e = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = e2e
_spec.loader.exec_module(e2e)

N8N_URL = "https://n8n.exemplo.com/webhook/mensageiro-e2e"
LOG_URL = "https://n8n.exemplo.com/webhook/mensageiro-e2e-log"


# ---------------------------------------------------------------- fluxo do n8n
def test_workflow_json_is_in_sync_with_the_js():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts/n8n_workflow.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout
    wf = json.loads((N8N / "mensageiro-e2e.json").read_text())
    nodes = {n["name"]: n for n in wf["nodes"]}
    hook = nodes["Webhook do mensageiro"]["parameters"]
    assert hook["httpMethod"] == "POST" and hook["path"] == "mensageiro-e2e"
    assert hook["responseMode"] == "responseNode" and hook["options"]["rawBody"] is True
    assert nodes["Ler registro (GET)"]["parameters"]["path"] == "mensageiro-e2e-log"
    code = nodes["Conferir assinatura e registrar"]["parameters"]["jsCode"]
    assert "require(" not in code  # roda sem liberar módulos no n8n
    assert set(wf["connections"]) == {
        "Webhook do mensageiro",
        "Conferir assinatura e registrar",
        "Ler registro (GET)",
        "Registro do teste",
    }


HARNESS = """
const { readFileSync, writeFileSync } = require('node:fs');
const [codeFile, reqFile, stateFile] = process.argv.slice(2);
const req = JSON.parse(readFileSync(reqFile, 'utf8'));
let state = {};
try { state = JSON.parse(readFileSync(stateFile, 'utf8')); } catch (e) {}
const item = { json: { headers: req.headers, query: req.query, body: JSON.parse(req.raw) },
               binary: req.noRaw ? undefined : { data: {} } };
const ctx = { helpers: { getBinaryDataBuffer: async () => Buffer.from(req.raw, 'utf8') } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const fn = new AsyncFunction('$input', '$getWorkflowStaticData', readFileSync(codeFile, 'utf8'));
fn.call(ctx, { first: () => item }, () => state).then((out) => {
  writeFileSync(stateFile, JSON.stringify(state));
  process.stdout.write(JSON.stringify(out[0].json));
});
"""


@pytest.fixture
def receptor(tmp_path: Path):  # type: ignore[no-untyped-def]
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js não instalado")
    secret = generate_secret()
    code = (N8N / "receptor.js").read_text().replace("whsec_COLE_AQUI_O_SEGREDO_DO_TESTE", secret)
    (tmp_path / "rec.js").write_text(code)
    (tmp_path / "harness.js").write_text(HARNESS)
    body = encode_payload(
        {
            "verify_code": "E2E-1234",
            "message": "Petição — ç",
            "data": {"task_status": "x", "v": 1.0},
        }
    )

    def call(  # type: ignore[no-untyped-def]
        secrets=None, revision=1, ts=None, query=None, attempt=1, no_raw=False, code_file="rec.js"
    ):
        headers = delivery_headers(
            secrets=secrets or [secret],
            message_id=f"msg_{revision}_{attempt}",
            timestamp=ts or int(time.time()),
            body=body.encode(),
            key="teste-mensageiro:e2e-abc-simples",
            revision=revision,
            attempt=attempt,
            source_version=5,
            replay_of_revision=None,
            event="order.x",
        )
        req = {"headers": headers, "raw": body, "query": query or {}, "noRaw": no_raw}
        (tmp_path / "req.json").write_text(json.dumps(req))
        out = subprocess.run(
            [
                node,
                str(tmp_path / "harness.js"),
                str(tmp_path / code_file),
                str(tmp_path / "req.json"),
                str(tmp_path / "state.json"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(out.stdout)

    call.tmp = tmp_path  # type: ignore[attr-defined]
    return call


def test_receptor_accepts_the_real_signature_and_flags_order(receptor):
    ok = receptor()
    assert ok["status"] == 200 and ok["resposta"]["recebido"]["assinatura"] == "ok"
    assert ok["resposta"]["recebido"]["corpo"] == "bruto"  # 1.0 só confere com o corpo bruto
    assert receptor(revision=3)["resposta"]["recebido"]["ordem"] == "ok"
    late = receptor(revision=2)["resposta"]["recebido"]["ordem"]
    assert late.startswith("fora de ordem")
    assert receptor(secrets=[generate_secret(), generate_secret()])["status"] == 401


def test_receptor_test_switches(receptor):
    bad = receptor(secrets=[generate_secret()])
    assert bad["status"] == 401 and "segredo do n8n" in bad["resposta"]["motivo"]
    old = receptor(ts=int(time.time()) - 3600)
    assert old["status"] == 401 and "tolerância" in old["resposta"]["motivo"]
    assert receptor(query={"falhar": "2"}, attempt=2)["status"] == 503
    assert receptor(query={"falhar": "2"}, attempt=3)["status"] == 200
    assert receptor(query={"status": "410"})["status"] == 410
    assert receptor(query={"verify_code": "E2E-1234"})["status"] == 200
    masked = receptor(query={"verify_code": "outro"})
    assert masked["status"] == 422 and "verify_code" in masked["resposta"]["motivo"]
    rebuilt = receptor(no_raw=True)["resposta"]["recebido"]["corpo"]
    assert rebuilt.startswith("remontado")


def test_receptor_without_secret_says_so(receptor):
    (receptor.tmp / "raw.js").write_text((N8N / "receptor.js").read_text())
    out = receptor(code_file="raw.js")
    assert out["status"] == 500 and "segredo não configurado" in out["resposta"]["motivo"]


def test_signature_rotation_is_accepted(receptor):
    secret = (receptor.tmp / "rec.js").read_text().split("const SEGREDO = '")[1].split("'")[0]
    assert receptor(secrets=[generate_secret(), secret])["status"] == 200
    assert sign(secret, "m", 1, b"x").startswith("v1,")


# ---------------------------------------------------------------- e2e.py contra a API real
class _Body(httpx.AsyncByteStream):
    """Corpo em stream: o worker lê o trecho da resposta com ``aiter_raw`` (D-40)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        yield self.data


class FakeN8n:
    """Mesmas regras do receptor.js, em Python, para o worker entregar dentro do teste."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.log: list[dict[str, Any]] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if self.down:
            return httpx.Response(404, json={"message": "webhook not registered"})
        if request.method == "GET":
            run = query.get("run", "")
            items = [r for r in self.log if f"-{run}-" in r["chave"]]
            return httpx.Response(200, json={"total": len(items), "itens": items})
        h = request.headers
        body = request.content
        expected = sign(self.secret, h["webhook-id"], int(h["webhook-timestamp"]), body)
        payload = json.loads(body)
        attempt = int(h.get("x-mensageiro-attempt", "1"))
        status, motivo = 200, None
        if expected not in h["webhook-signature"].split(" "):
            status, motivo = 401, "assinatura inválida: o segredo do n8n não é o mesmo"
        elif "status" in query:
            status = int(query["status"])
        elif "verify_code" in query and payload.get("verify_code") != query["verify_code"]:
            status, motivo = 422, "verify_code mascarado"
        elif "falhar" in query and attempt <= int(query["falhar"]):
            status, motivo = 503, "falha controlada pelo teste"
        self.log.append(
            {
                "chave": h["x-mensageiro-key"],
                "revisao": int(h["x-mensageiro-revision"]),
                "tentativa": attempt,
                "resposta": status,
                "assinatura": "ok" if status != 401 else "inválida",
                "ordem": "ok",
                "corpo": "bruto",
                "task_status": payload["data"]["task_status"],
                "verify_code": payload.get("verify_code"),
            }
        )
        answer = json.dumps({"ok": status == 200, "motivo": motivo}, ensure_ascii=False).encode()
        return httpx.Response(status, stream=_Body(answer))


def make_e2e(services, clock, fake: FakeN8n, secret: str, url: str = N8N_URL):  # type: ignore[no-untyped-def]
    api = TestClient(create_app(services), headers={"authorization": f"Bearer {TOKEN}"})
    cfg = e2e.Config(mensageiro_url="http://testserver", token=TOKEN, n8n_url=url, secret=secret)

    def step(seconds: float) -> None:
        """Um 'segundo' do teste: avança o relógio e deixa o worker trabalhar um pouco."""
        clock.advance(seconds)
        worker = Worker(
            services.repo,
            services.maintenance,
            services.metrics,
            transport=httpx.MockTransport(fake),
            run_maintenance=False,
        )

        async def main() -> None:
            task = asyncio.create_task(worker.run())
            await asyncio.sleep(0.15)
            worker.stop()
            await task

        asyncio.run(main())

    n8n = httpx.Client(transport=httpx.MockTransport(fake))
    return e2e.E2E(cfg, http=api, n8n=n8n, sleep=step), api


def test_all_scenarios_pass_against_the_real_api(services, clock):
    secret = generate_secret()
    runner, api = make_e2e(services, clock, FakeN8n(secret), secret)
    with api:
        report = runner.run(wait_seconds=30, run="abc123")
    text = e2e.summary(report)
    assert report["ok"], text
    by = {c["cenario"]: c for c in report["cenarios"]}
    assert by["retentativa"]["tentativas"] == 3
    assert by["gone"]["situacao"] == "expired:gone" and by["gone"]["tentativas"] == 1
    assert by["sensivel"]["situacao"] == "delivered"  # o n8n conferiu o valor real
    w = services.repo.get("teste-mensageiro:e2e-abc123-sensivel")
    assert w["payload"]["verify_code"] == "***"  # mascarado no mensageiro
    assert w["user_id"] == "teste-mensageiro"
    assert "E2E abc123: OK" in text

    with api:
        again = runner.check("abc123")
    assert again["ok"] and len(again["cenarios"]) == 5


def test_wrong_secret_points_to_the_secret(services, clock):
    secret = generate_secret()
    runner, api = make_e2e(services, clock, FakeN8n(generate_secret()), secret)
    with api:
        report = runner.run(["simples"], wait_seconds=3, run="sec1")
    [c] = report["cenarios"]
    assert not report["ok"] and c["situacao"] == "retrying"
    assert any("MENSAGEIRO_E2E_SECRET" in d for d in c["dicas"]), json.dumps(c, ensure_ascii=False)
    assert "assinatura" in c["ultima_resposta_do_n8n"]
    assert "resposta do n8n" in e2e.summary(report)


def test_internal_n8n_url_is_explained(services, clock):
    secret = generate_secret()
    fake = FakeN8n(secret)
    runner, api = make_e2e(
        services, clock, fake, secret, url="http://n8n:5678/webhook/mensageiro-e2e"
    )
    runner.cfg.n8n_log_url = LOG_URL
    with api:
        report = runner.run(["simples"], wait_seconds=1, run="int1")
    step = next(s for s in report["passos"] if s["passo"] == "publicar simples")
    assert not step["ok"] and "rede interna" in step["detalhe"]
    assert "URL pública do n8n" in step["dica"]


def test_inactive_workflow_and_wrong_token_stop_early(services, clock):
    secret = generate_secret()
    fake = FakeN8n(secret)
    fake.down = True
    runner, api = make_e2e(services, clock, fake, secret)
    with api:
        report = runner.run(["simples"], wait_seconds=1, run="off1")
        assert not report["ok"] and report["cenarios"] == []
        assert "/webhook-test/" in report["passos"][-1]["dica"]
        runner.http.headers["authorization"] = "Bearer errado"
        denied = runner.run(["simples"], wait_seconds=1, run="tok1")
    assert "token errado" in denied["passos"][0]["dica"]


@pytest.mark.parametrize(
    ("error", "status", "excerpt", "expected"),
    [
        (
            "ConnectError: destino bloqueado: n8n resolve para 172.18.0.3",
            None,
            None,
            "rede interna",
        ),
        ("HTTP 500", 500, '{"motivo":"segredo não configurado no nó Code"}', "constante SEGREDO"),
        ("HTTP 401", 401, '{"motivo":"webhook-timestamp ... fora da tolerância"}', "NTP"),
        ("HTTP 404", 404, "webhook not registered", "publique/ative"),
        ("HTTP 403", 403, "Access denied", "Cloudflare Access"),
        ("HTTP 301: redirecionamento não seguido", 301, None, "https"),
        ("HTTP 500", 500, "erro no nó", "Executions"),
        ("timeout após 10s", None, None, "Respond to"),
        ("ConnectError: [Errno -2] Name or service not known", None, None, "DNS"),
    ],
)
def test_hints(error, status, excerpt, expected):
    assert expected in (e2e.hint_for(error, status, excerpt) or "")


def test_route_handlers_validate_input(services, clock):
    secret = generate_secret()
    runner, api = make_e2e(services, clock, FakeN8n(secret), secret)
    cfg = runner.cfg
    assert e2e.handle_post(cfg, {"cenarios": ["nao-existe"]})[1] == 400
    assert e2e.handle_post(cfg, {"esperar": "muito"})[1] == 400
    assert e2e.handle_get(cfg, "../x")[1] == 400
    with api:
        body, status = e2e.handle_post(cfg, {"cenarios": ["simples"], "esperar": 99}, runner)
        assert status == 200 and body["reavaliar"].endswith(body["run"])
        again, status = e2e.handle_get(cfg, body["run"], ["simples"], runner)
    assert status == 200 and "OK" in again["texto"]


def test_config_from_env():
    with pytest.raises(ValueError, match="MENSAGEIRO_E2E_SECRET"):
        e2e.Config.from_env(
            {"MENSAGEIRO_URL": "x", "MENSAGEIRO_TOKEN": "y", "MENSAGEIRO_E2E_N8N_URL": "z"}
        )
    cfg = e2e.Config.from_env(
        {
            "MENSAGEIRO_URL": "https://m",
            "MENSAGEIRO_TOKEN": "t",
            "MENSAGEIRO_E2E_N8N_URL": N8N_URL + "?a=1",
            "MENSAGEIRO_E2E_SECRET": "whsec_x",
        }
    )
    assert cfg.log_url == LOG_URL
    assert e2e.new_secret().startswith("whsec_") and len(e2e.new_run()) == 14
