"""Data-folder layout and the path guard that every write must pass through."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from minime.errors import PathGuardError

DEFAULT_ROOT = Path("~/minime")
CONFIG_FILENAME = "config.yaml"


@dataclass(frozen=True, slots=True)
class DataLayout:
    """Absolute locations of everything inside one minime data folder.

    Attributes:
        root: The data folder itself (``~/minime`` by default).
        mirror: markitdown output of the sources; rebuildable, not in git.
        store: Git repository holding everything agents and the user write.
        notes: Knowledge notes inside the store.
        skills: Skill library (``SKILL.md`` packages) inside the store.
        state: Manifest, logs and the search index.
        config_file: The hand-editable ``config.yaml``.
    """

    root: Path
    mirror: Path
    store: Path
    notes: Path
    skills: Path
    state: Path
    config_file: Path

    @property
    def directories(self) -> tuple[Path, ...]:
        """Return every directory the layout needs, parents before children.

        Returns:
            The directories in creation order.
        """
        return (self.root, self.mirror, self.store, self.notes, self.skills, self.state)


def build_layout(root: Path) -> DataLayout:
    """Build the layout for a data folder, resolving ``~`` and symlinks in ``root``.

    Args:
        root: Location of the data folder; it does not have to exist yet.

    Returns:
        The layout with absolute, resolved paths.
    """
    resolved = root.expanduser().resolve()
    store = resolved / "store"
    return DataLayout(
        root=resolved,
        mirror=resolved / "mirror",
        store=store,
        notes=store / "notes",
        skills=store / "skills",
        state=resolved / "state",
        config_file=resolved / CONFIG_FILENAME,
    )


def resolve_inside(path: Path, *, root: Path) -> Path:
    """Resolve a write target and check that it stays inside ``root``.

    Symlinks are followed before the check, so a link that points out of the data
    folder is rejected just like ``..`` segments are.

    Args:
        path: The intended write target, absolute or relative to ``root``.
        root: The folder writes must stay inside.

    Returns:
        The resolved absolute target.

    Raises:
        PathGuardError: If the resolved target is not ``root`` or below it.
    """
    resolved_root = root.expanduser().resolve()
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
