"""Skill packages in ``store/skills/<name>/``: a ``SKILL.md`` plus optional text files.

``SKILL.md`` has front-matter with ``name``, ``description`` and optional ``tags``,
like the skill format agents already know. Profiles in ``config.yaml`` decide which
skills a client sees: an entry matches a skill by name or by tag, and ``all``
matches every skill. A client cannot read, change or delete a skill it cannot see.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.paths import DataLayout, resolve_inside

SKILL_FILENAME = "SKILL.md"
SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ALL_SKILLS = "all"
MAX_DESCRIPTION_CHARS = 1_024
MAX_FILE_CHARS = 500_000
MAX_FILES = 50


@dataclass(frozen=True, slots=True)
class Skill:
    """One skill package.

    Attributes:
        name: Folder name and identifier.
        description: When an agent should use the skill.
        tags: Tags that profiles can select on.
        content: The full ``SKILL.md`` text.
        files: Supporting files, relative to the skill folder (``SKILL.md`` excluded).
    """

    name: str
    description: str
    tags: tuple[str, ...]
    content: str
    files: tuple[str, ...]


def check_skill_name(name: str) -> str:
    """Check that a skill name is a safe folder name.

    Args:
        name: The proposed name.

    Returns:
        The name.

    Raises:
        InvalidReferenceError: If it is not lower case letters, digits and ``-``.
    """
    if not SKILL_NAME_PATTERN.fullmatch(name):
        message = (
            f"Skill name {name!r} is invalid; use lower case letters, digits and '-', "
            "e.g. 'meeting-notes'."
        )
        raise InvalidReferenceError(message)
    return name


def check_skill_file_path(path: str) -> PurePosixPath:
    """Check a supporting file path given by an agent.

    Args:
        path: Path relative to the skill folder.

    Returns:
        The path.

    Raises:
        InvalidReferenceError: If it is absolute, contains ``..``, is hidden, or is
            ``SKILL.md`` (which is set through ``content``).
    """
    relative = PurePosixPath(path)
    if (
        not path.strip()
        or relative.is_absolute()
        or ".." in relative.parts
        or any(part.startswith(".") for part in relative.parts)
    ):
        raise InvalidReferenceError(f"Skill file path {path!r} must be a plain relative path.")
    if relative.as_posix() == SKILL_FILENAME:
        raise InvalidReferenceError(f"Set {SKILL_FILENAME} through 'content', not 'files'.")
    return relative


def is_visible(skill_name: str, tags: Collection[str], *, allowed: Collection[str] | None) -> bool:
    """Return whether a profile may see a skill.

    Args:
        skill_name: The skill's name.
        tags: The skill's tags.
        allowed: The profile's entries (names, tags or ``all``); ``None`` means no
            profile applies (the local CLI), so everything is visible.

    Returns:
        Whether the skill is visible.
    """
    if allowed is None or ALL_SKILLS in allowed:
        return True
    return skill_name in allowed or bool(set(tags) & set(allowed))


def render_skill_md(name: str, description: str, body: str, *, tags: Sequence[str]) -> str:
    """Render ``SKILL.md`` with front-matter and a first heading.

    Args:
        name: Skill name.
        description: When to use the skill.
        body: Instructions in markdown; ``# <name>`` is added if it has no heading.
        tags: Tags for profile selection.

    Returns:
        The file content.

    Raises:
        InvalidReferenceError: If the description is blank or too long.
    """
    clean_description = " ".join(description.split())
    if not clean_description or len(clean_description) > MAX_DESCRIPTION_CHARS:
        message = f"A skill description needs 1 to {MAX_DESCRIPTION_CHARS} characters."
        raise InvalidReferenceError(message)
    clean_tags = list(dict.fromkeys(tag.strip().lower() for tag in tags if tag.strip()))
    metadata: dict[str, object] = {"kind": "skill", "skill": name}
    if clean_tags:
        metadata["tags"] = list(
            clean_tags
        )  # a copy: a shared list would be dumped as a YAML anchor
    front = {
        "name": name,
        "description": clean_description,
        "tags": clean_tags,
        "qmd": {"metadata": metadata},
    }
    text = body.strip()
    if not text.startswith("# "):
        text = f"# {name}\n\n{text}".strip()
    dumped = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1_000)
    return f"---\n{dumped}---\n\n{text}\n"


def parse_skill_md(text: str) -> tuple[str, tuple[str, ...], str]:
    """Read the description, tags and body from a ``SKILL.md``.

    Args:
        text: The file content.

    Returns:
        Description (empty if missing), tags and the markdown body.
    """
    if not text.startswith("---\n"):
        return "", (), text
    end = text.find("\n---", 4)
    if end == -1:
        return "", (), text
    try:
        front = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError:
        return "", (), text
    if not isinstance(front, dict):
        return "", (), text
    raw_tags = front.get("tags") or []
    tags = tuple(str(tag) for tag in raw_tags) if isinstance(raw_tags, list) else ()
    return str(front.get("description") or ""), tags, text[end + 4 :].lstrip("\n")


def list_skill_names(layout: DataLayout) -> tuple[str, ...]:
    """Return the names of the skill folders that contain a ``SKILL.md``.

    Args:
        layout: The data folder.

    Returns:
        Sorted skill names.
    """
    if not layout.skills.is_dir():
        return ()
    return tuple(
        sorted(
            path.name
            for path in layout.skills.iterdir()
            if path.is_dir() and not path.is_symlink() and (path / SKILL_FILENAME).is_file()
        )
    )


def read_skill(layout: DataLayout, name: str) -> Skill:
    """Read one skill package.

    Args:
        layout: The data folder.
        name: Skill name.

    Returns:
        The skill.

    Raises:
        DocumentNotFoundError: If there is no such skill.
    """
    folder = skill_folder(layout, name)
    skill_md = folder / SKILL_FILENAME
    if not skill_md.is_file():
        raise DocumentNotFoundError(f"No skill named {name!r}.")
    content = skill_md.read_text(encoding="utf-8", errors="replace")
    description, tags, _ = parse_skill_md(content)
    files = tuple(
        sorted(
            path.relative_to(folder).as_posix()
            for path in folder.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and path.name != SKILL_FILENAME
            and not any(part.startswith(".") for part in path.relative_to(folder).parts)
        )
    )
    return Skill(name=name, description=description, tags=tags, content=content, files=files)


def skill_folder(layout: DataLayout, name: str) -> Path:
    """Return a skill's folder after checking the name.

    Args:
        layout: The data folder.
        name: Skill name.

    Returns:
        ``store/skills/<name>``.
    """
    return layout.skills / check_skill_name(name)


def resolve_skill_file(layout: DataLayout, name: str, path: str) -> Path:
    """Resolve a file inside a skill folder through the path guard.

    Args:
        layout: The data folder.
        name: Skill name.
        path: Path relative to the skill folder (``SKILL.md`` allowed for reading).

    Returns:
        The resolved file path (it may not exist yet).

    Raises:
        InvalidReferenceError: If the path is not a plain relative path.
    """
    relative = PurePosixPath(path)
    if relative.as_posix() != SKILL_FILENAME:
        relative = check_skill_file_path(path)
    folder = skill_folder(layout, name)
    return resolve_inside(folder / Path(relative), root=folder)


def check_skill_files(files: Mapping[str, str]) -> dict[PurePosixPath, str]:
    """Validate supporting files passed by an agent.

    Args:
        files: Relative path to text content.

    Returns:
        The checked files.

    Raises:
        InvalidReferenceError: If there are too many, a path is unsafe, or a file is too big.
    """
    if len(files) > MAX_FILES:
        raise InvalidReferenceError(
            f"A skill can have at most {MAX_FILES} files, got {len(files)}."
        )
    checked = {}
    for path, content in files.items():
        if len(content) > MAX_FILE_CHARS:
            message = (
                f"Skill file {path!r} has {len(content)} characters; the limit is {MAX_FILE_CHARS}."
            )
            raise InvalidReferenceError(message)
        checked[check_skill_file_path(path)] = content
    return checked
