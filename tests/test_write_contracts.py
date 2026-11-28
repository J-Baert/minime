"""Contract: only ``minime.paths`` touches the filesystem for writing.

Every other module must go through its guarded helpers, so the path guard cannot
be bypassed by accident (CLAUDE.md principle 2). ``ALLOWED`` may only shrink.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "minime"
GUARD_MODULE = "paths.py"
_WRITE_METHODS = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "rmdir",
        "rmtree",
        "touch",
        "symlink_to",
        "hardlink_to",
        "rename",
        "mkdir",
        "makedirs",
        "remove",
        "move",
        "copy",
        "copyfile",
        "copytree",
        "chmod",
    }
)
_READ_MODES = frozenset({"r", "rb", "rt"})
ALLOWED: frozenset[str] = frozenset(
    {"init.py:mkdir"}  # creates the data-folder skeleton, each directory guarded first
)


def _violations() -> set[str]:
    found: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == GUARD_MODULE:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = _called_name(node)
            if name in _WRITE_METHODS or (name == "open" and _opens_for_writing(node)):
                found.add(f"{rel}:{name}")
    return found


def _called_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _opens_for_writing(node: ast.Call) -> bool:
    positional_mode = node.args[1:2] if isinstance(node.func, ast.Name) else node.args[:1]
    modes = [*positional_mode, *(kw.value for kw in node.keywords if kw.arg == "mode")]
    if not modes:
        return False
    mode = modes[0]
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return mode.value not in _READ_MODES
    # A non-literal first argument to `x.open(...)` is a URL or request (urllib), not a mode;
    # for the builtin `open(path, mode)` an unknown mode counts as a write.
    return isinstance(node.func, ast.Name)


def test_only_the_path_guard_module_writes_files() -> None:
    unexpected = _violations() - ALLOWED

    assert unexpected == set(), f"write outside minime.paths helpers: {sorted(unexpected)}"


@pytest.mark.parametrize("entry", sorted(ALLOWED))
def test_allowed_entry_is_still_needed(entry: str) -> None:
    assert entry in _violations(), f"{entry} no longer occurs; remove it from ALLOWED"
