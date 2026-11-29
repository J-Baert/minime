from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from minime.config import load_config
from minime.errors import InitError
from minime.init import initialize_root


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return home


def _snapshot(folder: Path, *, skip: Path) -> dict[str, float | None]:
    """Map every path under ``folder`` (except below ``skip``) to its file mtime.

    Directories map to None: a parent's mtime changes legitimately when ``skip`` is
    created inside it, while added, removed or touched files must still show up.
    """
    return {
        str(p): None if p.is_dir() else p.lstat().st_mtime
        for p in folder.rglob("*")
        if not p.is_relative_to(skip)
    }


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def test_initialize_root_creates_layout_config_and_store_repo(tmp_path: Path) -> None:
    home = _home(tmp_path)

    result = initialize_root(home / "minime", home=home)

    layout = result.layout
    assert all(d.is_dir() for d in layout.directories)
    assert load_config(layout.config_file).external_services.enabled == ()
    assert _git(layout.store, "log", "--format=%s").strip() == "minime: initialize store"
    assert result.was_initialized is False


def test_initialize_root_twice_keeps_existing_config_and_history(tmp_path: Path) -> None:
    home = _home(tmp_path)
    first = initialize_root(home / "minime", home=home)
    edited = first.layout.config_file.read_text(encoding="utf-8") + "# my edit\n"
    first.layout.config_file.write_text(edited, encoding="utf-8")

    second = initialize_root(home / "minime", home=home)

    assert second.created == ()
    assert second.was_initialized is True
    assert second.layout.config_file.read_text(encoding="utf-8") == edited
    assert _git(second.layout.store, "rev-list", "--count", "HEAD").strip() == "1"


def test_initialize_root_with_missing_subfolder_recreates_only_that(tmp_path: Path) -> None:
    home = _home(tmp_path)
    layout = initialize_root(home / "minime", home=home).layout
    layout.state.rmdir()

    result = initialize_root(home / "minime", home=home)

    assert result.created == (layout.state,)


def test_initialize_root_writes_nothing_outside_root(tmp_path: Path) -> None:
    home = _home(tmp_path)
    sources = home / "Documents"
    sources.mkdir()
    (sources / "report.docx").write_bytes(b"original")
    root = home / "minime"
    before = _snapshot(tmp_path, skip=root)

    initialize_root(root, home=home)

    assert _snapshot(tmp_path, skip=root) == before


def test_initialize_root_with_foreign_non_empty_folder_raises(tmp_path: Path) -> None:
    home = _home(tmp_path)
    folder = home / "Projects"
    folder.mkdir()
    (folder / "plan.docx").write_bytes(b"original")

    with pytest.raises(InitError, match=r"is not empty and has no config\.yaml"):
        initialize_root(folder, home=home)

    assert sorted(p.name for p in folder.iterdir()) == ["plan.docx"]


@pytest.mark.parametrize("relative", [".", ".."], ids=["home", "above-home"])
def test_initialize_root_at_home_or_above_raises(tmp_path: Path, relative: str) -> None:
    home = _home(tmp_path)

    with pytest.raises(InitError, match=r"dedicated folder below your home"):
        initialize_root(home / relative, home=home)


def test_initialize_root_on_a_file_raises(tmp_path: Path) -> None:
    home = _home(tmp_path)
    (home / "minime").write_text("not a folder", encoding="utf-8")

    with pytest.raises(InitError, match=r"exists and is not a folder"):
        initialize_root(home / "minime", home=home)


def test_init_ignores_hostile_global_git_template_and_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A global ``init.templateDir`` with a hook must neither be copied nor run."""
    marker = tmp_path / "hook-ran"
    template_hooks = tmp_path / "template" / "hooks"
    template_hooks.mkdir(parents=True)
    for hook in ("pre-commit", "post-commit"):
        (template_hooks / hook).write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        (template_hooks / hook).chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f"[init]\n\ttemplateDir = {tmp_path / 'template'}\n"
        f"[core]\n\tfsmonitor = {template_hooks / 'pre-commit'}\n"
        "[commit]\n\tgpgsign = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere.git"))

    result = initialize_root(tmp_path / "minime", home=tmp_path)

    assert not marker.exists()
    assert not (result.layout.store / ".git" / "hooks" / "pre-commit").exists()
    assert not (tmp_path / "elsewhere.git").exists()
    assert (result.layout.store / ".git").is_dir()


def test_init_makes_data_folder_owner_only(tmp_path: Path) -> None:
    result = initialize_root(tmp_path / "minime", home=tmp_path)

    assert result.layout.root.stat().st_mode & 0o777 == 0o700


def test_init_repairs_existing_data_folder_open_to_others(tmp_path: Path) -> None:
    result = initialize_root(tmp_path / "minime", home=tmp_path)
    result.layout.root.chmod(0o755)

    initialize_root(tmp_path / "minime", home=tmp_path)

    assert result.layout.root.stat().st_mode & 0o777 == 0o700
