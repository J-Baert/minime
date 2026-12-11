from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from mcp import Client

from helpers import FakeSearch, build_service
from minime.config import Config, write_config
from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.mcp_server import build_mcp_server
from minime.service import Minime
from minime.skills import check_skill_file_path, is_visible, parse_skill_md, render_skill_md


def _service(tmp_path: Path, *, search: FakeSearch | None = None) -> Minime:
    service = build_service(tmp_path, search=search)
    profiles = {"claude": ("all",), "copilot": ("writing", "meeting-notes"), "empty": ()}
    write_config(Config(profiles=profiles), layout=service.layout)
    return service


def _create(
    service: Minime, name: str, *, tags: tuple[str, ...] = (), profile: str = "claude"
) -> str:
    return service.skills.create(
        name,
        description=f"Use for {name}.",
        content="Do the thing.",
        tags=tags,
        files={"templates/t.md": "template"},
        reason="test",
        profile=profile,
    )["change_id"]


# --- pure helpers -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "tags", "allowed", "expected"),
    [
        ("x", (), None, True),
        ("x", (), ("all",), True),
        ("x", (), ("x",), True),
        ("x", ("writing",), ("writing",), True),
        ("x", ("other",), ("writing",), False),
        ("x", (), (), False),
    ],
    ids=["no-profile", "all", "by-name", "by-tag", "tag-mismatch", "empty-profile"],
)
def test_is_visible(
    name: str, tags: tuple[str, ...], allowed: tuple[str, ...] | None, expected: bool
) -> None:
    assert is_visible(name, tags, allowed=allowed) is expected


def test_render_then_parse_skill_md_round_trips_description_and_tags() -> None:
    text = render_skill_md("notes", "  Use for\n notes. ", "Steps.", tags=["Writing", "writing"])

    description, tags, body = parse_skill_md(text)

    assert (description, tags) == ("Use for notes.", ("writing",))
    assert body == "# notes\n\nSteps.\n"
    assert "kind: skill" in text


@pytest.mark.parametrize(
    "path",
    ["../x.md", "/etc/passwd", ".git/config", "a/../../b", "SKILL.md", " "],
    ids=["dotdot", "absolute", "hidden", "nested-dotdot", "skill-md", "blank"],
)
def test_check_skill_file_path_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(InvalidReferenceError):
        check_skill_file_path(path)


# --- library through the service ----------------------------------------------


def test_create_get_update_delete_revert_skill(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "meeting-notes", tags=("meetings",))

    skill = service.skills.get("meeting-notes")
    service.skills.update(
        "meeting-notes",
        content="New steps.",
        files={"extra.md": "e"},
        remove_files=["templates/t.md"],
        reason="improve",
        profile="claude",
    )
    updated = service.skills.get("meeting-notes")
    deleted = service.skills.delete("meeting-notes", reason="gone", profile="claude")
    service.revert(deleted["change_id"], reason="back", profile="claude")

    assert skill["files"] == ["templates/t.md"]
    assert skill["description"] == "Use for meeting-notes."
    assert updated["files"] == ["extra.md"]
    assert "New steps." in updated["content"]
    assert updated["description"] == "Use for meeting-notes."
    assert service.skills.get("meeting-notes")["files"] == ["extra.md"]
    assert not (service.layout.skills / "meeting-notes" / "templates").exists()


def test_profiles_see_only_their_skills(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "writing-style", tags=("writing",))
    _create(service, "meeting-notes")
    _create(service, "finance")

    names = {
        p: [s["name"] for s in service.skills.list(profile=p)]
        for p in ("claude", "copilot", "empty")
    }

    assert names == {
        "claude": ["finance", "meeting-notes", "writing-style"],
        "copilot": ["meeting-notes", "writing-style"],
        "empty": [],
    }
    assert [s["name"] for s in service.skills.list()] == names["claude"]


def test_invisible_skill_cannot_be_read_changed_or_deleted(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "finance")

    with pytest.raises(DocumentNotFoundError, match=r"No skill named 'finance'"):
        service.skills.get("finance", profile="copilot")
    with pytest.raises(DocumentNotFoundError):
        service.skills.get_file("finance", "templates/t.md", profile="copilot")
    with pytest.raises(DocumentNotFoundError):
        service.skills.update("finance", content="x", reason="r", profile="copilot")
    with pytest.raises(DocumentNotFoundError):
        service.skills.delete("finance", reason="r", profile="copilot")
    with pytest.raises(DocumentNotFoundError):
        service.get("qmd://skills/finance/SKILL.md", profile="copilot")
    assert (service.layout.skills / "finance" / "SKILL.md").is_file()


def test_search_hides_skills_outside_profile(tmp_path: Path) -> None:
    search = FakeSearch(
        [
            {"file": "qmd://skills/finance/SKILL.md", "title": "finance", "score": 0.9},
            {"file": "qmd://skills/writing-style/SKILL.md", "title": "w", "score": 0.8},
            {"file": "qmd://notes/plan.md", "title": "Plan", "score": 0.7},
        ]
    )
    service = _service(tmp_path, search=search)
    _create(service, "finance")
    _create(service, "writing-style", tags=("writing",))

    uris = [
        h.uri
        for h in service.search(
            "template", mode="keyword", collection="skills", profile="copilot"
        ).hits
    ]

    assert uris == ["qmd://skills/writing-style/templates/t.md"]
    assert search.bodies == []


def test_skill_search_filters_before_limit_and_tracks_supporting_file_changes(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    _create(service, "finance")
    _create(service, "secret")
    _create(service, "writing-style", tags=("writing",))

    hits = service.search(
        "template", mode="keyword", collection="skills", profile="copilot", limit=1
    ).hits
    assert [hit.uri for hit in hits] == ["qmd://skills/writing-style/templates/t.md"]

    service.skills.update(
        "writing-style",
        files={"templates/t.md": "new blueberry reference"},
        reason="test",
        profile="claude",
    )
    assert service.search("blueberry", mode="keyword", collection="skills", profile="copilot").hits
    service.skills.delete("writing-style", reason="test", profile="claude")
    assert not service.search(
        "blueberry", mode="keyword", collection="skills", profile="copilot"
    ).hits


def test_create_skill_reports_when_creator_cannot_see_it(tmp_path: Path) -> None:
    service = _service(tmp_path)

    result = service.skills.create(
        "finance", description="d", content="c", reason="r", profile="copilot"
    )

    assert result["visible_to_you"] is False


def test_create_existing_or_invalid_skill_raises(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "finance")

    with pytest.raises(InvalidReferenceError, match=r"already exists"):
        _create(service, "finance")
    with pytest.raises(InvalidReferenceError, match=r"Skill name '../evil' is invalid"):
        _create(service, "../evil")
    with pytest.raises(InvalidReferenceError, match=r"plain relative path"):
        service.skills.create(
            "ok",
            description="d",
            content="c",
            files={"../../config.yaml": "x"},
            reason="r",
            profile="claude",
        )
    assert sorted(p.name for p in service.layout.skills.iterdir()) == ["finance"]


def test_get_skill_file_refuses_symlink_out_of_skill(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "finance")
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (service.layout.skills / "finance" / "leak.md").symlink_to(secret)

    with pytest.raises(ValueError, match=r"outside the data folder"):
        service.skills.get_file("finance", "leak.md")


# --- MCP: one server per profile ----------------------------------------------


def test_mcp_profiles_get_different_skill_sets(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _create(service, "finance")
    _create(service, "writing-style", tags=("writing",))

    async def names(profile: str) -> list[str]:
        async with Client(build_mcp_server(service, profile=profile)) as client:
            result = await client.call_tool("list_skills", {})
            return [s["name"] for s in result.structured_content["skills"]]

    assert anyio.run(names, "claude") == ["finance", "writing-style"]
    assert anyio.run(names, "copilot") == ["writing-style"]


def test_mcp_agent_adds_skill_and_reverts_it(tmp_path: Path) -> None:
    service = _service(tmp_path)

    async def scenario() -> list[str]:
        async with Client(build_mcp_server(service, profile="claude")) as client:
            created = await client.call_tool(
                "create_skill",
                {
                    "name": "retro",
                    "description": "Run a retro.",
                    "content": "Steps.",
                    "reason": "test",
                },
            )
            await client.call_tool("revert", {"change_id": created.structured_content["change_id"]})
            listed = await client.call_tool("list_skills", {})
            return [s["name"] for s in listed.structured_content["skills"]]

    assert anyio.run(scenario) == []


def test_render_skill_md_writes_tags_without_yaml_anchors() -> None:
    """Regression: the tag list was shared with qmd.metadata and dumped as &id001/*id001."""
    text = render_skill_md("writing", "Write well.", "Body", tags=["style", "en"])

    assert "&id" not in text
    assert "*id" not in text
