"""MCP tool tests through an in-process client (the SDK's test transport)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
from mcp import Client
from starlette.routing import Route

from helpers import build_service
from minime.mcp_server import build_http_app, build_mcp_server
from minime.service import Minime


async def _call(service: Minime, tool: str, arguments: dict[str, Any]) -> Any:
    async with Client(build_mcp_server(service, profile="claude")) as client:
        return await client.call_tool(tool, arguments)


def _run(service: Minime, tool: str, arguments: dict[str, Any] | None = None) -> Any:
    return anyio.run(_call, service, tool, arguments or {})


def test_server_lists_phase_two_tools(tmp_path: Path) -> None:
    async def names() -> list[str]:
        async with Client(build_mcp_server(build_service(tmp_path), profile="claude")) as client:
            return [tool.name for tool in (await client.list_tools()).tools]

    assert set(anyio.run(names)) >= {
        "search",
        "get",
        "multi_get",
        "status",
        "ingest",
        "reindex",
        "add_source",
        "remove_source",
        "list_sources",
        "list_documents",
        "list_notes",
        "find_similar_notes",
        "revert_many",
    }


def test_search_tool_returns_structured_hits(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    (service.layout.notes / "plan.md").write_text("# Plan\nProject plan", encoding="utf-8")
    service.reindex_now()
    result = _run(
        service, "search", {"query": "plan", "collection": "notes", "limit": 2}
    )

    assert result.is_error is False
    assert result.structured_content["mode"] == "hybrid"
    assert result.structured_content["results"][0]["uri"] == "qmd://notes/plan.md"


def test_search_requires_collection_and_accepts_documents(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "plan.txt").write_text("migration plan", encoding="utf-8")
    service.add_source(str(folder))

    missing = _run(service, "search", {"query": "migration"})
    legacy = _run(service, "search", {"query": "migration", "collection": "mirror"})
    result = _run(
        service, "search", {"query": "migration", "collection": "documents", "mode": "keyword"}
    )

    assert missing.is_error
    assert legacy.is_error
    assert result.is_error is False
    hit = result.structured_content["results"][0]
    assert hit["collection"] == "documents"
    assert hit["uri"] == "qmd://mirror/docs/plan.txt.md"
    assert _run(service, "get", {"uri": hit["uri"]}).is_error is False


def test_tool_error_reaches_agent_with_minime_message(tmp_path: Path) -> None:
    result = _run(build_service(tmp_path), "get", {"uri": "qmd://notes/../../config.yaml"})

    assert result.is_error is True
    assert "has an invalid path '../../config.yaml'" in result.content[0].text


def test_add_source_tool_indexes_folder(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.txt").write_text("Alpha", encoding="utf-8")

    result = _run(service, "add_source", {"folder": str(folder)})

    assert result.structured_content["name"] == "docs"
    assert [r.rel_path for r in service.index.records("docs")] == ["a.txt"]


def test_http_app_mounts_one_endpoint_per_profile_plus_health(tmp_path: Path) -> None:
    app = build_http_app(build_service(tmp_path), profiles=["claude", "copilot"])

    paths = {route.path for route in app.routes if isinstance(route, Route)}

    assert paths == {"/health", "/mcp/claude", "/mcp/copilot"}


def test_note_tools_record_profile_and_revert(tmp_path: Path) -> None:
    service = build_service(tmp_path)

    added = _run(service, "add_note", {"title": "Plan", "content": "x", "reason": "test"})
    change_id = added.structured_content["change_id"]
    reverted = _run(service, "revert", {"change_id": change_id, "reason": "undo"})
    history = _run(service, "history", {}).structured_content["changes"]

    assert reverted.structured_content["reverts"] == change_id
    assert [(c["author"], c["profile"]) for c in history] == [
        ("agent", "claude"),
        ("agent", "claude"),
    ]
    assert not (service.layout.notes / "plan.md").exists()


def test_unexpected_tool_error_is_logged_and_described_to_agent(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    service = build_service(tmp_path)

    def _boom(**kwargs: Any) -> Any:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(service, "list_notes", _boom)

    result = _run(service, "list_notes")

    assert result.is_error is True
    assert "unexpected error in list_notes (RuntimeError: disk on fire)" in result.content[0].text
    assert "Tool list_notes failed unexpectedly" in caplog.text


def test_check_documents_tool_reports_offline_sources_without_pruning(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.txt").write_text("Alpha", encoding="utf-8")
    service.add_source(str(folder))
    (folder / "a.txt").unlink()
    folder.rmdir()

    result = _run(service, "check_documents", {})

    assert result.structured_content["offline_sources"] == ["docs"]
    assert "OFFLINE" in result.structured_content["summary"]
    assert [r.rel_path for r in service.index.records("docs")] == ["a.txt"]
