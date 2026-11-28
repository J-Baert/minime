from __future__ import annotations

from pathlib import Path

import pytest

from helpers import FakeSearch, build_service
from minime.errors import ConfigError, QmdError, SourceError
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


def test_search_hybrid_with_models_sends_lex_and_vec(tmp_path: Path) -> None:
    search = FakeSearch()
    service = build_service(tmp_path, search=search)

    results = service.search("plan", collection="notes", limit=3)

    assert results.mode == "hybrid"
    assert results.note == ""
    assert [h.uri for h in results.hits] == ["qmd://notes/plan.md", "qmd://skills/writing/SKILL.md"]
    assert [s["type"] for s in search.bodies[0]["searches"]] == ["lex", "vec"]
    assert search.bodies[0]["collections"] == ["notes"]


def test_search_hybrid_without_models_falls_back_to_keyword(tmp_path: Path) -> None:
    search = FakeSearch()
    service = build_service(tmp_path, search=search, models_ready=False)

    results = service.search("plan")

    assert results.mode == "keyword"
    assert "models missing" in results.note
    assert [s["type"] for s in search.bodies[0]["searches"]] == ["lex"]


def test_search_semantic_without_models_raises(tmp_path: Path) -> None:
    service = build_service(tmp_path, models_ready=False)

    with pytest.raises(QmdError, match=r"run `minime setup-models`"):
        service.search("plan", mode="semantic")


def test_search_without_backend_says_start_serve(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    bare = Minime(service.layout, jobs=JobRunner(inline=True))

    with pytest.raises(QmdError, match=r"minime serve"):
        bare.search("x")


def test_add_source_registers_and_ingests_then_remove_cleans_up(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)

    added = service.add_source(str(folder))
    listed = service.list_sources()
    removed = service.remove_source("docs")

    assert added == {
        "name": "docs",
        "path": str(folder.resolve()),
        "job": "ingest:docs",
        "queued": True,
    }
    assert listed[0]["files"] == 1
    assert listed[0]["by_status"] == {"ok": 1}
    assert removed == {"removed": "docs", "originals_touched": False}
    assert service.load_config().sources == ()
    assert not (service.layout.mirror / "docs").exists()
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
