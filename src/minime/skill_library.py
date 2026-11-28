"""Read and manage skill packages; every write is one versioned change in the store.

``allowed`` is the calling profile's entry list from ``config.yaml`` (``None`` for
the local CLI). Skills outside it behave as if they did not exist, for reads and
writes alike, so one client cannot see or change another client's skills.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.gitstore import GitStore
from minime.paths import DataLayout, delete_inside, prune_empty_parents, write_text_inside
from minime.skills import (
    SKILL_FILENAME,
    Skill,
    check_skill_files,
    check_skill_name,
    is_visible,
    list_skill_names,
    parse_skill_md,
    read_skill,
    render_skill_md,
    resolve_skill_file,
    skill_folder,
)


class SkillLibrary:
    """The skill packages in ``store/skills/``."""

    def __init__(self, layout: DataLayout, store: GitStore) -> None:
        """Bind to a data folder and its git store.

        Args:
            layout: The data folder.
            store: The versioned store.
        """
        self._layout = layout
        self._store = store

    def list(self, *, allowed: Collection[str] | None) -> list[dict[str, Any]]:
        """List the visible skills.

        Args:
            allowed: The profile's entries, or ``None`` for everything.

        Returns:
            Name, description and tags per skill.
        """
        skills = (read_skill(self._layout, name) for name in list_skill_names(self._layout))
        return [
            {"name": s.name, "description": s.description, "tags": list(s.tags)}
            for s in skills
            if is_visible(s.name, s.tags, allowed=allowed)
        ]

    def get(self, name: str, *, allowed: Collection[str] | None) -> dict[str, Any]:
        """Return a visible skill's ``SKILL.md`` and its file list.

        Args:
            name: Skill name.
            allowed: The profile's entries, or ``None``.

        Returns:
            The skill's fields.
        """
        skill = self._visible(name, allowed=allowed)
        return {**asdict(skill), "tags": list(skill.tags), "files": list(skill.files)}

    def get_file(self, name: str, path: str, *, allowed: Collection[str] | None) -> dict[str, Any]:
        """Return one supporting file of a visible skill.

        Args:
            name: Skill name.
            path: File path relative to the skill folder.
            allowed: The profile's entries, or ``None``.

        Returns:
            The file's path and text.

        Raises:
            DocumentNotFoundError: If the file does not exist.
        """
        self._visible(name, allowed=allowed)
        target = resolve_skill_file(self._layout, name, path)
        if not target.is_file():
            raise DocumentNotFoundError(f"Skill {name!r} has no file {path!r}.")
        return {
            "name": name,
            "path": path,
            "content": target.read_text(encoding="utf-8", errors="replace"),
        }

    def is_visible_path(self, path: str, *, allowed: Collection[str] | None) -> bool:
        """Return whether a path in the ``skills`` collection belongs to a visible skill.

        Args:
            path: Path inside the collection, e.g. ``writing/SKILL.md``.
            allowed: The profile's entries, or ``None``.

        Returns:
            Whether the profile may see it.
        """
        if allowed is None:
            return True
        name = path.split("/", 1)[0]
        try:
            skill = read_skill(self._layout, name)
        except (DocumentNotFoundError, InvalidReferenceError):
            return False
        return is_visible(skill.name, skill.tags, allowed=allowed)

    def create(
        self,
        name: str,
        *,
        description: str,
        content: str,
        tags: Sequence[str],
        files: Mapping[str, str],
        reason: str,
        profile: str,
    ) -> str:
        """Create a skill package as one change.

        Args:
            name: New skill name.
            description: When to use it.
            content: ``SKILL.md`` body (instructions).
            tags: Tags for profile selection.
            files: Supporting text files, relative path to content.
            reason: Why the skill is added.
            profile: Client profile making the change.

        Returns:
            The change id.

        Raises:
            InvalidReferenceError: If a skill with that name already exists.
        """
        check_skill_name(name)
        if (skill_folder(self._layout, name) / SKILL_FILENAME).exists():
            raise InvalidReferenceError(f"A skill named {name!r} already exists.")
        checked = check_skill_files(files)
        skill_md = render_skill_md(name, description, content, tags=tags)
        with self._store.change(
            summary=f"create_skill: {name}", reason=reason, profile=profile
        ) as done:
            self._write(name, SKILL_FILENAME, skill_md)
            for path, text in checked.items():
                self._write(name, path.as_posix(), text)
        return done[0].change_id

    def update(
        self,
        name: str,
        *,
        description: str | None,
        content: str | None,
        tags: Sequence[str] | None,
        files: Mapping[str, str],
        remove_files: Sequence[str],
        reason: str,
        profile: str,
        allowed: Collection[str] | None,
    ) -> str:
        """Change a visible skill as one change; ``None`` keeps a field as it is.

        Args:
            name: Skill name.
            description: New description, or ``None``.
            content: New ``SKILL.md`` body, or ``None``.
            tags: New tags, or ``None``.
            files: Supporting files to add or overwrite.
            remove_files: Supporting files to delete.
            reason: Why the skill is changed.
            profile: Client profile making the change.
            allowed: The profile's entries, or ``None``.

        Returns:
            The change id.

        Raises:
            DocumentNotFoundError: If a file to remove does not exist.
        """
        current = self._visible(name, allowed=allowed)
        checked = check_skill_files(files)
        old_description, old_tags, old_body = parse_skill_md(current.content)
        skill_md = render_skill_md(
            name,
            description if description is not None else old_description,
            content if content is not None else old_body,
            tags=tags if tags is not None else old_tags,
        )
        with self._store.change(
            summary=f"update_skill: {name}", reason=reason, profile=profile
        ) as done:
            self._write(name, SKILL_FILENAME, skill_md)
            for path, text in checked.items():
                self._write(name, path.as_posix(), text)
            for removed in remove_files:
                target = resolve_skill_file(self._layout, name, removed)
                if not target.is_file():
                    message = f"Skill {name!r} has no file {removed!r} to remove."
                    raise DocumentNotFoundError(message)
                folder = skill_folder(self._layout, name)
                delete_inside(target, root=folder)
                prune_empty_parents(target, root=folder)
        return done[0].change_id

    def delete(
        self, name: str, *, reason: str, profile: str, allowed: Collection[str] | None
    ) -> str:
        """Delete a visible skill package as one change (``revert`` restores it).

        Args:
            name: Skill name.
            reason: Why it is deleted.
            profile: Client profile making the change.
            allowed: The profile's entries, or ``None``.

        Returns:
            The change id.
        """
        self._visible(name, allowed=allowed)
        with self._store.change(
            summary=f"delete_skill: {name}", reason=reason, profile=profile
        ) as done:
            delete_inside(skill_folder(self._layout, name), root=self._layout.skills)
        return done[0].change_id

    def _visible(self, name: str, *, allowed: Collection[str] | None) -> Skill:
        """Read a skill, treating one the profile cannot see as missing.

        Args:
            name: Skill name.
            allowed: The profile's entries, or ``None``.

        Returns:
            The skill.

        Raises:
            DocumentNotFoundError: If it does not exist or is not visible.
        """
        skill = read_skill(self._layout, name)
        if not is_visible(skill.name, skill.tags, allowed=allowed):
            raise DocumentNotFoundError(f"No skill named {name!r}.")
        return skill

    def _write(self, name: str, path: str, text: str) -> None:
        """Write one file of a skill through the path guard (confined to its folder).

        Args:
            name: Skill name.
            path: Path relative to the skill folder.
            text: File content.
        """
        folder = skill_folder(self._layout, name)
        write_text_inside(resolve_skill_file(self._layout, name, path), text, root=folder)
