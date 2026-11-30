"""What minime holds, and how notes relate to the documents they were written from.

Routines use this to work incrementally: ``list_documents`` shows which source
documents already have a note, and ``list_notes`` shows which notes rest on an
original that changed or disappeared since the note last used it. Both compare
the ``source_hash`` a note recorded with the one in the document index.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from minime.docindex.query import build_doc_uri, split_doc_path
from minime.docindex.store import DocIndex, DocRecord
from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.note_book import NoteBook
from minime.notes import Note, NoteSource
from minime.search import build_uri, parse_reference

MAX_PAGE = 200
SourceState = Literal["current", "changed", "unknown", "missing"]
"""``current``: same original as when the note used it; ``changed``: the original
changed since; ``unknown``: the note recorded no hash; ``missing``: the document is
no longer indexed (deleted, unreadable, or its source removed)."""


@dataclass(frozen=True, slots=True)
class DocumentInfo:
    """One source document, from the document index.

    Attributes:
        uri: ``qmd://mirror/<path>``; pass it to ``get``.
        source: Source name.
        path: Path of the original, relative to its source folder.
        status: Conversion status (``ok``, ``empty``, ``failed``, ``skipped``).
        converted_at: When it was last converted (ISO 8601).
        source_hash: Hash of the original file.
    """

    uri: str
    source: str
    path: str
    status: str
    converted_at: str
    source_hash: str


def build_document_index(records: Iterable[DocRecord]) -> dict[str, DocumentInfo]:
    """Index every source document by uri. Pure.

    Args:
        records: The document index's records.

    Returns:
        Canonical uri to document.
    """
    index = {}
    for record in records:
        uri = build_doc_uri(record.source, record.rel_path)
        index[uri] = DocumentInfo(
            uri=uri,
            source=record.source,
            path=record.rel_path,
            status=record.status,
            converted_at=record.converted_at.isoformat(timespec="seconds"),
            source_hash=record.source_hash,
        )
    return index


def assess_source(source: NoteSource, documents: Mapping[str, DocumentInfo]) -> SourceState:
    """Compare what a note recorded about a document with the document now. Pure.

    Args:
        source: The note's record.
        documents: Current documents by canonical uri.

    Returns:
        The state; see ``SourceState``.
    """
    document = documents.get(canonical_uri(source.uri))
    if document is None:
        return "missing"
    if not source.source_hash:
        return "unknown"
    return "current" if source.source_hash == document.source_hash else "changed"


def canonical_uri(reference: str) -> str:
    """Return the canonical form of a document reference, or the text itself if unparsable.

    Args:
        reference: ``qmd://…`` (percent-encoded or not) or ``<collection>/<path>``.

    Returns:
        E.g. ``qmd://mirror/docs/Plan X.docx.md``.
    """
    try:
        collection, path = parse_reference(reference)
    except InvalidReferenceError:
        return reference
    return build_uri(collection, path)


def describe_note(note: Note, documents: Mapping[str, DocumentInfo]) -> dict[str, Any]:
    """Summarise a note with the state of each of its sources. Pure.

    Args:
        note: The note.
        documents: Current documents by canonical uri.

    Returns:
        Id, uri, title, tags, times, sources with state, and whether any source is stale.
    """
    sources = [
        {"uri": canonical_uri(s.uri), "state": assess_source(s, documents)} for s in note.sources
    ]
    return {
        "id": note.id,
        "uri": f"qmd://notes/{note.id}.md",
        "title": note.title,
        "tags": list(note.tags),
        "created": note.created.isoformat(timespec="seconds"),
        "updated": note.updated.isoformat(timespec="seconds"),
        "sources": sources,
        "stale": any(s["state"] in ("changed", "missing") for s in sources),
    }


class Catalog:
    """Read-only views over the source documents and the notes."""

    def __init__(self, index: DocIndex, notes: NoteBook) -> None:
        """Bind to the document index and the notes.

        Args:
            index: The document index.
            notes: The notes.
        """
        self._index = index
        self._notes = notes

    def resolve_sources(self, references: Sequence[str]) -> tuple[NoteSource, ...]:
        """Turn document references given by an agent into note sources with today's hash.

        Args:
            references: ``qmd://mirror/…`` uris (as ``search`` or ``list_documents`` return them).

        Returns:
            The sources.

        Raises:
            InvalidReferenceError: If a reference is not a source document.
            DocumentNotFoundError: If the document is not indexed.
        """
        sources = []
        for reference in references:
            collection, path = parse_reference(reference)
            if collection != "mirror":
                message = (
                    f"Note sources must be source documents (qmd://mirror/…), got {reference!r}."
                )
                raise InvalidReferenceError(message)
            record = self._index.record(*split_doc_path(path))
            if record is None:
                raise DocumentNotFoundError(f"No indexed source document {reference!r}.")
            sources.append(
                NoteSource(uri=build_uri("mirror", path), source_hash=record.source_hash)
            )
        return tuple(sources)

    def list_documents(
        self, *, source: str | None, without_notes: bool, limit: int, offset: int
    ) -> dict[str, Any]:
        """List source documents with the notes written from them.

        Args:
            source: Only this source; all sources when ``None``.
            without_notes: Only documents no note names as a source yet.
            limit: Page size, at most ``MAX_PAGE``.
            offset: Number of documents to skip.

        Returns:
            ``total`` matching documents and one page of ``documents``, sorted by source and path.
        """
        documents = self._documents()
        notes_by_uri: dict[str, list[dict[str, str]]] = {}
        for note in self._notes.read_all():
            for note_source in note.sources:
                state = assess_source(note_source, documents)
                notes_by_uri.setdefault(canonical_uri(note_source.uri), []).append(
                    {"id": note.id, "state": state}
                )
        rows = [
            {
                "uri": doc.uri,
                "source": doc.source,
                "path": doc.path,
                "status": doc.status,
                "converted_at": doc.converted_at,
                "notes": notes_by_uri.get(doc.uri, []),
            }
            for doc in sorted(documents.values(), key=lambda d: (d.source, d.path))
            if (source is None or doc.source == source)
            and not (without_notes and doc.uri in notes_by_uri)
        ]
        return _page(rows, key="documents", limit=limit, offset=offset)

    def list_notes(
        self, *, tag: str | None, stale_only: bool, limit: int, offset: int
    ) -> dict[str, Any]:
        """List notes with the state of their sources.

        Args:
            tag: Only notes with this tag.
            stale_only: Only notes with a source that changed or disappeared.
            limit: Page size, at most ``MAX_PAGE``.
            offset: Number of notes to skip.

        Returns:
            ``total`` matching notes and one page of ``notes``, sorted by id.
        """
        documents = self._documents()
        wanted = tag.strip().lower() if tag else None
        rows = [
            row
            for row in (describe_note(note, documents) for note in self._notes.read_all())
            if (wanted is None or wanted in row["tags"]) and (row["stale"] or not stale_only)
        ]
        return _page(rows, key="notes", limit=limit, offset=offset)

    def _documents(self) -> dict[str, DocumentInfo]:
        """Index the documents in the document index.

        Returns:
            Canonical uri to document.
        """
        return build_document_index(self._index.records())


def _page(rows: list[dict[str, Any]], *, key: str, limit: int, offset: int) -> dict[str, Any]:
    """Cut one page out of a result list.

    Args:
        rows: All matching rows.
        key: Name of the list in the result.
        limit: Page size (clamped to 1..``MAX_PAGE``).
        offset: Rows to skip (at least 0).

    Returns:
        ``total``, ``offset`` and the page under ``key``.
    """
    size = max(1, min(limit, MAX_PAGE))
    start = max(0, offset)
    return {"total": len(rows), "offset": start, key: rows[start : start + size]}
