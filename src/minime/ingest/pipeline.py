"""Ingest orchestration: scan each source, convert what changed, keep the mirror in sync.

This is the front door of the ingest package. Per source it runs:

1. scan the folder (read-only) and plan against the manifest;
2. forget deleted files (mirror document and manifest entry);
3. hash the candidates; convert the ones that really changed and write their
   mirror documents; log every external call;
4. sweep mirror files that no manifest entry accounts for;
5. save the manifest, so an interrupted run keeps its progress.

Sources that disappeared from the config lose their mirror folder. A source
folder that is missing (e.g. an unmounted drive) is reported and left alone.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from minime.config import Config, Source
from minime.errors import SourceError
from minime.external_log import log_external_call
from minime.ingest.convert import CONVERTER_ID, SUPPORTED_EXTENSIONS, Converter
from minime.ingest.manifest import Manifest, ManifestEntry, load_manifest, save_manifest
from minime.ingest.mirror import MirrorDocument, build_mirror_rel_path, render_mirror_document
from minime.ingest.plan import plan_source
from minime.ingest.scan import hash_file, scan_source
from minime.ingest.vocabulary import ConversionStatus, SourceFile
from minime.paths import DataLayout, delete_inside, prune_empty_parents, write_text_inside
from minime.sources import check_source_location

logger = logging.getLogger(__name__)

FileAction = Literal["converted", "refreshed", "deleted"]


@dataclass(frozen=True, slots=True)
class FileOutcome:
    """Something an ingest run did to one file's mirror.

    Attributes:
        rel_path: Path of the file relative to its source folder.
        action: ``converted`` (mirror rewritten), ``refreshed`` (touched but
            identical; only the manifest changed) or ``deleted`` (mirror removed).
        status: Conversion status, for ``converted`` outcomes.
        note: Why a conversion was skipped or failed.
    """

    rel_path: str
    action: FileAction
    status: ConversionStatus | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class SourceReport:
    """What an ingest run did for one source.

    Attributes:
        name: Source name.
        available: Whether the source folder was found.
        n_unchanged: Files skipped because nothing changed.
        outcomes: Everything that did change.
        n_swept: Stray mirror files removed.
    """

    name: str
    available: bool
    n_unchanged: int = 0
    outcomes: tuple[FileOutcome, ...] = ()
    n_swept: int = 0

    def count(self, action: FileAction, status: ConversionStatus | None = None) -> int:
        """Count outcomes with an action and, optionally, a conversion status.

        Args:
            action: The action to count.
            status: Only count outcomes with this status, if given.

        Returns:
            The number of matching outcomes.
        """
        return sum(
            1
            for outcome in self.outcomes
            if outcome.action == action and (status is None or outcome.status == status)
        )


@dataclass(frozen=True, slots=True)
class IngestReport:
    """What an ingest run did.

    Attributes:
        sources: One report per ingested source, in config order.
        removed_sources: Sources dropped from the config whose mirror was removed.
    """

    sources: tuple[SourceReport, ...] = ()
    removed_sources: tuple[str, ...] = field(default=())


def run_ingest(
    layout: DataLayout,
    config: Config,
    *,
    only: Sequence[str] = (),
    force: bool = False,
    clock: Callable[[], datetime] | None = None,
    converter: Converter | None = None,
) -> IngestReport:
    """Bring the mirror in line with the configured sources.

    Args:
        layout: The data folder.
        config: The parsed config.
        only: Names of the sources to ingest; all sources when empty.
        force: Convert every file again, even when nothing changed.
        clock: Returns the current aware time; defaults to UTC now.
        converter: Converter to use; built from ``config.external_services`` if omitted.

    Returns:
        A report of everything that changed.

    Raises:
        SourceError: If ``only`` names an unknown source, or a source lies inside
            the data folder.
        ExternalServiceError: If a switched-on external service cannot be used.
        ManifestError: If the manifest is unreadable.
    """
    now = clock or _utc_now
    selected = _select_sources(config, only)
    converter = converter or Converter(config.external_services)
    manifest = load_manifest(layout.manifest_file)

    # Phase 1: forget sources that are no longer configured.
    manifest, removed = _remove_unconfigured_sources(layout, manifest, config)

    # Phase 2: ingest each selected source, saving progress after each one.
    reports = []
    for source in selected:
        report, entries = _ingest_source(
            layout,
            source,
            manifest.sources.get(source.name, {}),
            converter=converter,
            force=force,
            now=now,
        )
        manifest = manifest.with_source(source.name, entries)
        save_manifest(manifest, layout=layout)
        reports.append(report)
    if removed and not selected:
        save_manifest(manifest, layout=layout)
    return IngestReport(sources=tuple(reports), removed_sources=removed)


def forget_source(layout: DataLayout, name: str) -> bool:
    """Remove one source's mirror folder and manifest entries.

    Args:
        layout: The data folder.
        name: Source name.

    Returns:
        Whether a mirror folder was deleted.

    Raises:
        ManifestError: If the manifest is unreadable.
    """
    manifest = load_manifest(layout.manifest_file)
    deleted = delete_inside(layout.mirror / name, root=layout.mirror)
    if name in manifest.sources:
        save_manifest(manifest.without_source(name), layout=layout)
    return deleted


def _select_sources(config: Config, only: Sequence[str]) -> tuple[Source, ...]:
    """Return the sources to ingest, in config order.

    Args:
        config: The parsed config.
        only: Requested source names; all when empty.

    Returns:
        The selected sources.

    Raises:
        SourceError: If a requested name is not configured.
    """
    if not only:
        return config.sources
    known = {source.name for source in config.sources}
    unknown = sorted(set(only) - known)
    if unknown:
        raise SourceError(f"Unknown source(s) {unknown!r}; configured: {sorted(known)!r}.")
    return tuple(source for source in config.sources if source.name in only)


def _remove_unconfigured_sources(
    layout: DataLayout, manifest: Manifest, config: Config
) -> tuple[Manifest, tuple[str, ...]]:
    """Delete the mirror folders of sources that are no longer in the config.

    Args:
        layout: The data folder.
        manifest: The current manifest.
        config: The parsed config.

    Returns:
        The manifest without those sources, and their names.
    """
    configured = {source.name for source in config.sources}
    on_disk = (
        {path.name for path in layout.mirror.iterdir() if path.is_dir()}
        if layout.mirror.is_dir()
        else set()
    )
    removed = tuple(sorted((set(manifest.sources) | on_disk) - configured))
    for name in removed:
        logger.info("Source %s removed from config; deleting its mirror", name)
        delete_inside(layout.mirror / name, root=layout.mirror)
        manifest = manifest.without_source(name)
    return manifest, removed


def _ingest_source(
    layout: DataLayout,
    source: Source,
    entries: dict[str, ManifestEntry],
    *,
    converter: Converter,
    force: bool,
    now: Callable[[], datetime],
) -> tuple[SourceReport, dict[str, ManifestEntry]]:
    """Ingest one source folder.

    Args:
        layout: The data folder.
        source: The source to ingest.
        entries: Its current manifest entries.
        converter: The converter.
        force: Convert every file again.
        now: Returns the current aware time.

    Returns:
        The source's report and its new manifest entries.
    """
    folder = source.path.expanduser().resolve()
    check_source_location(folder, layout=layout)
    if not folder.is_dir():
        logger.warning(
            "Source %s unavailable: %s is not a folder; mirror kept", source.name, folder
        )
        return SourceReport(name=source.name, available=False), entries

    files = scan_source(
        folder,
        extensions=SUPPORTED_EXTENSIONS,
        include=source.include,
        exclude=source.exclude,
        skip_dirs=frozenset({layout.root}),
    )
    plan = plan_source(files, entries, build_fingerprint=converter.build_fingerprint, force=force)
    new_entries = dict(entries)
    outcomes: list[FileOutcome] = []

    for key in plan.deleted:
        _delete_mirror_document(layout, new_entries.pop(key).mirror_path)
        outcomes.append(FileOutcome(rel_path=key, action="deleted"))

    for source_file in plan.candidates:
        outcome, entry = _process_candidate(
            layout,
            source,
            source_file,
            new_entries.get(source_file.rel_path.as_posix()),
            converter=converter,
            force=force,
            now=now,
        )
        if entry is None:
            new_entries.pop(source_file.rel_path.as_posix(), None)
        else:
            new_entries[source_file.rel_path.as_posix()] = entry
        outcomes.append(outcome)

    n_swept = _sweep_stray_mirror_files(layout, source.name, new_entries)
    report = SourceReport(
        name=source.name,
        available=True,
        n_unchanged=len(plan.unchanged),
        outcomes=tuple(outcomes),
        n_swept=n_swept,
    )
    logger.info(
        "Source %s ingested: converted=%d refreshed=%d deleted=%d unchanged=%d swept=%d",
        source.name,
        report.count("converted"),
        report.count("refreshed"),
        report.count("deleted"),
        report.n_unchanged,
        n_swept,
    )
    return report, new_entries


def _process_candidate(
    layout: DataLayout,
    source: Source,
    source_file: SourceFile,
    entry: ManifestEntry | None,
    *,
    converter: Converter,
    force: bool,
    now: Callable[[], datetime],
) -> tuple[FileOutcome, ManifestEntry | None]:
    """Hash a candidate file and convert it if its content or fingerprint changed.

    Args:
        layout: The data folder.
        source: The file's source.
        source_file: The scanned file.
        entry: Its manifest entry, if it has one.
        converter: The converter.
        force: Convert even when nothing changed.
        now: Returns the current aware time.

    Returns:
        The outcome and the file's new manifest entry (``None`` if it vanished).
    """
    key = source_file.rel_path.as_posix()
    try:
        source_hash = hash_file(source_file.abs_path)
    except OSError as exc:
        logger.warning("Source %s file %s unreadable: %s", source.name, key, exc)
        if entry is not None:
            _delete_mirror_document(layout, entry.mirror_path)
        return FileOutcome(rel_path=key, action="deleted", note=str(exc)), None
    fingerprint = converter.build_fingerprint(source_file.rel_path)
    if (
        not force
        and entry is not None
        and entry.source_hash == source_hash
        and entry.fingerprint == fingerprint
    ):
        refreshed = entry.model_copy(
            update={"size": source_file.size, "mtime_ns": source_file.mtime_ns}
        )
        return FileOutcome(rel_path=key, action="refreshed"), refreshed
    return _convert_and_write(
        layout,
        source,
        source_file,
        source_hash=source_hash,
        fingerprint=fingerprint,
        converter=converter,
        now=now,
    )


def _convert_and_write(
    layout: DataLayout,
    source: Source,
    source_file: SourceFile,
    *,
    source_hash: str,
    fingerprint: str,
    converter: Converter,
    now: Callable[[], datetime],
) -> tuple[FileOutcome, ManifestEntry]:
    """Convert one file, write its mirror document and log any external call.

    Args:
        layout: The data folder.
        source: The file's source.
        source_file: The scanned file.
        source_hash: Hash of the file's bytes.
        fingerprint: Current conversion fingerprint for the file.
        converter: The converter.
        now: Returns the current aware time.

    Returns:
        The outcome and the file's new manifest entry.
    """
    started_at = now()
    conversion = converter.convert(
        source_file.abs_path, rel_path=source_file.rel_path, size=source_file.size
    )
    for service in conversion.external_services:
        log_external_call(layout, service=service, subject=str(source_file.abs_path), at=started_at)
    mirror_rel = build_mirror_rel_path(source.name, source_file.rel_path)
    document = MirrorDocument(
        source=source.name,
        source_path=str(source_file.abs_path),
        rel_path=source_file.rel_path,
        source_hash=source_hash,
        source_size=source_file.size,
        source_mtime=datetime.fromtimestamp(source_file.mtime_ns / 1e9, tz=UTC),
        converted_at=started_at,
        converter=CONVERTER_ID,
        status=conversion.status,
        title=conversion.title,
        body=conversion.body,
        external_services=conversion.external_services,
        note=conversion.note,
    )
    write_text_inside(
        layout.mirror / Path(mirror_rel), render_mirror_document(document), root=layout.mirror
    )
    entry = ManifestEntry(
        source_hash=source_hash,
        size=source_file.size,
        mtime_ns=source_file.mtime_ns,
        fingerprint=fingerprint,
        status=conversion.status,
        mirror_path=mirror_rel.as_posix(),
        converted_at=started_at,
        external_services=conversion.external_services,
    )
    outcome = FileOutcome(
        rel_path=source_file.rel_path.as_posix(),
        action="converted",
        status=conversion.status,
        note=conversion.note,
    )
    return outcome, entry


def _delete_mirror_document(layout: DataLayout, mirror_path: str) -> None:
    """Delete one mirror document and any folders that become empty.

    Args:
        layout: The data folder.
        mirror_path: The document's POSIX path relative to ``mirror/``.
    """
    target = layout.mirror / Path(PurePosixPath(mirror_path))
    delete_inside(target, root=layout.mirror)
    prune_empty_parents(target, root=layout.mirror)


def _sweep_stray_mirror_files(
    layout: DataLayout, source_name: str, entries: dict[str, ManifestEntry]
) -> int:
    """Delete files in a source's mirror folder that no manifest entry accounts for.

    They are left over from a lost manifest or an interrupted write; the mirror
    is minime's own and can always be rebuilt.

    Args:
        layout: The data folder.
        source_name: The source whose mirror folder to sweep.
        entries: The source's manifest entries after this run.

    Returns:
        How many files were deleted.
    """
    folder = layout.mirror / source_name
    if not folder.is_dir():
        return 0
    expected = {entry.mirror_path for entry in entries.values()}
    n_swept = 0
    for path in sorted(folder.rglob("*")):
        if path.is_dir() or path.relative_to(layout.mirror).as_posix() in expected:
            continue
        _delete_mirror_document(layout, path.relative_to(layout.mirror).as_posix())
        n_swept += 1
    return n_swept


def _utc_now() -> datetime:
    """Return the current time in UTC.

    Returns:
        An aware datetime.
    """
    return datetime.now(UTC)


def summarise_ingest(report: IngestReport) -> str:
    """Return a one-line summary of an ingest report.

    Args:
        report: The report.

    Returns:
        E.g. ``"docs: 3 converted, 1 deleted, 10 unchanged"``.
    """
    parts = [f"{name}: removed" for name in report.removed_sources]
    for source in report.sources:
        if not source.available:
            parts.append(f"{source.name}: unavailable")
            continue
        parts.append(
            f"{source.name}: {source.count('converted')} converted, "
            f"{source.count('deleted')} deleted, {source.n_unchanged} unchanged"
        )
    return "; ".join(parts) or "no sources"
