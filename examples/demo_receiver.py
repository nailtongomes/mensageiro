#!/usr/bin/env python3
"""Receptor de demonstração (só biblioteca padrão), usado pelo compose.yaml e pelos prints.

- Caminho contendo ``/falha``: responde 500 (simula um cliente com problema).
- Caminho contendo ``/lento``: espera 3s e responde 200.
- Qualquer outro: 200.

Com ``WEBHOOK_SECRET`` definido (o mesmo ``secret`` enviado no PUT), confere a assinatura
Standard Webhooks e recusa com 401 se não bater. Cada entrega vira uma linha no log.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import os
import sys
import time

SECRET = os.environ.get("WEBHOOK_SECRET", "")
PORT = int(os.environ.get("PORT", "9000"))


def valid_signature(headers: dict[str, str], body: bytes) -> bool:
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    given = [s.split(",", 1)[1] for s in headers.get("webhook-signature", "").split() if "," in s]
    return any(hmac.compare_digest(expected, g) for g in given)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length", "0")))
        headers = {k.lower(): v for k, v in self.headers.items()}
        status = 200
        if SECRET and not valid_signature(headers, body):
            status = 401
        elif "/falha" in self.path:
            status = 500
        elif "/lento" in self.path:
            time.sleep(3)
        print(
            f"{status} {self.path} key={headers.get('x-mensageiro-key')} "
            f"rev={headers.get('x-mensageiro-revision')} id={headers.get('webhook-id')} "
            f"body={body.decode(errors='replace')[:200]}",
            flush=True,
        )
        self.send_response(status)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    print(f"receptor de demonstração em :{PORT}", file=sys.stderr, flush=True)
    http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()  # noqa: S104
