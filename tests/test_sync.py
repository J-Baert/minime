from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from helpers import FakeEmbedder, build_service
from minime.config import SyncSettings
from minime.jobs import JobRunner
from minime.paths import DataLayout, build_layout
from minime.service import Minime
from minime.sync import Debouncer, Route, SyncManager, next_nightly_run, route_event

_CET = timezone(timedelta(hours=1))


def _layout(tmp_path: Path) -> DataLayout:
    return build_layout(tmp_path / "home" / "minime")


# --- routing -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("docs/a.docx", Route("source", "docs")),
        ("docs/sub/b.pdf", Route("source", "docs")),
        ("docs/.DS_Store", None),
        ("docs/~$plan.docx", None),
        ("docs/.cache/x.pdf", None),
        ("home/minime/store/notes/n.md", Route("store", "store")),
        ("home/minime/store/.git/index", None),
        ("home/minime/mirror/docs/a.docx.md", None),
        ("home/minime/state/manifest.json", None),
        ("home/other.txt", Route("source", "home")),
        ("elsewhere/x.txt", None),
    ],
    ids=[
        "source-file",
        "source-nested",
        "hidden",
        "office-lock",
        "hidden-folder",
        "store-note",
        "store-git",
        "own-mirror",
        "own-state",
        "source-containing-data-folder",
        "unwatched",
    ],
)
def test_route_event(tmp_path: Path, relative: str, expected: Route | None) -> None:
    sources = {"docs": tmp_path / "docs", "home": tmp_path / "home"}

    assert route_event(tmp_path / relative, layout=_layout(tmp_path), sources=sources) == expected


def test_route_event_allows_source_below_a_hidden_folder(tmp_path: Path) -> None:
    folder = tmp_path / ".hidden-parent" / "docs"

    route = route_event(folder / "a.txt", layout=_layout(tmp_path), sources={"docs": folder})

    assert route == Route("source", "docs")


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 11, 28, 1, 0, tzinfo=_CET), datetime(2026, 11, 28, 3, 0, tzinfo=_CET)),
        (datetime(2026, 11, 28, 3, 0, tzinfo=_CET), datetime(2026, 11, 29, 3, 0, tzinfo=_CET)),
        (datetime(2026, 11, 28, 22, 0, tzinfo=_CET), datetime(2026, 11, 29, 3, 0, tzinfo=_CET)),
    ],
    ids=["later-today", "exactly-now", "tomorrow"],
)
def test_next_nightly_run(now: datetime, expected: datetime) -> None:
    assert next_nightly_run(now, at="03:00") == expected


def test_debouncer_releases_key_only_after_quiet_period() -> None:
    debouncer = Debouncer(delay_s=2.0)
    debouncer.note("source:docs", at=10.0)
    debouncer.note("source:docs", at=11.5)

    assert debouncer.take_due(now=13.0) == []
    assert debouncer.take_due(now=13.5) == ["source:docs"]
    assert debouncer.take_due(now=20.0) == []


# --- manager with fakes (no real watcher) ---------------------------------------


class _FakeObserver:
    """Fake watchdog observer at our seam: records schedule/unschedule calls."""

    def __init__(self) -> None:
        self.watched: list[str] = []

    def schedule(self, handler: Any, path: str, *, recursive: bool) -> str:
        self.watched.append(path)
        return path

    def unschedule(self, watch: str) -> None:
        self.watched.remove(watch)

    def start(self) -> None:
        return

    def stop(self) -> None:
        return

    def join(self, timeout: float) -> None:
        return


class _Calls:
    def __init__(self) -> None:
        self.log: list[str] = []

    def hook(self, label: str) -> Callable[..., None]:
        return lambda *args: self.log.append(":".join([label, *map(str, args)]))


def _manager(
    tmp_path: Path,
    calls: _Calls,
    *,
    clock: list[float],
    watch: bool = True,
    sources: dict[str, Path] | None = None,
    observer: _FakeObserver | None = None,
) -> SyncManager:
    return SyncManager(
        _layout(tmp_path),
        settings=SyncSettings(watch=watch, debounce_s=1.0),
        load_sources=lambda: sources or {},
        on_source_changed=calls.hook("source"),
        on_store_changed=calls.hook("store"),
        on_full_rescan=calls.hook("rescan"),
        observer_factory=lambda: observer or _FakeObserver(),  # type: ignore[return-value]
        monotonic=lambda: clock[0],
    )


def test_start_queues_store_sync_and_full_rescan(tmp_path: Path) -> None:
    calls = _Calls()
    manager = _manager(tmp_path, calls, clock=[0.0], watch=False)

    manager.start()
    manager.stop()

    assert calls.log == ["store", "rescan"]


def test_start_watches_existing_sources_and_store(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    observer = _FakeObserver()
    manager = _manager(
        tmp_path,
        _Calls(),
        clock=[0.0],
        observer=observer,
        sources={"docs": docs, "gone": tmp_path / "unplugged-drive"},
    )

    manager.start()
    manager.stop()

    assert sorted(observer.watched) == sorted([str(docs), str(_layout(tmp_path).store)])


def test_burst_of_events_becomes_one_ingest_per_source(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    calls, clock = _Calls(), [0.0]
    manager = _manager(tmp_path, calls, clock=clock, sources={"docs": docs})
    manager.start()
    manager.stop()
    calls.log.clear()

    for name in ("a.docx", "a.docx", "b.pdf"):
        manager.handle_path(docs / name)
    manager.handle_path(_layout(tmp_path).store / "notes" / "n.md")
    manager.handle_path(_layout(tmp_path).mirror / "docs" / "a.docx.md")
    clock[0] = 0.5
    early = manager.flush_due()
    clock[0] = 1.5
    late = manager.flush_due()

    assert early == []
    assert late == ["source:docs", "store"]
    assert calls.log == ["source:docs", "store"]


def test_failing_callback_does_not_stop_the_manager(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    clock = [0.0]

    def boom(name: str) -> None:
        raise RuntimeError("source removed")

    manager = SyncManager(
        _layout(tmp_path),
        settings=SyncSettings(watch=False, debounce_s=1.0),
        load_sources=lambda: {"docs": docs},
        on_source_changed=boom,
        on_store_changed=lambda: None,
        on_full_rescan=lambda: None,
        monotonic=lambda: clock[0],
    )
    manager._sources = {"docs": docs}
    manager.handle_path(docs / "a.txt")
    clock[0] = 5.0

    assert manager.flush_due() == ["source:docs"]


# --- service hooks ----------------------------------------------------------------


def test_store_sync_commits_hand_edits_as_user_change(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    (service.layout.notes / "typed.md").write_text("# Typed by hand\n", encoding="utf-8")

    summary = service.store_sync_now()

    assert "user edits committed" in summary
    assert [(c["author"], c["paths"]) for c in service.history()] == [("user", ("notes/typed.md",))]
    assert "no hand edits" in service.store_sync_now()


# --- real watcher (slow) ------------------------------------------------------------


def _wait_for(condition: Callable[[], bool], *, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    tick = threading.Event()
    while time.monotonic() < deadline:
        if condition():
            return True
        tick.wait(0.1)
    return condition()


@pytest.mark.slow
def test_real_watcher_indexes_new_file_and_commits_hand_edit(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    jobs = JobRunner()
    service = Minime(
        service.layout,
        jobs=jobs,
        model_cache_dir=tmp_path / "models",
        build_embedder=lambda model, path: FakeEmbedder(),
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    service.add_source(str(docs))
    manager = SyncManager(
        service.layout,
        settings=SyncSettings(debounce_s=0.3),
        load_sources=service.source_folders,
        on_source_changed=service.schedule_ingest,
        on_store_changed=service.schedule_store_sync,
        on_full_rescan=service.schedule_ingest,
    )
    jobs.start()
    manager.start()
    try:
        jobs.wait_idle(timeout_s=15)
        (docs / "fresh.txt").write_text("Nieuw bestand", encoding="utf-8")
        (service.layout.notes / "typed.md").write_text("# Typed\n", encoding="utf-8")

        indexed = _wait_for(lambda: service.index.record("docs", "fresh.txt") is not None)
        committed = _wait_for(lambda: any(c["author"] == "user" for c in service.history()))
    finally:
        manager.stop()
        jobs.stop()

    assert indexed
    assert committed
