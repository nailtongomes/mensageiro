#!/usr/bin/env python3
"""Popula um mensageiro com dados de demonstração (só biblioteca padrão).

Cria situações reais do fluxo de pedidos: entregues com estado terminal, destino falhando
(em retentativa), reenvios atrasados ignorados por causa do estado terminal (um liberado
como falso positivo e um descartado), expirados, abortados em lote por usuário, exportados
para envio externo e uma chave sobrescrita várias vezes (só a última versão é enviada).

Uso:
  python scripts/demo_seed.py --api http://localhost:8080 --token TOKEN \
      --receiver http://receiver:9000 [--secret whsec_...]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

args: argparse.Namespace


def call(method: str, path: str, body: object | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        args.api.rstrip("/") + path,
        data=data,
        method=method,
        headers={"authorization": f"Bearer {args.token}", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode()
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path}: HTTP {exc.code} {exc.read().decode()}") from exc
    if not text or not text.lstrip().startswith(("{", "[")):
        return {"raw": text}
    return json.loads(text)


def order(user: int, number: int, status: str, path: str = "ok", **extra: object) -> dict:
    body: dict = {
        "url": f"{args.receiver.rstrip('/')}/{path}/clientes/{user}/pedidos",
        "user_id": str(user),
        "event": f"pedido.{status}",
        "payload": {"order_id": str(number), "user_id": str(user), "status": status},
        **extra,
    }
    if args.secret:
        body["secret"] = args.secret
    return call("PUT", f"/v1/webhooks/{user}:{number}", body)


def wait_ready() -> None:
    for _ in range(60):
        try:
            with urllib.request.urlopen(args.api.rstrip("/") + "/health", timeout=2):
                return
        except OSError:
            time.sleep(1)
    raise SystemExit("mensageiro não respondeu em /health")


def main() -> None:
    global args
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8080")
    parser.add_argument("--token", required=True)
    parser.add_argument("--receiver", default="http://receiver:9000")
    parser.add_argument("--secret", default="")
    args = parser.parse_args()
    wait_ready()

    # 101: pedidos pagos, entregues; "pago" é estado terminal.
    for n in range(5001, 5006):
        order(101, n, "pago", terminal=True, source_version=3)
    # 102: cliente com o endpoint quebrado: fica em retentativa.
    for n in range(5101, 5105):
        order(102, n, "em_separacao", path="falha", source_version=2)
    # 103: entregue (terminal) e depois a origem reenvia um estado antigo que tinha falhado.
    for n in range(5201, 5204):
        order(103, n, "entregue", terminal=True, source_version=5)
    # 104: destino falhando com no máximo 1 tentativa: expira logo.
    for n in range(5301, 5304):
        order(104, n, "pago", path="falha", delivery={"max_attempts": 1})
    # 105 e 106: pendentes para um destino com problema (abortar e exportar).
    for n in range(5401, 5404):
        order(105, n, "pago", path="falha")
    for n in range(5501, 5504):
        order(106, n, "pago", path="falha")
    # 107: a mesma chave recebe três versões em sequência: só a última é enviada.
    for sv, status in enumerate(["criado", "em_separacao", "enviado"], start=1):
        order(107, 5601, status, source_version=sv)
    order(107, 5602, "entregue", path="lento", terminal=True, source_version=4)

    time.sleep(4)  # primeiras entregas e falhas

    ignored = []
    for n in range(5201, 5204):
        r = order(103, n, "falha_pagamento", source_version=4)
        ignored.append(r["ignored_id"])
    order(103, 5201, "falha_pagamento", source_version=4)  # repetição: só conta
    call("POST", f"/v1/ignored/{ignored[1]}/release", {"note": "demo: falso positivo"})
    call("POST", f"/v1/ignored/{ignored[2]}/dismiss", {"note": "demo: reenvio antigo, correto"})

    call("POST", "/v1/bulk/abort?user_id=105", {"note": "demo: cliente desativou a integração"})
    call("POST", "/v1/export/handoff?user_id=106&format=json", {"note": "demo: envio manual"})
    call("POST", "/v1/webhooks/102:5101/retry")
    # Testes em produção (D-45): cenários test:// sob o user_id de teste.
    call("POST", "/v1/test-run")
    print("dados de demonstração criados", file=sys.stderr)


if __name__ == "__main__":
    main()
