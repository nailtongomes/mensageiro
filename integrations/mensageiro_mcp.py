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


async def _query(source_id: int | None = None) -> dict[str, Any]:
    path = "summary" if source_id is None else f"applications/{source_id}"
    return await _fetch(path)


async def _fetch(path: str) -> dict[str, Any]:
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
                base + "/v1/operations/" + path, headers={"Authorization": "Bearer " + token}
            )
            if response.status_code != 200:
                raise RuntimeError(f"Consulta indisponível (HTTP {response.status_code})")
            data = response.json()
            if not isinstance(data, dict) or data.get("schema_version") != 1:
                raise ValueError
            return data
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("Falha de comunicação ou resposta incompatível") from exc


@server.tool()
async def get_operational_summary() -> dict[str, Any]:
    """Saúde das entregas nos últimos 15 minutos. Verifique idade e tamanho da amostra."""
    return await _query()


@server.tool()
async def list_applications() -> dict[str, Any]:
    """IDs e estado das aplicações no diagnóstico autorizado."""
    summary = await _query()
    return {
        "applications": [
            {k: row[k] for k in ("source_id", "status", "data_age_seconds")}
            for row in summary["applications"]
        ]
    }


async def _application(source_id: int, *fields: str) -> dict[str, Any]:
    data = await _query(source_id)
    return {
        key: data[key]
        for key in (
            "source_id",
            "generated_at",
            "data_age_seconds",
            "window_minutes",
            "sample_limit_reached",
            "sufficient_samples",
            *fields,
        )
    }


@server.tool()
async def get_application_health(source_id: int) -> dict[str, Any]:
    """Estado, tendência e recomendações da aplicação."""
    return await _application(source_id, "status", "trend", "findings")


@server.tool()
async def get_queue_status(source_id: int) -> dict[str, Any]:
    """Fila vencida, atraso e drenagem em segundos. Estimativa nula sem previsão."""
    data = await _application(source_id, "current", "flow")
    current = data.pop("current")
    return {**data, "due": current["due"], "lag_seconds": current["lag"]}


@server.tool()
async def get_delivery_statistics(source_id: int) -> dict[str, Any]:
    """Tentativas e entregas recentes. Vazão e entrada por minuto, sucesso inicial em fração."""
    return await _application(source_id, "current", "flow")


@server.tool()
async def compare_periods(source_id: int) -> dict[str, Any]:
    """Últimos 15 min e 60 anteriores. Compare taxas, não totais, somente se comparable."""
    return await _application(
        source_id, "current", "previous", "baseline_minutes", "comparable", "trend"
    )


@server.tool()
async def get_credential_health() -> dict[str, Any]:
    """Credenciais sem revogação e vencimentos nos próximos sete dias. Requer supervisão global."""
    return await _fetch("infrastructure/credentials")


@server.tool()
async def list_alerts() -> dict[str, Any]:
    """Alertas ativos agrupados por código e gravidade. Requer supervisão global."""
    return await _fetch("infrastructure/alerts")


@server.tool()
async def get_storage_health() -> dict[str, Any]:
    """Disco, WAL SQLite, spool e backup automático. Requer supervisão global."""
    return await _fetch("infrastructure/storage")


@server.tool()
async def get_service_health() -> dict[str, Any]:
    """Workers ativos, banco e fila. Requer supervisão global."""
    return await _fetch("infrastructure/service")


@server.tool()
async def get_failure_report(source_id: int) -> dict[str, Any]:
    """Últimas 2000 tentativas com falha por classe nos últimos 15 minutos de uma aplicação."""
    return await _fetch(f"applications/{source_id}/failures")


@server.tool()
async def get_operational_events() -> dict[str, Any]:
    """Até 100 incidentes encerrados nos últimos 30 dias. Requer supervisão global."""
    return await _fetch("infrastructure/events")


if __name__ == "__main__":
    server.run(transport="stdio")
