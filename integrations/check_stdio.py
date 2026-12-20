# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0", "httpx>=0.28,<1"]
# ///
"""Teste com API local descartável e cliente oficial do MCP."""

import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(url: str, admin: str) -> None:
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer " + admin}, trust_env=False
    ) as api:
        for _ in range(100):
            try:
                if (await api.get("/ready")).status_code == 200:
                    break
            except httpx.ConnectError:
                pass
            await asyncio.sleep(0.1)
        result = await api.post("/v1/supervisors", json={"name": "Teste", "source_id": 1})
        result.raise_for_status()
        data = result.json()
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("mensageiro_mcp.py"))],
            env={"MENSAGEIRO_URL": url, "MENSAGEIRO_SUPERVISOR_TOKEN": data["token"]},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            fields = {
                "get_failure_report": "by_class",
                "get_application_health": "status",
                "compare_periods": "previous",
                "get_delivery_statistics": "current",
                "get_queue_status": "lag_seconds",
            }
            global_tools = {
                "get_operational_events": "resolved",
                "get_service_health": "workers_alive",
                "get_storage_health": "backup",
                "list_alerts": "items",
                "get_credential_health": "supervisors",
            }
            assert {t.name for t in (await session.list_tools()).tools} == {
                "get_operational_summary",
                "list_applications",
                *fields,
                *global_tools,
            }
            assert (await session.call_tool("list_alerts", {})).isError
            listing = await session.call_tool("list_applications", {})
            assert listing.structuredContent["applications"][0]["source_id"] == 1
            for name, field in fields.items():
                result = await session.call_tool(name, {"source_id": 1})
                assert not result.isError and field in result.structuredContent
                if name in ("get_delivery_statistics", "get_queue_status"):
                    flow = result.structuredContent["flow"]
                    assert flow["first_attempt_success_rate"] is None
                    assert flow["estimated_drain_seconds"] == 0
            assert (await session.call_tool("compare_periods", {"source_id": 2})).isError
            response = await session.call_tool("get_operational_summary", {})
            assert (
                not response.isError
                and response.structuredContent["applications"][0]["source_id"] == 1
            )
            assert (await api.delete(f"/v1/supervisors/{data['id']}")).status_code == 204
            assert (await session.call_tool("get_operational_summary", {})).isError

        result = await api.post("/v1/supervisors", json={"name": "Global", "source_id": None})
        result.raise_for_status()
        params.env = {"MENSAGEIRO_URL": url, "MENSAGEIRO_SUPERVISOR_TOKEN": result.json()["token"]}
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            for name, field in global_tools.items():
                response = await session.call_tool(name, {})
                assert not response.isError and field in response.structuredContent


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        admin = secrets.token_urlsafe(32)
        env = {
            **os.environ,
            "MENSAGEIRO_API_TOKENS": admin,
            "MENSAGEIRO_DATABASE_URL": "sqlite:///" + directory + "/test.db",
            "MENSAGEIRO_DATA_DIR": directory,
            "MENSAGEIRO_HOST": "127.0.0.1",
            "MENSAGEIRO_PORT": "18192",
        }
        proc = subprocess.Popen([".venv/bin/mensageiro", "api"], env=env)
        try:
            asyncio.run(check("http://127.0.0.1:18192", admin))
        finally:
            proc.terminate()
            proc.wait(timeout=20)
