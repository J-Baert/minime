"""The document index: chunking, contentless storage, search ranking and snippets."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import numpy as np
import pytest

from helpers import FakeEmbedder
from minime.docindex.chunking import Span, split_spans
from minime.docindex.embedder import format_document, format_query, normalise
from minime.docindex.live import probe
from minime.docindex.query import (
    best_per_document,
    build_doc_uri,
    build_snippet,
    describe_unavailable,
    fuse_rankings,
    split_doc_path,
)
from minime.docindex.store import (
    ChunkRef,
    DocIndex,
    DocRecord,
    build_match_expression,
    build_name_terms,
)
from minime.errors import InvalidReferenceError, PathGuardError

_AT = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def _record(rel_path: str, **fields: object) -> DocRecord:
    values: dict[str, object] = {
        "source": "docs",
        "rel_path": rel_path,
        "source_hash": "sha256:1",
        "size": 1,
        "mtime_ns": 1,
        "fingerprint": "fp",
        "status": "ok",
        "converted_at": _AT,
    }
    values.update(fields)
    return DocRecord(**values)  # type: ignore[arg-type]


def _index(tmp_path: Path) -> DocIndex:
    return DocIndex(tmp_path / "state" / "docindex.sqlite", root=tmp_path / "state")


def _put(
    index: DocIndex, rel_path: str, text: str, *, embedder: FakeEmbedder | None = None
) -> None:
    spans = split_spans(text)
    vectors = (
        embedder.embed_documents([text[s.start : s.end] for s in spans], title="")
        if embedder
        else None
    )
    index.put(
        _record(rel_path, embed_model=embedder.model if embedder else ""),
        name=build_name_terms(rel_path),
        text=text,
        spans=spans,
        vectors=vectors,
    )


def _ref(rel_path: str, score: float = 0.5) -> ChunkRef:
    return ChunkRef(chunk_id=1, source="docs", rel_path=rel_path, start=0, end=1, score=score)


# --- chunking ----------------------------------------------------------------


def test_split_spans_covers_text_with_overlap_and_breaks_at_paragraphs() -> None:
    text = ("Paragraaf een. " * 20 + "\n\n") * 6

    spans = split_spans(text, size=400, overlap=50)

    assert spans[0].start == 0
    assert spans[-1].end == len(text)
    assert all(b.start < a.end for a, b in itertools.pairwise(spans))
    assert all(text[s.start : s.end].endswith(("\n\n", ". ")) for s in spans[:-1])


def test_split_spans_of_blank_text_is_empty() -> None:
    assert split_spans("  \n ") == ()


@pytest.mark.parametrize(("size", "overlap"), [(0, 0), (10, 10), (10, -1)])
def test_split_spans_rejects_bad_sizes(size: int, overlap: int) -> None:
    with pytest.raises(ValueError, match=r"Need size > 0"):
        split_spans("text", size=size, overlap=overlap)


# --- storage -----------------------------------------------------------------


def test_index_stores_no_readable_text(tmp_path: Path) -> None:
    index = _index(tmp_path)

    _put(index, "plan.txt", "De geheime overname van Gamma start in maart.")
    _put(index, "plan.txt", "De geheime overname van Gamma start in april.")
    index.close()

    stored = b"".join(p.read_bytes() for p in (tmp_path / "state").iterdir())
    assert b"overname van Gamma" not in stored
    assert b"start in maart" not in stored


def test_keyword_search_finds_words_and_file_names(tmp_path: Path) -> None:
    index = _index(tmp_path)
    _put(index, "notes/budget-2026.xlsx", "Kosten en baten.")
    _put(index, "plan.txt", "De migratie start in maart.")

    by_word = index.search_keyword("migratie", limit=5)
    by_name = index.search_keyword("budget", limit=5)

    assert [r.rel_path for r in by_word] == ["plan.txt"]
    assert 0 < by_word[0].score < 1
    assert [r.rel_path for r in by_name] == ["notes/budget-2026.xlsx"]


def test_deleting_a_document_removes_it_from_keyword_search(tmp_path: Path) -> None:
    index = _index(tmp_path)
    _put(index, "plan.txt", "De migratie start in maart.")

    assert index.delete("docs", "plan.txt") is True
    assert index.search_keyword("migratie", limit=5) == ()
    assert index.delete("docs", "plan.txt") is False


def test_replacing_a_document_forgets_its_old_words(tmp_path: Path) -> None:
    index = _index(tmp_path)
    _put(index, "plan.txt", "De migratie start in maart.")

    _put(index, "plan.txt", "Het budget is rond.")

    assert index.search_keyword("migratie", limit=5) == ()
    assert [r.rel_path for r in index.search_keyword("budget", limit=5)] == ["plan.txt"]


def test_fts_syntax_in_queries_is_treated_as_words(tmp_path: Path) -> None:
    index = _index(tmp_path)
    _put(index, "plan.txt", "Plan NEAR the end.")

    assert build_match_expression('plan" OR NEAR(x') == '"plan" OR "or" OR "near" OR "x"'
    assert [r.rel_path for r in index.search_keyword('plan" OR NEAR(', limit=5)] == ["plan.txt"]
    assert build_match_expression("  ...  ") == ""


def test_vectors_are_stored_per_model_and_reembedding_is_tracked(tmp_path: Path) -> None:
    index = _index(tmp_path)
    embedder = FakeEmbedder()
    _put(index, "a.txt", "sorteerstraat plastic flessen", embedder=embedder)
    _put(index, "b.txt", "zonder vectoren")

    table = index.vector_table(embedder.model)
    pending = index.needs_embedding(embedder.model)

    assert table.matrix.shape == (1, embedder.dim)
    assert [r.rel_path for r in pending] == ["b.txt"]
    assert [r.rel_path for r in index.needs_embedding("other-model")] == ["a.txt", "b.txt"]


def test_set_vectors_refuses_when_chunks_changed(tmp_path: Path) -> None:
    index = _index(tmp_path)
    _put(index, "a.txt", "een tekst")

    stored = index.set_vectors("docs", "a.txt", model="m", vectors=[np.ones(4), np.ones(4)])

    assert stored is False
    assert index.record("docs", "a.txt").embed_model == ""  # type: ignore[union-attr]


def test_generation_grows_with_every_write(tmp_path: Path) -> None:
    index = _index(tmp_path)
    before = index.generation()

    _put(index, "a.txt", "een")
    index.refresh_stat("docs", "a.txt", size=2, mtime_ns=2)

    assert index.generation() == before + 2


def test_index_outside_its_root_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PathGuardError, match=r"outside the data folder"):
        DocIndex(tmp_path / "elsewhere.sqlite", root=tmp_path / "state")


# --- uris, ranking, snippets -------------------------------------------------


def test_doc_uri_round_trips_through_split_doc_path() -> None:
    uri = build_doc_uri("docs", "Mijn map/plan.pdf")

    assert uri == "qmd://mirror/docs/Mijn map/plan.pdf.md"
    assert split_doc_path(PurePosixPath("docs/Mijn map/plan.pdf.md")) == (
        "docs",
        "Mijn map/plan.pdf",
    )


@pytest.mark.parametrize("path", ["plan.pdf.md", "docs/plan.pdf"])
def test_split_doc_path_rejects_paths_without_source_or_suffix(path: str) -> None:
    with pytest.raises(InvalidReferenceError, match=r"not a source document path"):
        split_doc_path(PurePosixPath(path))


def test_best_per_document_keeps_the_first_chunk_of_each() -> None:
    refs = [_ref("a", 0.9), _ref("b", 0.8), _ref("a", 0.7)]

    assert [(r.rel_path, r.score) for r in best_per_document(refs)] == [("a", 0.9), ("b", 0.8)]


def test_fuse_rankings_prefers_documents_both_rankings_agree_on() -> None:
    keyword = [_ref("a"), _ref("b"), _ref("c")]
    semantic = [_ref("c"), _ref("b"), _ref("d")]

    fused = fuse_rankings([keyword, semantic])

    assert sorted(r.rel_path for r in fused[:2]) == ["b", "c"]
    assert fused[0].score <= 1.0


def test_build_snippet_centres_on_the_first_matching_word() -> None:
    text = "Inleiding. " * 50 + "De sorteerstraat scheidt plastic flessen. " + "Slot. " * 50

    snippet = build_snippet(text, "plastic", size=80)

    assert "plastic" in snippet
    assert snippet.startswith("…")
    assert snippet.endswith("…")


@pytest.mark.parametrize(
    ("availability", "note"),
    [
        ("ok", ""),
        ("cloud_only", "[cloud-only in OneDrive/iCloud: get downloads it]"),
        ("missing", "[original missing]"),
        ("offline", "[original offline]"),
    ],
)
def test_describe_unavailable(availability: str, note: str) -> None:
    assert describe_unavailable(availability) == note  # type: ignore[arg-type]


def test_embedding_formats_match_qmd() -> None:
    gemma = "hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf"
    qwen = "hf:Qwen/Qwen3-Embedding-0.6B-GGUF/Qwen3-Embedding-0.6B-Q8_0.gguf"

    assert format_document("tekst", title="a.txt", model=gemma) == "title: a.txt | text: tekst"
    assert format_query("vraag", model=gemma) == "task: search result | query: vraag"
    assert format_document("tekst", title="a.txt", model=qwen) == "a.txt\ntekst"
    assert format_query("vraag", model=qwen).endswith("\nQuery: vraag")
    assert normalise(np.array([3.0, 4.0])).tolist() == pytest.approx([0.6, 0.8])


# --- probing originals -------------------------------------------------------


def test_probe_classifies_originals(tmp_path: Path) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "ok.txt").write_text("x", encoding="utf-8")
    locked = folder / "locked.txt"
    locked.write_text("x", encoding="utf-8")
    locked.chmod(0o000)
    (folder / "sub").mkdir()

    try:
        assert probe(folder / "ok.txt", source_folder=folder) == "ok"
        assert probe(folder / "gone.txt", source_folder=folder) == "missing"
        assert probe(folder / "sub", source_folder=folder) == "missing"
        assert probe(locked, source_folder=folder) == "unreadable"
        assert probe(tmp_path / "x" / "a.txt", source_folder=tmp_path / "x") == "offline"
    finally:
        locked.chmod(0o600)


def test_span_is_a_plain_value() -> None:
    assert Span(start=1, end=2) == Span(start=1, end=2)
