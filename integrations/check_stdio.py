# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0", "httpx>=0.28,<1"]
# ///
"""Teste com API local descartável e cliente oficial do MCP."""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import tomllib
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
            init = await session.initialize()
            project = tomllib.loads(await asyncio.to_thread(Path("pyproject.toml").read_text))[
                "project"
            ]
            assert init.serverInfo.version == project["version"]
            tools = (await session.list_tools()).tools
            assert len(tools) == 12 and all(t.annotations.readOnlyHint is True for t in tools)
            guide = next(
                r
                for r in (await session.list_resources()).resources
                if str(r.uri) == "mensageiro://docs/agents.md"
            )
            assert guide.mimeType == "text/markdown"
            text = (await session.read_resource(guide.uri)).contents[0].text
            assert text == (await api.get("/agents.md")).text and "30 consultas por minuto" in text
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
            assert {t.name for t in tools} == {
                "get_operational_summary",
                "list_applications",
                *fields,
                *global_tools,
            }
            denied = await session.call_tool("list_alerts", {})
            assert denied.isError
            message = denied.content[0].text
            assert "HTTP 403" in message and data["token"] not in message
            expected = await api.get(
                "/v1/operations/infrastructure/alerts",
                headers={"Authorization": "Bearer " + data["token"]},
            )
            assert expected.status_code == 403
            for field in ("message", "next_action"):
                assert expected.json()[field] in message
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
            # Até duas janelas se o relógio virar durante o teste.
            for _ in range(62):
                limited = await api.get(
                    "/v1/whoami", headers={"Authorization": "Bearer " + data["token"]}
                )
                if limited.status_code == 429:
                    failure = await session.call_tool("list_alerts", {})
                    if "HTTP 429" in failure.content[0].text:
                        break
            else:
                raise AssertionError("O MCP não informou HTTP 429")
            assert failure.isError
            error = failure.content[0].text
            context = json.loads(error[error.index("{") :])
            assert 1 <= int(context["Retry-After"]) <= 60
            for field in ("message", "next_action"):
                assert context[field] == limited.json()[field]
            assert (await api.delete(f"/v1/supervisors/{data['id']}")).status_code == 204
            revoked = await session.call_tool("get_operational_summary", {})
            assert revoked.isError and "HTTP 401" in revoked.content[0].text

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
