# Spike: an index without a readable copy of the originals

*2026-11-30. Goal set by Jan: **privacy**. No readable copy of a document's text should exist outside its original location.*

## Why the current design fails the goal

Every converted document's text is stored **three times** inside the data folder:

| Copy | Where | Size (1 source, 136 files) |
|---|---|---|
| mirror | `mirror/<source>/….md` | 1.7 MB |
| qmd `content` table | `state/.qmd/index.sqlite` | 1.6 MB |
| qmd FTS5 `documents_fts_content` | same file | 1.6 MB |

qmd 2.9 has no option to turn off either of its two copies. The FTS5 table is declared with stored content (`fts5(filepath, title, body)`), and its triggers fill it from `content.doc`. qmd processors (new in 2.9) only remove *our* copy, the mirror. So the goal cannot be reached on qmd as it is.

Notes in `store/` are copies by intent: they are knowledge the user asked to keep. They fall outside this goal.

## What "no readable copy" can mean

Some derived data is unavoidable. A keyword index holds words and their positions, which is enough to rebuild much of the text, and vectors reveal some of the meaning. The achievable goal is:

- no stored text, only words with positions, vectors and a pointer `(source, path, offsets, source_hash)`;
- conversions exist only in memory, during indexing or while answering a query;
- the derived data of a deleted or moved original is dropped on the next scan (we already detect deletes).

## Measurements (real source, read-only, text kept in memory)

On-demand conversion time per file, with markitdown loaded once:

| ext | n | median | p90 | max | largest file |
|---|---|---|---|---|---|
| .md | 101 | 0.002 s | 0.003 s | 0.065 s | 0.15 MB |
| .pptx | 8 | 0.094 s | 0.127 s | 0.127 s | 24 MB |
| .xlsx | 5 | 0.035 s | 0.058 s | 0.058 s | 0.27 MB |
| .pdf | 3 | 0.148 s | 2.773 s | 2.773 s | 2.1 MB |
| .docx | 1 | 0.716 s | — | 0.716 s | 9.4 MB |

Contentless FTS5 (`content='', contentless_delete=1`) on the same text:

- the index is 0.65 MB, against 2.15 MB for FTS5 with stored content (the text itself is 1.42 MB);
- BM25 ranking is identical to FTS5 with stored content on the test queries;
- `snippet()` returns nothing useful without stored content, so minime has to build snippets itself from a live conversion.

Other findings:

- **Python's `sqlite3` here cannot load extensions** (`enable_load_extension` is missing in the uv-managed 3.11). Using `sqlite-vec` would need `apsw` or `pysqlite3`. For a personal corpus of up to ~100k chunks, plain numpy cosine search over vectors stored as BLOBs is fast enough and needs no extension.
- **OneDrive:** 0 of 136 files were cloud-only placeholders today. If OneDrive evicts a file, a live read downloads it from OneDrive first, which is slow but sends nothing to a new party. Search keeps working from the index. Only snippets and `get` need the original.
- `onnxruntime` is already installed (through magika), so an ONNX embedding/reranker model needs no new native dependency. `llama-cpp-python` would need a compile.

## Conclusion

Converting at query time is affordable. Most files take milliseconds, and the worst case is a few seconds for a large PDF. An in-memory LRU cache in the `serve` process covers repeat reads within a session. A contentless keyword index works and is smaller.

What blocks the goal is the **search engine**, not the conversion: the mirror collection has to leave qmd. See the decision below.

## Decision needed (Jan)

Engine for the `mirror` collection (notes and skills can stay on qmd, since `store/` is their original location):

1. **minime's own index** *(recommended)*: contentless FTS5, plus vectors as BLOBs searched with numpy, plus embeddings through onnxruntime (embeddinggemma has an ONNX export). The reranker and query expansion are left out at first (they need chunk text, which we would convert live for the top-N only) and are added back if quality drops. Results from qmd (notes/skills) and from the mirror index are merged with RRF.
2. **Change qmd upstream** to add a contentless mode. This is the cleanest outcome, but its timing and acceptance are out of our hands.
3. **Accept qmd processors** (2 copies, both inside `index.sqlite`, retired when the original goes). This does not meet the goal; it is listed only for completeness.

Open sub-questions for option 1: a quality benchmark against qmd on a fixed query set before switching; migrating `qmd://mirror/...` URIs in note provenance; whether `get` on a cloud-only OneDrive file should download it or refuse.

**Decided (2026-11-30, Jan): option 1**, with llama-cpp-python for embeddings, `get` downloading cloud-only files (snippets never do), and offline source folders reported, not removed, until the user confirms. Built as phase 9; see "Phase 9 as built" in `docs/PLAN.md`.
