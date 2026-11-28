"""Subagent definitions in ``store/agents/<name>.md``, in Claude Code's own format.

A definition is one markdown file: front-matter with ``name``, ``description`` and
optional ``tools``, ``model`` and ``tags``, and the subagent's system prompt as the
body. Claude Code loads these files natively when the user links the folder into
``~/.claude/agents/`` (minime never writes there itself); other clients read them
through the MCP tools. ``tags`` is minime's addition: profiles select agents by name
or tag, like skills. Keys minime does not know (e.g. Claude Code's ``color``) are kept.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.gitstore import GitStore
from minime.paths import DataLayout, write_text_inside

logger = logging.getLogger(__name__)

AGENT_SUFFIX = ".md"
AGENT_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TOOL_PATTERN = re.compile(r"^[A-Za-z0-9_*.:-]{1,128}(\([^()\n]{0,200}\))?$")
MODEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.\-\[\]]{0,99}$")
MAX_DESCRIPTION_CHARS = 4_000
MAX_PROMPT_CHARS = 200_000
MAX_TOOLS = 100
_KNOWN_KEYS = ("name", "description", "tools", "model", "tags")
_BUILTIN_DIR = "builtin_agents"


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    """One subagent definition.

    Attributes:
        name: File name without ``.md``, and the agent's identifier.
        description: When the main agent should delegate to it.
        tools: Tools it may use; empty means it inherits every tool.
        model: Model alias or id (``sonnet``, ``haiku``, ``inherit``, ...); empty means default.
        tags: Tags that profiles can select on.
        prompt: The system prompt (markdown body).
        extra: Front-matter keys minime does not manage, kept as they are.
    """

    name: str
    description: str
    tools: tuple[str, ...]
    model: str
    tags: tuple[str, ...]
    prompt: str
    extra: Mapping[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        """Return the fields a listing shows.

        Returns:
            Name, description, tools, model and tags.
        """
        return {
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools),
            "model": self.model,
            "tags": list(self.tags),
        }


def check_agent_name(name: str) -> str:
    """Check that an agent name is a safe file name (and a valid Claude Code agent name).

    Args:
        name: The proposed name.

    Returns:
        The name.

    Raises:
        InvalidReferenceError: If it is not lower case letters, digits and ``-``.
    """
    if not AGENT_NAME_PATTERN.fullmatch(name):
        message = (
            f"Agent name {name!r} is invalid; use lower case letters, digits and '-', "
            "e.g. 'code-reviewer'."
        )
        raise InvalidReferenceError(message)
    return name


def agent_file(layout: DataLayout, name: str) -> Path:
    """Return an agent's file after checking the name.

    Args:
        layout: The data folder.
        name: Agent name.

    Returns:
        ``store/agents/<name>.md``.
    """
    return layout.agents / f"{check_agent_name(name)}{AGENT_SUFFIX}"


def build_agent(
    name: str,
    *,
    description: str,
    prompt: str,
    tools: Sequence[str] = (),
    model: str = "",
    tags: Sequence[str] = (),
    extra: Mapping[str, Any] | None = None,
) -> AgentDefinition:
    """Check and normalise the fields of an agent definition.

    Args:
        name: Agent name.
        description: When to delegate to it.
        prompt: System prompt.
        tools: Tool names; empty inherits every tool.
        model: Model alias or id; empty for the default.
        tags: Tags for profile selection.
        extra: Other front-matter keys to keep.

    Returns:
        The definition.

    Raises:
        InvalidReferenceError: If a field is blank, too long or malformed.
    """
    clean_description = description.strip()
    if not clean_description or len(clean_description) > MAX_DESCRIPTION_CHARS:
        raise InvalidReferenceError(
            f"An agent description needs 1 to {MAX_DESCRIPTION_CHARS} characters."
        )
    clean_prompt = prompt.strip()
    if not clean_prompt or len(clean_prompt) > MAX_PROMPT_CHARS:
        raise InvalidReferenceError(f"An agent prompt needs 1 to {MAX_PROMPT_CHARS} characters.")
    return AgentDefinition(
        name=check_agent_name(name),
        description=clean_description,
        tools=_check_tools(tools),
        model=_check_model(model),
        tags=tuple(dict.fromkeys(tag.strip().lower() for tag in tags if tag.strip())),
        prompt=clean_prompt,
        extra=dict(extra or {}),
    )


def render_agent_md(agent: AgentDefinition) -> str:
    """Render an agent definition as a Claude Code agent file.

    ``tools`` is written as one comma-separated string, as Claude Code expects.

    Args:
        agent: The definition.

    Returns:
        The file content.
    """
    front: dict[str, Any] = {"name": agent.name, "description": agent.description}
    if agent.tools:
        front["tools"] = ", ".join(agent.tools)
    if agent.model:
        front["model"] = agent.model
    if agent.tags:
        front["tags"] = list(agent.tags)
    front.update({k: v for k, v in agent.extra.items() if k not in _KNOWN_KEYS})
    dumped = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1_000)
    return f"---\n{dumped}---\n\n{agent.prompt}\n"


def parse_agent_md(name: str, text: str) -> AgentDefinition:
    """Read an agent file, written by minime or by hand.

    Hand-written files are read leniently: a missing description is empty, and
    ``tools`` may be a comma-separated string or a YAML list.

    Args:
        name: The agent's name (its file name without ``.md``).
        text: The file content.

    Returns:
        The definition.
    """
    front, body = _split_front_matter(text)
    raw_tools = front.get("tools") or []
    tools = raw_tools.split(",") if isinstance(raw_tools, str) else raw_tools
    raw_tags = front.get("tags") or []
    return AgentDefinition(
        name=name,
        description=str(front.get("description") or "").strip(),
        tools=tuple(str(t).strip() for t in tools if str(t).strip())
        if isinstance(tools, list)
        else (),
        model=str(front.get("model") or ""),
        tags=tuple(str(tag) for tag in raw_tags) if isinstance(raw_tags, list) else (),
        prompt=body.strip(),
        extra={k: v for k, v in front.items() if k not in _KNOWN_KEYS},
    )


def list_agent_names(layout: DataLayout) -> tuple[str, ...]:
    """Return the names of the agent files in ``store/agents/``.

    Args:
        layout: The data folder.

    Returns:
        Sorted agent names; files whose name is not a valid agent name are skipped.
    """
    if not layout.agents.is_dir():
        return ()
    return tuple(
        sorted(
            path.stem
            for path in layout.agents.iterdir()
            if path.suffix == AGENT_SUFFIX
            and path.is_file()
            and not path.is_symlink()
            and AGENT_NAME_PATTERN.fullmatch(path.stem)
        )
    )


def read_agent(layout: DataLayout, name: str) -> AgentDefinition:
    """Read one agent definition.

    Args:
        layout: The data folder.
        name: Agent name.

    Returns:
        The definition.

    Raises:
        DocumentNotFoundError: If there is no such agent.
    """
    path = agent_file(layout, name)
    if not path.is_file() or path.is_symlink():
        raise DocumentNotFoundError(f"No agent named {name!r}.")
    return parse_agent_md(name, path.read_text(encoding="utf-8", errors="replace"))


def load_builtin_agents() -> tuple[AgentDefinition, ...]:
    """Read the agent definitions shipped in the package.

    Returns:
        The definitions, sorted by name.
    """
    root = files("minime") / _BUILTIN_DIR
    entries = sorted(
        (e for e in root.iterdir() if e.is_file() and e.name.endswith(AGENT_SUFFIX)),
        key=lambda e: e.name,
    )
    return tuple(
        parse_agent_md(check_agent_name(e.name.removesuffix(AGENT_SUFFIX)), e.read_text("utf-8"))
        for e in entries
    )


def install_builtin_agents(layout: DataLayout, store: GitStore) -> tuple[str, ...]:
    """Copy the built-in agents that are not in the store yet, as one change.

    An agent already in the store is never overwritten, so user edits survive;
    a deleted one comes back on the next ``minime init``.

    Args:
        layout: The data folder.
        store: The versioned store.

    Returns:
        Names of the installed agents; empty when all were present.
    """
    missing = [a for a in load_builtin_agents() if not agent_file(layout, a.name).exists()]
    if not missing:
        return ()
    names = ", ".join(a.name for a in missing)
    with store.change(
        summary=f"install built-in agents: {names}",
        reason="Agents shipped with minime, installed by `minime init`.",
        profile="",
        author="minime",
    ):
        for agent in missing:
            write_text_inside(
                agent_file(layout, agent.name), render_agent_md(agent), root=layout.agents
            )
    logger.info("Agents installed: %s", names)
    return tuple(a.name for a in missing)


def _check_tools(tools: Sequence[str]) -> tuple[str, ...]:
    """Check tool names such as ``Read``, ``Bash(git:*)`` or ``mcp__minime__search``.

    Args:
        tools: The names.

    Returns:
        The names, stripped and without duplicates.

    Raises:
        InvalidReferenceError: If there are too many or a name is malformed.
    """
    clean = tuple(dict.fromkeys(t.strip() for t in tools if t.strip()))
    if len(clean) > MAX_TOOLS:
        raise InvalidReferenceError(f"An agent can list at most {MAX_TOOLS} tools.")
    for tool in clean:
        if not TOOL_PATTERN.fullmatch(tool):
            raise InvalidReferenceError(
                f"Tool name {tool!r} is invalid; use names like 'Read' or 'mcp__minime__search'."
            )
    return clean


def _check_model(model: str) -> str:
    """Check a model alias or id.

    Args:
        model: E.g. ``sonnet``, ``inherit`` or a full model id; empty for the default.

    Returns:
        The model, stripped.

    Raises:
        InvalidReferenceError: If it is malformed.
    """
    clean = model.strip()
    if clean and not MODEL_PATTERN.fullmatch(clean):
        raise InvalidReferenceError(
            f"Model {model!r} is invalid; use an alias like 'sonnet' or 'inherit', or a model id."
        )
    return clean


def _split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Split a markdown file into its YAML front-matter and body.

    Args:
        text: The file content.

    Returns:
        The front-matter (empty when missing or malformed) and the body.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    try:
        front = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(front, dict):
        return {}, text
    return front, text[end + 4 :].lstrip("\n")
