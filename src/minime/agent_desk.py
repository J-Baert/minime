"""Subagent definitions as clients see them: filtered by profile, every write versioned.

A profile's entries in ``config.yaml`` select agents the same way they select skills:
by name, by tag, or ``all``. An agent the profile cannot see behaves as if it did not
exist, for reads and writes alike.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from typing import Any

from minime.agents import (
    AgentDefinition,
    agent_file,
    build_agent,
    list_agent_names,
    read_agent,
    render_agent_md,
)
from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.gitstore import GitStore
from minime.paths import DataLayout, delete_inside, write_text_inside
from minime.skills import is_visible

AllowedFn = Callable[[str | None], Collection[str] | None]
"""Profile name (``None`` for the local CLI) to the profile's entries."""


class AgentDesk:
    """The agent tools behind the MCP server."""

    def __init__(self, layout: DataLayout, store: GitStore, *, allowed_for: AllowedFn) -> None:
        """Bind the desk to a data folder.

        Args:
            layout: The data folder.
            store: The versioned store.
            allowed_for: Returns a profile's entries.
        """
        self._layout = layout
        self._store = store
        self._allowed_for = allowed_for

    def list(self, *, profile: str | None = None) -> list[dict[str, Any]]:
        """List the agents a profile may see.

        Args:
            profile: Client profile; ``None`` (local CLI) sees every agent.

        Returns:
            Name, description, tools, model and tags per agent.
        """
        allowed = self._allowed_for(profile)
        agents = (read_agent(self._layout, name) for name in list_agent_names(self._layout))
        return [a.summary() for a in agents if is_visible(a.name, a.tags, allowed=allowed)]

    def get(self, name: str, *, profile: str | None = None) -> dict[str, Any]:
        """Return an agent's definition, including its system prompt.

        Args:
            name: Agent name.
            profile: Client profile.

        Returns:
            The definition's fields plus ``content``, the whole file.
        """
        agent = self._visible(name, profile=profile)
        return {**agent.summary(), "prompt": agent.prompt, "content": render_agent_md(agent)}

    def create(
        self,
        name: str,
        *,
        description: str,
        prompt: str,
        tools: Sequence[str] = (),
        model: str = "",
        tags: Sequence[str] = (),
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Create an agent definition as one versioned change.

        Args:
            name: Agent name (lower case, digits, ``-``).
            description: When to delegate to it.
            prompt: Its system prompt.
            tools: Tools it may use; empty inherits every tool.
            model: Model alias or id; empty for the default.
            tags: Tags that profiles can select on.
            reason: Why it is added.
            profile: Client profile making the change.

        Returns:
            The change id, the agent name, and whether the profile can see it.

        Raises:
            InvalidReferenceError: If an agent with that name already exists.
        """
        agent = build_agent(
            name, description=description, prompt=prompt, tools=tools, model=model, tags=tags
        )
        if agent_file(self._layout, name).exists():
            raise InvalidReferenceError(f"An agent named {name!r} already exists.")
        change_id = self._write(
            agent, summary=f"create_agent: {name}", reason=reason, profile=profile
        )
        visible = is_visible(agent.name, agent.tags, allowed=self._allowed_for(profile))
        return {"change_id": change_id, "name": name, "visible_to_you": visible}

    def update(
        self,
        name: str,
        *,
        description: str | None = None,
        prompt: str | None = None,
        tools: Sequence[str] | None = None,
        model: str | None = None,
        tags: Sequence[str] | None = None,
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Change an agent the profile can see; ``None`` keeps a field as it is.

        Args:
            name: Agent name.
            description: New description, or ``None``.
            prompt: New system prompt, or ``None``.
            tools: New tool list (empty: inherit every tool), or ``None``.
            model: New model (empty: default), or ``None``.
            tags: New tags, or ``None``.
            reason: Why it is changed.
            profile: Client profile making the change.

        Returns:
            The change id and agent name.
        """
        current = self._visible(name, profile=profile)
        agent = build_agent(
            name,
            description=current.description if description is None else description,
            prompt=current.prompt if prompt is None else prompt,
            tools=current.tools if tools is None else tools,
            model=current.model if model is None else model,
            tags=current.tags if tags is None else tags,
            extra=current.extra,
        )
        change_id = self._write(
            agent, summary=f"update_agent: {name}", reason=reason, profile=profile
        )
        return {"change_id": change_id, "name": name}

    def delete(self, name: str, *, reason: str, profile: str) -> dict[str, Any]:
        """Delete an agent the profile can see (``revert`` restores it).

        Args:
            name: Agent name.
            reason: Why it is deleted.
            profile: Client profile making the change.

        Returns:
            The change id and agent name.
        """
        self._visible(name, profile=profile)
        with self._store.change(
            summary=f"delete_agent: {name}", reason=reason, profile=profile
        ) as done:
            delete_inside(agent_file(self._layout, name), root=self._layout.agents)
        return {"change_id": done[0].change_id, "name": name}

    def _visible(self, name: str, *, profile: str | None) -> AgentDefinition:
        """Read an agent, treating one the profile cannot see as missing.

        Args:
            name: Agent name.
            profile: Client profile.

        Returns:
            The definition.

        Raises:
            DocumentNotFoundError: If it does not exist or is not visible.
        """
        agent = read_agent(self._layout, name)
        if not is_visible(agent.name, agent.tags, allowed=self._allowed_for(profile)):
            raise DocumentNotFoundError(f"No agent named {name!r}.")
        return agent

    def _write(self, agent: AgentDefinition, *, summary: str, reason: str, profile: str) -> str:
        """Write an agent file through the path guard, as one change.

        Args:
            agent: The definition.
            summary: The change summary.
            reason: Why.
            profile: Client profile making the change.

        Returns:
            The change id.
        """
        with self._store.change(summary=summary, reason=reason, profile=profile) as done:
            write_text_inside(
                agent_file(self._layout, agent.name),
                render_agent_md(agent),
                root=self._layout.agents,
            )
        return done[0].change_id
