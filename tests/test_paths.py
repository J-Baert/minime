from __future__ import annotations

from pathlib import Path

import pytest

from minime.errors import PathGuardError
from minime.paths import (
    append_text_inside,
    build_layout,
    delete_inside,
    open_log_handler_inside,
    prune_empty_parents,
    resolve_inside,
    write_text_inside,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    return root


def test_build_layout_puts_notes_and_skills_inside_store(tmp_path: Path) -> None:
    layout = build_layout(tmp_path / "data")

    assert layout.notes.parent == layout.store
    assert layout.skills.parent == layout.store
    assert layout.config_file == layout.root / "config.yaml"
    assert layout.root == (tmp_path / "data").resolve()


def test_resolve_inside_with_relative_path_returns_absolute_target(tmp_path: Path) -> None:
    root = _root(tmp_path)

    assert (
        resolve_inside(Path("store/notes/a.md"), root=root) == root.resolve() / "store/notes/a.md"
    )


def test_resolve_inside_with_root_itself_is_allowed(tmp_path: Path) -> None:
    root = _root(tmp_path)

    assert resolve_inside(root, root=root) == root.resolve()


@pytest.mark.parametrize(
    "target",
    [Path("../outside.md"), Path("store/../../outside.md")],
    ids=["parent", "nested-parent"],
)
def test_resolve_inside_with_dotdot_escape_raises(tmp_path: Path, target: Path) -> None:
    root = _root(tmp_path)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        resolve_inside(target, root=root)


def test_resolve_inside_with_absolute_outside_path_raises(tmp_path: Path) -> None:
    root = _root(tmp_path)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        resolve_inside(tmp_path / "sources" / "report.docx", root=root)


def test_resolve_inside_with_symlink_escape_raises(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sources = tmp_path / "sources"
    sources.mkdir()
    (root / "link").symlink_to(sources, target_is_directory=True)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        resolve_inside(Path("link/report.docx"), root=root)


def test_resolve_inside_with_sibling_prefix_name_raises(tmp_path: Path) -> None:
    root = _root(tmp_path)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        resolve_inside(tmp_path / "data-evil" / "x.md", root=root)


# --- guarded write helpers ---------------------------------------------------


def test_write_text_inside_creates_parents_and_leaves_no_temp_file(tmp_path: Path) -> None:
    target = write_text_inside(tmp_path / "a" / "b.md", "hallo", root=tmp_path)

    assert target.read_text(encoding="utf-8") == "hallo"
    assert sorted(p.name for p in target.parent.iterdir()) == ["b.md"]


def test_write_text_inside_refuses_target_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        write_text_inside(root / ".." / "escape.md", "x", root=root)
    assert not (tmp_path / "escape.md").exists()


def test_write_text_inside_refuses_root_that_is_a_symlink_elsewhere(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    (data / "mirror").symlink_to(outside)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        write_text_inside(data / "mirror" / "doc.md", "x", root=data / "mirror")
    assert list(outside.iterdir()) == []


def test_append_text_inside_appends(tmp_path: Path) -> None:
    append_text_inside(tmp_path / "log", "a\n", root=tmp_path)
    append_text_inside(tmp_path / "log", "b\n", root=tmp_path)

    assert (tmp_path / "log").read_text(encoding="utf-8") == "a\nb\n"


def test_delete_inside_removes_folder_without_following_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    precious = tmp_path / "precious.txt"
    precious.write_text("keep", encoding="utf-8")
    (root / "docs" / "link").symlink_to(precious)

    assert delete_inside(root / "docs", root=root) is True
    assert not (root / "docs").exists()
    assert precious.read_text(encoding="utf-8") == "keep"


def test_delete_inside_refuses_root_itself(tmp_path: Path) -> None:
    with pytest.raises(PathGuardError, match=r"Refusing to delete the folder"):
        delete_inside(tmp_path, root=tmp_path)


def test_delete_inside_missing_target_returns_false(tmp_path: Path) -> None:
    assert delete_inside(tmp_path / "nope", root=tmp_path) is False


def test_prune_empty_parents_stops_at_root_and_at_non_empty_folder(tmp_path: Path) -> None:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "keep.md").write_text("x", encoding="utf-8")

    prune_empty_parents(tmp_path / "a" / "b" / "c" / "gone.md", root=tmp_path)

    assert not (tmp_path / "a" / "b").exists()
    assert (tmp_path / "a" / "keep.md").exists()


def test_open_log_handler_inside_refuses_paths_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()

    with pytest.raises(PathGuardError):
        open_log_handler_inside(tmp_path / "elsewhere.log", root=root, max_bytes=10, backups=1)
