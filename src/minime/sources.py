"""Add and remove source folders in the config. Pure: the caller writes the result."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Sequence
from pathlib import Path

from minime.config import Config, Source
from minime.errors import SourceError
from minime.paths import DataLayout

_MAX_NAME_CHARS = 64
_FALLBACK_NAME = "source"


def build_source(
    folder: Path,
    *,
    layout: DataLayout,
    taken_names: Collection[str],
    name: str | None = None,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> Source:
    """Build a source for a folder that exists and lies outside the data folder.

    Args:
        folder: The folder to mirror, absolute, relative or starting with ``~``.
        layout: The data folder.
        taken_names: Names already used by other sources.
        name: Name to use; derived from the folder name when omitted.
        include: Glob patterns of which at least one must match, if any are given.
        exclude: Glob patterns of which none may match.

    Returns:
        The source, with a resolved absolute path.

    Raises:
        SourceError: If the folder does not exist, is not a folder, or lies inside
            the data folder.
    """
    resolved = folder.expanduser().resolve()
    if not resolved.exists():
        raise SourceError(f"Source folder {str(resolved)!r} does not exist.")
    if not resolved.is_dir():
        raise SourceError(f"Source {str(resolved)!r} is not a folder.")
    check_source_location(resolved, layout=layout)
    chosen = name if name is not None else derive_source_name(resolved, taken_names=taken_names)
    return Source(name=chosen, path=resolved, include=tuple(include), exclude=tuple(exclude))


def add_source(config: Config, source: Source) -> Config:
    """Return a config with one more source.

    Args:
        config: The current config.
        source: The source to add.

    Returns:
        The updated config, validated again.

    Raises:
        SourceError: If the name or the folder is already registered.
    """
    for existing in config.sources:
        if existing.name == source.name:
            raise SourceError(f"A source named {source.name!r} already exists.")
        if existing.path.expanduser().resolve() == source.path:
            message = f"Folder {str(source.path)!r} is already source {existing.name!r}."
            raise SourceError(message)
    return Config.model_validate({**config.model_dump(), "sources": (*config.sources, source)})


def remove_source(config: Config, name: str) -> Config:
    """Return a config without the named source.

    Args:
        config: The current config.
        name: Name of the source to remove.

    Returns:
        The updated config.

    Raises:
        SourceError: If no source has that name.
    """
    remaining = tuple(source for source in config.sources if source.name != name)
    if len(remaining) == len(config.sources):
        known = [source.name for source in config.sources]
        raise SourceError(f"No source named {name!r}; known sources are {known!r}.")
    return Config.model_validate({**config.model_dump(), "sources": remaining})


def check_source_location(folder: Path, *, layout: DataLayout) -> None:
    """Check that a resolved source folder is not the data folder or inside it.

    A source that *contains* the data folder is fine: scans skip it.

    Args:
        folder: Resolved absolute path of the source folder.
        layout: The data folder.

    Raises:
        SourceError: If the folder is the data folder or lies inside it.
    """
    if folder.is_relative_to(layout.root):
        message = (
            f"Source folder {str(folder)!r} is inside the minime data folder "
            f"{str(layout.root)!r}; minime would index its own output."
        )
        raise SourceError(message)


def derive_source_name(folder: Path, *, taken_names: Collection[str]) -> str:
    """Return a filesystem-safe, unused source name based on a folder name.

    Args:
        folder: The source folder.
        taken_names: Names already in use.

    Returns:
        E.g. ``"Projecten-2026"`` for ``~/Documents/Projecten 2026``, with ``-2``,
        ``-3``, ... appended if needed.
    """
    ascii_name = unicodedata.normalize("NFKD", folder.name).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", ascii_name).strip("-_")[:_MAX_NAME_CHARS]
    base = base or _FALLBACK_NAME
    candidate, counter = base, 2
    while candidate in taken_names:
        suffix = f"-{counter}"
        candidate = f"{base[: _MAX_NAME_CHARS - len(suffix)]}{suffix}"
        counter += 1
    return candidate
