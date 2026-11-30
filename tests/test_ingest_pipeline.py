"""Ingest pipeline behaviour through ``run_ingest``, on real files in ``tmp_path``.

Fast tests use small text files with real markitdown and a fake embedder. The
``slow`` tests run the synthetic mixed sample set in ``tests/data/samples``.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest

from helpers import FakeEmbedder
from minime.config import Config, ExternalServices, Source
from minime.docindex.live import LiveReader
from minime.docindex.store import DocIndex
from minime.errors import SourceError
from minime.ingest.convert import Conversion, Converter
from minime.ingest.pipeline import IngestReport, SourceReport, embed_pending, run_ingest
from minime.paths import DataLayout, build_layout

_SAMPLES = Path(__file__).parent / "data" / "samples"
_AT = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _layout(tmp_path: Path) -> DataLayout:
    layout = build_layout(tmp_path / "minime")
    for directory in layout.directories:
        directory.mkdir(parents=True, exist_ok=True)
    return layout


def _index(layout: DataLayout) -> DocIndex:
    return DocIndex(layout.doc_index_file, root=layout.state)


def _source_folder(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    folder = tmp_path / "docs"
    folder.mkdir(exist_ok=True)
    for rel, text in (files or {"a.txt": "Alpha tekst.", "sub/b.txt": "Beta tekst."}).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text, encoding="utf-8")
    return folder


def _config(folder: Path, *, name: str = "docs", **source_fields: object) -> Config:
    return Config(sources=(Source.model_validate({"name": name, "path": folder, **source_fields}),))


def _run(layout: DataLayout, config: Config, **kwargs: object) -> IngestReport:
    index = kwargs.pop("index", None) or _index(layout)
    return run_ingest(layout, config, index=index, clock=lambda: _AT, **kwargs)  # type: ignore[arg-type]


def _ingest(layout: DataLayout, config: Config, **kwargs: object) -> SourceReport:
    return _run(layout, config, **kwargs).sources[0]


def _paths(layout: DataLayout, source: str = "docs") -> list[str]:
    return [record.rel_path for record in _index(layout).records(source)]


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(folder).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _data_folder_bytes(layout: DataLayout) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(layout.root.rglob("*")) if p.is_file())


# --- first run and change detection ------------------------------------------


def test_first_run_indexes_every_file_without_keeping_a_copy(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(
        tmp_path, {"a.txt": "Het geheime voorstel ligt bij de klant.", "sub/b.txt": "Beta tekst."}
    )
    index = _index(layout)

    report = _ingest(layout, _config(folder), index=index, embedder=FakeEmbedder())

    assert report.count("converted", "ok") == 2
    assert [r.rel_path for r in index.records("docs")] == ["a.txt", "sub/b.txt"]
    assert [r.source for r in index.search_keyword("voorstel", limit=5)] == ["docs"]
    index.close()
    stored = _data_folder_bytes(layout)
    assert b"geheime voorstel ligt" not in stored
    assert b"Beta tekst" not in stored
    assert not layout.mirror.exists()


def test_without_embedder_documents_are_keyword_only_until_embed_pending(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    index = _index(layout)
    embedder = FakeEmbedder()
    _ingest(layout, _config(folder), index=index)
    reader = LiveReader(
        layout, build_converter=lambda: Converter(ExternalServices()), clock=lambda: _AT
    )

    pending_before = len(index.needs_embedding(embedder.model))
    done = embed_pending(
        index, folders={"docs": folder.resolve()}, reader=reader, embedder=embedder
    )

    assert pending_before == 2
    assert done == 2
    assert index.needs_embedding(embedder.model) == ()
    assert index.vector_table(embedder.model).matrix.shape == (2, embedder.dim)


def test_second_run_without_changes_converts_nothing(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    config = _config(_source_folder(tmp_path))
    _ingest(layout, config)

    report = _ingest(layout, config)

    assert report.outcomes == ()
    assert report.n_unchanged == 2


def test_touched_but_identical_file_is_refreshed_not_converted(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    config = _config(folder)
    _ingest(layout, config)
    os.utime(folder / "a.txt", ns=(1_000_000_000, 1_000_000_000))

    report = _ingest(layout, config)

    assert report.count("refreshed") == 1
    assert report.count("converted") == 0
    assert _index(layout).record("docs", "a.txt").mtime_ns == 1_000_000_000  # type: ignore[union-attr]
    assert _ingest(layout, config).n_unchanged == 2


def test_edited_file_is_converted_again(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    config = _config(folder)
    _ingest(layout, config)
    (folder / "a.txt").write_text("Alpha tekst, nu langer.", encoding="utf-8")

    report = _ingest(layout, config)

    assert [o.rel_path for o in report.outcomes] == ["a.txt"]
    assert [r.rel_path for r in _index(layout).search_keyword("langer", limit=5)] == ["a.txt"]


def test_force_converts_unchanged_files(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    config = _config(_source_folder(tmp_path))
    _ingest(layout, config)

    assert _ingest(layout, config, force=True).count("converted") == 2


# --- deletes -----------------------------------------------------------------


def test_deleted_file_loses_its_entry(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    config = _config(folder)
    _ingest(layout, config)
    (folder / "sub" / "b.txt").unlink()

    report = _ingest(layout, config)

    assert report.count("deleted") == 1
    assert _paths(layout) == ["a.txt"]
    assert _index(layout).search_keyword("beta", limit=5) == ()


def test_source_removed_from_config_loses_its_entries(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    _ingest(layout, _config(_source_folder(tmp_path)))

    report = _run(layout, Config())

    assert report == IngestReport(sources=(), removed_sources=("docs",))
    assert _index(layout).source_names() == ()


def test_missing_source_folder_keeps_entries(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    config = _config(folder)
    _ingest(layout, config)
    shutil.rmtree(folder)

    report = _ingest(layout, config)

    assert report.available is False
    assert _paths(layout) == ["a.txt", "sub/b.txt"]


def test_legacy_mirror_and_manifest_are_deleted(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    legacy = layout.mirror / "docs" / "a.txt.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("old copy", encoding="utf-8")
    layout.manifest_file.write_text("{}", encoding="utf-8")

    _ingest(layout, _config(_source_folder(tmp_path)))

    assert not layout.mirror.exists()
    assert not layout.manifest_file.exists()


# --- selection and errors ----------------------------------------------------


def test_include_and_exclude_patterns_limit_what_is_indexed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(
        tmp_path, {"keep.md": "k", "skip.txt": "s", "archive/old.md": "o", ".hidden/x.md": "h"}
    )

    _ingest(layout, _config(folder, include=["*.md"], exclude=["archive/**"]))

    assert _paths(layout) == ["keep.md"]


def test_unknown_source_name_raises(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(SourceError, match=r"Unknown source\(s\) \['nope'\]"):
        _run(layout, _config(_source_folder(tmp_path)), only=["nope"])


def test_source_inside_data_folder_raises(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(SourceError, match=r"inside the minime data folder"):
        _run(layout, _config(layout.store))


def test_source_containing_data_folder_skips_it(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    (layout.store / "notes" / "n.md").write_text("note", encoding="utf-8")
    (tmp_path / "top.txt").write_text("top", encoding="utf-8")

    _ingest(layout, _config(tmp_path, name="all"))

    assert _paths(layout, "all") == ["top.txt"]


def test_failed_conversion_is_indexed_by_name_and_not_retried_until_changed(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path, {"a.txt": "ok"})
    (folder / "broken.pdf").write_bytes(b"%PDF-1.7\n" + bytes(range(256)) * 4)
    config = _config(folder)

    first = _ingest(layout, config)
    second = _ingest(layout, config)

    assert first.count("converted", "failed") == 1
    assert first.count("converted", "ok") == 1
    assert _index(layout).record("docs", "broken.pdf").status == "failed"  # type: ignore[union-attr]
    assert [r.rel_path for r in _index(layout).search_keyword("broken", limit=5)] == ["broken.pdf"]
    assert second.outcomes == ()


# --- principles: read-only sources, path guard, external services ----------


def test_ingest_never_modifies_sources_or_writes_outside_data_folder(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path)
    config = _config(folder)
    outside_before = _snapshot(tmp_path / "docs")
    siblings_before = sorted(p.name for p in tmp_path.iterdir())

    _ingest(layout, config)
    os.utime(folder / "a.txt", ns=(5, 5))
    touched = _snapshot(folder)
    _ingest(layout, config, force=True)
    _run(layout, Config())  # removal path too

    assert _snapshot(folder) == touched
    assert set(touched) == set(outside_before)
    assert sorted(p.name for p in tmp_path.iterdir()) == siblings_before


class _FakeTranscribingConverter(Converter):
    """Fake at the converter seam: pretends every file went to an external service."""

    def convert(self, path: Path, *, rel_path: PurePosixPath, size: int) -> Conversion:
        return Conversion(
            status="ok", body="transcript", external_services=("audio_transcription",)
        )


def test_external_service_use_is_logged_and_labelled(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _source_folder(tmp_path, {"call.txt": "x"})

    _ingest(layout, _config(folder), converter=_FakeTranscribingConverter(ExternalServices()))

    log_lines = layout.external_calls_log.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in log_lines] == [
        {
            "time": "2026-11-28T12:00:00+00:00",
            "service": "audio_transcription",
            "subject": str(folder.resolve() / "call.txt"),
        }
    ]
    record = _index(layout).record("docs", "call.txt")
    assert record is not None
    assert record.external_services == ("audio_transcription",)


def test_local_only_ingest_writes_no_external_calls_log(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    _ingest(layout, _config(_source_folder(tmp_path)))

    assert not layout.external_calls_log.exists()


# --- mixed sample set (slow: real converters on pdf/docx/pptx/xlsx/msg) ------


def _sample_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "docs"
    shutil.copytree(_SAMPLES, folder)
    return folder


@pytest.mark.slow
def test_mixed_folder_is_indexed_and_second_run_only_processes_changes(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    folder = _sample_folder(tmp_path)
    config = _config(folder)

    first = _ingest(layout, config)
    status_by_file = {o.rel_path: o.status for o in first.outcomes}
    (folder / "notities.txt").write_text("Nieuwe notitie.", encoding="utf-8")
    second = _ingest(layout, config)

    assert status_by_file == {
        "budget.xlsx": "ok",
        "foto.png": "empty",
        "jaarverslag.pdf": "ok",
        "notities.txt": "ok",
        "offerte.msg": "ok",
        "review.pptx": "ok",
        "scan-contract.pdf": "empty",
        "voorstel.docx": "ok",
    }
    assert [(o.rel_path, o.action) for o in second.outcomes] == [("notities.txt", "converted")]
    assert second.n_unchanged == 7


@pytest.mark.slow
def test_mail_is_findable_by_its_subject(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    _ingest(layout, _config(_sample_folder(tmp_path)))

    hits = _index(layout).search_keyword("Offerte Gamma versie", limit=3)
    assert hits[0].rel_path == "offerte.msg"


@pytest.mark.slow
def test_ingest_of_samples_makes_no_network_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sockets are replaced by a recorder that refuses every connection attempt."""
    attempts: list[str] = []

    def _refuse(kind: str) -> object:
        def guard(*args: object, **kwargs: object) -> None:
            attempts.append(f"{kind}{args[1:2]}")
            raise OSError(f"network blocked in test ({kind})")

        return guard

    monkeypatch.setattr(socket.socket, "connect", _refuse("connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", _refuse("getaddrinfo"))
    layout = _layout(tmp_path)

    report = _ingest(layout, _config(_sample_folder(tmp_path)))

    assert attempts == []
    assert report.count("converted", "failed") == 0
