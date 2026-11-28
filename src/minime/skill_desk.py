"""Skills as clients see them: the library filtered by profile, with reindexing after writes.

``SkillLibrary`` works with an explicit list of allowed entries; this desk turns a
client profile into that list (from ``config.yaml``, read afresh each time) and
queues a reindex after every change, so search sees new skills.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from minime.skill_library import SkillLibrary

AllowedFn = Callable[[str | None], Collection[str] | None]
"""Profile name (``None`` for the local CLI) to the profile's skill entries."""


class SkillDesk:
    """The skill tools behind the MCP server and the CLI."""

    def __init__(
        self, library: SkillLibrary, *, allowed_for: AllowedFn, on_change: Callable[[], object]
    ) -> None:
        """Bind the desk to a library.

        Args:
            library: The skill packages.
            allowed_for: Returns a profile's skill entries.
            on_change: Queues a reindex after a write.
        """
        self._library = library
        self._allowed_for = allowed_for
        self._on_change = on_change

    def is_visible_path(self, path: str, *, profile: str | None) -> bool:
        """Return whether a path in the ``skills`` collection belongs to a skill the profile sees.

        Args:
            path: Path inside the collection, e.g. ``writing/SKILL.md``.
            profile: Client profile; ``None`` sees everything.

        Returns:
            Whether the profile may see it.
        """
        return self._library.is_visible_path(path, allowed=self._allowed_for(profile))

    def list(self, *, profile: str | None = None) -> list[dict[str, Any]]:
        """List the skills a profile may see.

        Args:
            profile: Client profile; ``None`` (local CLI) sees every skill.

        Returns:
            Name, description and tags per skill.
        """
        return self._library.list(allowed=self._allowed_for(profile))

    def get(self, name: str, *, profile: str | None = None) -> dict[str, Any]:
        """Return a skill's ``SKILL.md`` and file list.

        Args:
            name: Skill name.
            profile: Client profile.

        Returns:
            The skill.
        """
        return self._library.get(name, allowed=self._allowed_for(profile))

    def get_file(self, name: str, path: str, *, profile: str | None = None) -> dict[str, Any]:
        """Return one file of a skill.

        Args:
            name: Skill name.
            path: File path inside the skill.
            profile: Client profile.

        Returns:
            The file's text.
        """
        return self._library.get_file(name, path, allowed=self._allowed_for(profile))

    def create(
        self,
        name: str,
        *,
        description: str,
        content: str,
        tags: Sequence[str] = (),
        files: Mapping[str, str] | None = None,
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Create a skill package as one versioned change.

        Args:
            name: Skill name (lower case, digits, ``-``).
            description: When an agent should use it.
            content: Instructions (``SKILL.md`` body).
            tags: Tags that profiles can select on.
            files: Supporting text files, relative path to content.
            reason: Why it is added.
            profile: Client profile making the change.

        Returns:
            The change id, the skill name, and whether the profile can see it.
        """
        change_id = self._library.create(
            name,
            description=description,
            content=content,
            tags=tags,
            files=files or {},
            reason=reason,
            profile=profile,
        )
        self._on_change()
        visible = self.is_visible_path(f"{name}/SKILL.md", profile=profile)
        return {"change_id": change_id, "name": name, "visible_to_you": visible}

    def update(
        self,
        name: str,
        *,
        description: str | None = None,
        content: str | None = None,
        tags: Sequence[str] | None = None,
        files: Mapping[str, str] | None = None,
        remove_files: Sequence[str] = (),
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Change a skill the profile can see, as one versioned change.

        Args:
            name: Skill name.
            description: New description, or ``None``.
            content: New instructions, or ``None``.
            tags: New tags, or ``None``.
            files: Files to add or overwrite.
            remove_files: Files to delete.
            reason: Why it is changed.
            profile: Client profile making the change.

        Returns:
            The change id and skill name.
        """
        change_id = self._library.update(
            name,
            description=description,
            content=content,
            tags=tags,
            files=files or {},
            remove_files=remove_files,
            reason=reason,
            profile=profile,
            allowed=self._allowed_for(profile),
        )
        self._on_change()
        return {"change_id": change_id, "name": name}

    def delete(self, name: str, *, reason: str, profile: str) -> dict[str, Any]:
        """Delete a skill the profile can see (``revert`` restores it).

        Args:
            name: Skill name.
            reason: Why it is deleted.
            profile: Client profile making the change.

        Returns:
            The change id and skill name.
        """
        change_id = self._library.delete(
            name, reason=reason, profile=profile, allowed=self._allowed_for(profile)
        )
        self._on_change()
        return {"change_id": change_id, "name": name}
