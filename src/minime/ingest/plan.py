"""Compare a scan with the manifest: which files to convert, keep or forget. Pure."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from minime.ingest.manifest import ManifestEntry
from minime.ingest.vocabulary import SourceFile


@dataclass(frozen=True, slots=True)
class SourcePlan:
    """What an ingest run does with one source.

    Attributes:
        candidates: New files, files whose size or mtime changed, and files last
            converted under a different fingerprint. The pipeline hashes them;
            a touched-but-identical file is only refreshed in the manifest.
        unchanged: Files whose size, mtime and fingerprint all match the manifest.
        deleted: Manifest keys (relative POSIX paths) that are no longer on disk.
    """

    candidates: tuple[SourceFile, ...]
    unchanged: tuple[SourceFile, ...]
    deleted: tuple[str, ...]


def plan_source(
    files: Iterable[SourceFile],
    entries: Mapping[str, ManifestEntry],
    *,
    build_fingerprint: Callable[[PurePosixPath], str],
    force: bool = False,
) -> SourcePlan:
    """Split a source's scanned files into candidates, unchanged files and deletions.

    Args:
        files: The files the scan found.
        entries: The source's manifest entries, keyed by relative POSIX path.
        build_fingerprint: The current conversion fingerprint for a relative path.
        force: Treat every file as a candidate (``minime ingest --force``).

    Returns:
        The plan.
    """
    candidates: list[SourceFile] = []
    unchanged: list[SourceFile] = []
    seen: set[str] = set()
    for source_file in files:
        key = source_file.rel_path.as_posix()
        seen.add(key)
        entry = entries.get(key)
        if not force and entry is not None and _is_unchanged(source_file, entry, build_fingerprint):
            unchanged.append(source_file)
        else:
            candidates.append(source_file)
    deleted = tuple(sorted(key for key in entries if key not in seen))
    return SourcePlan(candidates=tuple(candidates), unchanged=tuple(unchanged), deleted=deleted)


def _is_unchanged(
    source_file: SourceFile,
    entry: ManifestEntry,
    build_fingerprint: Callable[[PurePosixPath], str],
) -> bool:
    """Return whether a file matches its manifest entry without reading the file.

    Args:
        source_file: The scanned file.
        entry: Its manifest entry.
        build_fingerprint: The current conversion fingerprint for a relative path.

    Returns:
        Whether size, mtime and fingerprint are all the same.
    """
    return (
        entry.size == source_file.size
        and entry.mtime_ns == source_file.mtime_ns
        and entry.fingerprint == build_fingerprint(source_file.rel_path)
    )
