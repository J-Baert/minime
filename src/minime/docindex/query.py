"""Search the source documents: keyword (BM25), semantic (vectors) or hybrid (both, fused).

Ranking needs only the index. The snippet shown with a hit is cut from a live
conversion of the original, at the chunk's offsets; it is skipped (with a short
note) when the original is cloud-only, gone, or changed since it was indexed.

Results use the same uris as before phase 9, ``qmd://mirror/<source>/<path>.md``,
so note provenance and agents' habits keep working.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path, PurePosixPath

import numpy as np
import yaml

from minime.docindex.embedder import Embedder
from minime.docindex.live import Availability, LiveReader, probe
from minime.docindex.pdf_snippets import read_location
from minime.docindex.store import ChunkRef, DocIndex, DocRecord, VectorTable
from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.ingest.convert import Conversion
from minime.search import MAX_DOCUMENT_CHARS, Document, SearchHit, SearchMode, build_uri

COLLECTION = "mirror"
DOC_SUFFIX = ".md"
RRF_K = 60
_CANDIDATES_PER_HIT = 8
_SNIPPET_WORKERS = 4
_SNIPPET_CHARS = 320
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def build_doc_uri(source: str, rel_path: str) -> str:
    """Return the uri of a source document. Pure.

    Args:
        source: Source name.
        rel_path: POSIX path of the original, relative to its source folder.

    Returns:
        ``qmd://mirror/<source>/<rel_path>.md``.
    """
    return build_uri(COLLECTION, PurePosixPath(source) / f"{rel_path}{DOC_SUFFIX}")


def split_doc_path(path: PurePosixPath) -> tuple[str, str]:
    """Split a path inside the ``mirror`` collection into source and original path. Pure.

    Args:
        path: E.g. ``docs/plan.pdf.md``.

    Returns:
        E.g. ``("docs", "plan.pdf")``.

    Raises:
        InvalidReferenceError: If the path has no source part or no ``.md`` suffix.
    """
    if len(path.parts) < 2 or not path.name.endswith(DOC_SUFFIX):
        message = f"'{path}' is not a source document path like '<source>/<file>.md'."
        raise InvalidReferenceError(message)
    rel = PurePosixPath(*path.parts[1:]).as_posix().removesuffix(DOC_SUFFIX)
    return path.parts[0], rel


class DocSearch:
    """Searches the document index and builds hits with live snippets."""

    def __init__(
        self,
        index: DocIndex,
        *,
        reader: LiveReader,
        source_folders: Callable[[], Mapping[str, Path]],
        embedder: Callable[[], Embedder | None],
    ) -> None:
        """Bind to the index.

        Args:
            index: The document index.
            reader: Converts originals for snippets.
            source_folders: Returns each configured source's folder.
            embedder: Returns the embedder, or ``None`` when the model is missing.
        """
        self._index = index
        self._reader = reader
        self._source_folders = source_folders
        self._embedder = embedder
        self._vectors: VectorTable | None = None
        self._vectors_model = ""
        self._lock = threading.Lock()

    def search(
        self,
        query: str,
        *,
        mode: SearchMode,
        limit: int,
        candidates: dict[str, ChunkRef] | None = None,
    ) -> tuple[SearchHit, ...]:
        """Find the documents that best match a query.

        Args:
            query: What to look for.
            mode: ``keyword``, ``semantic`` or ``hybrid``.
            limit: Maximum number of documents.
            candidates: When provided, collect matching chunks and defer snippet conversion.

        Returns:
            The hits, best first, one per document.
        """
        candidate_limit = limit * _CANDIDATES_PER_HIT
        rankings = []
        if mode in ("keyword", "hybrid"):
            rankings.append(
                best_per_document(self._index.search_keyword(query, limit=candidate_limit))
            )
        if mode in ("semantic", "hybrid"):
            rankings.append(best_per_document(self._search_vectors(query, limit=candidate_limit)))
        ranked = rankings[0] if len(rankings) == 1 else fuse_rankings(rankings)
        folders = self._source_folders()
        selected = ranked[:limit]
        if candidates is not None:
            candidates.update((build_doc_uri(ref.source, ref.rel_path), ref) for ref in selected)
            return tuple(
                SearchHit(
                    uri=uri,
                    collection=COLLECTION,
                    path=uri.removeprefix("qmd://mirror/"),
                    title=PurePosixPath(ref.rel_path).name,
                    score=round(ref.score, 4),
                    snippet="",
                )
                for ref in selected
                for uri in (build_doc_uri(ref.source, ref.rel_path),)
            )
        if not selected:
            return ()
        with ThreadPoolExecutor(max_workers=min(_SNIPPET_WORKERS, len(selected))) as executor:
            return tuple(
                executor.map(partial(self._build_hit, query=query, folders=folders), selected)
            )

    def add_snippets(
        self, hits: Sequence[SearchHit], query: str, candidates: Mapping[str, ChunkRef]
    ) -> tuple[SearchHit, ...]:
        """Populate snippets only for final document hits.

        Args:
            hits: Final ranked results.
            query: Search query for centering excerpts.
            candidates: Original document chunks indexed by URI.

        Returns:
            Results in their original order with document snippets filled in.
        """
        from dataclasses import replace

        folders = self._source_folders()

        def populate(hit: SearchHit) -> SearchHit:
            ref = candidates.get(hit.uri)
            return replace(hit, snippet=self._snippet(ref, query, folders=folders)) if ref else hit

        if not hits:
            return ()
        with ThreadPoolExecutor(max_workers=min(_SNIPPET_WORKERS, len(hits))) as executor:
            return tuple(executor.map(populate, hits))

    def _search_vectors(self, query: str, *, limit: int) -> tuple[ChunkRef, ...]:
        """Find the chunks closest in meaning to the query.

        Args:
            query: What to look for.
            limit: Maximum number of chunks.

        Returns:
            The chunks, best first; empty without an embedder or vectors.
        """
        embedder = self._embedder()
        if embedder is None:
            return ()
        table = self._vector_table(embedder.model)
        if table.matrix.size == 0:
            return ()
        scores = table.matrix @ embedder.embed_query(query)
        top = np.argsort(-scores)[:limit]
        return self._index.chunk_refs(
            [(int(table.chunk_ids[i]), max(0.0, float(scores[i]))) for i in top]
        )

    def _vector_table(self, model: str) -> VectorTable:
        """Return the vectors of ``model``, reloading them only after the index changed.

        Args:
            model: The embedding model.

        Returns:
            The current vector table.
        """
        with self._lock:
            generation = self._index.generation()
            if (
                self._vectors is None
                or self._vectors_model != model
                or self._vectors.generation != generation
            ):
                self._vectors = self._index.vector_table(model)
                self._vectors_model = model
            return self._vectors

    def _build_hit(self, ref: ChunkRef, query: str, *, folders: Mapping[str, Path]) -> SearchHit:
        """Build a hit, with a snippet from a live conversion where possible.

        Args:
            ref: The best chunk of the document.
            query: The query, to centre the snippet on a matching word.
            folders: Source folders by name.

        Returns:
            The hit.
        """
        uri = build_doc_uri(ref.source, ref.rel_path)
        return SearchHit(
            uri=uri,
            collection=COLLECTION,
            path=uri.removeprefix(f"qmd://{COLLECTION}/"),
            title=PurePosixPath(ref.rel_path).name,
            score=round(ref.score, 4),
            snippet=self._snippet(ref, query, folders=folders),
        )

    def _snippet(self, ref: ChunkRef, query: str, *, folders: Mapping[str, Path]) -> str:
        """Cut a snippet from the original, or explain why there is none.

        Args:
            ref: The chunk.
            query: The query.
            folders: Source folders by name.

        Returns:
            The excerpt, a bracketed note, or ``""`` for a document without text.
        """
        folder = folders.get(ref.source)
        if folder is None:
            return "[source no longer configured]"
        record = self._index.record(ref.source, ref.rel_path)
        path = folder / ref.rel_path
        withheld = self._withhold_snippet(ref, record, path=path, folder=folder)
        if withheld is not None:
            return withheld
        quick = self._pdf_snippet(path, record, ref, query)
        if quick is None:
            quick = self._text_snippet(path, record, ref, query)
        if quick is not None:
            return quick
        try:
            live = self._reader.read(path, rel_path=ref.rel_path)
        except DocumentNotFoundError:
            return "[original not reachable]"
        if record is None or (live.size, live.mtime_ns) != (record.size, record.mtime_ns):
            return "[original changed since indexing; reindex pending]"
        return build_snippet(live.conversion.body[ref.start : ref.end], query)

    def _pdf_snippet(
        self, path: Path, record: DocRecord | None, ref: ChunkRef, query: str
    ) -> str | None:
        """Use a verified PDF page location when available.

        Args:
            path: Original PDF path.
            record: Indexed document metadata.
            ref: Matching indexed chunk.
            query: Query used to center the snippet.

        Returns:
            A snippet or error message, or None to use the normal converter.
        """
        if record is None or path.suffix.lower() != ".pdf":
            return None
        location = self._index.pdf_location(ref.chunk_id)
        if location is None:
            return None
        try:
            before = path.stat()
            if (before.st_size, before.st_mtime_ns) != (record.size, record.mtime_ns):
                return "[original changed since indexing; reindex pending]"
            page_text = read_location(path, location)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return "[original changed since indexing; reindex pending]"
            return build_snippet(page_text, query) if page_text is not None else None
        except OSError:
            return "[original not reachable]"

    @staticmethod
    def _text_snippet(
        path: Path, record: DocRecord | None, ref: ChunkRef, query: str
    ) -> str | None:
        """Extract ASCII text directly when it matches the indexed version.

        Args:
            path: Original document path.
            record: Indexed file metadata.
            ref: Matching indexed chunk.
            query: Search query.

        Returns:
            A snippet or availability message, or None to use the normal converter.
        """
        if record is None or path.suffix.lower() not in (".md", ".txt"):
            return None
        try:
            before = path.stat()
            data = path.read_bytes()
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (record.size, record.mtime_ns) or (
                before.st_size,
                before.st_mtime_ns,
            ) != (after.st_size, after.st_mtime_ns):
                return "[original changed since indexing; reindex pending]"
            if data.isascii() and b"\x00" not in data:
                body = "\n".join(line.rstrip() for line in re.split(r"\r?\n", data.decode("ascii")))
                body = re.sub(r"\n{3,}", "\n\n", body)
                return build_snippet(body[ref.start : ref.end], query)
        except OSError:
            return "[original not reachable]"
        return None

    @staticmethod
    def _withhold_snippet(
        ref: ChunkRef, record: DocRecord | None, *, path: Path, folder: Path
    ) -> str | None:
        """Return why the original is not read for a snippet, or ``None`` to read it.

        Args:
            ref: The chunk.
            record: The document's record.
            path: The original file.
            folder: Its source folder.

        Returns:
            ``""`` for a document without text, a bracketed note, or ``None``.
        """
        if ref.end <= ref.start:
            return ""
        unavailable = describe_unavailable(probe(path, source_folder=folder))
        if unavailable:
            return unavailable
        if record is not None and record.external_services:
            return "[converted by an external service; not repeated for a snippet: use get]"
        return None


def describe_unavailable(availability: Availability) -> str:
    """Return the snippet note for an original that is not read for a snippet. Pure.

    Args:
        availability: The result of ``probe``.

    Returns:
        A bracketed note, or ``""`` when the original can be read.
    """
    if availability == "ok":
        return ""
    if availability == "cloud_only":
        return "[cloud-only in OneDrive/iCloud: get downloads it]"
    return f"[original {availability}]"


def best_per_document(refs: Sequence[ChunkRef]) -> tuple[ChunkRef, ...]:
    """Keep each document's best chunk, in ranking order. Pure.

    Args:
        refs: Chunks, best first.

    Returns:
        One chunk per document, best first.
    """
    seen: set[tuple[str, str]] = set()
    best = []
    for ref in refs:
        key = (ref.source, ref.rel_path)
        if key not in seen:
            seen.add(key)
            best.append(ref)
    return tuple(best)


def fuse_rankings(rankings: Sequence[Sequence[ChunkRef]]) -> tuple[ChunkRef, ...]:
    """Merge document rankings with reciprocal rank fusion. Pure.

    Each document keeps the chunk of the ranking where it placed best; its score
    becomes the fused score scaled to [0, 1].

    Args:
        rankings: Rankings of one chunk per document, best first.

    Returns:
        The fused ranking.
    """
    fused: dict[tuple[str, str], float] = {}
    chosen: dict[tuple[str, str], tuple[int, ChunkRef]] = {}
    for ranking in rankings:
        for rank, ref in enumerate(ranking, start=1):
            key = (ref.source, ref.rel_path)
            fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + rank)
            if key not in chosen or rank < chosen[key][0]:
                chosen[key] = (rank, ref)
    best_possible = len(rankings) / (RRF_K + 1)
    order = sorted(fused, key=lambda key: -fused[key])
    return tuple(
        ChunkRef(
            chunk_id=chosen[key][1].chunk_id,
            source=key[0],
            rel_path=key[1],
            start=chosen[key][1].start,
            end=chosen[key][1].end,
            score=fused[key] / best_possible,
        )
        for key in order
    )


def build_snippet(text: str, query: str, *, size: int = _SNIPPET_CHARS) -> str:
    """Return an excerpt of a chunk around the first word of the query it contains. Pure.

    Args:
        text: The chunk's text.
        query: The query.
        size: Maximum excerpt length.

    Returns:
        The excerpt on one line, with ``…`` where it was cut.
    """
    lowered = text.lower()
    positions = [
        found for word in _WORD_RE.findall(query.lower()) if (found := lowered.find(word)) != -1
    ]
    centre = min(positions) if positions else 0
    start = max(0, centre - size // 3)
    end = min(len(text), start + size)
    excerpt = " ".join(text[start:end].split())
    return f"{'…' if start > 0 else ''}{excerpt}{'…' if end < len(text) else ''}"


def render_source_document(
    path: PurePosixPath,
    *,
    record: DocRecord,
    original: Path,
    conversion: Conversion,
    stale: bool,
) -> Document:
    """Render a live conversion as a document: front-matter, a heading, then the text. Pure.

    Args:
        path: Path inside the ``mirror`` collection.
        record: The document's index record.
        original: The original file.
        conversion: The conversion made just now.
        stale: Whether the original changed since it was indexed.

    Returns:
        The document (``content`` cut at ``MAX_DOCUMENT_CHARS``).
    """
    front: dict[str, object] = {
        "source": record.source,
        "source_path": str(original),
        "source_rel_path": record.rel_path,
        "source_hash": record.source_hash,
        "indexed_at": record.converted_at.isoformat(timespec="seconds"),
        "status": conversion.status,
        "external_services": list(conversion.external_services),
        "read_live": True,
    }
    if stale:
        front["stale"] = True
    if conversion.note:
        front["note"] = conversion.note
    title = " ".join((conversion.title or "").split()).lstrip("#").strip() or original.name
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1_000)
    parts = [f"---\n{header}---", f"# {title}"]
    if conversion.body.strip():
        parts.append(conversion.body.strip())
    content = "\n\n".join(parts) + "\n"
    uri = build_uri(COLLECTION, path)
    return Document(
        uri=uri,
        collection=COLLECTION,
        path=path.as_posix(),
        content=content[:MAX_DOCUMENT_CHARS],
        truncated=len(content) > MAX_DOCUMENT_CHARS,
    )
