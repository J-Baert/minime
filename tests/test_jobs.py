from __future__ import annotations

import threading

from minime.jobs import JobRunner


def test_inline_runner_runs_job_immediately_and_records_it() -> None:
    runner = JobRunner(inline=True)

    assert runner.submit("a", lambda: "done") is True
    assert runner.snapshot()["recent"][0]["summary"] == "done"  # type: ignore[index]


def test_failing_job_is_recorded_and_runner_keeps_working() -> None:
    runner = JobRunner(inline=True)

    def boom() -> str:
        raise RuntimeError("disk full")

    runner.submit("bad", boom)
    runner.submit("good", lambda: "ok")

    recent = runner.snapshot()["recent"]
    assert [(r["key"], r["ok"]) for r in recent] == [("good", True), ("bad", False)]  # type: ignore[index]
    assert recent[1]["summary"] == "RuntimeError: disk full"  # type: ignore[index]


def test_threaded_runner_collapses_waiting_duplicates() -> None:
    runner = JobRunner()
    runner.start()
    gate = threading.Event()
    runs: list[str] = []

    def blocker() -> str:
        gate.wait(timeout=10)
        return "blocked"

    def counted() -> str:
        runs.append("x")
        return "counted"

    try:
        runner.submit("block", blocker)
        first = runner.submit("ingest", counted)
        second = runner.submit("ingest", counted)
        gate.set()
        assert runner.wait_idle(timeout_s=10)
    finally:
        runner.stop()

    assert (first, second) == (True, False)
    assert runs == ["x"]
