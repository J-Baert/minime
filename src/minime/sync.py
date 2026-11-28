"""Keep the mirror and the index fresh: file watcher, startup rescan and nightly rescan.

- **Watcher:** every source folder and ``store/`` are watched. Events are routed to
  a source (or to the store) and debounced, so a burst of saves becomes one job.
  A changed source gets an incremental ingest (unchanged files cost one ``stat``);
  a changed store gets its hand edits committed and the index refreshed.
- **Startup:** a full ingest picks up whatever changed while minime was not running.
- **Nightly:** a full ingest at ``sync.nightly_at`` (local time) as a safety net for
  missed events.

Events inside minime's own data folder are ignored (a source may contain it, e.g.
the home folder), as are hidden files, Office lock files and ``store/.git``, so
minime never reacts to its own writes.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver, ObservedWatch

from minime.config import SyncSettings
from minime.paths import DataLayout

logger = logging.getLogger(__name__)

STORE_KEY = "store"
_TICK_S = 0.25
_RECONCILE_EVERY_S = 10.0
_OFFICE_LOCK_PREFIX = "~$"


@dataclass(frozen=True, slots=True)
class Route:
    """Where a file event belongs.

    Attributes:
        kind: ``source`` (a configured source folder) or ``store``.
        name: The source name; ``store`` for the store.
    """

    kind: Literal["source", "store"]
    name: str


def route_event(path: Path, *, layout: DataLayout, sources: Mapping[str, Path]) -> Route | None:
    """Decide which part of minime a changed path concerns. Pure.

    Args:
        path: Absolute path from a file event.
        layout: The data folder.
        sources: Source name to resolved source folder.

    Returns:
        The route, or ``None`` for events minime ignores.
    """
    if path.is_relative_to(layout.store):
        return None if _is_noise(path.relative_to(layout.store)) else Route("store", STORE_KEY)
    if path.is_relative_to(layout.root):
        return None
    for name, folder in sources.items():
        if path.is_relative_to(folder):
            return None if _is_noise(path.relative_to(folder)) else Route("source", name)
    return None


def _is_noise(relative: Path) -> bool:
    """Return whether a path below a watched folder is hidden or an Office lock file.

    Args:
        relative: Path relative to the watched folder.

    Returns:
        Whether events for it are ignored (this covers ``store/.git``).
    """
    return any(part.startswith((".", _OFFICE_LOCK_PREFIX)) for part in relative.parts)


def next_nightly_run(now: datetime, *, at: str) -> datetime:
    """Return the next time the nightly rescan should run. Pure.

    Args:
        now: Current local time (aware).
        at: ``HH:MM`` in local time.

    Returns:
        Today at ``at`` if that is still ahead, otherwise tomorrow.
    """
    hour, minute = (int(part) for part in at.split(":"))
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate > now else candidate + timedelta(days=1)


class Debouncer:
    """Collects keys and releases each once it has been quiet for ``delay_s``."""

    def __init__(self, *, delay_s: float) -> None:
        """Create an empty debouncer.

        Args:
            delay_s: Quiet time before a key is released.
        """
        self._delay_s = delay_s
        self._last_seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def note(self, key: str, *, at: float) -> None:
        """Record activity for a key.

        Args:
            key: What changed (a route key).
            at: Monotonic time of the event.
        """
        with self._lock:
            self._last_seen[key] = at

    def take_due(self, *, now: float) -> list[str]:
        """Remove and return the keys that have been quiet long enough.

        Args:
            now: Current monotonic time.

        Returns:
            Due keys, sorted.
        """
        with self._lock:
            due = sorted(k for k, t in self._last_seen.items() if now - t >= self._delay_s)
            for key in due:
                del self._last_seen[key]
        return due


class SyncManager:
    """Runs the watcher, the debouncer and the nightly timer for ``minime serve``."""

    def __init__(
        self,
        layout: DataLayout,
        *,
        settings: SyncSettings,
        load_sources: Callable[[], Mapping[str, Path]],
        on_source_changed: Callable[[str], object],
        on_store_changed: Callable[[], object],
        on_full_rescan: Callable[[], object],
        observer_factory: Callable[[], BaseObserver] = Observer,
        monotonic: Callable[[], float] | None = None,
        local_now: Callable[[], datetime] | None = None,
    ) -> None:
        """Wire the sync machinery to the actions it triggers.

        Args:
            layout: The data folder.
            settings: The ``sync`` section of the config.
            load_sources: Returns source name to resolved folder (re-read periodically).
            on_source_changed: Queues an ingest of one source.
            on_store_changed: Queues committing hand edits and reindexing.
            on_full_rescan: Queues a full ingest of every source.
            observer_factory: Builds the watchdog observer (FSEvents on macOS).
            monotonic: Monotonic clock; ``time.monotonic`` by default.
            local_now: Local wall clock for the nightly timer.
        """
        self._layout = layout
        self._settings = settings
        self._load_sources = load_sources
        self._on_source_changed = on_source_changed
        self._on_store_changed = on_store_changed
        self._on_full_rescan = on_full_rescan
        self._observer_factory = observer_factory
        self._monotonic = monotonic or time.monotonic
        self._local_now = local_now or (lambda: datetime.now().astimezone())
        self._debouncer = Debouncer(delay_s=settings.debounce_s)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._observer: BaseObserver | None = None
        self._watches: dict[Path, ObservedWatch] = {}
        self._sources: dict[str, Path] = {}

    def start(self) -> None:
        """Queue the startup rescan and start watching (if enabled) and the nightly timer."""
        self._on_store_changed()
        self._on_full_rescan()
        if self._settings.watch:
            self._observer = self._observer_factory()
            self._reconcile_watches()
            self._observer.start()
            self._spawn(self._debounce_loop, "minime-sync-debounce")
        self._spawn(self._nightly_loop, "minime-sync-nightly")

    def stop(self) -> None:
        """Stop watching and stop the timers."""
        self._stop.set()
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=5)
        for thread in self._threads:
            thread.join(timeout=5)

    def handle_path(self, path: Path) -> None:
        """Route one changed path and note it for debouncing.

        Args:
            path: Absolute path from a file event.
        """
        route = route_event(path, layout=self._layout, sources=self._sources)
        if route is not None:
            key = STORE_KEY if route.kind == "store" else f"source:{route.name}"
            self._debouncer.note(key, at=self._monotonic())

    def flush_due(self) -> list[str]:
        """Trigger the actions for every key that has been quiet long enough.

        Returns:
            The keys that were triggered.
        """
        due = self._debouncer.take_due(now=self._monotonic())
        for key in due:
            try:
                if key == STORE_KEY:
                    self._on_store_changed()
                else:
                    self._on_source_changed(key.removeprefix("source:"))
            except Exception:  # e.g. the source was removed meanwhile; keep watching
                logger.warning("Sync could not queue work for %s", key, exc_info=True)
        return due

    def _debounce_loop(self) -> None:
        """Release debounced events, and keep the watch list in line with the config."""
        last_reconcile = self._monotonic()
        while not self._stop.wait(_TICK_S):
            self.flush_due()
            if self._monotonic() - last_reconcile >= _RECONCILE_EVERY_S:
                self._reconcile_watches()
                last_reconcile = self._monotonic()

    def _nightly_loop(self) -> None:
        """Queue a full rescan every night at the configured local time."""
        while True:
            now = self._local_now()
            wait_s = (next_nightly_run(now, at=self._settings.nightly_at) - now).total_seconds()
            if self._stop.wait(wait_s):
                return
            logger.info("Sync nightly rescan queued")
            self._on_full_rescan()

    def _reconcile_watches(self) -> None:
        """Watch exactly the configured, existing source folders plus the store."""
        if self._observer is None:
            return
        try:
            self._sources = {
                name: folder for name, folder in self._load_sources().items() if folder.is_dir()
            }
        except Exception:  # config being edited by hand; keep the current watches
            logger.warning("Sync could not reload sources; keeping current watches", exc_info=True)
            return
        wanted = {self._layout.store, *self._sources.values()}
        for folder in set(self._watches) - wanted:
            self._observer.unschedule(self._watches.pop(folder))
        for folder in wanted - set(self._watches):
            handler = _Handler(self.handle_path)
            self._watches[folder] = self._observer.schedule(handler, str(folder), recursive=True)
            logger.info("Sync watching %s", folder)

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        """Start a daemon thread and remember it.

        Args:
            target: The thread body.
            name: Thread name.
        """
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)


class _Handler(FileSystemEventHandler):
    """Forwards every event's paths (source and, for moves, destination)."""

    def __init__(self, on_path: Callable[[Path], None]) -> None:
        """Remember where to send paths.

        Args:
            on_path: Receives each changed path.
        """
        self._on_path = on_path

    def on_any_event(self, event: FileSystemEvent) -> None:
        """Forward an event's paths, ignoring pure reads.

        Args:
            event: The watchdog event.
        """
        if event.event_type in {"opened", "closed_no_write"}:
            return
        for raw in (event.src_path, event.dest_path):
            if raw:
                text = raw.decode() if isinstance(raw, bytes) else raw
                self._on_path(Path(text))
