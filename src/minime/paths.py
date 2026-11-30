"""Data-folder layout and the path guard that every write must pass through."""

from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from minime.errors import PathGuardError

DEFAULT_ROOT = Path("~/minime")
CONFIG_FILENAME = "config.yaml"
MANIFEST_FILENAME = "manifest.json"
DOC_INDEX_FILENAME = "docindex.sqlite"
EXTERNAL_CALLS_FILENAME = "external-calls.log"
PRIVATE_UMASK = 0o077
"""umask for minime and its child processes: new files 0600, new folders 0700."""
PRIVATE_DIR_MODE = 0o700
_GROUP_OTHER_BITS = 0o077
COLLECTION_NAMES = ("mirror", "notes", "skills")
"""Search collections. ``mirror`` is the source documents, served from minime's own
index and read live from the originals; ``notes`` and ``skills`` are folders in the store."""


@dataclass(frozen=True, slots=True)
class DataLayout:
    """Absolute locations of everything inside one minime data folder.

    Attributes:
        root: The data folder itself (``~/minime`` by default).
        mirror: Legacy folder of converted copies (before phase 9); only ever deleted.
        store: Git repository holding everything agents and the user write.
        notes: Knowledge notes inside the store.
        skills: Skill library (``SKILL.md`` packages) inside the store.
        agents: Subagent definitions (one ``<name>.md`` each) inside the store.
        state: Manifest, logs and the search index.
        config_file: The hand-editable ``config.yaml``.
        manifest_file: Legacy conversion record (before phase 9); only ever deleted.
        doc_index_file: minime's own index of the source documents (no text).
        external_calls_log: One JSON line per call to an external service.
    """

    root: Path
    mirror: Path
    store: Path
    notes: Path
    skills: Path
    agents: Path
    state: Path
    config_file: Path
    manifest_file: Path
    doc_index_file: Path
    external_calls_log: Path

    @property
    def directories(self) -> tuple[Path, ...]:
        """Return every directory the layout needs, parents before children.

        Returns:
            The directories in creation order.
        """
        return (
            self.root,
            self.store,
            self.notes,
            self.skills,
            self.agents,
            self.state,
        )

    @property
    def collections(self) -> dict[str, Path]:
        """Return the folder behind each collection that lives in the store (indexed by qmd).

        Returns:
            Mapping of collection name (``notes``, ``skills``) to folder.
        """
        return {"notes": self.notes, "skills": self.skills}


def build_layout(root: Path) -> DataLayout:
    """Build the layout for a data folder, resolving ``~`` and symlinks in ``root``.

    Args:
        root: Location of the data folder; it does not have to exist yet.

    Returns:
        The layout with absolute, resolved paths.
    """
    resolved = root.expanduser().resolve()
    store = resolved / "store"
    state = resolved / "state"
    return DataLayout(
        root=resolved,
        mirror=resolved / "mirror",
        store=store,
        notes=store / "notes",
        skills=store / "skills",
        agents=store / "agents",
        state=state,
        config_file=resolved / CONFIG_FILENAME,
        manifest_file=state / MANIFEST_FILENAME,
        doc_index_file=state / DOC_INDEX_FILENAME,
        external_calls_log=state / EXTERNAL_CALLS_FILENAME,
    )


def resolve_inside(path: Path, *, root: Path) -> Path:
    """Resolve a write target and check that it stays inside ``root``.

    Symlinks are followed before the check, so a link that points out of the data
    folder is rejected just like ``..`` segments are. ``root`` itself is anchored
    without following its last component: if ``root`` (say ``mirror/``) has been
    replaced by a symlink to somewhere else, every target under it is rejected.

    Args:
        path: The intended write target, absolute or relative to ``root``.
        root: The folder writes must stay inside.

    Returns:
        The resolved absolute target.

    Raises:
        PathGuardError: If the resolved target is not ``root`` or below it.
    """
    resolved_root = _anchor(root)
    candidate = path.expanduser()
    if not candidate.is_absolute():
        candidate = resolved_root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(resolved_root):
        message = (
            f"Write target {str(path)!r} resolves to {str(resolved)!r}, "
            f"which is outside the data folder {str(resolved_root)!r}."
        )
        raise PathGuardError(message)
    return resolved


def write_text_inside(path: Path, text: str, *, root: Path) -> Path:
    """Write ``text`` to ``path`` atomically, after the path guard has approved it.

    Missing parent folders are created. The text first goes to a temporary file
    next to the target, which then replaces the target in one step, so a crash
    never leaves a half-written file behind.

    Args:
        path: The write target, absolute or relative to ``root``.
        text: Content to write, encoded as UTF-8.
        root: The folder the target must stay inside.

    Returns:
        The resolved target that was written.

    Raises:
        PathGuardError: If the target resolves outside ``root``.
    """
    target = resolve_inside(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(target)
    return target


def append_text_inside(path: Path, text: str, *, root: Path) -> Path:
    """Append ``text`` to ``path``, after the path guard has approved it.

    Args:
        path: The file to append to, absolute or relative to ``root``.
        text: Content to append, encoded as UTF-8.
        root: The folder the target must stay inside.

    Returns:
        The resolved target that was appended to.

    Raises:
        PathGuardError: If the target resolves outside ``root``.
    """
    target = resolve_inside(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(text)
    return target


def open_append_inside(path: Path, *, root: Path) -> TextIO:
    """Open a file for appending, after the path guard has approved it.

    Used for long-lived log files handed to child processes.

    Args:
        path: The file to open, absolute or relative to ``root``.
        root: The folder the target must stay inside.

    Returns:
        A text handle the caller must close.

    Raises:
        PathGuardError: If the target resolves outside ``root``.
    """
    target = resolve_inside(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target.open("a", encoding="utf-8")


def open_log_handler_inside(
    path: Path, *, root: Path, max_bytes: int, backups: int
) -> logging.handlers.RotatingFileHandler:
    """Open a size-rotated log file, after the path guard has approved it.

    Rotation renames files next to the log (``minime.log.1``, ...), so it stays
    inside the same folder.

    Args:
        path: The log file, absolute or relative to ``root``.
        root: The folder the target must stay inside.
        max_bytes: Size at which the file is rotated.
        backups: Number of rotated files to keep.

    Returns:
        A logging handler the caller must close.

    Raises:
        PathGuardError: If the target resolves outside ``root``.
    """
    target = resolve_inside(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    return logging.handlers.RotatingFileHandler(
        target, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
    )


def open_database_inside(path: Path, *, root: Path) -> sqlite3.Connection:
    """Open (or create) an SQLite database, after the path guard has approved it.

    ``secure_delete`` is switched on, so SQLite overwrites deleted content with
    zeros instead of leaving it in free pages.

    Args:
        path: The database file, absolute or relative to ``root``.
        root: The folder the target must stay inside.

    Returns:
        A connection usable from several threads; the caller serialises access.

    Raises:
        PathGuardError: If the target resolves outside ``root``.
    """
    target = resolve_inside(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(target, check_same_thread=False, isolation_level=None)
    connection.execute("PRAGMA secure_delete = ON")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def is_private(path: Path) -> bool:
    """Return whether only the owner can access ``path`` (no group or other bits).

    Args:
        path: An existing file or folder.

    Returns:
        Whether its mode has no group or other permissions.
    """
    return path.stat().st_mode & _GROUP_OTHER_BITS == 0


def restrict_to_owner(root: Path) -> bool:
    """Make the data folder itself ``0700`` if group or others can access it.

    Everything minime keeps lives below this folder, so this one mode protects the
    mirror, notes, index, logs and config from other users of the Mac, whatever
    the modes of the files inside.

    Args:
        root: The data folder (the only path this helper changes).

    Returns:
        Whether the mode was changed.
    """
    target = resolve_inside(root, root=root)
    if is_private(target):
        return False
    target.chmod(PRIVATE_DIR_MODE)
    return True


def delete_inside(path: Path, *, root: Path) -> bool:
    """Delete a file or a whole folder, after the path guard has approved it.

    Folders are removed with their contents; symlinks inside them are removed,
    never followed. ``root`` itself can never be deleted.

    Args:
        path: The file or folder to delete, absolute or relative to ``root``.
        root: The folder the target must stay inside.

    Returns:
        Whether something was deleted (``False`` if it did not exist).

    Raises:
        PathGuardError: If the target resolves outside ``root`` or is ``root`` itself.
    """
    target = resolve_inside(path, root=root)
    if target == _anchor(root):
        raise PathGuardError(f"Refusing to delete the folder {str(target)!r} itself.")
    if target.is_dir():
        shutil.rmtree(target)
        return True
    if target.exists():
        target.unlink()
        return True
    return False


def prune_empty_parents(path: Path, *, root: Path) -> None:
    """Remove the empty folders between ``path`` and ``root``, deepest first.

    Args:
        path: A path inside ``root`` whose parent folders may now be empty.
        root: The folder to stop at; it is never removed.

    Raises:
        PathGuardError: If ``path`` resolves outside ``root``.
    """
    resolved_root = _anchor(root)
    current = resolve_inside(path, root=root).parent
    while current != resolved_root and current.is_dir() and not any(current.iterdir()):
        current.rmdir()
        current = current.parent


def _anchor(root: Path) -> Path:
    """Resolve a guard root's parents, but not the root's own last component.

    Args:
        root: The folder writes must stay inside.

    Returns:
        The absolute root with its parent folders resolved.
    """
    expanded = root.expanduser().absolute()
    return expanded.parent.resolve() / expanded.name
