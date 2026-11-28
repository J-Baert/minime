"""Knowledge notes in ``store/notes/<id>.md``: format and identifiers. Pure.

A note is markdown with front-matter. minime writes the first heading from the
title, so search shows a meaningful title::

    ---
    id: kick-off-acme
    title: Kick-off ACME
    tags: [acme, meeting]
    created: '2026-11-28T10:00:00+00:00'
    updated: '2026-11-28T10:00:00+00:00'
    sources:
    - uri: qmd://mirror/docs/Kick-off.docx.md
      source_hash: 3f9a...
    qmd:
      metadata:
        kind: note
        tags: [acme, meeting]
    ---

    # Kick-off ACME

    ...
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

import yaml

from minime.errors import InvalidReferenceError
from minime.search import parse_reference

MAX_SOURCES = 50
NOTE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
NOTE_SUFFIX = ".md"
MAX_TITLE_CHARS = 200
MAX_TAGS = 20
_MAX_ID_CHARS = 80


@dataclass(frozen=True, slots=True)
class NoteSource:
    """A mirrored document a note was written from.

    Attributes:
        uri: ``qmd://mirror/<path>`` (canonical, not percent-encoded).
        source_hash: Hash of the original file when the note last used it; empty
            if unknown (e.g. added by hand). A different current hash means the
            original changed since.
    """

    uri: str
    source_hash: str = ""


@dataclass(frozen=True, slots=True)
class Note:
    """One knowledge note.

    Attributes:
        id: File name without ``.md``; lower case letters, digits and ``-``.
        title: The note's title (also its first heading).
        tags: Free-form tags, lower case.
        created: When the note was created (aware).
        updated: When the note was last changed (aware).
        body: Markdown content below the heading.
        sources: Mirrored documents the note was written from.
    """

    id: str
    title: str
    tags: tuple[str, ...]
    created: datetime
    updated: datetime
    body: str
    sources: tuple[NoteSource, ...] = ()


def build_note(
    title: str,
    body: str,
    *,
    tags: Sequence[str],
    taken_ids: Collection[str],
    now: datetime,
    sources: Sequence[NoteSource] = (),
) -> Note:
    """Build a new note with an id derived from its title.

    Args:
        title: The note's title.
        body: Markdown content; a leading heading equal to the title is dropped.
        tags: Tags; normalised to lower case, duplicates removed.
        taken_ids: Ids already used by other notes.
        now: Creation time (aware).
        sources: Mirrored documents the note was written from.

    Returns:
        The note.

    Raises:
        InvalidReferenceError: If the title is blank or too long, or tags or sources
            are invalid.
    """
    clean_title = _clean_title(title)
    return Note(
        id=derive_note_id(clean_title, taken_ids=taken_ids),
        title=clean_title,
        tags=normalise_tags(tags),
        created=now,
        updated=now,
        body=_strip_title_heading(body, clean_title),
        sources=_check_sources(sources),
    )


def edit_note(
    note: Note,
    *,
    body: str | None,
    title: str | None,
    tags: Sequence[str] | None,
    now: datetime,
    sources: Sequence[NoteSource] | None = None,
) -> Note:
    """Return a note with new content; ``None`` keeps a field as it is.

    Args:
        note: The current note.
        body: New markdown content, or ``None``.
        title: New title, or ``None`` (the id never changes).
        tags: New tags, or ``None``.
        now: Change time (aware).
        sources: New source list (replaces the old one), or ``None``.

    Returns:
        The updated note.
    """
    new_title = _clean_title(title) if title is not None else note.title
    return replace(
        note,
        title=new_title,
        tags=normalise_tags(tags) if tags is not None else note.tags,
        body=_strip_title_heading(body, new_title) if body is not None else note.body,
        sources=_check_sources(sources) if sources is not None else note.sources,
        updated=now,
    )


def render_note(note: Note) -> str:
    """Render a note as markdown with front-matter.

    Args:
        note: The note.

    Returns:
        The file content, ending in a newline.
    """
    metadata: dict[str, object] = {"kind": "note"}
    if note.tags:
        metadata["tags"] = list(note.tags)
    front: dict[str, object] = {
        "id": note.id,
        "title": note.title,
        "tags": list(note.tags),
        "created": note.created.isoformat(timespec="seconds"),
        "updated": note.updated.isoformat(timespec="seconds"),
    }
    if note.sources:
        front["sources"] = [
            {"uri": s.uri, "source_hash": s.source_hash} if s.source_hash else {"uri": s.uri}
            for s in note.sources
        ]
    front["qmd"] = {"metadata": metadata}
    text = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1_000)
    parts = [f"---\n{text}---", f"# {note.title}"]
    if note.body.strip():
        parts.append(note.body.strip())
    return "\n\n".join(parts) + "\n"


def parse_note(note_id: str, text: str, *, fallback_time: datetime) -> Note:
    """Parse a note file, tolerating notes the user wrote or edited by hand.

    Args:
        note_id: The id (file name without ``.md``).
        text: The file content.
        fallback_time: Used when ``created``/``updated`` are missing.

    Returns:
        The note; a missing title falls back to the first heading or the id.
    """
    front, body = _split_front_matter(text)
    heading, body = _pop_heading(body)
    title = str(front.get("title") or heading or note_id)
    raw_tags = front.get("tags") or []
    tags = tuple(str(tag) for tag in raw_tags) if isinstance(raw_tags, list) else ()
    return Note(
        id=note_id,
        title=title,
        tags=tags,
        created=_parse_time(front.get("created"), fallback_time),
        updated=_parse_time(front.get("updated"), fallback_time),
        body=body.strip(),
        sources=_parse_sources(front.get("sources")),
    )


def parse_note_id(reference: str) -> str:
    """Accept ``my-note``, ``my-note.md``, ``notes/my-note.md`` or ``qmd://notes/my-note.md``.

    Args:
        reference: The note reference.

    Returns:
        The bare note id.

    Raises:
        InvalidReferenceError: If the reference is not a valid note id.
    """
    text = reference.strip()
    if text.startswith("qmd://") or text.startswith("notes/"):
        collection, path = parse_reference(text)
        if collection != "notes" or len(path.parts) != 1:
            raise InvalidReferenceError(f"{reference!r} is not a note reference.")
        text = path.name
    note_id = text.removesuffix(NOTE_SUFFIX)
    if not NOTE_ID_PATTERN.fullmatch(note_id):
        message = (
            f"Note id {reference!r} is invalid; ids use lower case letters, digits and '-', "
            "e.g. 'kick-off-acme'."
        )
        raise InvalidReferenceError(message)
    return note_id


def derive_note_id(title: str, *, taken_ids: Collection[str]) -> str:
    """Return an unused, file-safe id based on a title.

    Args:
        title: The note's title.
        taken_ids: Ids already in use.

    Returns:
        E.g. ``kick-off-acme``, with ``-2``, ``-3``, ... appended if needed.
    """
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")[:_MAX_ID_CHARS] or "note"
    candidate, counter = base, 2
    while candidate in taken_ids:
        suffix = f"-{counter}"
        candidate = f"{base[: _MAX_ID_CHARS - len(suffix)]}{suffix}"
        counter += 1
    return candidate


def normalise_tags(tags: Sequence[str]) -> tuple[str, ...]:
    """Lower-case, trim and de-duplicate tags.

    Args:
        tags: Raw tags.

    Returns:
        Clean tags in first-seen order.

    Raises:
        InvalidReferenceError: If there are too many tags or one is too long.
    """
    clean = tuple(dict.fromkeys(" ".join(tag.split()).lower() for tag in tags if tag.strip()))
    if len(clean) > MAX_TAGS or any(len(tag) > 50 for tag in clean):
        raise InvalidReferenceError(
            f"At most {MAX_TAGS} tags of up to 50 characters, got {list(tags)!r}."
        )
    return clean


def _check_sources(sources: Sequence[NoteSource]) -> tuple[NoteSource, ...]:
    """De-duplicate sources by uri (last one wins) and check their number.

    Args:
        sources: The sources.

    Returns:
        The sources in first-seen order.

    Raises:
        InvalidReferenceError: If there are more than ``MAX_SOURCES``.
    """
    by_uri = {source.uri: source for source in sources}
    if len(by_uri) > MAX_SOURCES:
        raise InvalidReferenceError(f"A note can name at most {MAX_SOURCES} sources.")
    return tuple(by_uri.values())


def _parse_sources(raw: object) -> tuple[NoteSource, ...]:
    """Read the ``sources`` front-matter, tolerating hand-written forms.

    Args:
        raw: The value: a list of ``{uri, source_hash}`` mappings or plain uri strings.

    Returns:
        The sources; anything unreadable is skipped.
    """
    if not isinstance(raw, list):
        return ()
    sources = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            sources.append(NoteSource(uri=item.strip()))
        elif isinstance(item, dict) and str(item.get("uri") or "").strip():
            sources.append(
                NoteSource(
                    uri=str(item["uri"]).strip(), source_hash=str(item.get("source_hash") or "")
                )
            )
    return tuple(sources)


def _clean_title(title: str) -> str:
    """Collapse a title to one line and check its length.

    Args:
        title: Raw title.

    Returns:
        The title on one line.

    Raises:
        InvalidReferenceError: If it is blank or longer than ``MAX_TITLE_CHARS``.
    """
    clean = " ".join(title.split()).lstrip("#").strip()
    if not clean or len(clean) > MAX_TITLE_CHARS:
        message = f"A note title needs 1 to {MAX_TITLE_CHARS} characters, got {len(clean)}."
        raise InvalidReferenceError(message)
    return clean


def _strip_title_heading(body: str, title: str) -> str:
    """Drop a leading ``# <title>`` line that would duplicate minime's own heading.

    Args:
        body: Markdown content.
        title: The note's title.

    Returns:
        The body without that heading.
    """
    heading, rest = _pop_heading(body)
    return rest.strip() if heading == title else body.strip()


def _pop_heading(body: str) -> tuple[str | None, str]:
    """Split off a first-level heading at the start of a body.

    Args:
        body: Markdown content.

    Returns:
        The heading text (or ``None``) and the remaining content.
    """
    stripped = body.lstrip()
    first, _, rest = stripped.partition("\n")
    if first.startswith("# "):
        return first[2:].strip(), rest
    return None, body


def _split_front_matter(text: str) -> tuple[dict[str, object], str]:
    """Split YAML front-matter from markdown, tolerating its absence or bad YAML.

    Args:
        text: File content.

    Returns:
        The front-matter mapping (empty if none) and the remaining markdown.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    try:
        front = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError:
        return {}, text
    rest = text[end + 4 :]
    return (front if isinstance(front, dict) else {}), rest.lstrip("\n")


def _parse_time(value: object, fallback: datetime) -> datetime:
    """Parse an ISO timestamp from front-matter.

    Args:
        value: The raw value.
        fallback: Returned when the value is missing or invalid.

    Returns:
        The parsed or fallback time.
    """
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return fallback
