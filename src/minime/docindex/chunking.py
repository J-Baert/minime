"""Split converted text into overlapping chunks, as character offsets. Pure.

The index keeps only the offsets: a chunk's text is cut from a fresh conversion of
the original whenever it is needed (snippets, embedding), never stored.
"""

from __future__ import annotations

from dataclasses import dataclass

CHUNK_CHARS = 2_000
"""Target chunk length; about 500 tokens, well inside the embedding context."""
OVERLAP_CHARS = 200
_BREAKS = ("\n\n", "\n", ". ", " ")
"""Preferred places to end a chunk, best first."""


@dataclass(frozen=True, slots=True)
class Span:
    """One chunk of a converted document.

    Attributes:
        start: Offset of the first character.
        end: Offset just past the last character.
    """

    start: int
    end: int


def split_spans(
    text: str, *, size: int = CHUNK_CHARS, overlap: int = OVERLAP_CHARS
) -> tuple[Span, ...]:
    """Split text into overlapping spans that end at a paragraph, line or word where possible.

    Args:
        text: The converted document.
        size: Target span length in characters.
        overlap: Characters each span shares with the previous one.

    Returns:
        The spans in order; empty for blank text.

    Raises:
        ValueError: If ``size`` is not positive or ``overlap`` is not below ``size``.
    """
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError(f"Need size > 0 and 0 <= overlap < size, got {size=} {overlap=}.")
    if not text.strip():
        return ()
    spans = []
    start = 0
    while start < len(text):
        end = _find_end(text, start=start, size=size)
        spans.append(Span(start=start, end=end))
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return tuple(spans)


def _find_end(text: str, *, start: int, size: int) -> int:
    """Return where a span starting at ``start`` should end.

    Args:
        text: The whole document.
        start: Offset where the span begins.
        size: Target span length.

    Returns:
        The end offset: the text's end, or just after the latest good break in the
        second half of the window, or ``start + size``.
    """
    limit = start + size
    if limit >= len(text):
        return len(text)
    floor = start + size // 2
    for marker in _BREAKS:
        found = text.rfind(marker, floor, limit)
        if found != -1:
            return found + len(marker)
    return limit
