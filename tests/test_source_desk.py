"""Source changes are versioned and revertable, and removal never races an ingest."""

from __future__ import annotations

import threading
from pathlib import Path

from helpers import (
    FakeEmbedder,
    FakeSearch,
    build_data_folder,
    build_service,
    download_models,
    write_index_config,
)
from minime.config import Config, Source, write_config
from minime.ingest.convert import Converter
from minime.ingest.pipeline import run_ingest
from minime.jobs import JobRunner
from minime.service import Minime


def _docs(tmp_path: Path, name: str = "docs") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "a.txt").write_text("Alpha", encoding="utf-8")
    return folder


def _queued_service(tmp_path: Path) -> Minime:
    """A service whose jobs wait in the queue until the test starts the worker."""
    layout = build_data_folder(tmp_path)
    write_index_config(layout)
    download_models(tmp_path / "models")
    return Minime(
        layout,
        jobs=JobRunner(),
        search_backend=FakeSearch(),
        model_cache_dir=tmp_path / "models",
        build_embedder=lambda model, path: FakeEmbedder(),
    )


def _indexed(service: Minime, source: str = "docs") -> list[str]:
    return [record.rel_path for record in service.index.records(source)]


def test_add_source_is_a_change_and_revert_removes_it_again(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)

    added = service.add_source(str(folder), reason="index my docs", profile="claude")
    undone = service.revert(added["change_id"], profile="claude")

    change = service.history(limit=2)[1]
    assert (change["summary"], change["reason"], change["profile"]) == (
        "add_source: docs",
        "index my docs",
        "claude",
    )
    assert undone["sources"] == ["source 'docs' removed; its index entries are deleted"]
    assert service.load_config().sources == ()
    assert _indexed(service) == []
    assert (folder / "a.txt").read_text(encoding="utf-8") == "Alpha"


def test_remove_source_is_a_change_and_revert_adds_it_back_and_indexes_it(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)
    service.add_source(str(folder), include=["*.txt"], profile="claude")

    removed = service.remove_source("docs", reason="not needed", profile="claude")
    assert _indexed(service) == []
    undone = service.revert(removed["change_id"], profile="claude")

    assert undone["sources"] == ["source 'docs' added back; indexing it again"]
    restored = service.load_config().sources
    assert [(s.name, s.path, s.include) for s in restored] == [
        ("docs", folder.resolve(), ("*.txt",))
    ]
    assert _indexed(service) == ["a.txt"]


def test_removing_a_hand_configured_source_records_it_first_so_it_can_be_restored(
    tmp_path: Path,
) -> None:
    service = build_service(tmp_path)
    folder = _docs(tmp_path)
    write_config(Config(sources=(Source(name="docs", path=folder),)), layout=service.layout)

    removed = service.remove_source("docs", profile="claude")
    service.revert(removed["change_id"], profile="claude")

    summaries = [c["summary"] for c in service.history(limit=4)]
    assert summaries[1:3] == ["remove_source: docs", "record source: docs"]
    assert [s.name for s in service.load_config().sources] == ["docs"]


def test_revert_many_of_add_and_note_restores_both(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    added = service.add_source(str(_docs(tmp_path)), profile="claude")
    note = service.add_note("Docs", "About docs.", reason="test", profile="claude")

    undone = service.revert_many([added["change_id"], note["change_id"]], profile="claude")

    assert undone["sources"] == ["source 'docs' removed; its index entries are deleted"]
    assert service.load_config().sources == ()


def test_removal_waits_for_an_ingest_that_is_already_running(tmp_path: Path) -> None:
    """An ingest that read the config before the removal must not leave entries behind."""
    service = _queued_service(tmp_path)
    folder = _docs(tmp_path)
    write_config(Config(sources=(Source(name="docs", path=folder),)), layout=service.layout)
    snapshot = service.load_config()
    started, release = threading.Event(), threading.Event()

    def slow_ingest() -> str:
        started.set()
        release.wait(timeout=10)
        run_ingest(
            service.layout,
            snapshot,
            index=service.index,
            converter=Converter(snapshot.external_services),
        )
        return "ingested"

    service.jobs.start()
    try:
        service.jobs.submit("ingest:docs", slow_ingest)
        assert started.wait(timeout=10)
        service.remove_source("docs", profile="claude")
        release.set()
        assert service.jobs.wait_idle(timeout_s=30)
    finally:
        service.jobs.stop()

    assert _indexed(service) == []


def test_cleanup_keeps_the_entries_when_the_source_was_added_again_meanwhile(
    tmp_path: Path,
) -> None:
    service = _queued_service(tmp_path)
    folder = _docs(tmp_path)
    service.add_source(str(folder), profile="claude")
    service.remove_source("docs", profile="claude")
    service.add_source(str(folder), profile="claude")

    service.jobs.start()
    try:
        assert service.jobs.wait_idle(timeout_s=30)
    finally:
        service.jobs.stop()

    assert [s.name for s in service.load_config().sources] == ["docs"]
    assert _indexed(service) == ["a.txt"]
