"""Built-in routines: shipped as skill packages, installed once, then ordinary skills."""

from __future__ import annotations

from pathlib import Path

from helpers import build_data_folder
from minime.gitstore import GitStore
from minime.routines import ROUTINE_TAG, install_routines, load_builtin_routines
from minime.skills import list_skill_names, parse_skill_md, read_skill

_EXPECTED = ("meeting-notes-to-note", "process-inbox", "tidy-notes")


def test_builtin_routines_are_valid_skills_tagged_routine() -> None:
    routines = load_builtin_routines()

    assert tuple(r.name for r in routines) == _EXPECTED
    for routine in routines:
        description, tags, body = parse_skill_md(routine.skill_md)
        assert description
        assert ROUTINE_TAG in tags
        assert body.startswith("# ")


def test_install_routines_adds_all_as_one_minime_change(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    store = GitStore(layout)

    installed = install_routines(layout, store)

    assert installed == _EXPECTED
    assert list_skill_names(layout) == _EXPECTED
    change = store.history(limit=1)[0]
    assert change.author == "minime"
    assert change.summary.startswith("install built-in routines: meeting-notes-to-note")


def test_install_routines_twice_installs_nothing_more(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    store = GitStore(layout)
    install_routines(layout, store)

    again = install_routines(layout, store)

    assert again == ()
    assert len(store.history(limit=10)) == 1


def test_install_routines_keeps_user_edits_and_restores_deleted_ones(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    store = GitStore(layout)
    install_routines(layout, store)
    edited = layout.skills / "tidy-notes" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "\nMy own rule.\n", encoding="utf-8")
    deleted = layout.skills / "process-inbox" / "SKILL.md"
    deleted.unlink()
    deleted.parent.rmdir()

    installed = install_routines(layout, store)

    assert installed == ("process-inbox",)
    assert read_skill(layout, "tidy-notes").content.endswith("My own rule.\n")
