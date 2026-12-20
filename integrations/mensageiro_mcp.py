# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0", "httpx>=0.28,<1"]
# ///
"""Servidor experimental STDIO. Configuração recebida apenas do processo hospedeiro."""

import os
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.fastmcp import FastMCP

server = FastMCP("Mensageiro")


@server.tool()
async def get_operational_summary() -> dict[str, Any]:
    """Saúde das entregas nos últimos 15 minutos. Verifique idade e tamanho da amostra."""
    base = os.environ.get("MENSAGEIRO_URL", "").rstrip("/")
    token = os.environ.get("MENSAGEIRO_SUPERVISOR_TOKEN", "")
    url = urlsplit(base)
    local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not token.startswith("sup_")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or url.path
        or (url.scheme != "https" and not local)
    ):
        raise ValueError("Confira o endereço HTTPS e a credencial de supervisão")
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = await client.get(
                base + "/v1/operations/summary", headers={"Authorization": "Bearer " + token}
            )
            if response.status_code != 200:
                raise RuntimeError(f"Consulta indisponível (HTTP {response.status_code})")
            data = response.json()
            if not isinstance(data, dict) or data.get("schema_version") != 1:
                raise ValueError
            return data
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("Falha de comunicação ou resposta incompatível") from exc


if __name__ == "__main__":
    server.run(transport="stdio")
