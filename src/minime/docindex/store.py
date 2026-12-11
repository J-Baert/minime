"""The document index in ``state/docindex.sqlite``: pointers, offsets and vectors, no text.

What it keeps per source file: where the original is, its hash, size and mtime,
how it was converted, and per chunk the character offsets in the conversion plus
an embedding vector. Keyword search uses a **contentless** FTS5 table: SQLite
keeps the words and their positions, not the text. Deleted rows are zeroed
(``secure_delete``) and freed pages are returned to the file system
(``auto_vacuum``), so nothing readable is left in free pages either.

All access goes through one connection guarded by a lock: ``serve`` reads from
request threads while the job worker writes.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from minime.docindex.chunking import Span
from minime.docindex.pdf_snippets import PdfLocation
from minime.ingest.vocabulary import ConversionStatus
from minime.paths import open_database_inside

SCHEMA_VERSION = "1"
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_MAX_QUERY_TOKENS = 32
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    converted_at TEXT NOT NULL,
    external_services TEXT NOT NULL DEFAULT '',
    embed_model TEXT NOT NULL DEFAULT '',
    UNIQUE (source, rel_path)
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    doc_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    start INTEGER NOT NULL,
    "end" INTEGER NOT NULL,
    vector BLOB
);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks (doc_id);
CREATE TABLE IF NOT EXISTS pdf_locations (
    chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    page INTEGER NOT NULL,
    start INTEGER NOT NULL,
    "end" INTEGER NOT NULL,
    page_hash TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5 (
    name, body, content = '', contentless_delete = 1,
    tokenize = 'porter unicode61 remove_diacritics 2'
);
"""


@dataclass(frozen=True, slots=True)
class DocRecord:
    """What the index knows about one source file.

    Attributes:
        source: Source name.
        rel_path: POSIX path of the original, relative to its source folder.
        source_hash: ``sha256:<hex>`` of the original's bytes when it was indexed.
        size: Size of the original in bytes.
        mtime_ns: Modification time of the original.
        fingerprint: What the conversion depended on besides the bytes.
        status: Conversion outcome.
        converted_at: When it was converted (aware).
        note: Why a conversion was skipped or failed; empty otherwise.
        external_services: External services that saw the file's content.
        embed_model: Model the chunk vectors were made with; empty when none.
    """

    source: str
    rel_path: str
    source_hash: str
    size: int
    mtime_ns: int
    fingerprint: str
    status: ConversionStatus
    converted_at: datetime
    note: str = ""
    external_services: tuple[str, ...] = ()
    embed_model: str = ""


@dataclass(frozen=True, slots=True)
class ChunkRef:
    """One chunk, found by a search.

    Attributes:
        chunk_id: Row id of the chunk.
        source: Source name of its document.
        rel_path: Path of its document's original.
        start: Offset of the chunk in the conversion.
        end: End offset of the chunk.
        score: Relevance in [0, 1].
    """

    chunk_id: int
    source: str
    rel_path: str
    start: int
    end: int
    score: float


@dataclass(frozen=True, slots=True)
class VectorTable:
    """Every stored vector of one model, for brute-force similarity search.

    Attributes:
        chunk_ids: Row id of the chunk behind each matrix row.
        matrix: One unit-length vector per row (float32).
        generation: Index generation the table was read at.
    """

    chunk_ids: np.ndarray
    matrix: np.ndarray
    generation: int


class DocIndex:
    """Reads and writes ``state/docindex.sqlite``."""

    def __init__(self, path: Path, *, root: Path) -> None:
        """Open (or create) the index.

        Args:
            path: The database file.
            root: The folder it must stay inside (``state/``).
        """
        self._lock = threading.RLock()
        self._db = open_database_inside(path, root=root)
        with self._lock:
            self._db.execute("PRAGMA auto_vacuum = FULL")  # takes effect on a new database
            self._db.executescript(_SCHEMA)
            self._db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,)
            )
            self._db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('generation', '0')")

    def close(self) -> None:
        """Close the connection."""
        with self._lock:
            self._db.close()

    # --- reads -------------------------------------------------------------------

    def generation(self) -> int:
        """Return a counter that grows with every write (for cache invalidation).

        Returns:
            The current generation.
        """
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'generation'").fetchone()
        return int(row[0])

    def source_names(self) -> tuple[str, ...]:
        """Return every source that has documents in the index.

        Returns:
            Sorted source names.
        """
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT source FROM documents ORDER BY source")
            return tuple(row[0] for row in rows)

    def records(self, source: str | None = None) -> tuple[DocRecord, ...]:
        """Return the records of one source, or of all sources.

        Args:
            source: Source name; every source when ``None``.

        Returns:
            The records, sorted by source and path.
        """
        query = f"SELECT {_RECORD_COLUMNS} FROM documents"
        params: tuple[str, ...] = ()
        if source is not None:
            query += " WHERE source = ?"
            params = (source,)
        with self._lock:
            rows = self._db.execute(query + " ORDER BY source, rel_path", params).fetchall()
        return tuple(_to_record(row) for row in rows)

    def record(self, source: str, rel_path: str) -> DocRecord | None:
        """Return one document's record.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.

        Returns:
            The record, or ``None`` if the file is not indexed.
        """
        with self._lock:
            row = self._db.execute(
                f"SELECT {_RECORD_COLUMNS} FROM documents WHERE source = ? AND rel_path = ?",
                (source, rel_path),
            ).fetchone()
        return _to_record(row) if row else None

    def spans(self, source: str, rel_path: str) -> tuple[tuple[int, Span], ...]:
        """Return a document's chunks as (chunk id, span), in order.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.

        Returns:
            The chunks; empty if the document is not indexed.
        """
        with self._lock:
            rows = self._db.execute(
                'SELECT c.id, c.start, c."end" FROM chunks c JOIN documents d ON d.id = c.doc_id'
                " WHERE d.source = ? AND d.rel_path = ? ORDER BY c.seq",
                (source, rel_path),
            ).fetchall()
        return tuple((row[0], Span(start=row[1], end=row[2])) for row in rows)

    def needs_embedding(self, model: str) -> tuple[DocRecord, ...]:
        """Return converted documents whose vectors are missing or from another model.

        Args:
            model: The configured embedding model.

        Returns:
            The records to embed again.
        """
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_RECORD_COLUMNS} FROM documents WHERE status = 'ok' AND embed_model != ?"
                " ORDER BY source, rel_path",
                (model,),
            ).fetchall()
        return tuple(_to_record(row) for row in rows)

    def search_keyword(self, query: str, *, limit: int) -> tuple[ChunkRef, ...]:
        """Find the chunks that best match the query's words (BM25).

        Args:
            query: Free text; it is reduced to words, so FTS syntax cannot be injected.
            limit: Maximum number of chunks.

        Returns:
            The chunks, best first; empty when the query has no words.
        """
        match = build_match_expression(query)
        if not match:
            return ()
        with self._lock:
            rows = self._db.execute(
                'SELECT c.id, d.source, d.rel_path, c.start, c."end", bm25(chunk_fts) AS rank'
                " FROM chunk_fts JOIN chunks c ON c.id = chunk_fts.rowid"
                " JOIN documents d ON d.id = c.doc_id"
                " WHERE chunk_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, limit),
            ).fetchall()
        return tuple(
            ChunkRef(
                chunk_id=row[0],
                source=row[1],
                rel_path=row[2],
                start=row[3],
                end=row[4],
                score=_bm25_to_unit(row[5]),
            )
            for row in rows
        )

    def vector_table(self, model: str) -> VectorTable:
        """Load every vector made with ``model``.

        Args:
            model: The embedding model.

        Returns:
            The vectors with their chunk ids; an empty table when there are none.
        """
        with self._lock:
            generation = self.generation()
            rows = self._db.execute(
                "SELECT c.id, c.vector FROM chunks c JOIN documents d ON d.id = c.doc_id"
                " WHERE c.vector IS NOT NULL AND d.embed_model = ?",
                (model,),
            ).fetchall()
        if not rows:
            return VectorTable(
                chunk_ids=np.zeros(0, dtype=np.int64),
                matrix=np.zeros((0, 0), dtype=np.float32),
                generation=generation,
            )
        ids = np.array([row[0] for row in rows], dtype=np.int64)
        matrix = np.vstack([np.frombuffer(row[1], dtype=np.float32) for row in rows])
        return VectorTable(chunk_ids=ids, matrix=matrix, generation=generation)

    def chunk_refs(self, scored: Sequence[tuple[int, float]]) -> tuple[ChunkRef, ...]:
        """Look up chunks by id, keeping the given order and scores.

        Args:
            scored: (chunk id, score) pairs.

        Returns:
            The chunks that still exist.
        """
        if not scored:
            return ()
        ids = [chunk_id for chunk_id, _ in scored]
        marks = ",".join("?" * len(ids))
        with self._lock:
            rows = self._db.execute(
                'SELECT c.id, d.source, d.rel_path, c.start, c."end" FROM chunks c'
                f" JOIN documents d ON d.id = c.doc_id WHERE c.id IN ({marks})",
                ids,
            ).fetchall()
        found = {row[0]: row for row in rows}
        return tuple(
            ChunkRef(
                chunk_id=chunk_id,
                source=found[chunk_id][1],
                rel_path=found[chunk_id][2],
                start=found[chunk_id][3],
                end=found[chunk_id][4],
                score=score,
            )
            for chunk_id, score in scored
            if chunk_id in found
        )

    # --- writes ------------------------------------------------------------------

    def put(
        self,
        record: DocRecord,
        *,
        name: str,
        text: str,
        spans: Sequence[Span],
        vectors: Sequence[np.ndarray] | None = None,
        pdf_locations: Sequence[PdfLocation | None] | None = None,
    ) -> None:
        """Index one document, replacing what was there. The text itself is not stored.

        Args:
            record: The document's record.
            name: Words to find the document by besides its text (file name, title).
            text: The conversion, used only to fill the keyword index; not stored.
            spans: The chunks; one empty name-only chunk is indexed when there are none.
            vectors: One unit vector per span, or ``None`` when not embedded yet.
            pdf_locations: Verified PDF page locations, or None when not available.

        Raises:
            ValueError: If ``vectors`` and ``spans`` differ in length.
        """
        if vectors is not None and len(vectors) != len(spans):
            message = f"Got {len(vectors)} vectors for {len(spans)} chunks of {record.rel_path!r}."
            raise ValueError(message)
        if pdf_locations is not None and len(pdf_locations) != len(spans):
            raise ValueError("PDF locations must match the indexed spans.")
        chunks = list(spans) or [Span(start=0, end=0)]
        with self._lock, self._transaction():
            self._delete(record.source, record.rel_path)
            cursor = self._db.execute(
                "INSERT INTO documents (source, rel_path, source_hash, size, mtime_ns,"
                " fingerprint, status, note, converted_at, external_services, embed_model)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                _from_record(record),
            )
            doc_id = cursor.lastrowid
            for seq, span in enumerate(chunks):
                vector = vectors[seq] if vectors is not None and spans else None
                chunk = self._db.execute(
                    'INSERT INTO chunks (doc_id, seq, start, "end", vector) VALUES (?, ?, ?, ?, ?)',
                    (doc_id, seq, span.start, span.end, _vector_bytes(vector)),
                )
                self._db.execute(
                    "INSERT INTO chunk_fts (rowid, name, body) VALUES (?, ?, ?)",
                    (chunk.lastrowid, name, text[span.start : span.end]),
                )
                location = pdf_locations[seq] if pdf_locations and spans else None
                if location is not None:
                    self._db.execute(
                        'INSERT INTO pdf_locations (chunk_id, page, start, "end", page_hash)'
                        " VALUES (?, ?, ?, ?, ?)",
                        (
                            chunk.lastrowid,
                            location.page,
                            location.start,
                            location.end,
                            location.page_hash,
                        ),
                    )

    def pdf_location(self, chunk_id: int) -> PdfLocation | None:
        """Look up an optional verified PDF location for a chunk.

        Args:
            chunk_id: Indexed chunk identifier.

        Returns:
            The page location, or None when unavailable.
        """
        with self._lock:
            row = self._db.execute(
                'SELECT page, start, "end", page_hash FROM pdf_locations WHERE chunk_id = ?',
                (chunk_id,),
            ).fetchone()
        return PdfLocation(*row) if row is not None else None

    def set_vectors(
        self, source: str, rel_path: str, *, model: str, vectors: Sequence[np.ndarray]
    ) -> bool:
        """Store new vectors for a document's existing chunks.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.
            model: The model that made the vectors.
            vectors: One unit vector per chunk, in chunk order.

        Returns:
            Whether they were stored (``False`` if the chunks changed meanwhile).
        """
        with self._lock, self._transaction():
            chunk_ids = [chunk_id for chunk_id, _ in self.spans(source, rel_path)]
            if len(chunk_ids) != len(vectors):
                return False
            for chunk_id, vector in zip(chunk_ids, vectors, strict=True):
                self._db.execute(
                    "UPDATE chunks SET vector = ? WHERE id = ?", (_vector_bytes(vector), chunk_id)
                )
            self._db.execute(
                "UPDATE documents SET embed_model = ? WHERE source = ? AND rel_path = ?",
                (model, source, rel_path),
            )
        return True

    def refresh_stat(self, source: str, rel_path: str, *, size: int, mtime_ns: int) -> None:
        """Record a new size and mtime for a file whose content did not change.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.
            size: New size.
            mtime_ns: New modification time.
        """
        with self._lock, self._transaction():
            self._db.execute(
                "UPDATE documents SET size = ?, mtime_ns = ? WHERE source = ? AND rel_path = ?",
                (size, mtime_ns, source, rel_path),
            )

    def delete(self, source: str, rel_path: str) -> bool:
        """Remove one document and everything derived from it.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.

        Returns:
            Whether it was indexed.
        """
        with self._lock, self._transaction():
            return self._delete(source, rel_path)

    def delete_source(self, source: str) -> int:
        """Remove every document of one source.

        Args:
            source: Source name.

        Returns:
            How many documents were removed.
        """
        with self._lock, self._transaction():
            paths = [
                row[0]
                for row in self._db.execute(
                    "SELECT rel_path FROM documents WHERE source = ?", (source,)
                )
            ]
            for rel_path in paths:
                self._delete(source, rel_path)
        return len(paths)

    def _delete(self, source: str, rel_path: str) -> bool:
        """Remove one document; the caller holds the lock and a transaction.

        Args:
            source: Source name.
            rel_path: POSIX path relative to the source folder.

        Returns:
            Whether it was indexed.
        """
        row = self._db.execute(
            "SELECT id FROM documents WHERE source = ? AND rel_path = ?", (source, rel_path)
        ).fetchone()
        if row is None:
            return False
        self._db.execute(
            "DELETE FROM chunk_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id = ?)",
            (row[0],),
        )
        self._db.execute("DELETE FROM documents WHERE id = ?", (row[0],))
        return True

    def _transaction(self) -> _Transaction:
        """Return a context manager for one write transaction that bumps the generation.

        Returns:
            The transaction.
        """
        return _Transaction(self._db)


class _Transaction:
    """``BEGIN IMMEDIATE`` … ``COMMIT``, or ``ROLLBACK`` on error; nests by doing nothing."""

    def __init__(self, db: sqlite3.Connection) -> None:
        """Wrap a connection.

        Args:
            db: The connection (autocommit mode).
        """
        self._db = db
        self._outer = False

    def __enter__(self) -> None:
        """Begin, unless a transaction is already open."""
        self._outer = not self._db.in_transaction
        if self._outer:
            self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        """Commit (with a new generation) or roll back.

        Args:
            exc_type: Exception type, if one was raised.
            exc: The exception, if one was raised.
            traceback: Its traceback.
        """
        if not self._outer:
            return
        if exc_type is not None:
            self._db.execute("ROLLBACK")
            return
        self._db.execute(
            "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'generation'"
        )
        self._db.execute("COMMIT")


def build_match_expression(query: str) -> str:
    """Turn free text into a safe FTS5 query: every word quoted, any word may match. Pure.

    Args:
        query: The search text.

    Returns:
        E.g. ``"sort" OR "engine"``; empty when the text has no words.
    """
    tokens = list(dict.fromkeys(token.lower() for token in _TOKEN_RE.findall(query)))
    return " OR ".join(f'"{token}"' for token in tokens[:_MAX_QUERY_TOKENS])


def build_name_terms(rel_path: str, title: str | None = None) -> str:
    """Return the words a document can be found by besides its text. Pure.

    Args:
        rel_path: POSIX path of the original, relative to its source folder.
        title: Title the converter found (e.g. a mail subject), if any.

    Returns:
        The path's parts split into words, plus the title.
    """
    words = re.sub(r"[/\\._\-]+", " ", rel_path)
    return f"{words} {title or ''}".strip()


_RECORD_COLUMNS = (
    "source, rel_path, source_hash, size, mtime_ns, fingerprint, status, note,"
    " converted_at, external_services, embed_model"
)


def _to_record(row: Iterable[object]) -> DocRecord:
    """Build a record from a ``_RECORD_COLUMNS`` row.

    Args:
        row: The database row.

    Returns:
        The record.
    """
    (
        source,
        rel_path,
        source_hash,
        size,
        mtime_ns,
        fingerprint,
        status,
        note,
        at,
        services,
        model,
    ) = tuple(row)
    return DocRecord(
        source=str(source),
        rel_path=str(rel_path),
        source_hash=str(source_hash),
        size=int(str(size)),
        mtime_ns=int(str(mtime_ns)),
        fingerprint=str(fingerprint),
        status=str(status),  # type: ignore[arg-type]
        converted_at=datetime.fromisoformat(str(at)),
        note=str(note),
        external_services=tuple(s for s in str(services).split(",") if s),
        embed_model=str(model),
    )


def _from_record(record: DocRecord) -> tuple[object, ...]:
    """Return a record's values in ``documents`` insert order.

    Args:
        record: The record.

    Returns:
        The column values.
    """
    return (
        record.source,
        record.rel_path,
        record.source_hash,
        record.size,
        record.mtime_ns,
        record.fingerprint,
        record.status,
        record.note,
        record.converted_at.isoformat(),
        ",".join(record.external_services),
        record.embed_model,
    )


def _vector_bytes(vector: np.ndarray | None) -> bytes | None:
    """Serialise a vector as float32 bytes.

    Args:
        vector: The vector, or ``None``.

    Returns:
        The bytes, or ``None``.
    """
    return None if vector is None else np.asarray(vector, dtype=np.float32).tobytes()


def _bm25_to_unit(rank: float) -> float:
    """Map an FTS5 bm25 rank (negative, lower is better) to [0, 1).

    Args:
        rank: The bm25 value.

    Returns:
        A score that grows with relevance.
    """
    strength = max(0.0, -float(rank))
    return strength / (1.0 + strength)
