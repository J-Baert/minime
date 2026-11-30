"""Check every indexed document against its original and drop the broken links.

The index only points at originals, so an entry whose original is gone or can no
longer be read is a broken link. ``check_documents`` probes each one without
reading (or downloading) it:

- ``missing`` or ``unreadable`` → the entry is removed;
- ``cloud_only`` → kept (``get`` downloads it), and counted;
- changed size or mtime → kept, and the source is reported for an ingest;
- a source folder that is missing entirely (``offline``) → kept and reported, so
  the user can check first (unmounted drive, OneDrive signed out); only
  ``prune_offline`` removes them;
- a source no longer in the config → removed.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from minime.docindex.live import probe
from minime.docindex.store import DocIndex

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SourceCheck:
    """What a check found for one source.

    Attributes:
        name: Source name.
        offline: Whether the source folder itself is missing.
        checked: Documents probed.
        removed: Paths whose entries were removed, with the reason.
        changed: Paths whose original changed since indexing (an ingest updates them).
        cloud_only: Paths whose original is a cloud placeholder.
        offline_pruned: Whether an offline source's entries were removed on request.
    """

    name: str
    offline: bool = False
    checked: int = 0
    removed: tuple[tuple[str, str], ...] = ()
    changed: tuple[str, ...] = ()
    cloud_only: tuple[str, ...] = ()
    offline_pruned: bool = False


@dataclass(frozen=True, slots=True)
class CheckReport:
    """What ``check_documents`` found and did.

    Attributes:
        sources: One entry per configured source that has indexed documents.
        unconfigured_removed: Sources no longer in the config, with how many entries
            were removed.
    """

    sources: tuple[SourceCheck, ...] = ()
    unconfigured_removed: tuple[tuple[str, int], ...] = field(default=())

    @property
    def offline(self) -> tuple[SourceCheck, ...]:
        """Return the sources whose folder is missing and whose entries were kept.

        Returns:
            Those sources.
        """
        return tuple(s for s in self.sources if s.offline and not s.offline_pruned)

    @property
    def needs_ingest(self) -> tuple[str, ...]:
        """Return the sources with changed originals.

        Returns:
            Their names.
        """
        return tuple(s.name for s in self.sources if s.changed)


def check_documents(
    index: DocIndex,
    *,
    folders: Mapping[str, Path],
    only: str | None = None,
    prune_offline: bool = False,
) -> CheckReport:
    """Probe every indexed original and remove the entries that point nowhere.

    Args:
        index: The document index.
        folders: Each configured source's folder, by name.
        only: Check only this source.
        prune_offline: Also remove the entries of sources whose folder is missing.

    Returns:
        The report.
    """
    unconfigured = []
    if only is None:
        for name in index.source_names():
            if name not in folders:
                unconfigured.append((name, index.delete_source(name)))
                logger.info("check: source %s is not configured; removed its entries", name)
    names = [only] if only is not None else sorted(folders)
    indexed = set(index.source_names())
    reports = tuple(
        _check_source(index, name, folders[name], prune_offline=prune_offline)
        for name in names
        if name in indexed and name in folders
    )
    return CheckReport(sources=reports, unconfigured_removed=tuple(unconfigured))


def _check_source(index: DocIndex, name: str, folder: Path, *, prune_offline: bool) -> SourceCheck:
    """Check one source's documents.

    Args:
        index: The document index.
        name: Source name.
        folder: Source folder.
        prune_offline: Remove the entries if the folder is missing.

    Returns:
        The source's report.
    """
    records = index.records(name)
    if not folder.is_dir():
        if prune_offline:
            index.delete_source(name)
            logger.warning("check: source %s offline; %d entries removed", name, len(records))
        else:
            logger.warning("check: source %s offline; %d entries kept", name, len(records))
        return SourceCheck(
            name=name, offline=True, checked=len(records), offline_pruned=prune_offline
        )
    removed, changed, cloud_only = [], [], []
    for record in records:
        path = folder / record.rel_path
        availability = probe(path, source_folder=folder)
        if availability in ("missing", "unreadable"):
            index.delete(name, record.rel_path)
            removed.append((record.rel_path, availability))
            continue
        if availability == "cloud_only":
            cloud_only.append(record.rel_path)
        info = path.stat()
        if (info.st_size, info.st_mtime_ns) != (record.size, record.mtime_ns):
            changed.append(record.rel_path)
    if removed:
        logger.info("check: source %s: %d broken entries removed", name, len(removed))
    return SourceCheck(
        name=name,
        checked=len(records),
        removed=tuple(removed),
        changed=tuple(changed),
        cloud_only=tuple(cloud_only),
    )


def summarise_check(report: CheckReport) -> str:
    """Return a one-line summary of a check.

    Args:
        report: The report.

    Returns:
        E.g. ``"docs: 120 checked, 2 removed, 1 changed; usb: OFFLINE, 40 kept"``.
    """
    parts = [f"{name}: not configured, {n} removed" for name, n in report.unconfigured_removed]
    for source in report.sources:
        if source.offline:
            verb = "removed" if source.offline_pruned else "kept (check, then --prune-offline)"
            parts.append(f"{source.name}: OFFLINE, {source.checked} {verb}")
            continue
        text = f"{source.name}: {source.checked} checked, {len(source.removed)} removed"
        if source.changed:
            text += f", {len(source.changed)} changed"
        if source.cloud_only:
            text += f", {len(source.cloud_only)} cloud-only"
        parts.append(text)
    return "; ".join(parts) or "nothing indexed"
