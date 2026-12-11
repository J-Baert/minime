# minime — v1 plan

**Update, 10 Dec 2026:** Notes now use the same local keyword and vector search
implementation as source documents, with a separate contentless notes index.
The legacy qmd notes collection is removed during startup; note files and their
`qmd://notes/` references remain in place. Skill search also uses the local search
implementation and preserves profile filtering and supporting Markdown files.
The normal startup and store sync jobs build and refresh both local indexes. qmd
continues maintaining its skills index for compatibility and model management.

> Your personal knowledge layer: a local MCP server that serves **skills** and **knowledge** to AI agents. Agents can also maintain it.

Status: draft, 27 Nov 2026; updated after the phase 0 spike (`docs/spikes/phase-0.md`), phases 1–8 (28 Nov 2026) and phase 9 (30 Nov 2026: no copies of source documents). Version 0.1.0. Background: `../2026-11-27_session-notes.md`.

---

## 1. Principles (non-negotiable)

1. **The knowledge layer runs locally.** Server, conversion, index, versioning and search models all run on the user's machine. What the user's agent or LLM does with retrieved content is outside our scope.
2. **Original files are read-only.** No tool can write, move or delete anything outside minime's own data folder.
3. **External services are opt-in and visible.** They are off by default, turned on explicitly, labelled per document, shown in `status`, and logged.
4. **Agent writes take effect immediately, and every one can be reverted.** Each write is one git commit with a `change_id`.
5. **Search stays fresh by itself.** A file watcher, plus a full rescan at startup and every night, plus manual `ingest`.

## 2. Architecture

```
 Sources (read-only)          minime data folder (~/minime by default)
 ~/Documents/...      ──►    ├── store/  (git)  ├── notes/    knowledge written by agents/user
 configured folders          │                  └── skills/   skill library (SKILL.md packages)
   ▲                         ├── state/         docindex.sqlite (documents: pointers, offsets,
   │ read live (get,         │                  vectors, contentless FTS; no text), external-calls
   │ snippets, embedding)    │                  log, .qmd/ (qmd index for notes + skills)
   │                         └── config.yaml
   │                                 │
   └──────────────  minime MCP server (llama.cpp embedder in-process)  ◄──►  AI clients
                                     │
                             qmd (stdio child; notes + skills search; models in ~/.cache/qmd/models)
```

*Changed in phase 9 (30 Nov 2026):* there is no `mirror/` any more. Source documents are indexed by minime itself and read live from the originals; qmd only indexes the store. See "Phase 9 as built".

- **qmd collections:** `notes` (the knowledge store) and `skills` (so skills are searchable too). *Until phase 9 also `mirror` (converted sources).* The uri scheme `qmd://mirror/<source>/<path>.md` is kept for source documents, now served by minime's own index.
- **qmd index location:** a project-local qmd index (`qmd init`) in `state/.qmd/`, so the index lives inside the data folder. qmd is always run with `cwd=state/` **and `PWD=state/`**. *(Phase 2 finding:)* qmd locates the local index through `$PWD`, not the real working directory; with only `cwd` set, `qmd init` wrote `.qmd/` into the caller's folder and collections landed in the user's **global** qmd index. minime therefore also refuses to run any qmd command except `init` until `state/.qmd/index.yml` exists. The GGUF models stay in qmd's shared cache `~/.cache/qmd/models`, and the model URIs are pinned in `state/.qmd/index.yml`. *(Added after phase 0: the spike confirmed that project-local indexes work.)*
- **Mirror document format** *(superseded in phase 9: no mirror files are written; `get` renders the same top-level front-matter live, without `qmd.metadata`)* *(extended after phase 0, see spike report §2.2, §2.4, §3.2)*:
  - **Front-matter, top level** (human-readable): `source`, `source_path`, `source_rel_path`, `source_hash`, `source_size`, `source_mtime`, `converted_at`, `converter`, `mirror_format`, `status` (`ok`/`empty`/`failed`/`skipped`), `external_services: []`, plus `empty: true` and a `note` (why it failed or was skipped) when they apply. *(Fields after `source_mtime` added in phase 1.)*
  - **Front-matter, `qmd.metadata` block** (filterable in search): scalars and non-empty flat arrays **only**, e.g. `source_ext`, `source_name`, `uses_external_services: false`. **No empty arrays, nulls or nested objects**: qmd silently drops such a document from filtered search. So `external_services` is copied in only when it is non-empty.
  - **First heading written by minime**, e.g. the file name or a mail subject. qmd takes a document's title from its first heading, and markitdown's own first headings are generic ("Email Message", "Sheet1").
  - **Empty conversions are mirrored too.** A scan, image or other file that converts to no text still gets a mirror document (heading + front-matter + `empty: true`), so it can be found by name, and `status` lists it.
- The mirror is **not** in git, because it can always be rebuilt from the sources. `store/` **is** in git.
- **Data folder:** `minime init` creates a root folder and minime manages everything inside it. The default is `~/minime`. It's visible on purpose, so the user can browse their notes and skills in Finder or an editor. The location can be changed during `init`.
  - **Warning:** `init` warns if the chosen folder is inside a cloud-synced location (iCloud Drive / "Desktop & Documents" sync, OneDrive, Dropbox). Otherwise the data would leave the machine after all.

## 3. Tech choices (proposed)

| Topic | Choice | Why |
|---|---|---|
| Language | **Python 3.11+** (decided) | Jan knows it best. markitdown is Python, and the official MCP Python SDK is mature. |
| MCP | `mcp` Python SDK | Standard. Supports stdio and Streamable HTTP. |
| Conversion | `markitdown` (library), called only via `convert_local` / `convert_stream` | The chosen stack. External plugins off by default. `lxml<6.2` is pinned because lxml 6.2 breaks every `.docx` (spike §3.3). |
| Search | **qmd HTTP daemon** (`POST /query`) for search; **qmd CLI** for `collection add/remove`, `update`, `embed`, `status` | Keeps qmd unchanged and easy to upgrade. *Changed after phase 0:* every CLI query starts a new process that loads 3 models (2–6 s per search). The daemon keeps them loaded (~0.6 s). See spike §2.5. |
| Git | `git` CLI via subprocess | Simple and transparent. The user can inspect it with normal git. |
| File watching | `watchdog` | Cross-platform. |
| Config | `config.yaml` | Readable and editable by hand. |
| Packaging | `uv` / `pipx install minime` | Easy local install. No company rollout yet. |

**Runtime model:** the file watcher needs a long-running process, so minime runs as **one background daemon** (`minime serve`). It serves MCP over HTTP on `127.0.0.1` only. A thin `minime mcp` stdio shim is provided for clients that only support stdio.

`minime serve` also **starts and supervises one qmd daemon**: `qmd mcp --http --host 127.0.0.1 --port <port>`, with `cwd=state/`. It health-checks it via `GET /health` and restarts it if it dies. The `--host` flag is mandatory: without it qmd binds to "localhost", which on macOS meant `[::1]` only (spike §2.5). minime talks to it over plain JSON (`POST /query`), not over MCP.

`search(query, mode)` maps onto qmd's typed sub-queries: `keyword` → `lex`, `semantic` → `vec`, `hybrid` → `lex` + `vec`.

## 4. MCP surface (v1)

**Knowledge, read**
- `search(query, mode=keyword|semantic|hybrid, collection?, limit?)`
- `get(path_or_id)`, `multi_get(ids)`: minime **reads the store files itself** and resolves `qmd://collection/path` URIs to its own folders; *(phase 9)* a `qmd://mirror/…` document is converted live from its original. *(Changed after phase 0: `qmd get` has no JSON output, and `multi-get` adds line-number prefixes by default.)*
- `status()`: index state, sources, last sync, active external services, *(phase 9)* warnings (e.g. an offline source)
- `check_documents(source?, prune_offline?)` *(phase 9)*: removes index entries whose original is gone or unreadable; an offline source folder is only reported unless `prune_offline`

**Sources** (an agent tells minime what to index, e.g. "index ~/Documents/Projects")
- `add_source(folder, name?, include?, exclude?, reason?)` → `change_id`: registers a folder (read-only) and starts ingest
- `remove_source(name, reason?)` → `change_id`: stops indexing it and removes its index entries (the original files stay untouched); `revert` adds it back *(versioned since the 29 Nov review)*
- `list_sources()`

**Knowledge, manage** (writes only inside `store/notes/`)
- `ingest(path?)`: reconvert one source or everything
- `add_note(title, content, tags?, sources?, reason)` → `change_id` *(`sources` added in phase 6)*
- `edit_note(id, content?, title?, tags?, sources?, reason)` → `change_id`
- `delete_note(id, reason)` → `change_id`
- `reindex()`

**Skills**
- `list_skills()`, `get_skill(name)`, `get_skill_file(name, path)` (same pattern as BRAEN)
- `create_skill(...)`, `update_skill(...)`, `delete_skill(...)` → `change_id`

**Agents** *(phase 8)*
- `list_agents()`, `get_agent(name)`: subagent definitions in Claude Code's format (name, description, tools, model, prompt)
- `create_agent(...)`, `update_agent(...)`, `delete_agent(...)` → `change_id`

**Versioning**
- `history(path?, limit?)`: change_id, author (agent/user), time, reason
- `revert(change_id)`: creates a new commit, so a revert can itself be undone
- `revert_many(change_ids)` *(phase 6)*: undoes several changes (e.g. one routine run) in one new commit, all or nothing

**Catalog** *(phase 6, for routines)*
- `list_documents(source?, without_notes?)`: indexed source documents and the notes written from each
- `list_notes(tag?, stale_only?)`: notes with the state of their sources (`current`/`changed`/`unknown`/`missing`)
- `find_similar_notes(id)`: closest notes in meaning, to spot duplicates

**Skill configuration per agent**
- Profiles in `config.yaml` decide which skills (and, since phase 8, agents) a client sees, e.g. `profiles: { claude: [all], copilot: [writing, meetings] }`.
- The client picks a profile through the connection (URL path `/mcp/<profile>` or a stdio argument).

## 5. Safety guards

- **Path guard:** every write path is resolved (symlinks included) and must fall under the narrowest folder it belongs to (`mirror/`, `state/` or `store/`). Anything else is a hard error. *(Phase 1:)* all writes go through `minime.paths` (`write_text_inside`, `append_text_inside`, `delete_inside`, `prune_empty_parents`). The guard root's own last component is not followed, so a `mirror/` replaced by a symlink to elsewhere is refused too.
- Sources are only ever opened read-only, and no tool takes a source path as a write target.
- Server binds to `127.0.0.1` only. So does the qmd daemon it supervises (explicit `--host 127.0.0.1`).
- Every external call is logged to `state/external-calls.log` (time, file, service).

*Added after phase 0 (spike §2.7, §3.4):*
- **markitdown entry points:** only `convert_local` / `convert_stream`. Never `convert()` with a string, because a string that looks like a URL is fetched over the network.
- **markitdown construction:** *(changed in phase 1)* `MarkItDown(enable_builtins=False, enable_plugins=False)` plus an **explicit converter allowlist** (`minime.ingest.convert`). URL converters (YouTube, Wikipedia, Bing, RSS) and `ZipConverter` are never registered; `ImageConverter` gets no `llm_client` and no exiftool.
- **Audio files** are only handed to markitdown when `external_services.audio_transcription` is on. markitdown transcribes audio through Google automatically whenever `speech_recognition` + `pydub` are importable; there is no flag. *Changed in phase 1:* instead of a `status` warning, `AudioConverter` is simply not registered while the switch is off, so no audio (not even inside another file) can reach Google. Audio files are still mirrored, as `skipped`, so they can be found by name. Switching it on without those packages installed is a config error.
- **External services without settings are refused** *(phase 1)*: `llm_image_description` and `azure_document_intelligence` need an LLM client or an Azure endpoint, which `config.yaml` cannot express yet. Turning either on makes `ingest` stop with an error instead of silently doing nothing. `youtube_transcription` has no effect on local files and only logs a warning.
- **qmd models must be local:** `status` checks that the three model URIs in `state/.qmd/index.yml` are `hf:` (downloaded GGUF files). Any `http(s)://` embed endpoint or `typesafe:` reranker counts as an external service, so it is shown in `status` and logged.
- **The model download is the one sanctioned outbound call:** `minime setup-models` fetches the GGUF models from Hugging Face once. It is explicit, logged in `state/external-calls.log`, and no file content is sent. After that, search runs fully offline (proven in the spike under a network-denying sandbox).
- **No network test:** a test converts a sample set with sockets blocked and asserts zero connection attempts.

## 6. Phases

| # | Phase | Deliverable | Done when |
|---|---|---|---|
| 0 | **Spikes & scaffold** | Repo structure, `pyproject`, CLI skeleton, config loader. Test qmd install and model download on macOS, its `--json` output, and markitdown on a set of sample files. | `minime --help` works; a spike report records what qmd and markitdown can and can't do |
| 1 | **Ingestion** | Source config, markitdown conversion, mirror with front-matter, manifest (skip unchanged files), deletes, external services opt-in and logged. `minime ingest` + full rescan. | A mixed folder (pdf/docx/pptx/xlsx/msg) is correctly mirrored, and a second run only processes changes |
| 2 | **Search over MCP** | `minime setup-models` (see below), qmd collections, supervised qmd daemon, `search`/`get`/`multi_get`/`status`, `add_source`/`remove_source`/`list_sources`, daemon + HTTP + stdio shim. | In Claude Desktop/Code you say "index folder X" and can then search it |
| 3 | **Store + versioning** | git store, note CRUD, `change_id`, `history`, `revert`, path guard. | An agent adds, edits, deletes and reverts a note. Every attempt to write outside the store fails (tests cover this) |
| 4 | **Skills module** | Skill library, read and manage tools, profiles per client. | One client sees a different skill set than another, and an agent can add a skill and revert it |
| 5 | **Sync** | Watcher + rescan at startup and nightly. | Editing a Word file is searchable within seconds; changes made while the service was off are picked up at startup |
| 6 | **Routines as skills** | First built-in routines: "process inbox folder", "turn meeting notes into a knowledge note", "find stale/duplicate notes". | An agent runs a routine end to end, and its changes can be reverted |
| 7 | **Hardening** | Test suite, README, Claude Desktop + Claude Code config examples, logging, error handling. | A colleague can install it with the README alone |
| 8 | **Subagents** *(added 28 Nov 2026, Jan)* | Subagent definitions in the store, served over MCP and loadable by Claude Code natively, plus one built-in agent. | A Claude Code session delegates to a minime agent that uses minime's tools, and an agent change can be reverted |
| 9 | **No copies** *(added 30 Nov 2026, Jan: privacy)* | Source documents indexed without storing their text; read live from the originals; `check` removes broken links. | No sentence of a source file is found anywhere in the data folder, and search still works by keyword and meaning |

Phases 1–3 make an **MVP that is usable right away**: searchable files plus notes that agents maintain.

**Phase 1 as built** *(28 Nov 2026)*:
- **CLI:** `minime source add <folder> [--name] [--include GLOB] [--exclude GLOB]`, `minime source list`, `minime source remove <name>`, `minime ingest [--source NAME] [--force]`. The phase 2 MCP tools `add_source`/`remove_source`/`list_sources` will call the same functions in `minime.sources`. `source add` rewrites `config.yaml`, so hand-written comments in it are lost (the standard header stays).
- **Source names** double as folder names under `mirror/`: letters, digits, `-` and `_`, at most 64 characters, unique. Derived from the folder name when not given. A source may not lie inside the data folder; a source that *contains* it (e.g. the home folder) is fine, and scans skip the data folder.
- **Selection:** hidden files and folders, Office lock files (`~$…`), symlinks and unsupported extensions are skipped. Globs without `/` match the file name anywhere; globs with `/` match the relative path, with `**` for any depth. Exclude wins over include. Files over 100 MB are mirrored as `skipped`.
- **Mirror path:** `mirror/<source>/<relative path>.md`, keeping the original extension (`plan.pdf.md`), so `plan.pdf` and `plan.docx` never collide.
- **Manifest** (`state/manifest.json`): per file the size, mtime, SHA-256, status, mirror path and a *fingerprint* (markitdown version + mirror format + the external services that apply to that file type). Same size and mtime and fingerprint → skipped without reading. Otherwise the file is hashed; the same hash only refreshes the manifest. A different fingerprint (markitdown upgrade, audio switched on) converts again.
- **Failures** are mirrored with `status: failed` and the error in `note`, and are **not retried** until the file or the fingerprint changes, or `--force`. One broken file never stops a run.
- **Deletes:** a deleted file loses its mirror document (empty folders are pruned). A source removed from the config loses its whole mirror folder. A source folder that is missing (e.g. an unmounted drive) is reported and its mirror is **kept**. Mirror files no manifest entry accounts for are swept.
- **Archives** (`.zip`) are out of scope for v1.

**Phase 2 as built** *(28 Nov 2026)*:
- **CLI:** `minime serve` (foreground daemon), `minime mcp [--profile]` (stdio shim), `minime setup-models [--trust-system-certificates]`, `minime status`, `minime search`. `minime ingest` also refreshes the index once one exists.
- **The stdio shim forwards to `minime serve`** over HTTP instead of running its own server, so there is one writer and one watcher however a client connects. If `serve` is not running, the shim says so.
- **MCP over HTTP:** `/mcp/<profile>` per profile in `config.yaml`, plus `/health`. The SDK's DNS-rebinding protection is on (a wrong `Host` header is refused). Tool errors carry minime's own message to the agent.
- **Search:** `hybrid` falls back to `keyword` (with a note) when the models are missing; `semantic` then fails with "run `minime setup-models`". `keyword` skips the reranker, so it needs no models. `get` reads through the path guard: `..`, absolute paths and symlinks out of a collection are refused.
- **No implicit downloads:** every qmd process except `setup-models` runs with `HF_ENDPOINT` pointed at a closed local port, and embedding only runs when all three models are present in qmd's cache.
- **No proxies on loopback:** the qmd HTTP client and the shim ignore `HTTP(S)_PROXY`, so traffic to `127.0.0.1` cannot be routed through a corporate proxy.
- **qmd daemon supervision:** health check every 15 s with restart; a daemon left over from a crashed run is found through `state/qmd-daemon.pid` and stopped. `serve` turns SIGTERM into a normal exit (uvicorn re-raises it, which would otherwise skip cleanup).
- **Background jobs:** ingest and reindex run on one worker thread; identical waiting jobs collapse into one. `add_source` returns at once; `status` shows running, waiting and recent jobs.
- **`setup-models` and TLS inspection:** instead of exporting one named root, minime exports all certificates of the macOS System keychain (the roots the Mac already trusts) to `state/system-ca.pem`, only with the user's OK, and reuses that file on later runs. A pull that shows no output for 90 s is stopped.
- Client setup: `docs/clients.md`.

**Phase 3 as built** *(28 Nov 2026)*:
- **Commit format:** subject (`add_note: <title>`, `edit_note: <id>`, ...), the agent's reason as body, and git trailers `Change-Id: c-<12 hex>`, `Minime-Author: agent|user`, `Minime-Profile: <profile>`, and `Minime-Reverts: <change_id>` on reverts. Plain `git log` in `store/` stays readable.
- **Hand edits** made in Finder or an editor are committed first, as their own `user` change, before any agent change. So an agent commit never swallows them, and each can be reverted separately.
- **Every agent write needs a reason.** A change that alters nothing is refused ("Nothing changed"). If a write fails halfway, its partial writes are discarded.
- **Revert** creates a new commit (so it can be reverted). If later changes touched the same lines, the revert is refused and the store is left as it was.
- **git hardening:** the store's git runs with hooks disabled, signing off and a fixed identity, so a global git setup can neither block nor run code on minime's commits (tested with a hostile global config).
- **Notes:** `store/notes/<id>.md`, flat. The id is derived from the title (lower case, digits, `-`) and never changes; edits keep it. Front-matter: `id`, `title`, `tags`, `created`, `updated`, and `qmd.metadata.kind: note` (+ `tags` when present). Hand-written notes without front-matter are read too.
- **Tools:** `add_note`, `edit_note` (omitted fields stay), `delete_note`, `history(path?)`, `revert(change_id)`. CLI: `minime history [path]`, `minime revert <change_id>`, so the user can undo agent changes without an agent.

**Phase 4 as built** *(28 Nov 2026)*:
- **Package format:** `store/skills/<name>/SKILL.md` plus optional text files. `SKILL.md` front-matter: `name`, `description`, `tags`, and `qmd.metadata` (`kind: skill`, `skill: <name>`, `tags`). minime adds `# <name>` when the body has no heading. Names: lower case letters, digits, `-`. Extra files: plain relative paths only (no `..`, no hidden parts, not `SKILL.md`), text only, at most 50 files of 500 000 characters.
- **Profiles** (`profiles:` in `config.yaml`): an entry matches a skill **by name or by tag**; `all` matches everything; an unknown profile sees nothing. The local CLI (no profile) sees every skill. *Decided while building:* the plan's example (`copilot: [writing, meetings]`) did not say whether entries are names or categories; both work now.
- **Invisible means absent:** a profile cannot list, read, update or delete a skill it cannot see; it gets "No skill named ...". Search results and `get` hide such skills too. A profile *can* create a skill it will not see afterwards; `create_skill` then returns `visible_to_you: false`.
- **Versioning:** create, update and delete are one commit each, like notes, so `revert` works on them.
- **Tools:** `list_skills`, `get_skill`, `get_skill_file`, `create_skill`, `update_skill` (omitted fields stay; `files` adds or overwrites, `remove_files` deletes), `delete_skill`.

**Phase 5 as built** *(28 Nov 2026)*:
- **Watcher:** watchdog (FSEvents on macOS) on every existing source folder and on `store/`. Events are routed to a source or to the store and **debounced** (`sync.debounce_s`, default 2 s), so a burst of saves becomes one job. A changed source gets an incremental ingest of that source (whole-folder scan; unchanged files cost one `stat`), then a reindex. A changed store gets its hand edits committed as a `user` change, then a reindex.
- **Ignored events:** anything inside minime's own data folder (a source may contain it, e.g. the home folder), hidden files and folders below a watched folder, Office lock files, and `store/.git`. So minime never reacts to its own writes.
- **Startup:** `serve` queues a store sync and a full ingest, which picks up changes made while minime was off. **Nightly:** a full ingest at `sync.nightly_at` (local time, default `03:00`).
- **Watch list follows the config:** every 10 s the watcher re-reads the sources, so `add_source`/`remove_source` and hand edits to `config.yaml` take effect without a restart. A source folder that is missing (unplugged drive) is simply not watched.
- **Measured:** a new `.docx` saved into a watched source was found by keyword search **2.4 s** later (2 s debounce + convert + index + embed); a file added while `serve` was stopped was searchable 2.4 s after `serve` started.
- Config: `sync: {watch: true, nightly_at: "03:00", debounce_s: 2.0}`.

**After phase 5** *(28 Nov 2026, from Jan's answers to Q6 and Q7)*:
- **Embedding model is a setting:** `search.embed_model` in `config.yaml`, default `embeddinggemma-300M` (multilingual enough in the Q6 comparison; `Qwen3-Embedding-0.6B` is the tested alternative). Only local `hf:…/….gguf` URIs are accepted; a remote embedding endpoint would send content off the machine. minime writes the model into `state/.qmd/index.yml` (at `serve` start, on every reindex, and before `setup-models` pulls). `state/embedded-model.txt` records which model made the current vectors; when they differ, the next embed is a full `qmd embed -f`. A running `serve` keeps its loaded model until it restarts.
- **qmd's trust gate:** qmd treats a project-local `index.yml` as untrusted when it names custom models or collection folders outside its project (`state/`). Untrusted and without a terminal, qmd **silently skips those collections and falls back to its default models**. Until now this only worked because `qmd collection add` recorded an approval, in the user's **global** `~/.config/qmd/trusted.json`; switching the model would have re-armed the gate and quietly emptied every search. minime now sets `QMD_CONFIG_DIR=state/qmd-config` (qmd's own config and trust file stay in the data folder) and `QMD_TRUST_LOCAL_CONFIG=1` (minime writes that `index.yml` itself). A slow test with real qmd covers the model switch.
- **`setup-models` stall guard fixed:** a TLS-blocked `qmd pull --progress` redraws a spinner forever, and every redraw counted as progress, so the 90 s guard never fired. Only output with new text counts now.
- **Mail (Q7, option b-light):** minime's own converters in `minime/ingest/mail.py` replace markitdown's `.msg` converter and add `.eml`. A mail is mirrored as a header block (From with name and address, To, Cc, Date, attachment names) plus the body: the plain-text body, else the HTML body converted to markdown. Attachment content is not converted (b-full, later if needed); inline signature images and hidden attachments are left out of the list. Mails carry their own fingerprint suffix (`mail-v1`), so only mails are converted again.

**Phase 6 as built** *(28 Nov 2026)*:
- **Routines are skill packages** shipped in the package (`src/minime/routine_skills/`): `process-inbox`, `meeting-notes-to-note`, `tidy-notes`, tagged `routine`. `minime init` copies the missing ones into `store/skills/` as one change by author `minime`; after that they are ordinary skills (editable, versioned, revertable). An installed routine is never overwritten, so user edits survive; a deleted one comes back on the next `init`. Not installed by `serve`, so deleting one sticks until the user re-runs `init`.
- **Provenance:** notes can name the mirrored documents they were written from (`sources`). minime stores each uri with the original's `source_hash` at that moment. That makes routines incremental and checkable without moving any original: `list_documents(without_notes=true)` is "the inbox still to process", and `list_notes(stale_only=true)` is "notes whose original changed or disappeared". Passing `sources` again in `edit_note` marks the note current.
- **Undo a run:** `revert_many(change_ids)` reverts several changes newest first in one commit, all or nothing (an unknown id or a conflict changes nothing). Routines end by reporting their change_ids.
- **Duplicates:** `find_similar_notes` runs a semantic search over the notes with the note's title and opening text. Measured live: the same content reworded scored ~0.6, the same content in another language ~0.5, related-but-different notes up to 0.5, so there is no safe automatic threshold. `tidy-notes` therefore always reads both notes and asks before merging or deleting.
- **The inbox** is a source named `inbox`; minime never moves processed files (principle 2), the user clears the folder when they like.
- **Done-when check:** `tests/test_routine_run.py` drives `process-inbox` through an MCP client (list → get → add_note with sources → nothing left → `revert_many` → all back). Live with real qmd: 6 inbox documents (incl. a `.msg`) became 6 notes, search over the notes worked cross-language, and one `revert_many` undid the run.
- **Also fixed:** `render_skill_md` wrote the tag list twice as the same object, so YAML dumped anchors (`&id001`/`*id001`) into every tagged `SKILL.md`.
- `service.py` split: skill tools moved to `SkillDesk` (`service.skills`), search types to `search.py`, the ingest summary to the pipeline.

**Phase 7 as built** *(28 Nov 2026, version 0.1.0)*:
- **README** written for a colleague installing from scratch: prerequisites, install (`uv tool install`), init, models, serve, connecting Claude Code (`claude mcp add --scope user …`) and Claude Desktop, routines, config and CLI reference, run at login, troubleshooting, update, uninstall. `docs/clients.md` holds the client details.
- **Verified by doing it:** a scratch `uv tool install` of the repo, then `init`, `setup-models`, `doctor`, and `serve` under the bare environment a LaunchAgent gets (`HOME` + the README's `PATH`): sources were mirrored and searched, the Claude Desktop bridge answered with a bare `PATH`, and the README's plist passes `plutil -lint`.
- **Run at login is a README recipe, not a command:** writing `~/Library/LaunchAgents` would break principle 2 (no writes outside the data folder), so the user creates the plist.
- **`minime doctor`:** checks git, qmd (and warns outside the tested 2.9.x), the data folder, cloud sync, the index, the models, whether `serve` runs, and external services; every problem comes with the command that fixes it. Exit 1 only when something blocks minime.
- **Logging:** `serve` also logs to `state/logs/minime.log` (1 MB, three rotations), through a guarded helper in `minime.paths`.
- **Error handling:** an unexpected exception in a tool is logged with its traceback and reaches the agent as a plain sentence; in the CLI it prints one line and exits 70 (`-v` shows the traceback); Ctrl-C exits 130. `serve` checks its own port before starting anything (before, it started qmd and logged "serving" before failing).
- **Fixes found while hardening:** the Claude Desktop bridge did not pass on minime's instructions or version, so Desktop agents never learned about routines; `sync.nightly_at: 13:30` typed without quotes was read by YAML as the number 810 and rejected.
- **Dependencies:** `uv tool install` ignores `uv.lock`, so `pyproject.toml` now caps the libraries whose APIs minime calls (`mcp<3`, `markitdown<0.2`, `httpx2<3`, `watchdog<8`) and declares `httpx2` and `olefile`, which minime imports directly.

**Phase 8 as built** *(28 Nov 2026)*:
- **Why:** Jan asked whether minime could also provide subagents to Claude sessions. An MCP server cannot register subagents in Claude Code; Claude Code reads them from `~/.claude/agents/`, `.claude/agents/` or plugins. So minime keeps the definitions and offers them two ways.
- **Format:** `store/agents/<name>.md`, Claude Code's own subagent file: front-matter `name`, `description`, optional `tools` (one comma-separated string; omitted = inherit every tool) and `model`, plus minime's `tags`; the body is the system prompt. Unknown keys (e.g. `color`) are kept on update. Hand-written files are read leniently (`tools` as a list is fine). Symlinked files are ignored. Agents are **not** in the search index: `list_agents` is enough, and qmd stays as it was.
- **Native in Claude Code:** the user links the folder once, `ln -s ~/minime/store/agents ~/.claude/agents/minime`; minime never writes into `~/.claude` (principle 2). *Spike:* Claude Code 2.1 loads agents from a symlinked subfolder of `.claude/agents/`, and ignores extra front-matter keys. `minime doctor` reports whether the link exists (only when `~/.claude` exists). Through the link Claude Code sees **every** agent; profiles only filter the MCP tools.
- **Over MCP:** `list_agents`, `get_agent`, `create_agent`, `update_agent`, `delete_agent`, filtered by the same profile entries as skills (name, tag or `all`); an invisible agent behaves as missing. Every write is one commit, so `revert` and `history` work as for notes and skills.
- **Built-in agent:** `minime-researcher` (read-only: `search`, `get`, `multi_get`, `list_notes`, `list_documents`) answers questions from the knowledge layer with `qmd://` sources, so search results stay out of the main conversation. `minime init` installs it like the routines (one change by `minime`, never overwritten). Its `tools` use the `mcp__minime__…` names, so it assumes the MCP server is registered as `minime` (as the README says).
- **Risk noted:** an agent can create a subagent with broad tools, which Claude Code then offers natively through the link. This is the same trust level as skills; every such change is versioned, shows the profile that made it in `history`, and can be reverted.
- **Done-when check:** headless Claude Code with only a project-level link and the MCP server: it delegated a question to `minime-researcher`, which called `mcp__minime__search` and `mcp__minime__get` and answered with the right `qmd://` source. Unit tests cover format, profiles, versioning, MCP, built-ins and the doctor check.

**Review fixes** *(29 Nov 2026, from a code review Jan ran)*:
- **qmd has no network port any more.** It ran as `qmd mcp --http` on `127.0.0.1:<qmd_port>` without authentication, so any local process (or another user on the Mac) could query the whole index and bypass minime's profile filtering. qmd 2.9 offers no Unix socket and no auth for HTTP, but `qmd mcp` without `--http` speaks MCP over stdio. `serve` now keeps one such child process and talks to it over its pipes (`minime.qmd_search`: a small synchronous JSON-RPC client; calls serialised, a timed-out call kills the process and the supervisor restarts it). The same `query` tool takes the same `searches` body. `server.qmd_port` is gone; older config files with it still load. `minime search` starts its own short-lived qmd (it cannot reach `serve`'s): keyword search takes about 1 s, semantic about 4 s because it loads the models. minime's own port (`server.port`) is still loopback without authentication: the designed surface, with its filtering.
- **git runs isolated everywhere.** `minime init` ran `git init` and the first commit with the user's global config active, so a global `init.templateDir` could install a hook that the first commit then ran. `minime.git_safety` now builds every git call for `init` and the store: global and system config not read (`GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM=/dev/null`), `GIT_*` variables dropped (`GIT_DIR` could point git elsewhere), `core.hooksPath=/dev/null`, `core.fsmonitor=false`, no signing, fixed identity, `git init --template=` and `commit --no-verify`.
- **The data folder is owner-only.** Files and folders inherited the caller's umask (usually `022`), so a data folder in a shared location left the mirror, notes, logs and config readable by other users of the Mac. The CLI now sets umask `077` at startup (qmd and git children inherit it: new files `0600`, folders `0700`), `init` and `serve` reset the data folder itself to `0700` when it is looser (one mode protects everything below it), and `doctor` warns with the `chmod` command.
- **Source changes are versioned.** `add_source`/`remove_source` rewrote `config.yaml` and deleted mirror data without a change id, contradicting principle 4. `config.yaml` stays the configuration (and stays hand-editable), but every add or remove through the tools is now also one store change that writes or deletes `store/sources/<name>.yaml` (`minime.source_desk`). Both tools return a `change_id` and show in `history`. After `revert`/`revert_many`, minime applies the records the revert touched to `config.yaml`: an undone removal re-adds the source and mirrors it again (the mirror is derived data, rebuilt from the originals), an undone add removes it. A source configured by hand is recorded first (`record source: <name>`, by `minime`) so its removal can be undone too. Records are a log, not configuration: editing one by hand changes nothing. The CLI's `minime source add/remove` stay unversioned: they are the user's own edits, like editing `config.yaml`.
- **Source removal no longer races ingest.** `remove_source` deleted the mirror and manifest entries on the calling thread while the job worker could be ingesting that source, which could write them back. The config change still happens at once; the cleanup is now a job on the same single worker, so it runs after any ingest in progress, and it is skipped when the source was added again in the meantime.

**Phase 9 as built** *(30 Nov 2026; spike: `docs/spikes/no-copy-index.md`)*:
- **Why:** Jan's goal is privacy: no readable copy of a document should exist outside its original location. The mirror plus qmd stored each document's text three times (`mirror/`, qmd's `content` table, qmd's FTS table), and qmd 2.9 cannot run without storing text, so source documents left qmd.
- **Decided (Jan, 30 Nov):** option 1 of the spike (minime's own index); embeddings through **llama-cpp-python** with the GGUF qmd already downloaded (no new download; compiles at install, needs the Xcode command-line tools); a **cloud-only** OneDrive/iCloud original is downloaded by `get` but never for a snippet; a **missing source folder** is reported, never removed, until the user checks and asks (`--prune-offline`).
- **Index** (`state/docindex.sqlite`, `minime.docindex.store`): per file the source, path, hash, size, mtime, fingerprint, status, note, external services and embedding model; per chunk (about 2 000 characters, 200 overlap, ending at a paragraph, line or word) the character offsets and a float32 vector. Keyword search is a **contentless** FTS5 table (`content=''`): words and positions, no text. File names (and a mail's subject) are indexed as words too, so empty conversions stay findable by name. `secure_delete` zeroes deleted rows and `auto_vacuum` returns freed pages. The file is opened through the path guard (`open_database_inside`).
- **No text on disk:** ingest converts in memory, chunks, embeds and indexes, then drops the conversion. Snippets, `get` and later embedding (`embed_pending`, for documents indexed while the model was missing or after a model change) convert the original again, with a 16-entry in-memory cache keyed by path, size and mtime. A test ingests real files and asserts that no sentence from them appears in any file under the data folder; on the real OneDrive source, 0 of 71 sampled phrases were found.
- **Search:** keyword (BM25 over chunks), semantic (cosine over all vectors in numpy, reloaded only when the index generation changes) and hybrid (reciprocal rank fusion, k = 60), best chunk per document. Without a collection, document hits and qmd's note/skill hits are fused by rank. Embedding prompts match qmd's (`title: … | text: …` / `task: search result | query: …` for embeddinggemma). No reranker and no query expansion for documents yet; add them back if real queries show the need.
- **Snippets** are cut from a live conversion at the chunk's offsets, and withheld with a note when the original is cloud-only, missing, offline, changed since indexing (offsets would be wrong), or was converted by an external service (a snippet must not send it again).
- **`get` on a document** probes the original, converts it live and renders the old front-matter plus `read_live: true`; a changed original is returned as it is now, marked `stale: true`, and its source is queued for ingest. A gone original gives an error that points to `check`.
- **`check`** (`minime check`, MCP `check_documents`, and before every full ingest: startup and nightly) probes every indexed original without reading it (`lstat`, `os.access`, the macOS `SF_DATALESS` flag): missing or unreadable → entry removed; changed → reported; cloud-only → kept; whole source folder missing → kept, shown in `status.warnings` and by a non-zero exit of `minime check`, removed only with `prune_offline`.
- **Migration:** the first ingest or reindex deletes `mirror/` and `state/manifest.json`, removes qmd's `mirror` collection and runs `qmd cleanup` (drops the stored text and vacuums). The conversion fingerprint changed (`index-v2`), so every file is indexed again. Uris stay `qmd://mirror/<source>/<path>.md`, so note provenance keeps working; `source_hash` is still the SHA-256 of the original.
- **Measured** (OneDrive source, 136 files, 1.4 MB of text): first index 65 s with Metal (`n_gpu_layers=-1`; 4 min 35 s CPU only), index file 4.7 MB (about 2.4 MB vectors). Searches 0.01–0.8 s, the first semantic one about 3 s while the model loads.
- **Open:** a search-quality benchmark of the new document search against qmd on a fixed query set (the spike's sub-question) is not done yet; a `get` of a document converted by an external service calls that service again (logged; only audio transcription can be on today). Snippets never do: such hits show a note instead.

**`minime setup-models` (phase 2)** *(added after phase 0, spike §2.5)*: it runs `qmd pull` itself, with progress and a stall timeout. On corporate networks, HTTPS often goes through a TLS-inspecting proxy whose root CA Node does not trust. `qmd pull` then **hangs forever without an error**. On a stall or a certificate error, `setup-models` explains this. With the user's OK, it exports that inspection root from the macOS System keychain to `state/` and retries with `NODE_EXTRA_CA_CERTS`. That adds one CA; it never disables TLS verification. The download is logged as an external call.

## 7. Out of scope for v1

- Company-wide rollout and distributing models internally
- Sources that aren't files (Outlook/Teams/OneNote via API)
- A UI (CLI + MCP only)
- Sync between machines

## 8. Open questions

1. ~~Language~~ → **Python** (decided).
2. ~~Data folder~~ → `minime init` creates a root folder (default `~/minime`, visible, configurable) and manages it (decided).
3. ~~First sources~~ → nothing is preconfigured. An agent adds folders via `add_source` (decided).
4. ~~Clients~~ → **Claude first**: Claude Desktop and Claude Code (decided). Others come later.
5. ~~Dev workflow~~ → **Claude Code runs locally on the Mac** in `minime/` (decided). It needs a full shell, git, and local qmd/markitdown tests. Context for Claude Code is in `CLAUDE.md` at the repo root.
6. **Embedding model: keep the default or go multilingual?** qmd's default `embeddinggemma-300M` is English-optimised, and much AE content is Dutch. In the spike, NL↔EN retrieval already worked on a small corpus. The alternative is `Qwen3-Embedding-0.6B` via `QMD_EMBED_MODEL`, which is multilingual, larger, and needs a full re-embed. *Proposal:* decide in phase 2 on real data, by comparing both on a handful of Dutch and English queries.
   **Decided (2026-11-28, Jan): multilingual is a must.** Expect Dutch and English mostly, plus French and German. → First plan: switch the embed model to `Qwen3-Embedding-0.6B` (pinned as `models.embed` in `state/.qmd/index.yml`, so `status` and the model check see it), followed by a full re-embed. Downloaded on 2026-11-28 (639 MB). The reranker (`qwen3-reranker-0.6b`) is already multilingual.
   **Measured (28 Nov, synthetic set, not real data):** 20 short documents (5 each in NL, EN, FR, DE, 8 of them near-duplicate distractors such as sick leave next to vacation) and 16 queries, each in a different language from its target. Semantic search: `embeddinggemma` put the target first 16/16, `Qwen3-Embedding` 14/16 (the other two at rank 2, behind a distractor). Hybrid search: 16/16 against 13/16. So despite qmd's "English-optimised" label, `embeddinggemma` handled cross-lingual NL/EN/FR/DE at least as well here, at half the size. **Decided (28 Nov, Jan): back to `embeddinggemma` as the default** (334 MB vs 639 MB, about 150 MB vs 1.2 GB memory while embedding, about 2.5× faster to embed, and no worse in this test). Qwen3 stays one setting away (`search.embed_model`). Re-run the comparison on real documents once a real source is added.
7. ~~Mail content that markitdown drops~~ → **b-light (decided 2026-11-28, Jan):** recover CC, date, sender name and HTML-only bodies, read `.eml` too, no attachment content yet. See "After phase 5" in §6. Original question: **recover it, or accept the loss?** markitdown's `.msg` converter keeps From/To/Subject/plain body only. It loses CC, date, sender name, the HTML body (an HTML-only mail comes out empty) and attachments. Options: (a) accept it for v1; (b) in phase 1, read the missing fields with `olefile` ourselves, and mirror each attachment as its own document linked to the mail.
