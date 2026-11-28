"""Create, change and delete notes in ``store/notes/``; each write is one versioned change."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from minime.errors import DocumentNotFoundError
from minime.gitstore import Change, GitStore
from minime.notes import (
    NOTE_SUFFIX,
    Note,
    NoteSource,
    build_note,
    edit_note,
    parse_note,
    parse_note_id,
    render_note,
)
from minime.paths import DataLayout, delete_inside, write_text_inside


class NoteBook:
    """The notes in ``store/notes/``; every write goes through the path guard and git."""

    def __init__(self, layout: DataLayout, store: GitStore, *, now: Callable[[], datetime]) -> None:
        """Bind to a data folder and its git store.

        Args:
            layout: The data folder.
            store: The versioned store.
            now: Returns the current aware time.
        """
        self._layout = layout
        self._store = store
        self._now = now

    def read(self, reference: str) -> Note:
        """Read one note.

        Args:
            reference: Note id or uri.

        Returns:
            The note.
        """
        return self._read(parse_note_id(reference))

    def read_all(self) -> list[Note]:
        """Read every note, sorted by id.

        Returns:
            The notes.
        """
        return [self._read(note_id) for note_id in sorted(self._ids())]

    def add(
        self,
        title: str,
        content: str,
        *,
        tags: Sequence[str],
        sources: Sequence[NoteSource] = (),
        reason: str,
        profile: str,
    ) -> tuple[Change, str]:
        """Create a note.

        Args:
            title: The note's title; its id is derived from it.
            content: Markdown body.
            tags: Tags.
            sources: Mirrored documents the note was written from.
            reason: Why the note is added.
            profile: Client profile making the change.

        Returns:
            The change and the new note's id.
        """
        with self._store.change(
            summary=f"add_note: {title}", reason=reason, profile=profile
        ) as done:
            note = build_note(
                title,
                content,
                tags=tags,
                taken_ids=self._ids(),
                now=self._now(),
                sources=sources,
            )
            self._write(note.id, render_note(note))
        return done[0], note.id

    def edit(
        self,
        reference: str,
        *,
        content: str | None,
        title: str | None,
        tags: Sequence[str] | None,
        sources: Sequence[NoteSource] | None = None,
        reason: str,
        profile: str,
    ) -> tuple[Change, str]:
        """Change a note; ``None`` keeps a field as it is.

        Args:
            reference: Note id or uri.
            content: New body, or ``None``.
            title: New title, or ``None``.
            tags: New tags, or ``None``.
            sources: New source list (replaces the old one), or ``None``.
            reason: Why the note is changed.
            profile: Client profile making the change.

        Returns:
            The change and the note id.
        """
        note_id = parse_note_id(reference)
        with self._store.change(
            summary=f"edit_note: {note_id}", reason=reason, profile=profile
        ) as done:
            updated = edit_note(
                self._read(note_id),
                body=content,
                title=title,
                tags=tags,
                now=self._now(),
                sources=sources,
            )
            self._write(note_id, render_note(updated))
        return done[0], note_id

    def delete(self, reference: str, *, reason: str, profile: str) -> tuple[Change, str]:
        """Delete a note.

        Args:
            reference: Note id or uri.
            reason: Why the note is deleted.
            profile: Client profile making the change.

        Returns:
            The change and the note id.
        """
        note_id = parse_note_id(reference)
        with self._store.change(
            summary=f"delete_note: {note_id}", reason=reason, profile=profile
        ) as done:
            self._read(note_id)
            delete_inside(self._path(note_id), root=self._layout.notes)
        return done[0], note_id

    def _ids(self) -> set[str]:
        """Return the ids of the notes on disk.

        Returns:
            Note ids.
        """
        return {path.stem for path in self._layout.notes.glob(f"*{NOTE_SUFFIX}")}

    def _read(self, note_id: str) -> Note:
        """Read and parse one note.

        Args:
            note_id: A valid note id.

        Returns:
            The parsed note.

        Raises:
            DocumentNotFoundError: If the note does not exist.
        """
        path = self._path(note_id)
        if not path.is_file():
            raise DocumentNotFoundError(f"No note with id {note_id!r}.")
        return parse_note(note_id, path.read_text(encoding="utf-8"), fallback_time=self._now())

    def _write(self, note_id: str, text: str) -> None:
        """Write a note file, confined to ``store/notes/``.

        Args:
            note_id: A valid note id.
            text: Rendered note.
        """
        write_text_inside(self._path(note_id), text, root=self._layout.notes)

    def _path(self, note_id: str) -> Path:
        """Return a note's file path.

        Args:
            note_id: A valid note id.

        Returns:
            ``store/notes/<id>.md``.
        """
        return self._layout.notes / f"{note_id}{NOTE_SUFFIX}"
