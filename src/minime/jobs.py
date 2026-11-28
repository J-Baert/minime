"""One background worker that runs ingest and index jobs in order, one at a time.

Jobs are keyed: submitting a key that is already waiting is a no-op, so a burst of
file events or repeated tool calls collapses into one run. Running every job on
one thread also serialises all mirror and index writes.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

_HISTORY_SIZE = 20
_STOP = "__stop__"


@dataclass(frozen=True, slots=True)
class JobRecord:
    """One finished job.

    Attributes:
        key: The job's key, e.g. ``"ingest:docs"``.
        started_at: When it started (aware).
        finished_at: When it finished (aware).
        ok: Whether it completed without an exception.
        summary: The job's own summary, or the error message.
    """

    key: str
    started_at: datetime
    finished_at: datetime
    ok: bool
    summary: str


class JobRunner:
    """Runs submitted jobs on one worker thread, or inline when ``inline`` is set."""

    def __init__(
        self, *, inline: bool = False, clock: Callable[[], datetime] | None = None
    ) -> None:
        """Create a runner; call ``start`` before submitting (unless inline).

        Args:
            inline: Run each job synchronously inside ``submit`` (tests, CLI).
            clock: Returns the current aware time; UTC now by default.
        """
        self._inline = inline
        self._clock = clock or (lambda: datetime.now(UTC))
        self._queue: queue.Queue[str] = queue.Queue()
        self._pending: dict[str, Callable[[], str]] = {}
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._running: str | None = None
        self._history: deque[JobRecord] = deque(maxlen=_HISTORY_SIZE)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the worker thread (no-op when inline or already started)."""
        if self._inline or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._work, name="minime-jobs", daemon=True)
        self._thread.start()

    def stop(self, *, timeout_s: float = 30.0) -> None:
        """Let the current job finish, drop waiting jobs, and stop the worker.

        Args:
            timeout_s: How long to wait for the running job.
        """
        if self._thread is None:
            return
        with self._lock:
            self._pending.clear()
        self._queue.put(_STOP)
        self._thread.join(timeout=timeout_s)
        self._thread = None

    def submit(self, key: str, job: Callable[[], str]) -> bool:
        """Queue a job unless one with the same key is already waiting.

        Args:
            key: Identifies the job; equal keys are collapsed while waiting.
            job: Does the work and returns a one-line summary.

        Returns:
            Whether the job was queued (``False`` if an equal one was waiting).
        """
        if self._inline:
            self._run(key, job)
            return True
        with self._lock:
            if key in self._pending:
                return False
            self._pending[key] = job
        self._queue.put(key)
        return True

    def wait_idle(self, *, timeout_s: float = 30.0) -> bool:
        """Block until no job is running or waiting.

        Args:
            timeout_s: Maximum time to wait.

        Returns:
            Whether the runner became idle in time.
        """
        with self._idle:
            return self._idle.wait_for(
                lambda: self._running is None and not self._pending, timeout=timeout_s
            )

    def snapshot(self) -> dict[str, object]:
        """Return the running job, waiting jobs and recent results.

        Returns:
            A JSON-ready summary for ``status``.
        """
        with self._lock:
            return {
                "running": self._running,
                "pending": sorted(self._pending),
                "recent": [
                    {
                        "key": record.key,
                        "finished_at": record.finished_at.isoformat(timespec="seconds"),
                        "ok": record.ok,
                        "summary": record.summary,
                    }
                    for record in reversed(self._history)
                ],
            }

    def _work(self) -> None:
        """Take jobs off the queue until the stop marker arrives."""
        while True:
            key = self._queue.get()
            if key == _STOP:
                return
            with self._lock:
                job = self._pending.pop(key, None)
                if job is not None:
                    self._running = key
            if job is not None:
                self._run(key, job)
            with self._idle:
                self._running = None
                self._idle.notify_all()

    def _run(self, key: str, job: Callable[[], str]) -> None:
        """Run one job and record its outcome; an exception never kills the worker.

        Args:
            key: The job's key.
            job: The job.
        """
        started_at = self._clock()
        try:
            summary, ok = job(), True
        except Exception as exc:  # worker boundary: record the failure, keep serving
            logger.exception("Job %s failed", key)
            summary, ok = f"{type(exc).__name__}: {exc}", False
        else:
            logger.info("Job %s done: %s", key, summary)
        record = JobRecord(
            key=key, started_at=started_at, finished_at=self._clock(), ok=ok, summary=summary
        )
        with self._lock:
            self._history.append(record)
