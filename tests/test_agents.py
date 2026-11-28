"""Subagent definitions: Claude Code format, profiles, versioning, MCP tools, built-ins, doctor."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
import yaml
from mcp import Client

from helpers import build_data_folder, build_service
from minime.agents import (
    build_agent,
    install_builtin_agents,
    list_agent_names,
    load_builtin_agents,
    parse_agent_md,
    read_agent,
    render_agent_md,
)
from minime.config import Config, write_config
from minime.doctor import Probes, run_checks
from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.gitstore import GitStore
from minime.mcp_server import build_mcp_server
from minime.service import Minime


def _service(tmp_path: Path) -> Minime:
    service = build_service(tmp_path)
    profiles = {"claude": ("all",), "copilot": ("review", "writer"), "empty": ()}
    write_config(Config(profiles=profiles), layout=service.layout)
    return service


def _create(
    service: Minime, name: str, *, tags: tuple[str, ...] = (), profile: str = "claude"
) -> str:
    return service.agents.create(
        name,
        description=f"Use for {name}.",
        prompt="You do the thing.",
        tools=("Read", "Grep"),
        tags=tags,
        reason="test",
        profile=profile,
    )["change_id"]


def _front(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


# --- format -------------------------------------------------------------------


def test_render_agent_md_writes_claude_code_format() -> None:
    agent = build_agent(
        "code-reviewer",
        description="Reviews code.",
        prompt="  You review code.  ",
        tools=["Read", " Grep ", "Read", "mcp__minime__search"],
        model="sonnet",
        tags=["Review", "review"],
    )

    text = render_agent_md(agent)

    assert _front(text) == {
        "name": "code-reviewer",
        "description": "Reviews code.",
        "tools": "Read, Grep, mcp__minime__search",
        "model": "sonnet",
        "tags": ["review"],
    }
    assert text.endswith("---\n\nYou review code.\n")


def test_render_agent_md_omits_empty_optional_fields() -> None:
    agent = build_agent("helper", description="Helps.", prompt="Help.")

    assert _front(render_agent_md(agent)) == {"name": "helper", "description": "Helps."}


def test_parse_agent_md_reads_hand_written_file_and_keeps_unknown_keys() -> None:
    text = (
        "---\nname: helper\ndescription: |\n  Helps.\n  <example>x</example>\n"
        "tools: [Read, Bash(git:*)]\ncolor: blue\n---\n\nBe helpful.\n"
    )

    agent = parse_agent_md("helper", text)

    assert agent.description == "Helps.\n<example>x</example>"
    assert agent.tools == ("Read", "Bash(git:*)")
    assert agent.extra == {"color": "blue"}
    assert agent.prompt == "Be helpful."
    assert "color: blue" in render_agent_md(agent)


def test_parse_agent_md_without_front_matter_is_all_prompt() -> None:
    agent = parse_agent_md("bare", "Just a prompt.")

    assert (agent.description, agent.tools, agent.prompt) == ("", (), "Just a prompt.")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"name": "../evil"}, r"Agent name '\.\./evil' is invalid"),
        ({"name": "Upper"}, r"Agent name 'Upper' is invalid"),
        ({"description": "  "}, r"An agent description needs 1 to"),
        ({"prompt": ""}, r"An agent prompt needs 1 to"),
        ({"tools": ["Read\nmodel: opus"]}, r"Tool name .* is invalid"),
        ({"model": "son net"}, r"Model 'son net' is invalid"),
    ],
    ids=["traversal", "upper-case", "blank-description", "blank-prompt", "bad-tool", "bad-model"],
)
def test_build_agent_rejects_invalid_fields(kwargs: dict, match: str) -> None:
    fields = {"name": "ok", "description": "D.", "prompt": "P.", **kwargs}

    with pytest.raises(InvalidReferenceError, match=match):
        build_agent(**fields)


# --- desk: versioning and profiles ---------------------------------------------


def test_create_get_update_delete_revert_agent(tmp_path: Path) -> None:
    service = _service(tmp_path)

    created = _create(service, "researcher")
    updated = service.agents.update(
        "researcher", model="haiku", tools=[], reason="cheaper", profile="claude"
    )
    agent = service.agents.get("researcher", profile="claude")
    deleted = service.agents.delete("researcher", reason="gone", profile="claude")
    service.revert(deleted["change_id"], profile="claude")

    assert created != updated["change_id"]
    assert (agent["model"], agent["tools"], agent["prompt"]) == ("haiku", [], "You do the thing.")
    assert agent["content"].startswith("---\nname: researcher\n")
    assert list_agent_names(service.layout) == ("researcher",)
    assert [c["summary"] for c in service.history(limit=4)][1:] == [
        "delete_agent: researcher",
        "update_agent: researcher",
        "create_agent: researcher",
    ]


def test_update_agent_keeps_hand_written_extra_keys(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "helper")
    path = service.layout.agents / "helper.md"
    path.write_text(path.read_text(encoding="utf-8").replace("---\n\n", "color: red\n---\n\n"))

    service.agents.update("helper", prompt="New prompt.", reason="test", profile="claude")

    assert read_agent(service.layout, "helper").extra == {"color": "red"}


def test_profiles_see_only_their_agents(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "writer")
    _create(service, "finance-bot")
    _create(service, "linter", tags=("review",))

    def names(profile: str | None) -> list[str]:
        return [a["name"] for a in service.agents.list(profile=profile)]

    assert names("claude") == ["finance-bot", "linter", "writer"]
    assert names("copilot") == ["linter", "writer"]
    assert names("empty") == []
    assert names(None) == ["finance-bot", "linter", "writer"]


def test_invisible_agent_cannot_be_read_changed_or_deleted(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "finance-bot")

    with pytest.raises(DocumentNotFoundError, match="No agent named 'finance-bot'"):
        service.agents.get("finance-bot", profile="copilot")
    with pytest.raises(DocumentNotFoundError, match="No agent named 'finance-bot'"):
        service.agents.update("finance-bot", prompt="x", reason="r", profile="copilot")
    with pytest.raises(DocumentNotFoundError, match="No agent named 'finance-bot'"):
        service.agents.delete("finance-bot", reason="r", profile="copilot")


def test_create_agent_reports_when_creator_cannot_see_it(tmp_path: Path) -> None:
    service = _service(tmp_path)

    result = service.agents.create(
        "secret", description="D.", prompt="P.", reason="test", profile="copilot"
    )

    assert result["visible_to_you"] is False


def test_create_existing_agent_raises(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "writer")

    with pytest.raises(InvalidReferenceError, match="An agent named 'writer' already exists"):
        _create(service, "writer")


def test_symlinked_agent_file_is_ignored(tmp_path: Path) -> None:
    service = _service(tmp_path)
    secret = tmp_path / "secret.md"
    secret.write_text("---\nname: leak\ndescription: x\n---\nsecret\n", encoding="utf-8")
    service.layout.agents.mkdir(parents=True, exist_ok=True)
    (service.layout.agents / "leak.md").symlink_to(secret)

    assert list_agent_names(service.layout) == ()
    with pytest.raises(DocumentNotFoundError, match="No agent named 'leak'"):
        service.agents.get("leak")


# --- MCP ----------------------------------------------------------------------


def test_mcp_agent_creates_agent_and_reverts_it(tmp_path: Path) -> None:
    service = _service(tmp_path)

    async def scenario() -> tuple[dict, list[str]]:
        async with Client(build_mcp_server(service, profile="claude")) as client:
            created = await client.call_tool(
                "create_agent",
                {
                    "name": "contract-reviewer",
                    "description": "Reviews contracts.",
                    "prompt": "You review contracts.",
                    "tools": ["Read"],
                    "reason": "test",
                },
            )
            got = await client.call_tool("get_agent", {"name": "contract-reviewer"})
            await client.call_tool("revert", {"change_id": created.structured_content["change_id"]})
            listed = await client.call_tool("list_agents", {})
            return got.structured_content, [a["name"] for a in listed.structured_content["agents"]]

    got, after = anyio.run(scenario)

    assert (got["tools"], got["prompt"]) == (["Read"], "You review contracts.")
    assert after == []


def test_mcp_profiles_get_different_agent_sets(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "writer")
    _create(service, "finance-bot")

    async def names(profile: str) -> list[str]:
        async with Client(build_mcp_server(service, profile=profile)) as client:
            result = await client.call_tool("list_agents", {})
            return [a["name"] for a in result.structured_content["agents"]]

    assert anyio.run(names, "claude") == ["finance-bot", "writer"]
    assert anyio.run(names, "copilot") == ["writer"]


# --- built-ins ----------------------------------------------------------------


def test_builtin_agents_are_valid_and_read_only() -> None:
    agents = load_builtin_agents()

    assert [a.name for a in agents] == ["minime-researcher"]
    researcher = agents[0]
    assert researcher.description
    assert researcher.tools
    assert all(t.startswith("mcp__minime__") for t in researcher.tools)
    assert not {"mcp__minime__add_note", "mcp__minime__edit_note"} & set(researcher.tools)


def test_install_builtin_agents_once_and_keeps_user_edits(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    store = GitStore(layout)

    first = install_builtin_agents(layout, store)
    path = layout.agents / "minime-researcher.md"
    path.write_text(path.read_text(encoding="utf-8") + "My rule.\n", encoding="utf-8")
    again = install_builtin_agents(layout, store)

    assert first == ("minime-researcher",)
    assert again == ()
    assert path.read_text(encoding="utf-8").endswith("My rule.\n")
    assert store.history(limit=5)[-1].author == "minime"


# --- doctor -------------------------------------------------------------------


def _agent_check(tmp_path: Path, home: Path) -> tuple[str, str] | None:
    layout = build_data_folder(tmp_path)
    probes = Probes(which=lambda _: None, version_of=lambda _: "", is_up=lambda _: False)
    checks = run_checks(layout.root, home=home, probes=probes, model_cache_dir=tmp_path / "m")
    return next(((c.level, c.fix) for c in checks if c.name == "claude code agents"), None)


def test_doctor_skips_agent_link_check_without_claude_code(tmp_path: Path) -> None:
    assert _agent_check(tmp_path, tmp_path / "home") is None


def test_doctor_warns_when_agents_are_not_linked(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude" / "agents").mkdir(parents=True)

    level, fix = _agent_check(tmp_path, home) or ("", "")

    assert level == "warn"
    assert "ln -s" in fix
    assert "~/.claude/agents/minime" in fix


def test_doctor_ok_when_agents_are_linked(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude" / "agents").mkdir(parents=True)
    layout = build_data_folder(tmp_path)
    (home / ".claude" / "agents" / "minime").symlink_to(layout.agents)

    assert _agent_check(tmp_path, home) == ("ok", "")
