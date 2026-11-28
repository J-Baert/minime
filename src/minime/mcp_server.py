"""MCP surface: one tool set per client profile, served over HTTP on 127.0.0.1.

Each profile in ``config.yaml`` gets its own endpoint, ``/mcp/<profile>``. The
tools are thin: they call the ``Minime`` front door and return JSON-ready values.
A ``MinimeError`` becomes a tool error with its message, which agents can act on.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict
from importlib.metadata import version
from typing import Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route

from minime.errors import MinimeError
from minime.search import SearchMode
from minime.service import Minime

SERVER_NAME = "minime"
_ToolFn = TypeVar("_ToolFn", bound=Callable[..., Any])
INSTRUCTIONS = """\
minime is the user's personal knowledge layer, running on their own machine.

- search: find knowledge in the user's mirrored documents (collection 'mirror'), their \
notes ('notes') and skills ('skills'). Use mode 'hybrid' by default, 'keyword' for exact \
names or codes. Then call get with a result's uri to read the whole document.
- Sources: when the user asks to index a folder, call add_source with its path. minime \
only ever reads source folders; it never changes, moves or deletes the user's files.
- Notes: add_note / edit_note / delete_note write knowledge notes. Always give a short \
reason. Every write returns a change_id; history lists changes and revert(change_id) undoes \
one (a revert can be reverted too).
- Skills: list_skills shows the skills available to you; get_skill reads one before you \
follow it. create_skill / update_skill / delete_skill maintain them (versioned like notes).
- status shows what is indexed, running jobs, and which external services are switched on.
"""


def build_mcp_server(service: Minime, *, profile: str) -> MCPServer:
    """Build the MCP server for one client profile.

    Args:
        service: The minime front door.
        profile: The client profile (decides which skills the client sees).

    Returns:
        The server with every tool registered.
    """
    server: MCPServer = MCPServer(
        name=SERVER_NAME, instructions=INSTRUCTIONS, version=version("minime")
    )
    _register_knowledge_tools(server, service, profile=profile)
    _register_source_tools(server, service)
    _register_note_tools(server, service, profile=profile)
    _register_skill_tools(server, service, profile=profile)
    return server


def build_http_app(service: Minime, *, profiles: Sequence[str]) -> Starlette:
    """Build the HTTP app: ``/mcp/<profile>`` per profile, plus ``/health``.

    The MCP SDK's DNS-rebinding protection is on (it is the default for 127.0.0.1),
    so a web page in the user's browser cannot call the tools.

    Args:
        service: The minime front door.
        profiles: Client profile names.

    Returns:
        The ASGI app; serve it on 127.0.0.1 only.
    """
    servers = [build_mcp_server(service, profile=profile) for profile in profiles]
    routes: list[BaseRoute] = [Route("/health", _health, methods=["GET"])]
    for profile, server in zip(profiles, servers, strict=True):
        app = server.streamable_http_app(streamable_http_path=f"/mcp/{profile}", host="127.0.0.1")
        routes.extend(app.routes)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            for server in servers:
                await stack.enter_async_context(server.session_manager.run())
            yield

    return Starlette(routes=routes, lifespan=lifespan)


async def _health(_: Request) -> JSONResponse:
    """Answer ``GET /health`` so the stdio shim and scripts can probe the daemon.

    Args:
        _: The request.

    Returns:
        ``{"status": "ok", "server": "minime"}``.
    """
    return JSONResponse({"status": "ok", "server": SERVER_NAME})


def _register_knowledge_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register ``search``, ``get``, ``multi_get``, ``status``, ``ingest`` and ``reindex``.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile (hides skills it may not see).
    """

    @_tool(server)
    def search(
        query: str,
        mode: SearchMode = "hybrid",
        collection: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search the user's documents, notes and skills.

        Args:
            query: What to look for, in any language.
            mode: 'hybrid' (default), 'keyword' (exact terms) or 'semantic' (meaning).
            collection: Optional: 'mirror' (documents), 'notes' or 'skills'.
            limit: Maximum number of results (1-50).

        Returns:
            Results with uri, title, score and snippet; pass a uri to get.
        """
        results = service.search(
            query, mode=mode, collection=collection, limit=limit, profile=profile
        )
        return {
            "mode": results.mode,
            "note": results.note,
            "results": [asdict(hit) for hit in results.hits],
        }

    @_tool(server)
    def get(uri: str) -> dict[str, Any]:
        """Read one whole document by its uri (e.g. 'qmd://notes/my-note.md').

        Args:
            uri: A uri from search, or '<collection>/<path>'.

        Returns:
            The document's uri, collection, path and markdown content.
        """
        return asdict(service.get(uri, profile=profile))

    @_tool(server)
    def multi_get(uris: list[str]) -> dict[str, Any]:
        """Read up to 20 documents at once.

        Args:
            uris: Document uris from search.

        Returns:
            One entry per uri: the document, or an error message.
        """
        return {"documents": service.multi_get(uris, profile=profile)}

    @_tool(server)
    def status() -> dict[str, Any]:
        """Show sources, search health, running jobs and active external services.

        Returns:
            The status report.
        """
        return service.status()

    @_tool(server)
    def ingest(source: str | None = None, force: bool = False) -> dict[str, Any]:
        """Re-scan one source (or all) and update the mirror and index in the background.

        Args:
            source: Source name; all sources when omitted.
            force: Convert every file again, even unchanged ones.

        Returns:
            The queued job.
        """
        return service.schedule_ingest(source, force=force)

    @_tool(server)
    def reindex() -> dict[str, Any]:
        """Refresh the search index from the mirror, notes and skills in the background.

        Returns:
            The queued job.
        """
        return service.schedule_reindex()


def _register_source_tools(server: MCPServer, service: Minime) -> None:
    """Register ``add_source``, ``remove_source`` and ``list_sources``.

    Args:
        server: The MCP server.
        service: The minime front door.
    """

    @_tool(server)
    def add_source(
        folder: str,
        name: str | None = None,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
    ) -> dict[str, Any]:
        """Index a folder: register it (read-only) and start mirroring it in the background.

        Args:
            folder: Absolute path or '~/...' of the folder to index.
            name: Optional short name; derived from the folder name otherwise.
            include: Optional glob patterns, e.g. ['*.pdf', 'Projects/**'].
            exclude: Optional glob patterns to skip, e.g. ['archive/**'].

        Returns:
            The new source's name and path, and the queued ingest job.
        """
        return service.add_source(folder, name=name, include=include or (), exclude=exclude or ())

    @_tool(server)
    def remove_source(name: str) -> dict[str, Any]:
        """Stop indexing a source and delete its mirror copies. Original files are untouched.

        Args:
            name: Source name, from list_sources.

        Returns:
            What was removed.
        """
        return service.remove_source(name)

    @_tool(server)
    def list_sources() -> dict[str, Any]:
        """List the indexed folders with file counts.

        Returns:
            The sources.
        """
        return {"sources": service.list_sources()}


def _register_note_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register ``add_note``, ``edit_note``, ``delete_note``, ``history`` and ``revert``.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile, recorded with every change.
    """

    @_tool(server)
    def add_note(
        title: str, content: str, reason: str, tags: list[str] | None = None
    ) -> dict[str, Any]:
        """Create a knowledge note. Takes effect immediately and can be reverted.

        Args:
            title: Short title; the note id is derived from it.
            content: The note in markdown.
            reason: Why you add it (shown in history).
            tags: Optional tags, e.g. ['acme', 'meeting'].

        Returns:
            change_id, note id and uri.
        """
        return service.add_note(title, content, tags=tags or (), reason=reason, profile=profile)

    @_tool(server)
    def edit_note(
        id: str,
        reason: str,
        content: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change a note. Omitted fields stay as they are. Can be reverted.

        Args:
            id: Note id or uri (e.g. 'kick-off-acme' or 'qmd://notes/kick-off-acme.md').
            reason: Why you change it.
            content: New markdown content (replaces the whole body).
            title: New title (the id does not change).
            tags: New tags (replace the old ones).

        Returns:
            change_id, note id and uri.
        """
        return service.edit_note(
            id, content=content, title=title, tags=tags, reason=reason, profile=profile
        )

    @_tool(server)
    def delete_note(id: str, reason: str) -> dict[str, Any]:
        """Delete a note. revert(change_id) brings it back.

        Args:
            id: Note id or uri.
            reason: Why you delete it.

        Returns:
            change_id and note id.
        """
        return service.delete_note(id, reason=reason, profile=profile)

    @_tool(server)
    def history(path: str | None = None, limit: int = 20) -> dict[str, Any]:
        """List changes to notes and skills, newest first.

        Args:
            path: Optional: only changes to this note or skill (uri or 'notes/<id>.md').
            limit: Maximum number of changes.

        Returns:
            Changes with change_id, author (agent/user), time, summary and reason.
        """
        return {"changes": service.history(path=path, limit=limit)}

    @_tool(server)
    def revert(change_id: str, reason: str = "") -> dict[str, Any]:
        """Undo one change (from history) with a new change that can itself be reverted.

        Args:
            change_id: The change to undo.
            reason: Why you undo it.

        Returns:
            The new change.
        """
        return service.revert(change_id, reason=reason, profile=profile)


def _register_skill_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register the skill read and manage tools.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile; decides which skills are visible.
    """

    @_tool(server)
    def list_skills() -> dict[str, Any]:
        """List the skills available to you, with a description of when to use each.

        Returns:
            Name, description and tags per skill.
        """
        return {"skills": service.list_skills(profile=profile)}

    @_tool(server)
    def get_skill(name: str) -> dict[str, Any]:
        """Read a skill's instructions (SKILL.md) and the list of its extra files.

        Args:
            name: Skill name from list_skills.

        Returns:
            name, description, tags, content and files.
        """
        return service.get_skill(name, profile=profile)

    @_tool(server)
    def get_skill_file(name: str, path: str) -> dict[str, Any]:
        """Read one extra file of a skill (e.g. a template it refers to).

        Args:
            name: Skill name.
            path: File path from get_skill's files.

        Returns:
            The file's content.
        """
        return service.get_skill_file(name, path, profile=profile)

    @_tool(server)
    def create_skill(
        name: str,
        *,
        description: str,
        content: str,
        reason: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a skill. Takes effect immediately and can be reverted.

        Args:
            name: Lower case name with '-', e.g. 'meeting-notes'.
            description: When an agent should use this skill (one or two sentences).
            content: The instructions in markdown.
            reason: Why you add it.
            tags: Optional tags; profiles can select skills by tag.
            files: Optional extra text files, e.g. {'template.md': '...'}.

        Returns:
            change_id, name, and whether your profile can see the new skill.
        """
        return service.create_skill(
            name,
            description=description,
            content=content,
            tags=tags or (),
            files=files,
            reason=reason,
            profile=profile,
        )

    @_tool(server)
    def update_skill(
        name: str,
        *,
        reason: str,
        description: str | None = None,
        content: str | None = None,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        remove_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change a skill. Omitted fields stay as they are. Can be reverted.

        Args:
            name: Skill name.
            reason: Why you change it.
            description: New description.
            content: New instructions (replaces the SKILL.md body).
            tags: New tags.
            files: Extra files to add or overwrite.
            remove_files: Extra files to delete.

        Returns:
            change_id and name.
        """
        return service.update_skill(
            name,
            description=description,
            content=content,
            tags=tags,
            files=files,
            remove_files=remove_files or (),
            reason=reason,
            profile=profile,
        )

    @_tool(server)
    def delete_skill(name: str, reason: str) -> dict[str, Any]:
        """Delete a skill. revert(change_id) brings it back.

        Args:
            name: Skill name.
            reason: Why you delete it.

        Returns:
            change_id and name.
        """
        return service.delete_skill(name, reason=reason, profile=profile)


def _tool(server: MCPServer) -> Callable[[_ToolFn], _ToolFn]:
    """Register a function as a tool whose expected failures reach the agent verbatim.

    ``MinimeError`` and validation errors carry messages written for the caller
    (what, where, expected, got); the SDK would otherwise replace them with a
    generic "Error executing tool".

    Args:
        server: The MCP server to register on.

    Returns:
        A decorator.
    """

    def decorator(fn: _ToolFn) -> _ToolFn:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except (MinimeError, ValidationError) as exc:
                raise ToolError(str(exc)) from exc

        server.add_tool(wrapper)
        return fn

    return decorator
