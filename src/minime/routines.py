"""Built-in routines: skill packages shipped with minime that describe how to maintain it.

They live in the package (``minime/routine_skills/<name>/SKILL.md``) and are copied into
``store/skills/`` by ``minime init``, as one versioned change. From then on they
are ordinary skills: the user or an agent can edit, delete or revert them. A
routine that is already in the store is never overwritten, so edits survive a
reinstall; a deleted one comes back on the next ``minime init``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable

from minime.gitstore import GitStore
from minime.paths import DataLayout, write_text_inside
from minime.skills import (
    SKILL_FILENAME,
    check_skill_name,
    parse_skill_md,
    render_skill_md,
    skill_folder,
)

logger = logging.getLogger(__name__)

ROUTINE_TAG = "routine"
_PACKAGE_DIR = "routine_skills"


@dataclass(frozen=True, slots=True)
class Routine:
    """One built-in routine.

    Attributes:
        name: Skill name.
        skill_md: The rendered ``SKILL.md``, as it is written into the store.
    """

    name: str
    skill_md: str


def load_builtin_routines() -> tuple[Routine, ...]:
    """Read the routines shipped in the package.

    Returns:
        The routines, sorted by name.
    """
    root = files("minime") / _PACKAGE_DIR
    return tuple(
        _load(entry) for entry in sorted(root.iterdir(), key=lambda e: e.name) if _is_routine(entry)
    )


def install_routines(layout: DataLayout, store: GitStore) -> tuple[str, ...]:
    """Copy the built-in routines that are not in the store yet, as one change.

    Args:
        layout: The data folder.
        store: The versioned store.

    Returns:
        Names of the installed routines; empty when all were present.
    """
    missing = [
        r
        for r in load_builtin_routines()
        if not (skill_folder(layout, r.name) / SKILL_FILENAME).exists()
    ]
    if not missing:
        return ()
    names = ", ".join(r.name for r in missing)
    with store.change(
        summary=f"install built-in routines: {names}",
        reason="Routines shipped with minime, installed by `minime init`.",
        profile="",
        author="minime",
    ):
        for routine in missing:
            folder = skill_folder(layout, routine.name)
            write_text_inside(folder / SKILL_FILENAME, routine.skill_md, root=layout.skills)
    logger.info("Routines installed: %s", names)
    return tuple(r.name for r in missing)


def _is_routine(entry: Traversable) -> bool:
    """Return whether a package entry is a routine folder.

    Args:
        entry: An entry of the package's ``routines`` folder.

    Returns:
        Whether it is a folder with a ``SKILL.md``.
    """
    return entry.is_dir() and (entry / SKILL_FILENAME).is_file()


def _load(entry: Traversable) -> Routine:
    """Read one routine folder and render its ``SKILL.md`` in minime's skill format.

    Args:
        entry: The routine folder.

    Returns:
        The routine.
    """
    name = check_skill_name(entry.name)
    description, tags, body = parse_skill_md((entry / SKILL_FILENAME).read_text(encoding="utf-8"))
    return Routine(name=name, skill_md=render_skill_md(name, description, body, tags=tags))
