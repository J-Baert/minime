from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from minime.errors import ManifestError, PathGuardError
from minime.ingest.manifest import Manifest, ManifestEntry, load_manifest, save_manifest
from minime.paths import DataLayout, build_layout


def _layout(tmp_path: Path) -> DataLayout:
    layout = build_layout(tmp_path / "minime")
    layout.state.mkdir(parents=True)
    return layout


def _entry() -> ManifestEntry:
    return ManifestEntry(
        source_hash="sha256:abc",
        size=3,
        mtime_ns=1,
        fingerprint="fp",
        status="ok",
        mirror_path="docs/a.txt.md",
        converted_at=datetime(2026, 11, 28, tzinfo=UTC),
    )


def test_load_manifest_when_missing_returns_empty(tmp_path: Path) -> None:
    assert load_manifest(tmp_path / "manifest.json") == Manifest()


def test_save_then_load_manifest_round_trips(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    manifest = Manifest().with_source("docs", {"a.txt": _entry()})

    save_manifest(manifest, layout=layout)

    assert load_manifest(layout.manifest_file) == manifest


def test_load_manifest_when_corrupt_raises_with_hint(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ManifestError, match=r"Delete it to rebuild the mirror"):
        load_manifest(path)


def test_without_source_drops_only_that_source() -> None:
    manifest = Manifest().with_source("a", {"x": _entry()}).with_source("b", {"y": _entry()})

    assert set(manifest.without_source("a").sources) == {"b"}


def test_save_manifest_refuses_state_symlinked_outside(tmp_path: Path) -> None:
    layout = build_layout(tmp_path / "minime")
    layout.root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    layout.state.symlink_to(outside)

    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        save_manifest(Manifest(), layout=build_layout(layout.root))
    assert list(outside.iterdir()) == []
