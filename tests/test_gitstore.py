from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from helpers import build_data_folder
from minime.errors import ChangeNotFoundError, NoChangeError, RevertConflictError, StoreError
from minime.gitstore import GitStore
from minime.paths import DataLayout


def _store(tmp_path: Path) -> tuple[DataLayout, GitStore]:
    layout = build_data_folder(tmp_path)
    return layout, GitStore(layout)


def _write(layout: DataLayout, name: str, text: str) -> None:
    (layout.notes / name).write_text(text, encoding="utf-8")


def _change(
    store: GitStore, layout: DataLayout, name: str, text: str, summary: str = "edit"
) -> str:
    with store.change(summary=summary, reason="because", profile="claude") as done:
        _write(layout, name, text)
    return done[0].change_id


def test_change_commits_with_trailers_and_shows_in_history(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)

    change_id = _change(store, layout, "a.md", "one\n", summary="add_note: A")
    history = store.history()

    assert len(history) == 1
    change = history[0]
    assert change.change_id == change_id
    assert change_id.startswith("c-")
    assert len(change_id) == 14
    assert (change.author, change.profile, change.summary, change.reason) == (
        "agent",
        "claude",
        "add_note: A",
        "because",
    )
    assert change.paths == ("notes/a.md",)


def test_hand_edits_are_committed_as_separate_user_change(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _write(layout, "mine.md", "typed in an editor\n")

    _change(store, layout, "agent.md", "agent text\n")

    history = store.history()
    assert [(c.author, c.paths) for c in history] == [
        ("agent", ("notes/agent.md",)),
        ("user", ("notes/mine.md",)),
    ]


def test_revert_restores_previous_content_and_can_itself_be_reverted(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "v1\n")
    second = _change(store, layout, "a.md", "v2\n")

    undo = store.revert(second, reason="wrong", profile="claude")
    v1 = (layout.notes / "a.md").read_text(encoding="utf-8")
    store.revert(undo.change_id, reason="was right after all", profile="claude")

    assert v1 == "v1\n"
    assert undo.reverts == second
    assert (layout.notes / "a.md").read_text(encoding="utf-8") == "v2\n"


def test_revert_of_deletion_brings_file_back(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "keep me\n")
    with store.change(summary="delete", reason="cleanup", profile="claude") as done:
        (layout.notes / "a.md").unlink()

    store.revert(done[0].change_id, reason="oops", profile="claude")

    assert (layout.notes / "a.md").read_text(encoding="utf-8") == "keep me\n"


def test_conflicting_revert_raises_and_leaves_store_clean(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "base\n")
    first = _change(store, layout, "a.md", "first edit\n")
    _change(store, layout, "a.md", "second edit\n")

    with pytest.raises(RevertConflictError, match=r"later changes touched the same content"):
        store.revert(first, reason="r", profile="claude")

    assert (layout.notes / "a.md").read_text(encoding="utf-8") == "second edit\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=layout.store, capture_output=True, text=True
    )
    assert status.stdout == ""


def test_failed_change_block_discards_its_writes(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)

    def half_written_change() -> None:
        with store.change(summary="s", reason="r", profile="p"):
            _write(layout, "half.md", "half-written")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        half_written_change()

    assert not (layout.notes / "half.md").exists()
    assert store.history() == []


def test_change_without_reason_or_without_effect_raises(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "x\n")

    with (
        pytest.raises(StoreError, match=r"needs a reason"),
        store.change(summary="s", reason=" ", profile="p"),
    ):
        pass
    with pytest.raises(NoChangeError, match=r"Nothing changed"):
        _change(store, layout, "a.md", "x\n")


def test_revert_unknown_change_raises(tmp_path: Path) -> None:
    _, store = _store(tmp_path)

    with pytest.raises(ChangeNotFoundError, match=r"No change with id 'c-000000000000'"):
        store.revert("c-000000000000", reason="r", profile="p")


def test_history_filters_by_path(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "a\n")
    _change(store, layout, "b.md", "b\n")

    assert [c.paths for c in store.history(path="notes/a.md")] == [("notes/a.md",)]


def test_hostile_global_git_config_cannot_block_or_hook_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "hook-ran"
    (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
    (hooks / "pre-commit").chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f"[core]\n\thooksPath = {hooks}\n[commit]\n\tgpgsign = true\n[user]\n\tsigningkey = nope\n",
        encoding="utf-8",
    )
    layout, store = _store(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))

    _change(store, layout, "a.md", "x\n")

    assert not marker.exists()
    assert len(store.history()) == 1


def test_revert_many_undoes_several_changes_in_one_commit(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "a1\n")
    second = _change(store, layout, "a.md", "a2\n")
    third = _change(store, layout, "b.md", "b\n")

    change = store.revert_many([second, third], reason="undo run", profile="claude")

    assert (layout.notes / "a.md").read_text(encoding="utf-8") == "a1\n"
    assert not (layout.notes / "b.md").exists()
    assert change.reverts == f"{third}, {second}"
    assert change.summary == "revert 2 changes: edit; edit"
    assert store.history(limit=1)[0].change_id == change.change_id


def test_revert_many_order_of_ids_does_not_matter(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    first = _change(store, layout, "a.md", "a1\n")
    second = _change(store, layout, "a.md", "a2\n")

    store.revert_many([first, second], reason="r", profile="claude")

    assert not (layout.notes / "a.md").exists()


def test_revert_many_with_unknown_id_changes_nothing(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    known = _change(store, layout, "a.md", "a\n")
    before = store.history(limit=50)

    with pytest.raises(ChangeNotFoundError, match=r"No change with id 'c-000000000000'"):
        store.revert_many([known, "c-000000000000"], reason="r", profile="claude")

    assert store.history(limit=50) == before
    assert (layout.notes / "a.md").read_text(encoding="utf-8") == "a\n"


def test_revert_many_conflict_changes_nothing(tmp_path: Path) -> None:
    layout, store = _store(tmp_path)
    _change(store, layout, "a.md", "base\n")
    first = _change(store, layout, "a.md", "first\n")
    _change(store, layout, "a.md", "second\n")
    other = _change(store, layout, "b.md", "b\n")

    with pytest.raises(RevertConflictError, match=r"later changes touched the same content"):
        store.revert_many([first, other], reason="r", profile="claude")

    assert (layout.notes / "b.md").read_text(encoding="utf-8") == "b\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=layout.store, capture_output=True, text=True
    )
    assert status.stdout == ""


def test_revert_many_without_ids_raises(tmp_path: Path) -> None:
    _, store = _store(tmp_path)

    with pytest.raises(StoreError, match=r"at least one change_id"):
        store.revert_many([], reason="r", profile="claude")
