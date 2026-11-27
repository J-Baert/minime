# minime — v1 plan

> Your personal knowledge layer: a local MCP server that serves **skills** and **knowledge** to AI agents. Agents can also maintain it.

Status: draft, 27 Nov 2026. Background: `../2026-11-27_session-notes.md`.

---

## 1. Principles (non-negotiable)

1. **The knowledge layer runs locally.** Server, conversion, mirror, index, versioning and search models all run on the user's machine. What the user's agent or LLM does with retrieved content is outside our scope.
2. **Original files are read-only.** No tool can write, move or delete anything outside minime's own data folder.
3. **External services are opt-in and visible.** They are off by default, turned on explicitly, labelled per document, shown in `status`, and logged.
4. **Agent writes take effect immediately, and every one can be reverted.** Each write is one git commit with a `change_id`.
5. **Search stays fresh by itself.** A file watcher, plus a full rescan at startup and every night, plus manual `ingest`.

## 2. Architecture

```
 Sources (read-only)          minime data folder (~/minime by default)
 ~/Documents/...      ──►    ├── mirror/        markitdown output (.md + front-matter)
 configured folders          ├── store/  (git)  ├── notes/    knowledge written by agents/user
                             │                  └── skills/   skill library (SKILL.md packages)
                             ├── state/         manifest (hash/mtime per source), external-calls log
                             └── config.yaml
                                     │
                             qmd (index + hybrid search, local GGUF models)
                                     │
                             minime MCP server  ◄──►  AI clients (Claude, Copilot, Cursor, …)
```

- **qmd collections:** `mirror` (converted sources), `notes` (the knowledge store) and `skills` (so skills are searchable too).
- **Mirror front-matter:** `source_path`, `source_hash`, `source_mtime`, `converted_at`, `converter`, `external_services: []`.
- The mirror is **not** in git, because it can always be rebuilt from the sources. `store/` **is** in git.
- **Data folder:** `minime init` creates a root folder and minime manages everything inside it. The default is `~/minime`. It's visible on purpose, so the user can browse their notes and skills in Finder or an editor. The location can be changed during `init`.
  - **Warning:** `init` warns if the chosen folder is inside a cloud-synced location (iCloud Drive / "Desktop & Documents" sync, OneDrive, Dropbox). Otherwise the data would leave the machine after all.

## 3. Tech choices (proposed)

| Topic | Choice | Why |
|---|---|---|
| Language | **Python 3.11+** (decided) | Jan knows it best. markitdown is Python, and the official MCP Python SDK is mature. |
| MCP | `mcp` Python SDK | Standard. Supports stdio and Streamable HTTP. |
| Conversion | `markitdown` (library) | The chosen stack. External plugins off by default. |
| Search | `qmd` called through its CLI (`--json`) | Keeps qmd unchanged and easy to upgrade. Must check the JSON output in phase 0. |
| Git | `git` CLI via subprocess | Simple and transparent. The user can inspect it with normal git. |
| File watching | `watchdog` | Cross-platform. |
| Config | `config.yaml` | Readable and editable by hand. |
| Packaging | `uv` / `pipx install minime` | Easy local install. No company rollout yet. |

**Runtime model:** the file watcher needs a long-running process, so minime runs as **one background daemon** (`minime serve`). It serves MCP over HTTP on `127.0.0.1` only. A thin `minime mcp` stdio shim is provided for clients that only support stdio.

## 4. MCP surface (v1)

**Knowledge, read**
- `search(query, mode=keyword|semantic|hybrid, collection?, limit?)`
- `get(path_or_id)`, `multi_get(ids)`
- `status()`: index state, sources, last sync, active external services

**Sources** (an agent tells minime what to index, e.g. "index ~/Documents/Projects")
- `add_source(folder, name?, include?, exclude?)`: registers a folder (read-only) and starts ingest
- `remove_source(name)`: stops indexing it and removes its mirror copies and index entries (the original files stay untouched)
- `list_sources()`

**Knowledge, manage** (writes only inside `store/notes/`)
- `ingest(path?)`: reconvert one source or everything
- `add_note(title, content, tags?, reason)` → `change_id`
- `edit_note(id, content, reason)` → `change_id`
- `delete_note(id, reason)` → `change_id`
- `reindex()`

**Skills**
- `list_skills()`, `get_skill(name)`, `get_skill_file(name, path)` (same pattern as BRAEN)
- `create_skill(...)`, `update_skill(...)`, `delete_skill(...)` → `change_id`

**Versioning**
- `history(path?, limit?)`: change_id, author (agent/user), time, reason
- `revert(change_id)`: creates a new commit, so a revert can itself be undone

**Skill configuration per agent**
- Profiles in `config.yaml` decide which skills a client sees, e.g. `profiles: { claude: [all], copilot: [writing, meetings] }`.
- The client picks a profile through the connection (URL path `/mcp/<profile>` or a stdio argument).

## 5. Safety guards

- **Path guard:** every write path is resolved (symlinks included) and must fall under `store/`. Anything else is a hard error.
- Sources are only ever opened read-only, and no tool takes a source path as a write target.
- Server binds to `127.0.0.1` only.
- Every external call is logged to `state/external-calls.log` (time, file, service).

## 6. Phases

| # | Phase | Deliverable | Done when |
|---|---|---|---|
| 0 | **Spikes & scaffold** | Repo structure, `pyproject`, CLI skeleton, config loader. Test qmd install and model download on macOS, its `--json` output, and markitdown on a set of sample files. | `minime --help` works; a spike report records what qmd and markitdown can and can't do |
| 1 | **Ingestion** | Source config, markitdown conversion, mirror with front-matter, manifest (skip unchanged files), deletes, external services opt-in and logged. `minime ingest` + full rescan. | A mixed folder (pdf/docx/pptx/xlsx/msg) is correctly mirrored, and a second run only processes changes |
| 2 | **Search over MCP** | qmd collections, `search`/`get`/`multi_get`/`status`, `add_source`/`remove_source`/`list_sources`, daemon + HTTP + stdio shim. | In Claude Desktop/Code you say "index folder X" and can then search it |
| 3 | **Store + versioning** | git store, note CRUD, `change_id`, `history`, `revert`, path guard. | An agent adds, edits, deletes and reverts a note. Every attempt to write outside the store fails (tests cover this) |
| 4 | **Skills module** | Skill library, read and manage tools, profiles per client. | One client sees a different skill set than another, and an agent can add a skill and revert it |
| 5 | **Sync** | Watcher + rescan at startup and nightly. | Editing a Word file is searchable within seconds; changes made while the service was off are picked up at startup |
| 6 | **Routines as skills** | First built-in routines: "process inbox folder", "turn meeting notes into a knowledge note", "find stale/duplicate notes". | An agent runs a routine end to end, and its changes can be reverted |
| 7 | **Hardening** | Test suite, README, Claude Desktop + Claude Code config examples, logging, error handling. | A colleague can install it with the README alone |

Phases 1–3 make an **MVP that is usable right away**: searchable files plus notes that agents maintain.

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
