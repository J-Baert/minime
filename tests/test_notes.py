from __future__ import annotations

from datetime import UTC, datetime

import pytest

from minime.errors import InvalidReferenceError
from minime.notes import (
    NoteSource,
    build_note,
    derive_note_id,
    edit_note,
    parse_note,
    parse_note_id,
    render_note,
)

_T0 = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
_T1 = datetime(2026, 11, 28, 11, 0, tzinfo=UTC)


def test_build_note_derives_id_and_drops_duplicate_heading() -> None:
    note = build_note(
        "Kick-off ACME",
        "# Kick-off ACME\n\nDecisions.",
        tags=["ACME", "acme", " Meeting "],
        taken_ids={"kick-off-acme"},
        now=_T0,
    )

    assert note.id == "kick-off-acme-2"
    assert note.tags == ("acme", "meeting")
    assert note.body == "Decisions."


def test_render_then_parse_note_round_trips() -> None:
    note = build_note("Plan", "Body text.", tags=["x"], taken_ids=set(), now=_T0)

    parsed = parse_note(note.id, render_note(note), fallback_time=_T1)

    assert parsed == note


def test_render_note_metadata_has_no_empty_lists() -> None:
    text = render_note(build_note("Plan", "b", tags=[], taken_ids=set(), now=_T0))

    assert "kind: note" in text
    assert "    tags: []" not in text
    assert "\n# Plan\n\nb\n" in text


def test_parse_note_tolerates_hand_written_file_without_front_matter() -> None:
    note = parse_note("idea", "# My idea\n\nWritten in an editor.\n", fallback_time=_T0)

    assert (note.title, note.body, note.created) == ("My idea", "Written in an editor.", _T0)


def test_edit_note_keeps_omitted_fields_and_updates_time() -> None:
    note = build_note("Plan", "old", tags=["a"], taken_ids=set(), now=_T0)

    edited = edit_note(note, body="new", title=None, tags=None, now=_T1)

    assert (edited.id, edited.title, edited.tags, edited.body) == ("plan", "Plan", ("a",), "new")
    assert (edited.created, edited.updated) == (_T0, _T1)


@pytest.mark.parametrize(
    "reference",
    ["plan", "plan.md", "notes/plan.md", "qmd://notes/plan.md"],
    ids=["bare", "suffix", "store-path", "uri"],
)
def test_parse_note_id_accepts_common_forms(reference: str) -> None:
    assert parse_note_id(reference) == "plan"


@pytest.mark.parametrize(
    "reference",
    ["../config", "notes/../x.md", "Plan", "qmd://mirror/plan.md", "notes/sub/x.md", ""],
    ids=["dotdot", "nested-dotdot", "uppercase", "other-collection", "subfolder", "empty"],
)
def test_parse_note_id_rejects_anything_else(reference: str) -> None:
    with pytest.raises(InvalidReferenceError):
        parse_note_id(reference)


def test_derive_note_id_strips_path_characters_and_accents() -> None:
    assert derive_note_id("../../etc/passwd", taken_ids=set()) == "etc-passwd"
    assert derive_note_id("Café — résumé!", taken_ids=set()) == "cafe-resume"
    assert derive_note_id("???", taken_ids=set()) == "note"


def test_build_note_rejects_blank_title() -> None:
    with pytest.raises(InvalidReferenceError, match=r"title needs 1 to 200 characters"):
        build_note("  # ", "b", tags=[], taken_ids=set(), now=_T0)


def test_note_sources_round_trip_through_front_matter() -> None:
    sources = (
        NoteSource("qmd://mirror/inbox/Offerte.msg.md", "abc"),
        NoteSource("qmd://mirror/inbox/x.md"),
    )
    note = build_note("Offerte", "Body", tags=[], taken_ids=set(), now=_T0, sources=sources)

    parsed = parse_note(note.id, render_note(note), fallback_time=_T1)

    assert parsed.sources == sources


def test_build_note_keeps_one_source_per_uri() -> None:
    sources = [NoteSource("qmd://mirror/a.md", "old"), NoteSource("qmd://mirror/a.md", "new")]

    note = build_note("A", "", tags=[], taken_ids=set(), now=_T0, sources=sources)

    assert note.sources == (NoteSource("qmd://mirror/a.md", "new"),)


def test_parse_note_accepts_hand_written_source_strings_and_skips_junk() -> None:
    text = "---\ntitle: T\nsources:\n- qmd://mirror/a.md\n- 42\n- {other: x}\n---\n# T\n"

    note = parse_note("t", text, fallback_time=_T0)

    assert note.sources == (NoteSource("qmd://mirror/a.md"),)


def test_edit_note_without_sources_keeps_them() -> None:
    note = build_note(
        "A", "", tags=[], taken_ids=set(), now=_T0, sources=[NoteSource("qmd://mirror/a.md")]
    )

    edited = edit_note(note, body="New", title=None, tags=None, now=_T1)

    assert edited.sources == note.sources
