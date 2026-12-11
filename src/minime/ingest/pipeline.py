"""Ingest orchestration: scan each source, convert what changed, keep the index in sync.

This is the front door of the ingest package. Per source it runs:

1. scan the folder (read-only) and plan against the document index;
2. forget deleted files;
3. hash the candidates; convert the ones that really changed, in memory, and
   index them: chunk offsets, keyword index and vectors. **No text is stored**;
   the conversion is dropped once the document is indexed. Every external call
   is logged.

Sources that disappeared from the config lose their entries. A source folder
that is missing (e.g. an unmounted drive) is reported and left alone.

Before phase 9 minime kept converted copies in ``mirror/`` and a
``state/manifest.json``; ``remove_legacy_copies`` deletes both.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from minime.config import Config, Source
from minime.docindex.chunking import split_spans
from minime.docindex.embedder import Embedder
from minime.docindex.live import LiveReader
from minime.docindex.pdf_snippets import locate_chunks
from minime.docindex.store import DocIndex, DocRecord, build_name_terms
from minime.errors import DocumentNotFoundError, SourceError
from minime.external_log import log_external_call
from minime.ingest.convert import SUPPORTED_EXTENSIONS, Conversion, Converter
from minime.ingest.plan import plan_source
from minime.ingest.scan import hash_file, scan_source
from minime.ingest.vocabulary import ConversionStatus, SourceFile
from minime.paths import DataLayout, delete_inside
from minime.sources import check_source_location

logger = logging.getLogger(__name__)

FileAction = Literal["converted", "refreshed", "deleted"]


@dataclass(frozen=True, slots=True)
class FileOutcome:
    """Something an ingest run did to one file's index entry.

    Attributes:
        rel_path: Path of the file relative to its source folder.
        action: ``converted`` (indexed again), ``refreshed`` (touched but identical;
            only size and mtime were updated) or ``deleted`` (entry removed).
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
    """

    name: str
    available: bool
    n_unchanged: int = 0
    outcomes: tuple[FileOutcome, ...] = ()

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
        removed_sources: Sources dropped from the config whose entries were removed.
    """

    sources: tuple[SourceReport, ...] = ()
    removed_sources: tuple[str, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class _Context:
    """What every file of one run needs.

    Attributes:
        layout: The data folder.
        index: The document index.
        converter: The converter.
        embedder: Makes vectors; ``None`` when the model is missing.
        force: Convert every file again.
        now: Returns the current aware time.
    """

    layout: DataLayout
    index: DocIndex
    converter: Converter
    embedder: Embedder | None
    force: bool
    now: Callable[[], datetime]


def run_ingest(
    layout: DataLayout,
    config: Config,
    *,
    index: DocIndex,
    only: Sequence[str] = (),
    force: bool = False,
    clock: Callable[[], datetime] | None = None,
    converter: Converter | None = None,
    embedder: Embedder | None = None,
) -> IngestReport:
    """Bring the document index in line with the configured sources.

    Args:
        layout: The data folder.
        config: The parsed config.
        index: The document index.
        only: Names of the sources to ingest; all sources when empty.
        force: Convert every file again, even when nothing changed.
        clock: Returns the current aware time; defaults to UTC now.
        converter: Converter to use; built from ``config.external_services`` if omitted.
        embedder: Makes vectors for new documents; without one they are indexed
            for keyword search only and embedded later (``embed_pending``).

    Returns:
        A report of everything that changed.

    Raises:
        SourceError: If ``only`` names an unknown source, or a source lies inside
            the data folder.
        ExternalServiceError: If a switched-on external service cannot be used.
    """
    selected = _select_sources(config, only)
    context = _Context(
        layout=layout,
        index=index,
        converter=converter or Converter(config.external_services),
        embedder=embedder,
        force=force,
        now=clock or _utc_now,
    )
    remove_legacy_copies(layout)
    configured = {source.name for source in config.sources}
    removed = tuple(name for name in index.source_names() if name not in configured)
    for name in removed:
        logger.info("Source %s removed from config; deleting its index entries", name)
        index.delete_source(name)
    reports = tuple(_ingest_source(context, source) for source in selected)
    return IngestReport(sources=reports, removed_sources=removed)


def forget_source(index: DocIndex, name: str) -> bool:
    """Remove one source's index entries.

    Args:
        index: The document index.
        name: Source name.

    Returns:
        Whether it had entries.
    """
    return index.delete_source(name) > 0


def remove_legacy_copies(layout: DataLayout) -> bool:
    """Delete the converted copies and manifest kept before phase 9.

    Args:
        layout: The data folder.

    Returns:
        Whether anything was deleted.
    """
    deleted = delete_inside(layout.mirror, root=layout.root)
    deleted = delete_inside(layout.manifest_file, root=layout.state) or deleted
    if deleted:
        logger.info("Deleted the legacy mirror copies; the originals are read live now")
    return deleted


def embed_pending(
    index: DocIndex,
    *,
    folders: Mapping[str, Path],
    reader: LiveReader,
    embedder: Embedder,
) -> int:
    """Make vectors for documents indexed without them (or with another model).

    Each original is converted again, in memory; one that changed since indexing
    is left for the next ingest.

    Args:
        index: The document index.
        folders: Source folders by name.
        reader: Converts originals.
        embedder: Makes the vectors.

    Returns:
        How many documents were embedded.
    """
    done = 0
    for record in index.needs_embedding(embedder.model):
        folder = folders.get(record.source)
        if folder is None:
            continue
        try:
            live = reader.read(folder / record.rel_path, rel_path=record.rel_path)
        except DocumentNotFoundError:
            continue
        if (live.size, live.mtime_ns) != (record.size, record.mtime_ns):
            continue
        spans = [span for _, span in index.spans(record.source, record.rel_path)]
        body = live.conversion.body
        vectors = embedder.embed_documents(
            [body[s.start : s.end] for s in spans], title=PurePosixPath(record.rel_path).name
        )
        if index.set_vectors(record.source, record.rel_path, model=embedder.model, vectors=vectors):
            done += 1
    return done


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


def _ingest_source(context: _Context, source: Source) -> SourceReport:
    """Ingest one source folder.

    Args:
        context: The run's shared settings.
        source: The source to ingest.

    Returns:
        The source's report.
    """
    folder = source.path.expanduser().resolve()
    check_source_location(folder, layout=context.layout)
    if not folder.is_dir():
        logger.warning("Source %s unavailable: %s is not a folder; index kept", source.name, folder)
        return SourceReport(name=source.name, available=False)

    files = scan_source(
        folder,
        extensions=SUPPORTED_EXTENSIONS,
        include=source.include,
        exclude=source.exclude,
        skip_dirs=frozenset({context.layout.root}),
    )
    records = {record.rel_path: record for record in context.index.records(source.name)}
    plan = plan_source(
        files, records, build_fingerprint=context.converter.build_fingerprint, force=context.force
    )
    outcomes: list[FileOutcome] = []
    for key in plan.deleted:
        context.index.delete(source.name, key)
        outcomes.append(FileOutcome(rel_path=key, action="deleted"))
    for source_file in plan.candidates:
        record = records.get(source_file.rel_path.as_posix())
        outcomes.append(_process_candidate(context, source, source_file, record))

    report = SourceReport(
        name=source.name,
        available=True,
        n_unchanged=len(plan.unchanged),
        outcomes=tuple(outcomes),
    )
    logger.info(
        "Source %s ingested: converted=%d refreshed=%d deleted=%d unchanged=%d",
        source.name,
        report.count("converted"),
        report.count("refreshed"),
        report.count("deleted"),
        report.n_unchanged,
    )
    return report


def _process_candidate(
    context: _Context, source: Source, source_file: SourceFile, record: DocRecord | None
) -> FileOutcome:
    """Hash a candidate file and index it again if its content or fingerprint changed.

    Args:
        context: The run's shared settings.
        source: The file's source.
        source_file: The scanned file.
        record: Its index record, if it has one.

    Returns:
        The outcome.
    """
    key = source_file.rel_path.as_posix()
    try:
        source_hash = hash_file(source_file.abs_path)
    except OSError as exc:
        logger.warning("Source %s file %s unreadable: %s", source.name, key, exc)
        context.index.delete(source.name, key)
        return FileOutcome(rel_path=key, action="deleted", note=str(exc))
    fingerprint = context.converter.build_fingerprint(source_file.rel_path)
    if (
        not context.force
        and record is not None
        and record.source_hash == source_hash
        and record.fingerprint == fingerprint
    ):
        context.index.refresh_stat(
            source.name, key, size=source_file.size, mtime_ns=source_file.mtime_ns
        )
        return FileOutcome(rel_path=key, action="refreshed")
    return _convert_and_index(
        context, source, source_file, source_hash=source_hash, fingerprint=fingerprint
    )


def _convert_and_index(
    context: _Context,
    source: Source,
    source_file: SourceFile,
    *,
    source_hash: str,
    fingerprint: str,
) -> FileOutcome:
    """Convert one file in memory, index it and log any external call.

    Args:
        context: The run's shared settings.
        source: The file's source.
        source_file: The scanned file.
        source_hash: Hash of the file's bytes.
        fingerprint: Current conversion fingerprint for the file.

    Returns:
        The outcome.
    """
    started_at = context.now()
    conversion = context.converter.convert(
        source_file.abs_path, rel_path=source_file.rel_path, size=source_file.size
    )
    for service in conversion.external_services:
        log_external_call(
            context.layout, service=service, subject=str(source_file.abs_path), at=started_at
        )
    _index_conversion(
        context,
        source.name,
        source_file,
        conversion,
        source_hash=source_hash,
        fingerprint=fingerprint,
        converted_at=started_at,
    )
    return FileOutcome(
        rel_path=source_file.rel_path.as_posix(),
        action="converted",
        status=conversion.status,
        note=conversion.note,
    )


def _index_conversion(
    context: _Context,
    source: str,
    source_file: SourceFile,
    conversion: Conversion,
    *,
    source_hash: str,
    fingerprint: str,
    converted_at: datetime,
) -> None:
    """Chunk, embed and index one conversion; the text itself is not kept.

    Args:
        context: The run's shared settings.
        source: Source name.
        source_file: The scanned file.
        conversion: The conversion.
        source_hash: Hash of the file's bytes.
        fingerprint: Conversion fingerprint.
        converted_at: When the conversion started.
    """
    spans = split_spans(conversion.body) if conversion.status == "ok" else ()
    pdf_locations = (
        locate_chunks(source_file.abs_path, conversion.body, spans)
        if source_file.rel_path.suffix.lower() == ".pdf"
        and spans
        and not conversion.external_services
        else None
    )
    vectors = None
    embed_model = ""
    if context.embedder is not None and spans:
        embed_model = context.embedder.model
        vectors = context.embedder.embed_documents(
            [conversion.body[s.start : s.end] for s in spans], title=source_file.rel_path.name
        )
    record = DocRecord(
        source=source,
        rel_path=source_file.rel_path.as_posix(),
        source_hash=source_hash,
        size=source_file.size,
        mtime_ns=source_file.mtime_ns,
        fingerprint=fingerprint,
        status=conversion.status,
        converted_at=converted_at,
        note=conversion.note,
        external_services=conversion.external_services,
        embed_model=embed_model,
    )
    context.index.put(
        record,
        name=build_name_terms(record.rel_path, conversion.title),
        text=conversion.body,
        spans=spans,
        vectors=vectors,
        pdf_locations=pdf_locations,
    )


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
