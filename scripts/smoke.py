#!/usr/bin/env python3
"""Smoke test da imagem Docker (só biblioteca padrão).

Sobe um receptor local, roda a imagem em modo ``serve`` com ``--network host``,
registra um webhook, espera a entrega e confere a assinatura Standard Webhooks.

Uso: python scripts/smoke.py mensageiro:dev
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "mensageiro:dev"
API_PORT = 18080
RX_PORT = 18081
TOKEN = "smoke-token"
received: list[tuple[dict[str, str], bytes]] = []


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        received.append(({k.lower(): v for k, v in self.headers.items()}, body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{API_PORT}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"authorization": f"Bearer {TOKEN}", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def wait(predicate, timeout: float, what: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(0.3)
    raise SystemExit(f"FALHOU: {what}")


def main() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", RX_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    name = f"mensageiro-smoke-{int(time.time())}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--network",
            "host",
            "-e",
            f"MENSAGEIRO_API_TOKENS={TOKEN}",
            "-e",
            f"MENSAGEIRO_PORT={API_PORT}",
            "-e",
            "MENSAGEIRO_POLL_INTERVAL=0.2",
            "-e",
            "MENSAGEIRO_BLOCK_PRIVATE_DESTINATIONS=false",  # o receptor é local (D-57)
            IMAGE,
            "serve",
        ],
        check=True,
    )
    try:
        wait(lambda: call("GET", "/ready")[0] == 200, 60, "/ready não respondeu 200")
        status, data = call(
            "PUT",
            "/v1/webhooks/order:smoke",
            {
                "url": f"http://127.0.0.1:{RX_PORT}/cb",
                "payload": {"order_id": "smoke", "task_status": "entregue"},
                "source_version": 1,
            },
        )
        assert status == 201 and data["revision"] == 1, (status, data)
        wait(
            lambda: call("GET", "/v1/webhooks/order:smoke")[1]["status"] == "delivered",
            20,
            "webhook não foi entregue",
        )
        headers, body = received[0]
        _, secret = call("GET", "/v1/webhooks/order:smoke/secret")
        key = base64.b64decode(secret["secret"].removeprefix("whsec_"))
        signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        assert f"v1,{expected}" in headers["webhook-signature"].split(" "), "assinatura inválida"
        assert (
            call(
                "PUT",
                "/v1/webhooks/order:smoke",
                {
                    "url": f"http://127.0.0.1:{RX_PORT}/cb",
                    "payload": {"x": 1},
                    "source_version": 0,
                },
            )[0]
            == 409
        )
        assert call("GET", "/v1/alerts")[0] == 200
        assert call("GET", "/health")[0] == 200
        print("smoke test OK")
    finally:
        subprocess.run(["docker", "logs", "--tail", "30", name], check=False)
        subprocess.run(["docker", "stop", name], check=False, capture_output=True)
        server.shutdown()


if __name__ == "__main__":
    main()
