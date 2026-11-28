"""Walk a source folder read-only: list the files to mirror and hash them on demand."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from minime.ingest.selection import is_selected
from minime.ingest.vocabulary import SourceFile

logger = logging.getLogger(__name__)

_HASH_CHUNK_BYTES = 1024 * 1024


def scan_source(
    folder: Path,
    *,
    extensions: frozenset[str],
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    skip_dirs: frozenset[Path] = frozenset(),
) -> tuple[SourceFile, ...]:
    """List the files in a source folder that minime mirrors.

    Symlinks are neither followed nor listed, hidden folders are not entered, and
    folders in ``skip_dirs`` (the minime data folder, when a source contains it)
    are pruned. Unreadable folders and files that vanish mid-scan are logged and
    skipped.

    Args:
        folder: Resolved absolute path of the source folder.
        extensions: Supported extensions, lower case with the dot.
        include: Glob patterns of which at least one must match, if any are given.
        exclude: Glob patterns of which none may match.
        skip_dirs: Resolved folders never to enter.

    Returns:
        The selected files, sorted by relative path.
    """
    found: list[SourceFile] = []
    for dirpath, dirnames, filenames in os.walk(folder, onerror=_log_walk_error):
        current = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not name.startswith(".")
            and not (current / name).is_symlink()
            and (current / name) not in skip_dirs
        )
        for name in filenames:
            source_file = _inspect_file(
                current / name,
                folder=folder,
                extensions=extensions,
                include=include,
                exclude=exclude,
            )
            if source_file is not None:
                found.append(source_file)
    return tuple(sorted(found, key=lambda item: item.rel_path))


def hash_file(path: Path) -> str:
    """Return the SHA-256 of a file's bytes, reading it in chunks.

    Args:
        path: File to hash; opened read-only.

    Returns:
        ``"sha256:<hex digest>"``.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _inspect_file(
    path: Path,
    *,
    folder: Path,
    extensions: frozenset[str],
    include: Sequence[str],
    exclude: Sequence[str],
) -> SourceFile | None:
    """Return a ``SourceFile`` for one directory entry, or ``None`` if it is not mirrored.

    Args:
        path: Absolute path of the entry.
        folder: The source folder.
        extensions: Supported extensions.
        include: Include patterns.
        exclude: Exclude patterns.

    Returns:
        The file's scan record, or ``None``.
    """
    rel_path = PurePosixPath(path.relative_to(folder).as_posix())
    if not is_selected(rel_path, extensions=extensions, include=include, exclude=exclude):
        return None
    if path.is_symlink():
        logger.debug("Scan %s skipped: symlink", path)
        return None
    try:
        stat = path.stat()
    except OSError as exc:
        logger.warning("Scan %s skipped: %s", path, exc)
        return None
    return SourceFile(
        rel_path=rel_path, abs_path=path, size=stat.st_size, mtime_ns=stat.st_mtime_ns
    )


def _log_walk_error(exc: OSError) -> None:
    """Log a folder that ``os.walk`` could not read, and carry on.

    Args:
        exc: The error ``os.walk`` reported.
    """
    logger.warning("Scan %s skipped: %s", exc.filename, exc.strerror)
