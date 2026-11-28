"""Phase 6 "done when": an agent runs a routine end to end over MCP, and its changes revert.

The agent is scripted: it follows the steps of the built-in ``process-inbox`` routine
with the same tool calls a real agent makes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
from mcp import Client

from helpers import build_service
from minime.gitstore import GitStore
from minime.mcp_server import build_mcp_server
from minime.routines import install_routines
from minime.service import Minime


class _Agent:
    """Calls tools like an agent would, and fails loudly on a tool error."""

    def __init__(self, client: Client) -> None:
        self._client = client

    async def call(self, tool: str, **arguments: Any) -> Any:
        result = await self._client.call_tool(tool, arguments)
        assert result.is_error is False, result.content
        return result.structured_content


def _service(tmp_path: Path) -> tuple[Minime, Path]:
    service = build_service(tmp_path)
    install_routines(service.layout, GitStore(service.layout))
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "offerte.txt").write_text("Offerte Gamma: 22.500 euro, start in maart.", "utf-8")
    (inbox / "kickoff.txt").write_text("Kick-off ACME: migratie in drie golven.", "utf-8")
    return service, inbox


async def _process_inbox(agent: _Agent, inbox: Path) -> list[str]:
    """Follow the process-inbox steps; return the change ids of the run."""
    skill = await agent.call("get_skill", name="process-inbox")
    assert "list_documents" in skill["content"]
    sources = await agent.call("list_sources")
    if not any(s["name"] == "inbox" for s in sources["sources"]):
        await agent.call("add_source", folder=str(inbox), name="inbox")
    new = await agent.call("list_documents", source="inbox", without_notes=True)
    change_ids = []
    for document in new["documents"]:
        text = (await agent.call("get", uri=document["uri"]))["content"]
        title = text.split("\n# ", 1)[1].split("\n", 1)[0]
        written = await agent.call(
            "add_note",
            title=f"Inbox: {title}",
            content=f"Summary of {title}.",
            tags=["inbox"],
            sources=[document["uri"]],
            reason=f"process-inbox: {document['path']}",
        )
        change_ids.append(written["change_id"])
    return change_ids


def test_agent_runs_process_inbox_then_reverts_the_whole_run(tmp_path: Path) -> None:
    service, inbox = _service(tmp_path)

    async def scenario() -> dict[str, Any]:
        async with Client(build_mcp_server(service, profile="claude")) as client:
            agent = _Agent(client)
            change_ids = await _process_inbox(agent, inbox)
            after_run = await agent.call("list_documents", source="inbox", without_notes=True)
            second_run = await _process_inbox(agent, inbox)
            notes_after_run = await agent.call("list_notes", tag="inbox")
            undone = await agent.call(
                "revert_many", change_ids=change_ids, reason="user: undo inbox run"
            )
            after_revert = await agent.call("list_documents", source="inbox", without_notes=True)
            notes_after_revert = await agent.call("list_notes", tag="inbox")
            return {
                "change_ids": change_ids,
                "after_run": after_run,
                "second_run": second_run,
                "notes_after_run": notes_after_run,
                "undone": undone,
                "after_revert": after_revert,
                "notes_after_revert": notes_after_revert,
            }

    run = anyio.run(scenario)

    assert len(run["change_ids"]) == 2
    assert run["after_run"]["total"] == 0
    assert run["second_run"] == []  # nothing left to process: the run is idempotent
    assert run["notes_after_run"]["total"] == 2
    assert all(not n["stale"] for n in run["notes_after_run"]["notes"])
    assert set(run["undone"]["reverts"].split(", ")) == set(run["change_ids"])
    assert run["after_revert"]["total"] == 2
    assert run["notes_after_revert"]["total"] == 0
    assert (inbox / "offerte.txt").read_text("utf-8").startswith("Offerte Gamma")
