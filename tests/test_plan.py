from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from minime.ingest.manifest import ManifestEntry
from minime.ingest.plan import plan_source
from minime.ingest.vocabulary import SourceFile


def _file(rel: str, *, size: int = 10, mtime_ns: int = 1) -> SourceFile:
    return SourceFile(
        rel_path=PurePosixPath(rel), abs_path=Path("/src") / rel, size=size, mtime_ns=mtime_ns
    )


def _entry(*, size: int = 10, mtime_ns: int = 1, fingerprint: str = "fp") -> ManifestEntry:
    return ManifestEntry(
        source_hash="sha256:abc",
        size=size,
        mtime_ns=mtime_ns,
        fingerprint=fingerprint,
        status="ok",
        mirror_path="docs/x.md",
        converted_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _fingerprint(_: PurePosixPath) -> str:
    return "fp"


def test_plan_source_splits_new_changed_unchanged_and_deleted() -> None:
    files = [_file("new.txt"), _file("same.txt"), _file("grown.txt", size=11)]
    entries = {"same.txt": _entry(), "grown.txt": _entry(), "gone.txt": _entry()}

    plan = plan_source(files, entries, build_fingerprint=_fingerprint)

    assert [f.rel_path.as_posix() for f in plan.candidates] == ["new.txt", "grown.txt"]
    assert [f.rel_path.as_posix() for f in plan.unchanged] == ["same.txt"]
    assert plan.deleted == ("gone.txt",)


def test_plan_source_with_new_mtime_makes_candidate() -> None:
    plan = plan_source(
        [_file("a.txt", mtime_ns=2)], {"a.txt": _entry()}, build_fingerprint=_fingerprint
    )

    assert len(plan.candidates) == 1


def test_plan_source_with_changed_fingerprint_makes_candidate() -> None:
    entries = {"a.txt": _entry(fingerprint="markitdown 0.1.8")}

    plan = plan_source([_file("a.txt")], entries, build_fingerprint=_fingerprint)

    assert len(plan.candidates) == 1


def test_plan_source_with_force_makes_everything_a_candidate() -> None:
    plan = plan_source(
        [_file("a.txt")], {"a.txt": _entry()}, build_fingerprint=_fingerprint, force=True
    )

    assert len(plan.candidates) == 1
    assert plan.unchanged == ()


def test_plan_source_counts_are_conserved() -> None:
    files = [_file(f"{i}.txt", size=i) for i in range(6)]
    entries = {f"{i}.txt": _entry(size=i) for i in range(0, 9, 2)}

    plan = plan_source(files, entries, build_fingerprint=_fingerprint)

    assert len(plan.candidates) + len(plan.unchanged) == len(files)
    assert set(plan.deleted) == set(entries) - {f.rel_path.as_posix() for f in files}
