"""Receptor controlado para o benchmark (ASGI + uvicorn, só loopback).

Rotas de entrega (o comportamento vem do caminho):
  /fast            200 imediato
  /slow?d=2        200 após d segundos
  /err             500
  /hang            não responde (força timeout no serviço)
Controle:
  GET  /__stats    contagens e chegadas (key, revisão, message_id, horário)
  GET  /__count    total de chegadas e chaves distintas confirmadas
  POST /__reset    zera os registros
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from typing import Any
from urllib.parse import parse_qs

arrivals: list[tuple[str, int, str, float, int]] = []
counts: Counter[str] = Counter()
ok_keys: set[str] = set()


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    path = scope["path"]
    more = True
    while more:  # consome o corpo
        msg = await receive()
        more = msg.get("more_body", False)

    if path == "/__stats":
        body = json.dumps({"counts": counts, "arrivals": arrivals}).encode()
        await _respond(send, 200, body)
        return
    if path == "/__count":
        body = json.dumps({"total": len(arrivals), "ok_keys": len(ok_keys)}).encode()
        await _respond(send, 200, body)
        return
    if path == "/__reset":
        arrivals.clear()
        counts.clear()
        ok_keys.clear()
        await _respond(send, 200, b"{}")
        return

    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    now = time.time()
    status = 200
    if path == "/slow":
        delay = float(parse_qs(scope["query_string"].decode()).get("d", ["2"])[0])
        await asyncio.sleep(delay)
    elif path == "/err":
        status = 500
    elif path == "/hang":
        await asyncio.sleep(3600)
    counts[path] += 1
    if status == 200:
        ok_keys.add(headers.get("x-mensageiro-key", ""))
    arrivals.append(
        (
            headers.get("x-mensageiro-key", ""),
            int(headers.get("x-mensageiro-revision", "0")),
            headers.get("webhook-id", ""),
            now,
            status,
        )
    )
    await _respond(send, status, b"ok")


async def _respond(send: Any, status: int, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=19000)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
