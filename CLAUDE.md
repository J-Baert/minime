# CLAUDE.md — minime

minime is a **personal knowledge layer**. It is a local MCP server that serves **skills** and **knowledge** to AI agents. Agents can also maintain it: add, edit, delete and revert.

- **Plan:** `docs/PLAN.md`. Read it first. It contains the architecture, the MCP surface, the phases and the open questions.
- **Users:** `README.md` is the install and usage guide; keep it true when commands, config or defaults change.
- **Background and decisions:** `../2026-11-27_session-notes.md` (outside the repo, in the parent folder).

## Non-negotiable principles

1. **The knowledge layer runs locally.** No data from the layer leaves the machine, except through external services the user has explicitly turned on.
2. **Original files are read-only.** No code path may write, move or delete anything outside minime's own data folder. Every write path goes through the path guard, and tests must prove it.
3. **External services** (e.g. markitdown audio transcription, LLM image descriptions, Azure Document Intelligence) are **off by default**. They are turned on explicitly, labelled per document in front-matter, shown in `status`, and logged.
4. **Every agent write is one git commit in `store/`** with a `change_id`, and can be reverted with `revert(change_id)`.
5. The server binds to `127.0.0.1` only.

## Stack

- Python 3.11+, managed with `uv`
- `mcp` (official Python SDK), `markitdown`, `watchdog`, `pyyaml`
- `qmd` (npm `@tobilu/qmd`): a supervised HTTP daemon on `127.0.0.1` for search (`POST /query`), and the CLI for collections/update/embed/status. Index in `state/.qmd/`.
  qmd finds its local index through `$PWD`, not the real working directory: only call it through `minime.qmd` (which sets `cwd` and `PWD` to `state/`, `QMD_CONFIG_DIR` to `state/qmd-config/` and `QMD_TRUST_LOCAL_CONFIG=1`), or it touches the user's global qmd config, or silently skips collections after a model change.
- `lxml<6.2` is pinned (lxml 6.2 breaks markitdown on `.docx`); see `docs/spikes/phase-0.md`.
- Tests: `pytest`. Lint/format: `ruff`.

## Working conventions

- Work **phase by phase** following `docs/PLAN.md`. Start with **phase 0** (spikes + scaffold) and write the spike findings to `docs/spikes/`.
- Write files only through the guarded helpers in `minime.paths` (`write_text_inside`, `append_text_inside`, `delete_inside`), with the narrowest root (`mirror/`, `state/`, `store/`). Never `open(..., "w")` or `shutil` directly.
- Tests **never** use real user folders. Always use `tmp_path` fixtures. Never hardcode user paths.
- Make small commits with clear messages. **Ask Jan before you `git push`.**
- If a plan decision turns out wrong in practice, update `docs/PLAN.md` (and note why) instead of silently diverging.
- Ask Jan before resolving an open question from the plan.
