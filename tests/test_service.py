from __future__ import annotations

import os
from pathlib import Path
from threading import Barrier

import pytest

from helpers import FakeSearch, build_service
from minime.errors import (
    ConfigError,
    DocumentNotFoundError,
    InvalidReferenceError,
    PathGuardError,
    QmdError,
    SourceError,
)
from minime.jobs import JobRunner
from minime.paths import build_layout
from minime.service import Minime


def _docs(tmp_path: Path) -> Path:
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.txt").write_text("Alpha", encoding="utf-8")
    return folder


def test_service_requires_initialised_data_folder(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"run `minime init`"):
        Minime(build_layout(tmp_path / "nope"), jobs=JobRunner(inline=True))


def test_search_skills_hybrid_uses_local_index(tmp_path: Path) -> None:
    search = FakeSearch()
    service = build_service(tmp_path, search=search)
    service.skills.create(
        "planning", description="plan work", content="Make a plan", reason="test", profile="claude"
    )

    results = service.search("plan", collection="skills", limit=3)

    assert results.mode == "hybrid"
    assert results.note == ""
    assert [h.uri for h in results.hits] == ["qmd://skills/planning/SKILL.md"]
    assert search.bodies == []


def test_search_hybrid_without_models_falls_back_to_keyword(tmp_path: Path) -> None:
    search = FakeSearch()
    service = build_service(tmp_path, search=search, models_ready=False)

    results = service.search("plan")

    assert results.mode == "keyword"
    assert "models missing" in results.note
    assert search.bodies == []


def test_search_runs_document_and_store_queries_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = build_service(tmp_path)
    barrier = Barrier(2, timeout=5)

    def documents(*args: object, **kwargs: object) -> tuple[()]:
        barrier.wait()
        return ()

    def store(*args: object, **kwargs: object) -> tuple[()]:
        barrier.wait()
        return ()

    monkeypatch.setattr(service.documents, "search", documents)
    monkeypatch.setattr(service, "_search_store", store)
    assert service.search("plan", mode="keyword").hits == ()


def test_search_sorts_recent_files_within_relevance_buckets(tmp_path: Path) -> None:
    hits = [{"file": f"notes/{i}.md", "score": 1 - i / 10} for i in range(6)]
    service = build_service(tmp_path, search=FakeSearch(results=hits))
    for i in range(6):
        path = service.layout.notes / f"{i}.md"
        path.write_text("test", encoding="utf-8")
        os.utime(path, (1000 + i, 1000 + i))

    service.reindex_now()

    results = service.search("test", mode="keyword", collection="notes")

    assert [hit.relevance_bucket for hit in results.hits] == [1, 1, 1, 1, 1, 2]
    assert [hit.modified_at for hit in results.hits[:5]] == sorted(
        [hit.modified_at for hit in results.hits[:5]], reverse=True
    )
    assert all(hit.modified_at for hit in results.hits)


def test_search_semantic_without_models_raises(tmp_path: Path) -> None:
    service = build_service(tmp_path, models_ready=False)

    with pytest.raises(QmdError, match=r"run `minime setup-models`"):
        service.search("plan", mode="semantic")


def test_search_without_backend_uses_local_index(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    bare = Minime(service.layout, jobs=JobRunner(inline=True))

    assert bare.search("x", mode="keyword", collection="skills").hits == ()


def test_add_source_registers_and_ingests_then_remove_cleans_up(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)

    added = service.add_source(str(folder))
    listed = service.list_sources()
    removed = service.remove_source("docs")

    assert added == {
        "change_id": added["change_id"],
        "name": "docs",
        "path": str(folder.resolve()),
        "job": "ingest:docs",
        "queued": True,
    }
    assert listed[0]["files"] == 1
    assert listed[0]["by_status"] == {"ok": 1}
    assert removed == {
        "change_id": removed["change_id"],
        "removed": "docs",
        "originals_touched": False,
    }
    assert service.load_config().sources == ()
    assert service.index.records("docs") == ()
    assert (folder / "a.txt").read_text(encoding="utf-8") == "Alpha"


def test_add_source_twice_raises(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)
    service.add_source(str(folder))

    with pytest.raises(SourceError, match=r"already source 'docs'"):
        service.add_source(str(folder), name="other")


def test_schedule_ingest_unknown_source_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"No source named 'x'"):
        build_service(tmp_path).schedule_ingest("x")


def test_get_and_multi_get_read_documents_and_report_errors(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    (service.layout.notes / "plan.md").write_text("# Plan\n", encoding="utf-8")

    documents = service.multi_get(["qmd://notes/plan.md", "notes/missing.md", "../x"])

    assert service.get("notes/plan.md").content == "# Plan\n"
    assert documents[0]["content"] == "# Plan\n"
    assert "No document" in documents[1]["error"]
    assert "must start with one of" in documents[2]["error"]


def test_multi_get_limits_batch_size(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"at most 20 references, got 21"):
        build_service(tmp_path).multi_get(["notes/a.md"] * 21)


def test_multi_get_reads_concurrently_and_preserves_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from minime.search import Document

    service = build_service(tmp_path)
    barrier = Barrier(2, timeout=5)
    calls: list[str] = []

    def get(reference: str, *, profile: str | None = None) -> Document:
        calls.append(reference)
        barrier.wait()
        if reference == "missing":
            raise DocumentNotFoundError("missing document")
        return Document(uri=reference, collection="notes", path=reference, content="content")

    monkeypatch.setattr(service, "get", get)
    results = service.multi_get(["first", "missing", "first"])
    assert [result["uri"] for result in results] == ["first", "missing", "first"]
    assert results[1]["error"] == "missing document"
    assert sorted(calls) == ["first", "missing"]


def test_status_reports_sources_search_and_external_services(tmp_path: Path) -> None:
    service = build_service(tmp_path, search=FakeSearch(healthy=False))

    status = service.status()

    assert status["data_folder"] == str(service.layout.root)
    assert status["search"]["daemon_up"] is False
    assert status["search"]["models_ready"] is True
    assert status["search"]["remote_models"] == []
    assert status["external_services"] == {
        "enabled": [],
        "calls_logged": 0,
        "log": str(service.layout.external_calls_log),
    }


# --- notes and versioning (phase 3) -------------------------------------------


def test_note_lifecycle_add_edit_delete_revert(tmp_path: Path) -> None:
    service = build_service(tmp_path)

    added = service.add_note(
        "Kick-off ACME", "Decisions.", tags=["acme"], reason="meeting", profile="claude"
    )
    edited = service.edit_note(
        added["id"], content="Decisions, revised.", reason="fix", profile="claude"
    )
    deleted = service.delete_note(added["uri"], reason="obsolete", profile="claude")
    service.revert(deleted["change_id"], reason="still needed", profile="claude")

    note = service.get("qmd://notes/kick-off-acme.md").content
    assert added["uri"] == "qmd://notes/kick-off-acme.md"
    assert "Decisions, revised." in note
    assert [c["summary"] for c in service.history()] == [
        "revert: delete_note: kick-off-acme",
        "delete_note: kick-off-acme",
        "edit_note: kick-off-acme",
        "add_note: Kick-off ACME",
    ]
    assert {c["change_id"] for c in service.history()} >= {added["change_id"], edited["change_id"]}


def test_edit_unknown_note_raises_and_commits_nothing(tmp_path: Path) -> None:
    service = build_service(tmp_path)

    with pytest.raises(DocumentNotFoundError, match=r"No note with id 'nope'"):
        service.edit_note("nope", content="x", reason="r", profile="claude")
    assert service.history() == []


def test_note_writes_cannot_leave_the_notes_folder(tmp_path: Path) -> None:
    service = build_service(tmp_path)

    with pytest.raises(InvalidReferenceError):
        service.edit_note("../../config", content="x", reason="r", profile="claude")
    with pytest.raises(InvalidReferenceError):
        service.delete_note("qmd://mirror/docs/a.txt.md", reason="r", profile="claude")
    added = service.add_note("../../etc/passwd", "x", reason="r", profile="claude")

    assert added["id"] == "etc-passwd"
    assert (service.layout.notes / "etc-passwd.md").is_file()


def test_notes_folder_symlinked_outside_is_refused(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    service.layout.notes.rmdir()
    service.layout.notes.symlink_to(outside)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        service.add_note("Plan", "x", reason="r", profile="claude")
    assert list(outside.iterdir()) == []
