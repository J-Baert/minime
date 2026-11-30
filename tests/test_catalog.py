"""Catalog: which documents have notes, which notes rest on changed originals."""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers import FakeSearch, build_service
from minime.errors import ConfigError, DocumentNotFoundError, InvalidReferenceError
from minime.service import Minime


def _service_with_inbox(tmp_path: Path, files: dict[str, str]) -> tuple[Minime, Path]:
    service = build_service(tmp_path)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for name, text in files.items():
        (inbox / name).write_text(text, encoding="utf-8")
    service.add_source(str(inbox), name="inbox")
    return service, inbox


def _note_from(service: Minime, uri: str, title: str = "Note") -> str:
    return str(
        service.add_note(title, "Body", sources=[uri], reason="test", profile="claude")["id"]
    )


def test_list_documents_shows_which_documents_have_notes(tmp_path: Path) -> None:
    service, _ = _service_with_inbox(tmp_path, {"a.txt": "Alpha", "b.txt": "Beta"})
    note_id = _note_from(service, "qmd://mirror/inbox/a.txt.md")

    listing = service.list_documents(source="inbox")
    unprocessed = service.list_documents(source="inbox", without_notes=True)

    assert listing["total"] == 2
    assert [(d["path"], d["notes"]) for d in listing["documents"]] == [
        ("a.txt", [{"id": note_id, "state": "current"}]),
        ("b.txt", []),
    ]
    assert [d["uri"] for d in unprocessed["documents"]] == ["qmd://mirror/inbox/b.txt.md"]


def test_changed_original_makes_note_stale_until_sources_are_passed_again(
    tmp_path: Path,
) -> None:
    service, inbox = _service_with_inbox(tmp_path, {"a.txt": "Alpha"})
    note_id = _note_from(service, "qmd://mirror/inbox/a.txt.md")
    (inbox / "a.txt").write_text("Alpha, revised", encoding="utf-8")
    service.ingest_now()

    stale = service.list_notes(stale_only=True)
    service.edit_note(
        note_id,
        content="Revised",
        sources=["qmd://mirror/inbox/a.txt.md"],
        reason="refresh",
        profile="claude",
    )

    assert [(n["id"], n["sources"]) for n in stale["notes"]] == [
        (note_id, [{"uri": "qmd://mirror/inbox/a.txt.md", "state": "changed"}])
    ]
    assert service.list_notes(stale_only=True)["total"] == 0


def test_deleted_original_marks_note_source_missing(tmp_path: Path) -> None:
    service, inbox = _service_with_inbox(tmp_path, {"a.txt": "Alpha"})
    _note_from(service, "qmd://mirror/inbox/a.txt.md")
    (inbox / "a.txt").unlink()
    service.ingest_now()

    notes = service.list_notes()["notes"]

    assert notes[0]["sources"][0]["state"] == "missing"
    assert notes[0]["stale"] is True


def test_percent_encoded_source_uri_is_stored_canonically(tmp_path: Path) -> None:
    service, _ = _service_with_inbox(tmp_path, {"Plan X.txt": "Plan"})

    note_id = _note_from(service, "qmd://mirror/inbox/Plan%20X.txt.md")

    assert service.list_notes()["notes"][0]["sources"] == [
        {"uri": "qmd://mirror/inbox/Plan X.txt.md", "state": "current"}
    ]
    assert service.list_documents()["documents"][0]["notes"][0]["id"] == note_id


@pytest.mark.parametrize(
    ("uri", "error", "match"),
    [
        ("qmd://notes/other.md", InvalidReferenceError, r"must be source documents"),
        ("qmd://mirror/inbox/nope.md", DocumentNotFoundError, r"No indexed source document"),
        ("qmd://mirror/../config.yaml", InvalidReferenceError, r"invalid path"),
    ],
    ids=["not-a-document", "missing", "traversal"],
)
def test_add_note_rejects_bad_sources(
    tmp_path: Path, uri: str, error: type[Exception], match: str
) -> None:
    service, _ = _service_with_inbox(tmp_path, {"a.txt": "Alpha"})

    with pytest.raises(error, match=match):
        service.add_note("N", "Body", sources=[uri], reason="test", profile="claude")

    assert service.list_notes()["total"] == 0


def test_list_notes_filters_by_tag_and_pages(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    for idx in range(3):
        service.add_note(f"N{idx}", "x", tags=["acme"], reason="t", profile="claude")
    service.add_note("Other", "x", tags=["beta"], reason="t", profile="claude")

    page = service.list_notes(tag="ACME", limit=2, offset=1)

    assert page["total"] == 3
    assert [n["id"] for n in page["notes"]] == ["n1", "n2"]


def test_list_documents_with_unknown_source_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"No source named 'nope'"):
        build_service(tmp_path).list_documents(source="nope")


def test_find_similar_notes_leaves_out_the_note_itself(tmp_path: Path) -> None:
    hits = [
        {"file": "qmd://notes/plan.md", "title": "Plan", "score": 1.0, "snippet": ""},
        {"file": "qmd://notes/plan-2.md", "title": "Plan", "score": 0.9, "snippet": ""},
    ]
    search = FakeSearch(hits)
    service = build_service(tmp_path, search=search)
    service.add_note("Plan", "Migration plan", reason="t", profile="claude")

    result = service.find_similar_notes("plan")

    assert result["mode"] == "semantic"
    assert [hit["uri"] for hit in result["similar"]] == ["qmd://notes/plan-2.md"]
    assert search.bodies[0]["collections"] == ["notes"]
    assert search.bodies[0]["searches"][0]["query"] == "Plan Migration plan"
