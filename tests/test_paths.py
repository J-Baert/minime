from __future__ import annotations

from pathlib import Path

import pytest

from minime.errors import PathGuardError
from minime.paths import build_layout, resolve_inside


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
