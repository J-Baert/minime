"""MCP surface: one tool set per client profile, served over HTTP on 127.0.0.1.

Each profile in ``config.yaml`` gets its own endpoint, ``/mcp/<profile>``. The
tools are thin: they call the ``Minime`` front door and return JSON-ready values.
A ``MinimeError`` becomes a tool error with its message, which agents can act on.
"""

from __future__ import annotations

import contextlib
import functools
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict
from importlib.metadata import version
from typing import Any, Literal, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route

from minime.docindex.check import summarise_check
from minime.errors import MinimeError
from minime.search import SearchMode
from minime.service import Minime

logger = logging.getLogger(__name__)

SERVER_NAME = "minime"
_ToolFn = TypeVar("_ToolFn", bound=Callable[..., Any])
INSTRUCTIONS = """\
minime is the user's personal knowledge layer, running on their own machine.

- search: find knowledge in the user's source documents (collection 'documents'), their \
notes ('notes') and skills ('skills'). Form a short query using the distinctive subject and \
concept from the user's question, omitting question words; do not invent extra terms. \
Choose a collection for every search: 'documents' for originals, 'notes' for notes, or \
'skills' for skills. Search another collection separately if needed. Document result URIs \
still begin qmd://mirror/; pass them unchanged to get. Use mode 'hybrid' by default, \
'keyword' for exact codes or file names. Results are grouped by search relevance in buckets \
of five, then sorted by \
file modification time, newest first, within each bucket. Lower bucket numbers mean greater \
relevance. A modification time is not necessarily the date of the information. \
Then call get with a result's uri to read the whole document. minime keeps \
no copy of source documents: get reads the original live, so it fails when the original \
is gone, and a cloud-only OneDrive/iCloud file is downloaded first.
- Sources: when the user asks to index a folder, call add_source with its path. minime \
only ever reads source folders; it never changes, moves or deletes the user's files. \
add_source and remove_source return a change_id; revert undoes them.
- Notes: add_note / edit_note / delete_note write knowledge notes. Always give a short \
reason, and pass sources (the qmd://mirror/... uris you used) when a note comes from \
documents. Every write returns a change_id; history lists changes, revert(change_id) undoes \
one and revert_many undoes several at once (a revert can be reverted too).
- list_documents / list_notes / find_similar_notes show what is there: documents without \
notes, notes whose original changed, and likely duplicates.
- Routines: skills tagged 'routine' (process-inbox, meeting-notes-to-note, tidy-notes) are \
step-by-step procedures for maintaining this knowledge layer. When the user asks for one of \
these jobs, get_skill it and follow it.
- Skills: list_skills shows the skills available to you; get_skill reads one before you \
follow it. create_skill / update_skill / delete_skill maintain them (versioned like notes).
- Agents: list_agents shows subagent definitions (name, description, tools, model). In Claude \
Code, linked agents are already available as subagent types. Elsewhere, get_agent and give its \
prompt to a subagent (or follow it yourself) for that task. create_agent / update_agent / \
delete_agent maintain them (versioned like notes).
- status shows what is indexed, running jobs, and which external services are switched on. \
If status lists warnings (e.g. a source folder is offline), tell the user.
- check_documents removes index entries whose original is gone or unreadable. A source \
whose whole folder is missing is only reported: tell the user and let them check it first; \
only pass prune_offline=true after they confirm the folder is gone for good.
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
    _register_source_tools(server, service, profile=profile)
    _register_note_tools(server, service, profile=profile)
    _register_skill_tools(server, service, profile=profile)
    _register_agent_tools(server, service, profile=profile)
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
        collection: Literal["documents", "notes", "skills"],
        mode: SearchMode = "hybrid",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search the user's documents, notes and skills.

        Args:
            query: Distinctive subject and concept in a few words, in any language.
            mode: 'hybrid' (default), 'keyword' (exact terms) or 'semantic' (meaning).
            collection: Required: 'documents', 'notes' or 'skills'.
            limit: Maximum number of results (1-50).

        Returns:
            Results with uri, title, score, snippet, relevance_bucket and modified_at.
            Buckets follow search relevance in groups of five; results within each bucket
            are sorted by file modification time, newest first. Missing dates come last.
            Pass a uri to get. The result count is limited by limit (maximum 50).
        """
        results = service.search(
            query,
            mode=mode,
            collection="mirror" if collection == "documents" else collection,
            limit=limit,
            profile=profile,
        )
        return {
            "mode": results.mode,
            "note": results.note,
            "results": [
                {
                    **asdict(hit),
                    "collection": "documents" if hit.collection == "mirror" else hit.collection,
                }
                for hit in results.hits
            ],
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
        """Re-scan one source (or all) and update the index in the background.

        Args:
            source: Source name; all sources when omitted.
            force: Convert every file again, even unchanged ones.

        Returns:
            The queued job.
        """
        return service.schedule_ingest(source, force=force)

    @_tool(server)
    def reindex() -> dict[str, Any]:
        """Refresh the search index from the documents, notes and skills in the background.

        Returns:
            The queued job.
        """
        return service.schedule_reindex()

    @_tool(server)
    def check_documents(source: str | None = None, prune_offline: bool = False) -> dict[str, Any]:
        """Remove index entries whose original was deleted, moved or cannot be read.

        A source whose whole folder is missing (unmounted drive, OneDrive signed out) is
        only reported, unless prune_offline is true. Ask the user before pruning.

        Args:
            source: Only this source; all sources when omitted.
            prune_offline: Also remove the entries of sources whose folder is missing.

        Returns:
            summary, plus per source: checked, removed (path and reason), changed,
            cloud_only, offline; and offline_sources that were kept.
        """
        report = service.check_now(source, prune_offline=prune_offline)
        return {
            "summary": summarise_check(report),
            "sources": [asdict(s) for s in report.sources],
            "unconfigured_removed": [
                {"source": name, "removed": n} for name, n in report.unconfigured_removed
            ],
            "offline_sources": [s.name for s in report.offline],
        }


def _register_source_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register ``add_source``, ``remove_source`` and ``list_sources``.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile, recorded on source changes.
    """

    @_tool(server)
    def add_source(
        folder: str,
        name: str | None = None,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Index a folder: register it (read-only) and start indexing it in the background.

        Args:
            folder: Absolute path or '~/...' of the folder to index.
            name: Optional short name; derived from the folder name otherwise.
            include: Optional glob patterns, e.g. ['*.pdf', 'Projects/**'].
            exclude: Optional glob patterns to skip, e.g. ['archive/**'].
            reason: Optional: why it is added (shown in history).

        Returns:
            change_id (revert removes the source again), the source's name and path,
            and the queued ingest job.
        """
        return service.add_source(
            folder,
            name=name,
            include=include or (),
            exclude=exclude or (),
            reason=reason,
            profile=profile,
        )

    @_tool(server)
    def remove_source(name: str, reason: str = "") -> dict[str, Any]:
        """Stop indexing a source and delete its index entries. Original files are untouched.

        Args:
            name: Source name, from list_sources.
            reason: Optional: why it is removed (shown in history).

        Returns:
            change_id (revert adds the source back and indexes it again) and what was removed.
        """
        return service.remove_source(name, reason=reason, profile=profile)

    @_tool(server)
    def list_sources() -> dict[str, Any]:
        """List the indexed folders with file counts.

        Returns:
            The sources.
        """
        return {"sources": service.list_sources()}


def _register_note_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register the note, versioning and catalog tools.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile, recorded with every change.
    """

    @_tool(server)
    def add_note(
        title: str,
        content: str,
        reason: str,
        tags: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a knowledge note. Takes effect immediately and can be reverted.

        Args:
            title: Short title; the note id is derived from it.
            content: The note in markdown.
            reason: Why you add it (shown in history).
            tags: Optional tags, e.g. ['acme', 'meeting'].
            sources: uris of the source documents you wrote it from (qmd://mirror/...).
                minime remembers their current state, so list_notes can tell when an
                original changed and list_documents can tell which documents have a note.

        Returns:
            change_id, note id and uri.
        """
        return service.add_note(
            title, content, tags=tags or (), sources=sources or (), reason=reason, profile=profile
        )

    @_tool(server)
    def edit_note(
        id: str,
        *,
        reason: str,
        content: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change a note. Omitted fields stay as they are. Can be reverted.

        Args:
            id: Note id or uri (e.g. 'kick-off-acme' or 'qmd://notes/kick-off-acme.md').
            reason: Why you change it.
            content: New markdown content (replaces the whole body).
            title: New title (the id does not change).
            tags: New tags (replace the old ones).
            sources: New list of source document uris (replaces the old list). Pass it
                after updating a note from a changed original, so the note is current again.

        Returns:
            change_id, note id and uri.
        """
        return service.edit_note(
            id,
            content=content,
            title=title,
            tags=tags,
            sources=sources,
            reason=reason,
            profile=profile,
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

    @_tool(server)
    def revert_many(change_ids: list[str], reason: str = "") -> dict[str, Any]:
        """Undo several changes at once, e.g. everything one routine run did; all or nothing.

        Args:
            change_ids: The changes to undo (the change_ids your writes returned).
            reason: Why you undo them.

        Returns:
            The new change (one change that can itself be reverted).
        """
        return service.revert_many(change_ids, reason=reason, profile=profile)

    @_tool(server)
    def list_documents(
        source: str | None = None, without_notes: bool = False, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """List indexed source documents, with the notes written from each one.

        Args:
            source: Only documents of this source (see list_sources), e.g. 'inbox'.
            without_notes: Only documents that no note names as a source yet.
            limit: Page size (at most 200).
            offset: Documents to skip, for the next page.

        Returns:
            total and documents: uri, source, path, status (ok/empty/failed/skipped),
            converted_at and notes (id and state: current/changed/unknown).
        """
        return service.list_documents(
            source=source, without_notes=without_notes, limit=limit, offset=offset
        )

    @_tool(server)
    def list_notes(
        tag: str | None = None, stale_only: bool = False, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """List knowledge notes with the state of the documents they were written from.

        Args:
            tag: Only notes with this tag.
            stale_only: Only notes whose source changed or disappeared since.
            limit: Page size (at most 200).
            offset: Notes to skip, for the next page.

        Returns:
            total and notes: id, uri, title, tags, created, updated, sources (uri and state:
            current/changed/unknown/missing) and stale.
        """
        return service.list_notes(tag=tag, stale_only=stale_only, limit=limit, offset=offset)

    @_tool(server)
    def find_similar_notes(id: str, limit: int = 5) -> dict[str, Any]:
        """Find the notes closest in meaning to one note, e.g. to spot duplicates.

        Args:
            id: Note id or uri.
            limit: Maximum number of similar notes.

        Returns:
            The note id, the search mode used, and similar notes (uri, title, score).
        """
        return service.find_similar_notes(id, limit=limit)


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
        return {"skills": service.skills.list(profile=profile)}

    @_tool(server)
    def get_skill(name: str) -> dict[str, Any]:
        """Read a skill's instructions (SKILL.md) and the list of its extra files.

        Args:
            name: Skill name from list_skills.

        Returns:
            name, description, tags, content and files.
        """
        return service.skills.get(name, profile=profile)

    @_tool(server)
    def get_skill_file(name: str, path: str) -> dict[str, Any]:
        """Read one extra file of a skill (e.g. a template it refers to).

        Args:
            name: Skill name.
            path: File path from get_skill's files.

        Returns:
            The file's content.
        """
        return service.skills.get_file(name, path, profile=profile)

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
        return service.skills.create(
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
        return service.skills.update(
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
        return service.skills.delete(name, reason=reason, profile=profile)


def _register_agent_tools(server: MCPServer, service: Minime, *, profile: str) -> None:
    """Register the subagent definition tools.

    Args:
        server: The MCP server.
        service: The minime front door.
        profile: Client profile; decides which agents are visible.
    """

    @_tool(server)
    def list_agents() -> dict[str, Any]:
        """List the subagent definitions available to you, with when to delegate to each.

        Returns:
            Name, description, tools, model and tags per agent.
        """
        return {"agents": service.agents.list(profile=profile)}

    @_tool(server)
    def get_agent(name: str) -> dict[str, Any]:
        """Read a subagent definition, including its system prompt.

        Args:
            name: Agent name from list_agents.

        Returns:
            name, description, tools, model, tags, prompt and content (the whole file).
        """
        return service.agents.get(name, profile=profile)

    @_tool(server)
    def create_agent(
        name: str,
        *,
        description: str,
        prompt: str,
        reason: str,
        tools: list[str] | None = None,
        model: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a subagent definition (Claude Code format). Can be reverted.

        Args:
            name: Lower case letters, digits and '-', e.g. 'contract-reviewer'.
            description: When the main agent should delegate to it; be specific.
            prompt: Its system prompt: role, steps, what to return.
            reason: Why you add it.
            tools: Tools it may use, e.g. ['Read', 'Grep', 'mcp__minime__search'];
                omit to let it inherit every tool.
            model: Optional model alias ('sonnet', 'opus', 'haiku', 'inherit') or id.
            tags: Optional tags; profiles can select agents by tag.

        Returns:
            change_id, name, and whether your profile can see the new agent.
        """
        return service.agents.create(
            name,
            description=description,
            prompt=prompt,
            tools=tools or (),
            model=model,
            tags=tags or (),
            reason=reason,
            profile=profile,
        )

    @_tool(server)
    def update_agent(
        name: str,
        *,
        reason: str,
        description: str | None = None,
        prompt: str | None = None,
        tools: list[str] | None = None,
        model: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change a subagent definition. Omitted fields stay as they are. Can be reverted.

        Args:
            name: Agent name.
            reason: Why you change it.
            description: New description.
            prompt: New system prompt.
            tools: New tool list; [] lets it inherit every tool.
            model: New model; '' for the default.
            tags: New tags.

        Returns:
            change_id and name.
        """
        return service.agents.update(
            name,
            description=description,
            prompt=prompt,
            tools=tools,
            model=model,
            tags=tags,
            reason=reason,
            profile=profile,
        )

    @_tool(server)
    def delete_agent(name: str, reason: str) -> dict[str, Any]:
        """Delete a subagent definition. revert(change_id) brings it back.

        Args:
            name: Agent name.
            reason: Why you delete it.

        Returns:
            change_id and name.
        """
        return service.agents.delete(name, reason=reason, profile=profile)


def _tool(server: MCPServer) -> Callable[[_ToolFn], _ToolFn]:
    """Register a function as a tool whose expected failures reach the agent verbatim.

    ``MinimeError`` and validation errors carry messages written for the caller
    (what, where, expected, got); the SDK would otherwise replace them with a
    generic "Error executing tool". Any other exception is a bug: its traceback
    goes to the log and the agent gets a plain description.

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
            except Exception as exc:  # tool boundary: log the traceback, tell the agent plainly
                logger.exception("Tool %s failed unexpectedly", fn.__name__)
                message = (
                    f"minime hit an unexpected error in {fn.__name__} "
                    f"({type(exc).__name__}: {exc}). The details are in minime's log "
                    "(state/logs/minime.log); please tell the user."
                )
                raise ToolError(message) from exc

        server.add_tool(wrapper)
        return fn

    return decorator
