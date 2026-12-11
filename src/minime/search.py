"""Search requests and document references: pure mapping between minime and qmd.

minime's ``search(query, mode)`` becomes qmd's typed sub-queries. Results carry
``qmd://<collection>/<path>`` URIs, which minime resolves to files in its own
data folder (read through the path guard, so a crafted URI cannot escape it).
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.paths import COLLECTION_NAMES, DataLayout, resolve_inside

SearchMode = Literal["keyword", "semantic", "hybrid"]
URI_SCHEME = "qmd://"
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
MAX_DOCUMENT_CHARS = 200_000


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One search result.

    Attributes:
        uri: ``qmd://<collection>/<path>``; pass it to ``get``.
        collection: ``mirror``, ``notes`` or ``skills``.
        path: Path inside the collection.
        title: The document's first heading.
        score: Relevance in [0, 1].
        snippet: Matching excerpt, with line numbers.
    """

    uri: str
    collection: str
    path: str
    title: str
    score: float
    snippet: str
    relevance_bucket: int = 0
    modified_at: str | None = None


@dataclass(frozen=True, slots=True)
class Document:
    """A document read from the data folder.

    Attributes:
        uri: ``qmd://<collection>/<path>``.
        collection: ``mirror``, ``notes`` or ``skills``.
        path: Path inside the collection.
        content: Full markdown text (front-matter included), possibly truncated.
        truncated: Whether ``content`` was cut at ``MAX_DOCUMENT_CHARS``.
    """

    uri: str
    collection: str
    path: str
    content: str
    truncated: bool = False


def build_query_body(
    query: str,
    *,
    mode: SearchMode,
    collections: Sequence[str] = (),
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Build the body for qmd's ``POST /query``.

    ``keyword`` runs BM25 only and skips the reranker, so it needs no models.
    ``semantic`` and ``hybrid`` use the embedding model and the reranker.

    Args:
        query: The user's search text.
        mode: ``keyword``, ``semantic`` or ``hybrid``.
        collections: Collections to search; all when empty.
        limit: Maximum number of results, clamped to [1, ``MAX_LIMIT``].

    Returns:
        The JSON-ready request body.

    Raises:
        InvalidReferenceError: If the query is blank or a collection is unknown.
    """
    text = " ".join(query.split())
    if not text:
        raise InvalidReferenceError("Search query must not be empty.")
    unknown = sorted(set(collections) - set(COLLECTION_NAMES))
    if unknown:
        message = f"Unknown collection(s) {unknown!r}; expected some of {list(COLLECTION_NAMES)!r}."
        raise InvalidReferenceError(message)
    searches = {
        "keyword": [{"type": "lex", "query": text}],
        "semantic": [{"type": "vec", "query": text}],
        "hybrid": [{"type": "lex", "query": text}, {"type": "vec", "query": text}],
    }[mode]
    body: dict[str, Any] = {
        "searches": searches,
        "limit": max(1, min(limit, MAX_LIMIT)),
        "rerank": mode != "keyword",
    }
    if collections:
        body["collections"] = list(collections)
    return body


def parse_hits(payload: Mapping[str, Any]) -> tuple[SearchHit, ...]:
    """Turn qmd's ``/query`` response into search hits.

    Args:
        payload: The decoded JSON response.

    Returns:
        The hits, in qmd's ranking order. Entries with an unexpected URI are dropped.
    """
    hits = []
    for raw in payload.get("results", []):
        try:
            collection, path = parse_reference(str(raw.get("file", "")))
        except InvalidReferenceError:
            continue
        hits.append(
            SearchHit(
                uri=build_uri(collection, path),
                collection=collection,
                path=path.as_posix(),
                title=str(raw.get("title") or path.name),
                score=float(raw.get("score") or 0.0),
                snippet=str(raw.get("snippet") or ""),
            )
        )
    return tuple(hits)


def parse_reference(reference: str) -> tuple[str, PurePosixPath]:
    """Split a document reference into collection and relative path.

    Accepts ``qmd://<collection>/<path>`` (percent-encoded, as qmd returns it) or
    ``<collection>/<path>``.

    Args:
        reference: The reference to parse.

    Returns:
        The collection name and the path inside it.

    Raises:
        InvalidReferenceError: If the collection is unknown or the path is empty,
            absolute, or contains ``..``.
    """
    text = reference.strip()
    if text.startswith(URI_SCHEME):
        text = urllib.parse.unquote(text.removeprefix(URI_SCHEME))
    collection, _, rest = text.partition("/")
    if collection not in COLLECTION_NAMES:
        message = (
            f"Reference {reference!r} must start with one of {list(COLLECTION_NAMES)!r}, "
            "e.g. 'qmd://notes/my-note.md'."
        )
        raise InvalidReferenceError(message)
    path = PurePosixPath(rest)
    if not rest or path.is_absolute() or ".." in path.parts:
        raise InvalidReferenceError(f"Reference {reference!r} has an invalid path {rest!r}.")
    return collection, path


def build_uri(collection: str, path: PurePosixPath) -> str:
    """Return the canonical, human-readable URI for a document.

    Args:
        collection: Collection name.
        path: Path inside the collection.

    Returns:
        ``qmd://<collection>/<path>`` (not percent-encoded).
    """
    return f"{URI_SCHEME}{collection}/{path.as_posix()}"


def read_document(layout: DataLayout, reference: str) -> Document:
    """Read a note or skill file from the store by reference.

    Args:
        layout: The data folder.
        reference: ``qmd://<collection>/<path>`` or ``<collection>/<path>``.

    Returns:
        The document.

    Raises:
        InvalidReferenceError: If the reference is malformed or escapes its collection.
        DocumentNotFoundError: If no such file exists.
    """
    collection, path = parse_reference(reference)
    folder = layout.collections.get(collection)
    if folder is None:
        message = f"{build_uri(collection, path)!r} is not a file in the store; it is read live."
        raise DocumentNotFoundError(message)
    try:
        target = resolve_inside(folder / Path(path), root=folder)
    except ValueError as exc:
        raise InvalidReferenceError(f"Reference {reference!r} escapes its collection.") from exc
    if not target.is_file():
        raise DocumentNotFoundError(f"No document at {build_uri(collection, path)!r}.")
    content = target.read_text(encoding="utf-8", errors="replace")
    truncated = len(content) > MAX_DOCUMENT_CHARS
    return Document(
        uri=build_uri(collection, path),
        collection=collection,
        path=path.as_posix(),
        content=content[:MAX_DOCUMENT_CHARS],
        truncated=truncated,
    )


class SearchBackend(Protocol):
    """What minime needs from the search engine (qmd's HTTP daemon, or a test fake)."""

    def is_healthy(self) -> bool:
        """Return whether the backend answers.

        Returns:
            Whether searches can run.
        """
        ...

    def query(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run one search request.

        Args:
            body: qmd ``/query`` request body.

        Returns:
            qmd ``/query`` response body.
        """
        ...


@dataclass(frozen=True, slots=True)
class SearchResults:
    """Hits plus how the search actually ran.

    Attributes:
        hits: The results, best first.
        mode: The mode that ran (``hybrid`` falls back to ``keyword`` without models).
        note: Explanation when the mode was changed; empty otherwise.
    """

    hits: tuple[SearchHit, ...]
    mode: SearchMode
    note: str = ""
