"""Monta o fluxo do n8n do teste de ponta a ponta a partir dos .js em ``examples/n8n``.

    python scripts/n8n_workflow.py           # regrava examples/n8n/mensageiro-e2e.json
    python scripts/n8n_workflow.py --check   # falha se o JSON estiver desatualizado (testes)

O JavaScript fica em arquivos próprios para ser lido, revisado e testado (tests/test_e2e_kit.py
roda o receptor no Node com assinaturas feitas pelo mensageiro).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "examples" / "n8n"
OUT = FOLDER / "mensageiro-e2e.json"


def respond(name: str, position: list[int]) -> dict[str, object]:
    return {
        "parameters": {
            "respondWith": "json",
            "responseBody": "={{ $json.resposta }}",
            "options": {"responseCode": "={{ $json.status }}"},
        },
        "id": f"mensageiro-e2e-{name.lower().replace(' ', '-')}",
        "name": name,
        "type": "n8n-nodes-base.respondToWebhook",
        "typeVersion": 1.1,
        "position": position,
    }


def workflow() -> dict[str, object]:
    receptor = (FOLDER / "receptor.js").read_text()
    registro = (FOLDER / "registro.js").read_text()
    nodes = [
        {
            "parameters": {
                "httpMethod": "POST",
                "path": "mensageiro-e2e",
                "responseMode": "responseNode",
                "options": {"rawBody": True},
            },
            "id": "mensageiro-e2e-webhook",
            "name": "Webhook do mensageiro",
            "type": "n8n-nodes-base.webhook",
            "typeVersion": 2,
            "position": [0, 0],
            "webhookId": "6f1d3c52-6b2e-4f0a-9a57-6d2c1e0e2e01",
        },
        {
            "parameters": {"jsCode": receptor},
            "id": "mensageiro-e2e-receptor",
            "name": "Conferir assinatura e registrar",
            "type": "n8n-nodes-base.code",
            "typeVersion": 2,
            "position": [240, 0],
        },
        respond("Responder ao mensageiro", [480, 0]),
        {
            "parameters": {
                "httpMethod": "GET",
                "path": "mensageiro-e2e-log",
                "responseMode": "responseNode",
                "options": {},
            },
            "id": "mensageiro-e2e-log",
            "name": "Ler registro (GET)",
            "type": "n8n-nodes-base.webhook",
            "typeVersion": 2,
            "position": [0, 240],
            "webhookId": "6f1d3c52-6b2e-4f0a-9a57-6d2c1e0e2e02",
        },
        {
            "parameters": {"jsCode": registro},
            "id": "mensageiro-e2e-registro",
            "name": "Registro do teste",
            "type": "n8n-nodes-base.code",
            "typeVersion": 2,
            "position": [240, 240],
        },
        respond("Responder com o registro", [480, 240]),
    ]

    def link(target: str) -> dict[str, object]:
        return {"main": [[{"node": target, "type": "main", "index": 0}]]}

    return {
        "name": "mensageiro: receptor E2E",
        "nodes": nodes,
        "connections": {
            "Webhook do mensageiro": link("Conferir assinatura e registrar"),
            "Conferir assinatura e registrar": link("Responder ao mensageiro"),
            "Ler registro (GET)": link("Registro do teste"),
            "Registro do teste": link("Responder com o registro"),
        },
        "active": False,
        "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "all"},
        "pinData": {},
        "meta": {"templateCredsSetupCompleted": True},
    }


def render() -> str:
    return json.dumps(workflow(), ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT.relative_to(ROOT)} desatualizado: rode python scripts/n8n_workflow.py")
            return 1
        return 0
    OUT.write_text(text)
    print(f"gravado {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
