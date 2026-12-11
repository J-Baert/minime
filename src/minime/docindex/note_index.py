"""Index knowledge notes using the document search engine."""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from minime.docindex.chunking import split_spans
from minime.docindex.embedder import Embedder
from minime.docindex.live import LiveReader
from minime.docindex.store import DocIndex, DocRecord, build_name_terms
from minime.errors import DocumentNotFoundError
from minime.paths import resolve_inside

logger = logging.getLogger(__name__)


def sync_notes(
    index: DocIndex,
    folder: Path,
    reader: LiveReader,
    embedder: Embedder | None,
    *,
    source: str = "notes",
) -> None:
    """Synchronize note files and vectors without storing their text.

    Args:
        index: Dedicated notes index.
        folder: Directory containing notes.
        reader: Live conversion and in-memory cache.
        embedder: Optional local embedding model.
        source: Internal collection name for the index.
    """

    def fail_walk(error: OSError) -> None:
        raise error

    try:
        entries = [
            Path(directory) / name
            for directory, _, names in os.walk(folder, onerror=fail_walk)
            for name in names
            if Path(name).suffix.lower() == ".md"
        ]
        if not folder.is_dir():
            return
    except OSError:
        logger.exception("Cannot read notes directory; preserving notes search index")
        return
    records = {record.rel_path: record for record in index.records(source)}
    present = {path.relative_to(folder).as_posix() for path in entries}
    for name in set(records) - present:
        index.delete(source, name)
    for path in entries:
        relative = path.relative_to(folder).as_posix()
        try:
            target = resolve_inside(path, root=folder)
            if not target.is_file():
                continue
            info = target.stat()
            old = records.get(relative)
            model = embedder.model if embedder else ""
            if old and (old.size, old.mtime_ns, old.embed_model) == (
                info.st_size,
                info.st_mtime_ns,
                model,
            ):
                continue
            live = reader.read(target, rel_path=relative)
            if live.conversion.status not in ("ok", "empty"):
                logger.warning("Cannot index note %s: %s", path.name, live.conversion.note)
                continue
            body = live.conversion.body
            spans = split_spans(body)
            vectors = (
                embedder.embed_documents([body[s.start : s.end] for s in spans], title=path.name)
                if embedder and spans
                else None
            )
            record = DocRecord(
                source=source,
                rel_path=relative,
                source_hash=hashlib.sha256(target.read_bytes()).hexdigest(),
                size=live.size,
                mtime_ns=live.mtime_ns,
                fingerprint="note-v1",
                status=live.conversion.status,
                converted_at=datetime.now(UTC),
                embed_model=model if vectors else "",
            )
            index.put(
                record,
                name=build_name_terms(path.name, live.conversion.title),
                text=body,
                spans=spans,
                vectors=vectors,
            )
        except (OSError, ValueError, DocumentNotFoundError):
            logger.exception("Cannot index note %s; retaining previous index entry", path.name)
