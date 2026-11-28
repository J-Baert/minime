from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
from mcp import Client

from helpers import build_service
from minime.mcp_server import build_mcp_server
from minime.shim import build_endpoint, build_proxy_server


def test_build_endpoint_targets_loopback_profile_path() -> None:
    assert build_endpoint(8765, "claude") == "http://127.0.0.1:8765/mcp/claude"


def test_proxy_forwards_tool_list_and_calls(tmp_path: Path) -> None:
    service = build_service(tmp_path)

    async def scenario() -> tuple[list[str], Any]:
        async with (
            Client(build_mcp_server(service, profile="claude")) as upstream,
            Client(build_proxy_server(upstream)) as client,
        ):
            names = [tool.name for tool in (await client.list_tools()).tools]
            result = await client.call_tool("search", {"query": "plan"})
            return names, result

    names, result = anyio.run(scenario)

    assert "search" in names
    assert "add_source" in names
    assert result.structured_content["results"][0]["uri"] == "qmd://notes/plan.md"
