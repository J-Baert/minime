# Phase 0 spike report: qmd and markitdown

Date: 27 Nov 2026 · Machine: MacBook (Apple Silicon arm64, 24 GB RAM, macOS 26.2)
Versions: qmd 2.9.0 (Node 26.0.0) · markitdown 0.1.9 (Python 3.11.6) · uv 0.13.10

All experiments ran on synthetic data in a temporary folder. No real user files were read.

## TL;DR

| Question | Answer |
|---|---|
| Does qmd install cleanly on macOS? | Yes. `npm i -g @tobilu/qmd@2.9.0` took 28 s, with prebuilt native modules and no compiler needed. |
| Can minime keep the qmd index inside its data folder? | Yes. `qmd init` in a folder creates a project-local `.qmd/index.yml` + `index.sqlite`. Models stay in `~/.cache/qmd/models`. |
| Is qmd's `--json` usable? | For `search`/`vsearch`/`query`/`multi-get`, yes. **`get` has no JSON mode**, so minime reads files itself. |
| First model download / first query | 2.1 GB in **5 min 50 s**, but only after a fix: behind a corporate TLS-inspecting proxy Node rejects the proxy's root CA and `qmd pull` **hangs silently** (see 2.5). First hybrid query via the CLI is 2–6 s *every time* (a new process loads 3 models). Via qmd's HTTP daemon: 1.7 s once, then **~0.6 s**. |
| Does qmd stay offline after the download? | **Yes.** `embed`, `search`, `vsearch`, `query` and the HTTP daemon all ran inside a macOS sandbox that denies all outbound IP traffic. |
| Does markitdown handle pdf/docx/pptx/xlsx/msg? | Yes, after **pinning `lxml<6.2`**. lxml 6.2 breaks *every* `.docx`. |
| Does markitdown call external services by default? | No: 0 network attempts across all samples under a socket guard. **But audio transcription has no switch**: it silently sends audio to Google whenever `speech_recognition` + `pydub` are importable. |

## 1. Environment check

| Tool | Found | Action |
|---|---|---|
| Python | 3.13.9 (pyenv global), 3.11.6 (pyenv) | Project pinned to 3.11 via `.python-version` (lowest supported version) |
| uv | missing | `brew install uv` → 0.13.10 |
| node / npm | 26.0.0 / 11.12.1 | ok (qmd needs node ≥ 22) |
| git | 2.50.1 | ok |
| qmd | missing | `npm i -g @tobilu/qmd@2.9.0` |
| markitdown | missing | project dependency with local-only extras |

Gotcha: pyenv shims for `python3.11` only work inside the repo, because of `.python-version`. Outside it, `uv venv --python python3.11` fails. Use `~/.pyenv/versions/3.11.6/bin/python3.11` or run from the repo.

## 2. qmd

### 2.1 Install and index location

- `qmd init` in a folder creates `.qmd/index.yml`, `.qmd/index.sqlite` and a lock file. Later commands run **with that folder as cwd** use it, so minime should run qmd with `cwd=<root>/state`. The index then lives in `state/.qmd/`, inside the data folder.
- `index.yml` pins the three model URIs (`hf:` GGUF). minime can rely on that pin and check it in `status`.
- Model cache: `$XDG_CACHE_HOME/qmd/models` or `~/.cache/qmd/models`. Index and models are separate, which is what we want: models are shared, the index is per data folder.
- `qmd collection add <dir> --name <n>` indexes right away. 4 small docs took 0.14 s.

### 2.2 JSON output

`qmd search "<q>" --json -n N` (BM25, no models) took about 0.1 s:

```json
[{ "docid": "#5d9297", "score": 0.68,
   "file": "qmd://mirror/projects/kickoff-acme.docx.md", "line": 7,
   "title": "Kick-off ACME datamigratie",
   "snippet": "@@ -6,4 @@ (5 before, 8 after)\n---\n# Kick-off ..." }]
```

- `--full-path` swaps `file` to the on-disk path and drops `docid`. Prefer the `qmd://collection/rel` URI plus our own mapping. That stays stable if the data folder moves.
- `multi-get <glob> --json --no-line-numbers` returns `[{file, docid, title, body}]`. Without `--no-line-numbers`, every body line is prefixed with `N: `. In `multi-get`, `file` is relative to the collection, without the collection name.
- **`get` ignores `--json`**: it prints a text header plus line-numbered content. → minime's `get`/`multi_get` read the mirror/store files directly (we own them) and use qmd only for search.
- `title` comes from the **first Markdown heading**, not from a front-matter `title:`. markitdown's `.msg` output starts with `# Email Message`, so every mail gets the same title. → The mirror writer should emit its own first heading (subject or filename).
- Front-matter is indexed as body text, so `source_path` terms are searchable. That's useful for finding a file by name.

### 2.3 Incremental update and deletes

`qmd update` after modifying 1 file, deleting 1 and adding 1 took 0.12 s. The deleted document disappeared from results. That works for phase 1 (rescan) and phase 5 (watcher → `qmd update`).

### 2.4 Metadata filtering

- Plain front-matter keys are **not** filterable. Filterable fields must sit under a namespaced block:
  ```yaml
  qmd:
    metadata:
      author: agent
      tags: [delivery, retro]
  ```
- Allowed values are strings, numbers, booleans, and flat homogeneous arrays. **Empty arrays, nulls and nested objects make the document disappear from filtered search**, with only a vague warning ("lack current metadata extraction"). That happens to our planned `external_services: []`.
- → Mirror front-matter keeps the human-readable fields at top level, as planned. It adds a `qmd.metadata` block with filterable scalars only (e.g. `source_ext`, `source_collection`, `uses_external_services: false`, non-empty `external_services` only when present).

### 2.5 Models: download and first query

**Download blocked by TLS inspection (corporate network).** The test machine's traffic goes through a **TLS-inspecting proxy**, which re-signs HTTPS with its own root CA (installed in the macOS System keychain). curl trusts it via the keychain. Node uses its own CA bundle, so `fetch` fails with `SELF_SIGNED_CERT_IN_CHAIN`. node-llama-cpp swallows that error, and `qmd pull` sits at "Gathering information" **forever**, with 0 % CPU, no TCP connection and no error.
- `NODE_OPTIONS=--use-system-ca` (Node 26) did **not** help.
- What worked: export that single root to a PEM and set `NODE_EXTRA_CA_CERTS` for the pull:
  ```sh
  security find-certificate -a -c "<proxy root CA common name>" -p /Library/Keychains/System.keychain > proxy-root.pem
  NODE_EXTRA_CA_CERTS=$PWD/proxy-root.pem qmd pull
  ```
  This **adds one CA**. It does not weaken verification. Never use `NODE_TLS_REJECT_UNAUTHORIZED=0`.
- → `minime setup-models` (or `init`) should run `qmd pull` itself with a timeout and progress. On a stall or a cert error it should explain this, and offer to export the inspection root from the System keychain. Probably everyone on a TLS-inspecting network hits this (inferred from one machine, not verified).

**Timings (offline sandbox, 9 small docs, M-series GPU via Metal):**

| Step | Time |
|---|---|
| `qmd pull` (3 models, 2.1 GB, through the proxy) | 5 min 50 s |
| `qmd embed` (9 docs, first model load included) | ~1 s |
| `qmd search` (BM25) CLI | 0.15 s |
| `qmd vsearch` CLI | ~1.0 s |
| `qmd query` CLI, new query (expansion + rerank) | **2.1 – 6.4 s** |
| `qmd query` CLI, repeated query (qmd caches expansions/rerank in SQLite) | 0.85 s |
| HTTP daemon `POST /query`, first call (loads models) | 1.75 s |
| HTTP daemon `POST /query`, new lex+vec query with rerank | **0.57 s** |
| HTTP daemon lex-only | 0.09 s |
| Peak RSS of one CLI query | ~850 MB |
| Index size (9 docs + vectors) | 6.6 MB |

**Takeaway:** a CLI call per search pays process start plus model load every time. For an agent that searches repeatedly, minime should keep **one qmd HTTP daemon running beside `minime serve`** (`qmd mcp --http --host 127.0.0.1 --port <p>`, cwd `state/`) and call `POST /query` (JSON in and out, same `qmd://` URIs, supports `filter` and `collections`). Use the CLI for `collection add/remove`, `update`, `embed` and `status`. Note that the daemon **bound to `[::1]` only** by default ("localhost"). Pass `--host 127.0.0.1` explicitly to match principle 5.

`POST /query` takes typed sub-queries (`[{type: lex|vec|hyde, query}]`) instead of one string. minime's `search(query, mode)` maps `keyword`→`lex`, `semantic`→`vec`, `hybrid`→`lex`+`vec`.

**Retrieval quality (small corpus, NL + EN):**
- Cross-lingual works: "hoe schatten we projecten in" → the English note "How we estimate projects" (score 1.0 in `query`). "vacation approval" / "who approved my summer leave" → the Dutch mail "Verlofaanvraag zomer" (0.78–0.88). "welke certificering wil ik halen" → "Persoonlijke leerdoelen" (0.84).
- Weak on tables: `vsearch "training budget"` returned nothing. `query` ranked the budget sheet (row "Opleidingen") 2nd, behind an unrelated note. Spreadsheets have little prose to embed. Generating a short textual summary per sheet in the mirror may help (phase 1, optional).
- xlsx documents get the title "Sheet1" and mails get "Email Message" (titles come from the first heading). The mirror writer must emit a meaningful first heading.

### 2.6 Language

The default embedding model `embeddinggemma-300M` is English-optimised. BM25 has no Dutch stemming: `migratie` does not match `datamigratie` or `migreren`. A lot of AE content is Dutch. Semantic search bridged NL↔EN well in this small test (2.5), so keep the default for now and re-evaluate on real data in phase 2. qmd supports `QMD_EMBED_MODEL` (e.g. Qwen3-Embedding-0.6B, multilingual), which needs a full re-embed.

### 2.7 Network audit (source)

- Hugging Face: `qmd pull` and the first use of a missing model (node-llama-cpp `resolveModelFile`). `HF_ENDPOINT` can redirect it.
- `api.typesafe.ai`: only for `typesafe:` rerank model URIs (opt-in remote reranker).
- Remote embeddings: only when `models.embed` is an `http(s)://…` URI.
- → minime must check that all three model URIs in `state/.qmd/index.yml` are `hf:` (downloaded, local) and report anything else in `status` as an external service.

## 3. markitdown

### 3.1 Samples

These were generated synthetically (python-docx, python-pptx, openpyxl, fpdf2, plus a hand-built OLE/CFB `.msg` following MS-OXMSG):

| File | Contents |
|---|---|
| `voorstel.docx` | H1/H2, bold/italic, bullets, numbered list, table with merged cell, image, header/footer, comment, Dutch accents |
| `review.pptx` | title + speaker notes, nested bullets, table, column chart, picture with alt text |
| `budget.xlsx` | merged title row, empty row, formulas (`=SUM`), € number format, 2nd sheet with dates/booleans |
| `jaarverslag.pdf` | 2 pages, headings, paragraph, table |
| `scan-contract.pdf` | image-only PDF (simulated scan) |
| `offerte.msg` | sender, to, **cc**, subject, **date**, plain body, **HTML body**, **1 attachment** |
| `foto.png`, `notities.txt` | image with text, plain text |

### 3.2 Results (`MarkItDown().convert_local()`, defaults)

| File | Time | Chars | Quality |
|---|---|---|---|
| docx | 0.08 s | 559 | **Good.** Headings, emphasis, lists, table correct. Lost: header/footer, comment text, image (becomes `![](data:image/png;base64...)` with no alt). Tables get an empty header row (first row lands in the body). |
| pptx | 0.015 s | 663 | **Good.** Slide markers, notes, table, and **chart data as a table**. Picture alt text kept. Lost: bullet nesting (flattened), text inside images. |
| xlsx | 0.013 s | 462 | **Fair.** One table per sheet. Noise: `Unnamed: n` headers from the merged title, `NaN` rows. Formulas without cached values become `NaN`; files saved by real Excel carry cached values (to verify on real files in phase 1). Number formats (€) are lost. Datetimes are fine. |
| pdf (text) | 0.008 s | 436 | **Good.** Text plus a clean table (pdfplumber). Headings come out as plain lines, not `#`. |
| pdf (scan) | 0.003 s | **0** | **Empty.** No OCR. |
| msg | 0.002 s | 237 | **Fair.** From/To/Subject/plain body. Lost: **CC, date, sender name, attachments (names and content)**. The HTML body is ignored, so an HTML-only mail would come out empty. |
| png | 0.002 s | **0** | **Empty.** Only EXIF (needs the `exiftool` binary) or an LLM caption (external). No OCR. |
| txt | 0.002 s | 38 | Exact. |

- Import: 13.6 s on the first (cold) run, **0.4 s** after that. Conversion itself is milliseconds per file.
- Empty output is a normal result, not an error. Phase 1 must still create a mirror entry, with the filename as heading plus `empty: true` or similar, so the file can be found by name and `status` can list "converted to nothing".

### 3.3 Bug: lxml 6.2 breaks every `.docx`

- Symptom: `FileConversionException … DocxConverter threw ValueError: Could not find the body element`. This happened even on a one-paragraph docx.
- Cause: markitdown's `pre_process_docx` re-serialises `word/document.xml` through `BeautifulSoup(..., features="xml")`. With lxml 6.2.0, that drops every namespace prefix (`<w:body>` → `<body>`), and mammoth no longer finds the body. mammoth alone converts the file fine.
- Bisect: lxml 5.4.0 ✓, 6.0.4 ✓, 6.1.3 ✓, 6.2.0 ✗. The bs4 version (4.14 vs 4.15) makes no difference.
- Fix: `lxml<6.2` in `pyproject.toml`. The regression test `tests/test_dependencies.py` (marked `slow`) builds a minimal docx by hand. Lift the pin once that test passes on a newer lxml. Worth an upstream issue to markitdown.

### 3.4 External services audit

Runtime check: `socket.connect`, `create_connection` and `getaddrinfo` were patched to record and block. Converting all 8 samples made **0 attempts**.

Source audit of markitdown 0.1.9, listing every path that can leave the machine:

| Feature | Trigger | Default in minime |
|---|---|---|
| URL fetching (`requests`) | `convert(source)` with an `http(s)://`, `file:` or `data:` string; `convert_uri` / `convert_response` | Never reached: minime calls **only `convert_local` / `convert_stream`** |
| YouTube transcripts | YouTube URLs only (+ `youtube-transcript-api`) | Unreachable (no URLs, extra not installed) |
| LLM image captions (images, pptx pictures) | `llm_client` + `llm_model` passed in | Off: never passed unless enabled |
| Azure Document Intelligence / Content Understanding | `docintel_endpoint` / `cu_endpoint` passed in | Off: never passed, extras not installed |
| **Audio transcription (Google Web Speech)** | **Implicit**: runs for audio files whenever `speech_recognition` + `pydub` are importable | Off only because the extra isn't installed. **Not a real opt-in.** |
| Plugins | `enable_plugins=True` loads any installed `markitdown.plugin` entry point | Keep `False` |
| exiftool | Auto-detected on `PATH` / `EXIFTOOL_PATH`, run as a subprocess | Local binary; not installed here. Allowed (local). |
| magika (file-type detection) | Always | Local ONNX model, no network (confirmed) |

Requirements for phase 1:
1. Call only `convert_local` / `convert_stream`. Never `convert()` with a string that could be a URL.
2. Do not route audio files to markitdown unless `external_services.audio_transcription` is on. If `speech_recognition` is importable while the flag is off, `status` shows a warning.
3. Construct `MarkItDown(enable_plugins=False)` explicitly, and pass `llm_client` / `docintel_endpoint` only from the matching config flag.
4. Keep the socket-guard idea as a test: convert the sample set with networking blocked, assert zero attempts.

## 4. Scaffold (delivered)

- `pyproject.toml` (uv, `uv_build`), `src/minime/`, `tests/`, ruff + mypy + pytest config from the python-style template.
- `minime --help`, `minime --version`, `minime init [--root PATH] [--yes]`:
  - creates `mirror/`, `store/{notes,skills}` (git repo with an initial commit; identity and `gpgsign=false` passed per command so global git config can't interfere), `state/`, `config.yaml`;
  - safe to re-run: keeps an existing config and history, recreates only missing folders;
  - refuses home or an ancestor of home, an existing file, and any non-empty folder without `config.yaml`;
  - warns about cloud sync: `~/Library/CloudStorage/*` (OneDrive, Dropbox, Google Drive …), iCloud Drive, iCloud "Desktop & Documents" (read from Finder prefs), and legacy `~/Dropbox` / `~/OneDrive*` folders. It asks interactively, and refuses without `--yes` when not on a TTY.
- `paths.resolve_inside`: the path guard. Every write in `init` goes through it. Tests cover `..`, absolute paths, symlink escapes and sibling-prefix names (`data` vs `data-evil`).
- `config.py`: strict Pydantic (`extra="forbid"`). External services off. `server.host` is `Literal["127.0.0.1"]`, so any other host is a validation error. Default port 8765.
- `lxml<6.2` pin plus a `slow` regression test (3.3).
- Tests: 188 passing (`tests/` + docstring contract test). ruff and mypy are clean.
