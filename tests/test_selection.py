from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from minime.ingest.selection import is_selected, matches_glob

_EXTENSIONS = frozenset({".pdf", ".docx", ".txt"})


def _selected(path: str, *, include: tuple[str, ...] = (), exclude: tuple[str, ...] = ()) -> bool:
    return is_selected(
        PurePosixPath(path), extensions=_EXTENSIONS, include=include, exclude=exclude
    )


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("a/b/plan.pdf", "*.pdf", True),
        ("plan.PDF", "*.pdf", True),
        ("a/b/plan.pdf", "a/*.pdf", False),
        ("a/plan.pdf", "a/*.pdf", True),
        ("a/plan.pdf", "a/**/*.pdf", True),
        ("a/b/c/plan.pdf", "a/**/*.pdf", True),
        ("x/a/plan.pdf", "a/**/*.pdf", False),
        ("archive/2020/x.pdf", "archive/**", True),
        ("plan1.pdf", "plan?.pdf", True),
        ("plan[1].pdf", "plan[1].pdf", True),
    ],
    ids=[
        "name-any-depth",
        "case-insensitive",
        "star-one-level",
        "star-match",
        "globstar-zero",
        "globstar-many",
        "anchored-at-root",
        "trailing-globstar",
        "question-mark",
        "brackets-literal",
    ],
)
def test_matches_glob_follows_documented_semantics(path: str, pattern: str, expected: bool) -> None:
    assert matches_glob(PurePosixPath(path), pattern) is expected


@pytest.mark.parametrize(
    "path",
    [".git/config.txt", "a/.hidden/x.pdf", ".DS_Store", "~$plan.docx", "video.mkv", "noext"],
    ids=["hidden-dir", "nested-hidden-dir", "hidden-file", "office-lock", "unsupported", "noext"],
)
def test_is_selected_skips_hidden_lock_and_unsupported_files(path: str) -> None:
    assert not _selected(path)


def test_is_selected_accepts_supported_file_without_filters() -> None:
    assert _selected("Projects/plan.DOCX")


def test_is_selected_with_include_requires_a_match() -> None:
    assert _selected("a/plan.pdf", include=("*.pdf",))
    assert not _selected("a/notes.txt", include=("*.pdf",))


def test_is_selected_exclude_wins_over_include() -> None:
    assert not _selected("archive/plan.pdf", include=("*.pdf",), exclude=("archive/**",))
