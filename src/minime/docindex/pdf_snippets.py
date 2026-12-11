"""Locate PDF chunks without retaining document text in the index."""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

import pypdfium2 as pdfium

from minime.docindex.chunking import Span

logger = logging.getLogger(__name__)
_PDF_LOCK = threading.Lock()
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class PdfLocation:
    """A matching range of a PDF page, verified by a hash of the extracted page."""

    page: int
    start: int
    end: int
    page_hash: str


def _page_hash(text: str) -> str:
    """Hash extracted page text without persisting it.

    Args:
        text: Page text.

    Returns:
        SHA-256 digest.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pages(path: Path) -> list[str]:
    """Extract PDF text while serializing access to PDFium.

    Args:
        path: Original PDF path.

    Returns:
        Extracted page text in page order.
    """
    with _PDF_LOCK:
        document = pdfium.PdfDocument(str(path))
        try:
            pages = []
            for page in document:
                try:
                    text_page = page.get_textpage()
                    try:
                        pages.append(text_page.get_text_bounded())
                    finally:
                        text_page.close()
                finally:
                    page.close()
            return pages
        finally:
            document.close()


def locate_chunks(path: Path, text: str, spans: Sequence[Span]) -> tuple[PdfLocation | None, ...]:
    """Align indexed chunks to PDFium pages, withholding uncertain matches.

    Args:
        path: Original PDF.
        text: The indexed conversion, held in memory.
        spans: Indexed chunks in order.

    Returns:
        One location per chunk, or None where alignment is uncertain.
    """
    try:
        pages = _pages(path)
    except Exception:
        logger.exception(
            "Cannot locate PDF pages for %s; snippets will use normal conversion", path
        )
        return tuple(None for _ in spans)
    page_words = [list(_WORD.finditer(page)) for page in pages]
    normalized = [[m.group().casefold() for m in words] for words in page_words]
    locations = []
    for span in spans:
        words = [m.group().casefold() for m in _WORD.finditer(text[span.start : span.end])]
        candidates = []
        for page, page_tokens in enumerate(normalized):
            if not words or not page_tokens:
                continue
            match = SequenceMatcher(None, words, page_tokens, autojunk=False).find_longest_match()
            if match.size >= 12:
                candidates.append((match.size, page, match.b, match.b + match.size))
        candidates.sort(reverse=True)
        if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
            locations.append(None)
            continue
        _, page, start, end = candidates[0]
        matches = page_words[page]
        locations.append(
            PdfLocation(
                page, matches[start].start(), matches[end - 1].end(), _page_hash(pages[page])
            )
        )
    return tuple(locations)


def read_location(path: Path, location: PdfLocation) -> str | None:
    """Read and verify a single indexed PDF page range.

    Args:
        path: Original PDF.
        location: Indexed page and range.

    Returns:
        Matching text, or None if the page changed or cannot be read.
    """
    try:
        with _PDF_LOCK:
            document = pdfium.PdfDocument(str(path))
            try:
                page = document[location.page]
                try:
                    text_page = page.get_textpage()
                    try:
                        text = text_page.get_text_bounded()
                    finally:
                        text_page.close()
                finally:
                    page.close()
            finally:
                document.close()
        if _page_hash(text) != location.page_hash or not 0 <= location.start < location.end <= len(
            text
        ):
            return None
        return text[location.start : location.end]
    except Exception:
        logger.exception("Cannot read indexed PDF page from %s; using normal conversion", path)
        return None
