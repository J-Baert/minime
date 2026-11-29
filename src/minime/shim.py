"""``minime mcp``: a stdio MCP server that forwards every call to ``minime serve``.

Some clients (Claude Desktop's config file) only launch stdio servers. The shim
keeps them on the same single daemon, so there is exactly one writer to the data
folder and one file watcher, whichever way a client connects.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

import httpx2
import mcp_types as types
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server

from minime.errors import ConfigError

SHIM_NAME = "minime"
_CONNECT_TIMEOUT_S = 10.0
_READ_TIMEOUT_S = 600.0


def build_endpoint(port: int, profile: str) -> str:
    """Return the daemon's MCP URL for a profile.

    Args:
        port: ``server.port`` from the config.
        profile: Client profile name.

    Returns:
        ``http://127.0.0.1:<port>/mcp/<profile>``.
    """
    return f"http://127.0.0.1:{port}/mcp/{profile}"


def is_serve_running(port: int) -> bool:
    """Return whether ``minime serve`` answers its health check on 127.0.0.1 (proxies ignored).

    Args:
        port: ``server.port`` from the config.

    Returns:
        Whether minime answered.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=3) as response:
            return bool(json.load(response).get("server") == SHIM_NAME)
    except (OSError, ValueError):
        return False


def check_daemon(port: int) -> None:
    """Check that ``minime serve`` answers on 127.0.0.1.

    Args:
        port: ``server.port`` from the config.

    Raises:
        ConfigError: If it does not answer.
    """
    if not is_serve_running(port):
        raise ConfigError(f"minime serve is not running on 127.0.0.1:{port}; start it first.")


def build_proxy_server(upstream: Client) -> Server[Any]:
    """Build a stdio-side server whose tools, version and instructions are the upstream server's.

    The instructions matter: they tell the agent how to use minime (and that the
    routines exist), and Claude Desktop only ever talks to this side.

    Args:
        upstream: A connected client for the daemon (or, in tests, any server).

    Returns:
        The forwarding server.
    """

    async def list_tools(
        _: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return await upstream.list_tools(cursor=params.cursor if params else None)

    async def call_tool(
        _: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await upstream.call_tool(params.name, params.arguments)

    info = upstream.server_info
    return Server(
        SHIM_NAME,
        version=info.version if info else "",
        instructions=upstream.instructions,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def run_shim(*, port: int, profile: str) -> None:
    """Serve MCP on stdin/stdout, forwarding to ``minime serve`` until stdin closes.

    Args:
        port: ``server.port`` from the config.
        profile: Client profile name.
    """
    # trust_env=False: never route the hop to 127.0.0.1 through a proxy from the environment.
    timeout = httpx2.Timeout(_CONNECT_TIMEOUT_S, read=_READ_TIMEOUT_S)
    async with httpx2.AsyncClient(trust_env=False, timeout=timeout) as http_client:
        transport = streamable_http_client(build_endpoint(port, profile), http_client=http_client)
        async with Client(transport) as upstream:
            await _serve_stdio(build_proxy_server(upstream))


async def _serve_stdio(proxy: Server[Any]) -> None:
    """Run a server on stdin/stdout until stdin closes.

    Args:
        proxy: The server to run.
    """
    async with stdio_server() as (read_stream, write_stream):
        await proxy.run(read_stream, write_stream, proxy.create_initialization_options())
