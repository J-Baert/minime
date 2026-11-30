from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from minime.errors import DocumentNotFoundError, InvalidReferenceError
from minime.paths import DataLayout, build_layout
from minime.search import (
    MAX_DOCUMENT_CHARS,
    build_query_body,
    parse_hits,
    parse_reference,
    read_document,
)


def _layout(tmp_path: Path) -> DataLayout:
    layout = build_layout(tmp_path / "minime")
    for directory in layout.directories:
        directory.mkdir(parents=True, exist_ok=True)
    return layout


@pytest.mark.parametrize(
    ("mode", "types", "rerank"),
    [("keyword", ["lex"], False), ("semantic", ["vec"], True), ("hybrid", ["lex", "vec"], True)],
    ids=["keyword", "semantic", "hybrid"],
)
def test_build_query_body_maps_modes_to_typed_searches(
    mode: str, types: list[str], rerank: bool
) -> None:
    body = build_query_body("  plan   gamma ", mode=mode, limit=5)  # type: ignore[arg-type]

    assert [s["type"] for s in body["searches"]] == types
    assert {s["query"] for s in body["searches"]} == {"plan gamma"}
    assert body["rerank"] is rerank
    assert body["limit"] == 5
    assert "collections" not in body


def test_build_query_body_clamps_limit_and_scopes_collection() -> None:
    body = build_query_body("x", mode="keyword", collections=["notes"], limit=999)

    assert body["limit"] == 50
    assert body["collections"] == ["notes"]


def test_build_query_body_rejects_blank_query_and_unknown_collection() -> None:
    with pytest.raises(InvalidReferenceError, match=r"must not be empty"):
        build_query_body("   ", mode="keyword")
    with pytest.raises(InvalidReferenceError, match=r"Unknown collection\(s\) \['mail'\]"):
        build_query_body("x", mode="keyword", collections=["mail"])


def test_parse_hits_decodes_uris_and_drops_foreign_ones() -> None:
    payload = {
        "results": [
            {
                "file": "qmd://mirror/Mijn%20Docs/Plan.docx.md",
                "title": "Plan",
                "score": 0.8,
                "snippet": "3: x",
            },
            {"file": "qmd://elsewhere/a.md", "title": "?", "score": 0.5},
        ]
    }

    hits = parse_hits(payload)

    assert len(hits) == 1
    assert hits[0].uri == "qmd://mirror/Mijn Docs/Plan.docx.md"
    assert (hits[0].collection, hits[0].path, hits[0].score) == (
        "mirror",
        "Mijn Docs/Plan.docx.md",
        0.8,
    )


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("qmd://notes/a.md", ("notes", "a.md")),
        ("notes/sub/a.md", ("notes", "sub/a.md")),
        ("qmd://mirror/A%20B.md", ("mirror", "A B.md")),
    ],
    ids=["uri", "bare", "percent-encoded"],
)
def test_parse_reference_accepts_uri_and_bare_forms(
    reference: str, expected: tuple[str, str]
) -> None:
    collection, path = parse_reference(reference)

    assert (collection, path) == (expected[0], PurePosixPath(expected[1]))


@pytest.mark.parametrize(
    ("reference", "message"),
    [
        ("qmd://mirror/../config.yaml", r"invalid path"),
        ("qmd://mirror/%2E%2E/config.yaml", r"invalid path"),
        ("notes//etc/passwd", r"invalid path"),
        ("qmd://notes/", r"invalid path"),
        ("state/manifest.json", r"must start with one of"),
    ],
    ids=["dotdot", "encoded-dotdot", "absolute", "empty", "unknown-collection"],
)
def test_parse_reference_rejects_escapes(reference: str, message: str) -> None:
    with pytest.raises(InvalidReferenceError, match=message):
        parse_reference(reference)


def test_read_document_reads_file_inside_collection(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    (layout.notes / "a.md").write_text("# A\n", encoding="utf-8")

    document = read_document(layout, "qmd://notes/a.md")

    assert (document.uri, document.content, document.truncated) == (
        "qmd://notes/a.md",
        "# A\n",
        False,
    )


def test_read_document_missing_raises_not_found(tmp_path: Path) -> None:
    with pytest.raises(DocumentNotFoundError, match=r"No document at 'qmd://notes/nope.md'"):
        read_document(_layout(tmp_path), "notes/nope.md")


def test_read_document_refuses_symlink_out_of_collection(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    secret = tmp_path / "secret.md"
    secret.write_text("secret", encoding="utf-8")
    (layout.notes / "link.md").symlink_to(secret)

    with pytest.raises(InvalidReferenceError, match=r"escapes its collection"):
        read_document(layout, "notes/link.md")


def test_read_document_refuses_source_documents_which_are_read_live(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(DocumentNotFoundError, match=r"not a file in the store; it is read live"):
        read_document(layout, "mirror/docs/a.txt.md")


def test_read_document_truncates_huge_files(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    (layout.notes / "big.md").write_text("x" * (MAX_DOCUMENT_CHARS + 10), encoding="utf-8")

    document = read_document(layout, "notes/big.md")

    assert document.truncated is True
    assert len(document.content) == MAX_DOCUMENT_CHARS
