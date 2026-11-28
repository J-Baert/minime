"""Decide which files in a source folder minime mirrors: hidden-file rules plus glob patterns."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import PurePosixPath

_OFFICE_LOCK_PREFIX = "~$"


def is_selected(
    rel_path: PurePosixPath,
    *,
    extensions: frozenset[str],
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> bool:
    """Return whether a file inside a source folder should be mirrored.

    A file is skipped when any part of its path is hidden (starts with ``.``), when
    it is an Office lock file (``~$...``), when its extension is not supported, when
    ``include`` is non-empty and no pattern matches, or when an ``exclude`` pattern
    matches. Exclude wins over include.

    Args:
        rel_path: Path of the file relative to the source folder.
        extensions: Supported extensions, lower case with the dot (``".pdf"``).
        include: Glob patterns of which at least one must match, if any are given.
        exclude: Glob patterns of which none may match.

    Returns:
        Whether the file is mirrored.
    """
    if is_hidden(rel_path) or rel_path.name.startswith(_OFFICE_LOCK_PREFIX):
        return False
    if rel_path.suffix.lower() not in extensions:
        return False
    if include and not any(matches_glob(rel_path, pattern) for pattern in include):
        return False
    return not any(matches_glob(rel_path, pattern) for pattern in exclude)


def is_hidden(rel_path: PurePosixPath) -> bool:
    """Return whether any part of a relative path is hidden (starts with a dot).

    Args:
        rel_path: Path relative to a source folder.

    Returns:
        Whether the path or one of its folders is hidden.
    """
    return any(part.startswith(".") for part in rel_path.parts)


def matches_glob(rel_path: PurePosixPath, pattern: str) -> bool:
    """Return whether a relative path matches one glob pattern.

    A pattern without ``/`` is matched against the file name only, so ``*.pdf``
    matches at any depth. A pattern with ``/`` is matched against the whole
    relative path: ``*`` and ``?`` stay within one folder level, and ``**``
    matches any number of levels, including none.

    Args:
        rel_path: Path relative to the source folder.
        pattern: The glob pattern.

    Returns:
        Whether the pattern matches.

    Example:
        >>> matches_glob(PurePosixPath("a/b/c.pdf"), "a/**/*.pdf")
        True
        >>> matches_glob(PurePosixPath("a/c.pdf"), "a/**/*.pdf")
        True
    """
    if "/" not in pattern:
        return _compile_glob(pattern).fullmatch(rel_path.name) is not None
    return _compile_glob(pattern.strip("/")).fullmatch(rel_path.as_posix()) is not None


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Translate a glob pattern into an anchored regular expression.

    Args:
        pattern: Glob pattern using ``*``, ``?`` and ``**``.

    Returns:
        The compiled expression; ``re`` caches compiled patterns itself.
    """
    regex = []
    idx = 0
    while idx < len(pattern):
        if pattern.startswith("**/", idx):
            regex.append("(?:.*/)?")
            idx += 3
        elif pattern.startswith("**", idx):
            regex.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            regex.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            regex.append("[^/]")
            idx += 1
        else:
            regex.append(re.escape(pattern[idx]))
            idx += 1
    return re.compile("".join(regex), flags=re.IGNORECASE)
