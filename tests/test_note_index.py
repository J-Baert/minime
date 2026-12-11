from pathlib import Path

from helpers import FakeSearch, build_service


def test_notes_search_uses_local_index_and_tracks_edits_and_deletes(tmp_path: Path) -> None:
    backend = FakeSearch()
    service = build_service(tmp_path, search=backend)
    path = service.layout.notes / "project.md"
    path.write_text("# Project\nA unique blueberry milestone", encoding="utf-8")
    service.reindex_now()

    hits = service.search("blueberry", mode="keyword", collection="notes").hits
    assert [hit.uri for hit in hits] == ["qmd://notes/project.md"]
    assert "blueberry" in hits[0].snippet
    assert backend.bodies == []

    path.write_text("# Project\nA unique strawberry milestone", encoding="utf-8")
    service.reindex_now()
    assert not service.search("blueberry", mode="keyword", collection="notes").hits
    assert service.search("strawberry", mode="keyword", collection="notes").hits

    path.unlink()
    service.reindex_now()
    assert not service.search("strawberry", mode="keyword", collection="notes").hits


def test_empty_notes_do_not_query_qmd(tmp_path: Path) -> None:
    backend = FakeSearch()
    service = build_service(tmp_path, search=backend)
    assert not service.search("anything", collection="notes").hits
    assert backend.bodies == []


def test_nested_notes_remain_searchable(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = service.layout.notes / "project"
    folder.mkdir()
    (folder / "plan.md").write_text("# Plan\nblueberry", encoding="utf-8")
    service.reindex_now()
    hits = service.search("blueberry", mode="keyword", collection="notes").hits
    assert [hit.uri for hit in hits] == ["qmd://notes/project/plan.md"]


def test_agent_note_changes_and_revert_refresh_search(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    service.add_note("Plan", "blueberry milestone", reason="test", profile="claude")
    assert service.search("blueberry", mode="keyword", collection="notes").hits

    change = service.edit_note(
        "plan", content="strawberry milestone", reason="test", profile="claude"
    )
    assert not service.search("blueberry", mode="keyword", collection="notes").hits
    assert service.search("strawberry", mode="keyword", collection="notes").hits

    service.revert(change["change_id"], reason="test", profile="claude")
    assert service.search("blueberry", mode="keyword", collection="notes").hits
    assert not service.search("strawberry", mode="keyword", collection="notes").hits
