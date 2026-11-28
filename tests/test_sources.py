from __future__ import annotations

from pathlib import Path

import pytest

from minime.config import Config, Source
from minime.errors import SourceError
from minime.paths import DataLayout, build_layout
from minime.sources import add_source, build_source, derive_source_name, remove_source


def _layout(tmp_path: Path) -> DataLayout:
    return build_layout(tmp_path / "minime")


def _folder(tmp_path: Path, name: str = "Projects") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _source(name: str = "docs", path: Path = Path("/src/docs")) -> Source:
    return Source(name=name, path=path)


def test_build_source_resolves_path_and_derives_name(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "Projecten 2026")

    source = build_source(folder, layout=_layout(tmp_path), taken_names=set())

    assert source.name == "Projecten-2026"
    assert source.path == folder.resolve()


def test_build_source_missing_folder_raises(tmp_path: Path) -> None:
    with pytest.raises(SourceError, match=r"does not exist"):
        build_source(tmp_path / "nope", layout=_layout(tmp_path), taken_names=set())


def test_build_source_file_instead_of_folder_raises(tmp_path: Path) -> None:
    path = tmp_path / "plan.docx"
    path.write_bytes(b"x")

    with pytest.raises(SourceError, match=r"is not a folder"):
        build_source(path, layout=_layout(tmp_path), taken_names=set())


def test_build_source_inside_data_folder_raises(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    (layout.mirror).mkdir(parents=True)

    with pytest.raises(SourceError, match=r"inside the minime data folder"):
        build_source(layout.mirror, layout=layout, taken_names=set())


def test_build_source_containing_data_folder_is_allowed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.root.mkdir()

    source = build_source(tmp_path, layout=layout, taken_names=set())

    assert source.path == tmp_path.resolve()


@pytest.mark.parametrize(
    ("folder", "taken", "expected"),
    [
        ("Mails Ü", set(), "Mails-U"),
        ("docs", {"docs"}, "docs-2"),
        ("docs", {"docs", "docs-2"}, "docs-3"),
        ("???", set(), "source"),
    ],
    ids=["ascii-fold", "dedupe", "dedupe-twice", "fallback"],
)
def test_derive_source_name(folder: str, taken: set[str], expected: str) -> None:
    assert derive_source_name(Path(folder), taken_names=taken) == expected


def test_add_source_duplicate_name_raises() -> None:
    config = Config(sources=(_source(),))

    with pytest.raises(SourceError, match=r"named 'docs' already exists"):
        add_source(config, _source(path=Path("/other")))


def test_add_source_duplicate_folder_raises() -> None:
    config = Config(sources=(_source(),))

    with pytest.raises(SourceError, match=r"is already source 'docs'"):
        add_source(config, _source(name="docs2"))


def test_add_then_remove_source_round_trips() -> None:
    config = add_source(Config(), _source())

    assert [s.name for s in config.sources] == ["docs"]
    assert remove_source(config, "docs") == Config()


def test_remove_unknown_source_lists_known_ones() -> None:
    with pytest.raises(SourceError, match=r"No source named 'x'; known sources are \['docs'\]"):
        remove_source(Config(sources=(_source(),)), "x")
