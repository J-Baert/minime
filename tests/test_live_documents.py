"""Source documents end to end: indexed without copies, read live, checked for broken links."""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import pytest
import yaml

from helpers import FakeSearch, build_service
from minime import cli
from minime.docindex.chunking import split_spans
from minime.errors import DocumentNotFoundError
from minime.service import Minime


def _service_with_docs(tmp_path: Path, files: dict[str, str] | None = None) -> tuple[Minime, Path]:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    for name, text in (
        files or {"plan.txt": "De migratie start in maart.", "b.txt": "Budget"}
    ).items():
        (folder / name).write_text(text, encoding="utf-8")
    service.add_source(str(folder))
    return service, folder


def _front(content: str) -> dict[str, object]:
    return yaml.safe_load(content.split("---\n", 2)[1])


# --- get reads the original live ----------------------------------------------


def test_get_converts_the_original_live(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)

    document = service.get("qmd://mirror/docs/plan.txt.md")

    front = _front(document.content)
    assert front["source_path"] == str(folder.resolve() / "plan.txt")
    assert front["read_live"] is True
    assert "stale" not in front
    assert "De migratie start in maart." in document.content
    assert not service.layout.mirror.exists()


def test_get_of_a_changed_original_returns_it_marked_stale_and_reindexes(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "plan.txt").write_text("De migratie is uitgesteld tot juni.", encoding="utf-8")

    document = service.get("qmd://mirror/docs/plan.txt.md")

    assert _front(document.content)["stale"] is True
    assert "uitgesteld tot juni" in document.content
    assert [
        h.path for h in service.search("uitgesteld", mode="keyword", collection="mirror").hits
    ] == ["docs/plan.txt.md"]


def test_get_of_a_deleted_original_says_so_and_points_to_check(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "plan.txt").unlink()

    with pytest.raises(DocumentNotFoundError, match=r"is missing.*Run `check`"):
        service.get("qmd://mirror/docs/plan.txt.md")


def test_get_of_an_unindexed_document_is_not_found(tmp_path: Path) -> None:
    service, _ = _service_with_docs(tmp_path)

    with pytest.raises(DocumentNotFoundError, match=r"No indexed source document"):
        service.get("qmd://mirror/docs/nope.txt.md")


# --- search over documents, notes and skills --------------------------------


def test_document_search_needs_no_qmd_and_gives_live_snippets(tmp_path: Path) -> None:
    service, _ = _service_with_docs(tmp_path)

    results = service.search("migratie", mode="hybrid", collection="mirror")

    assert results.hits[0].uri == "qmd://mirror/docs/plan.txt.md"
    assert "migratie start in maart" in results.hits[0].snippet
    assert results.hits[0].title == "plan.txt"


def test_snippet_of_a_changed_original_is_withheld(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "plan.txt").write_text("De migratie, nu anders verwoord en langer.", encoding="utf-8")

    hit = service.search("migratie", mode="keyword", collection="mirror").hits[0]

    assert hit.snippet == "[original changed since indexing; reindex pending]"


def test_search_without_collection_fuses_documents_with_notes_and_skills(tmp_path: Path) -> None:
    search = FakeSearch()
    service = build_service(tmp_path, search=search)
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "plan.txt").write_text("Plan voor de migratie.", encoding="utf-8")
    service.add_source(str(folder))

    results = service.search("plan", mode="keyword")

    uris = [h.uri for h in results.hits]
    assert set(uris) == {
        "qmd://mirror/docs/plan.txt.md",
        "qmd://notes/plan.md",
        "qmd://skills/writing/SKILL.md",
    }
    assert search.bodies[0]["collections"] == ["notes", "skills"]


# --- check: broken links -----------------------------------------------------


def test_check_removes_entries_of_deleted_and_unreadable_originals(tmp_path: Path) -> None:
    service, folder = _service_with_docs(
        tmp_path, {"keep.txt": "blijft", "gone.txt": "weg", "locked.txt": "op slot"}
    )
    (folder / "gone.txt").unlink()
    (folder / "locked.txt").chmod(0o000)
    try:
        report = service.check_now()
    finally:
        (folder / "locked.txt").chmod(0o600)

    (docs,) = report.sources
    assert sorted(docs.removed) == [("gone.txt", "missing"), ("locked.txt", "unreadable")]
    assert [r.rel_path for r in service.index.records("docs")] == ["keep.txt"]
    assert sorted(p.name for p in folder.iterdir()) == ["keep.txt", "locked.txt"]


def test_check_reports_changed_originals_without_removing_them(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "b.txt").write_text("Budget, herzien", encoding="utf-8")

    report = service.check_now()

    assert report.sources[0].changed == ("b.txt",)
    assert report.needs_ingest == ("docs",)
    assert len(service.index.records("docs")) == 2


def test_offline_source_is_kept_and_flagged_until_pruned_on_request(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    shutil.rmtree(folder)

    report = service.check_now()
    warnings = service.status()["warnings"]
    pruned = service.check_now(prune_offline=True)

    assert [s.name for s in report.offline] == ["docs"]
    assert len(warnings) == 1
    assert "Source 'docs' is offline" in warnings[0]
    assert pruned.sources[0].offline_pruned is True
    assert service.index.records("docs") == ()
    assert service.status()["warnings"] == []


def test_full_ingest_runs_the_check_first(tmp_path: Path) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "b.txt").unlink()

    summary = service.ingest_now()

    assert summary.startswith("check: docs: 2 checked, 1 removed")
    assert [r.rel_path for r in service.index.records("docs")] == ["plan.txt"]


def test_cli_check_prints_removed_entries_and_flags_offline_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service, folder = _service_with_docs(tmp_path)
    (folder / "b.txt").unlink()

    code = cli.main(["check", "--root", str(service.layout.root)])
    out = capsys.readouterr().out
    shutil.rmtree(folder)
    offline_code = cli.main(["check", "--root", str(service.layout.root)])
    offline_out = capsys.readouterr().out

    assert code == cli.EXIT_OK
    assert "removed  b.txt (missing)" in out
    assert offline_code == cli.EXIT_ERROR
    assert "FOLDER MISSING, 1 entries kept" in offline_out


def test_snippet_never_repeats_an_external_service_call(tmp_path: Path) -> None:
    service, _ = _service_with_docs(tmp_path)
    record = service.index.record("docs", "plan.txt")
    assert record is not None
    service.index.put(
        dataclasses.replace(record, external_services=("audio_transcription",)),
        name="plan txt",
        text="De migratie start in maart.",
        spans=split_spans("De migratie start in maart."),
    )

    hit = service.search("migratie", mode="keyword", collection="mirror").hits[0]

    assert hit.snippet.startswith("[converted by an external service")
    assert not service.layout.external_calls_log.exists()
