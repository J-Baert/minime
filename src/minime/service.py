"""The front door: everything the MCP tools and the CLI can ask of minime.

``Minime`` ties the data folder, the config, the search backend and the job runner
together. Reads answer directly; ingest and index work goes through the job
runner, so it never blocks a tool call for long and never runs twice at once.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from minime.config import Config, load_config, write_config
from minime.errors import ConfigError, DocumentNotFoundError, MinimeError, QmdError
from minime.gitstore import Change, GitStore
from minime.ingest.convert import Converter
from minime.ingest.manifest import load_manifest
from minime.ingest.pipeline import IngestReport, forget_source, run_ingest
from minime.jobs import JobRunner
from minime.models import ModelStatus, are_models_ready, check_models, find_model_cache_dir
from minime.note_book import NoteBook
from minime.paths import DataLayout, build_layout
from minime.qmd import QmdCli, read_index_config
from minime.search import (
    Document,
    SearchHit,
    SearchMode,
    build_query_body,
    parse_hits,
    parse_reference,
    read_document,
)
from minime.skill_library import SkillLibrary
from minime.sources import add_source, build_source, remove_source

logger = logging.getLogger(__name__)

MAX_MULTI_GET = 20


class SearchBackend(Protocol):
    """What minime needs from the search engine (qmd's HTTP daemon, or a test fake)."""

    def is_healthy(self) -> bool:
        """Return whether the backend answers.

        Returns:
            Whether searches can run.
        """
        ...

    def query(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run one search request.

        Args:
            body: qmd ``/query`` request body.

        Returns:
            qmd ``/query`` response body.
        """
        ...


@dataclass(frozen=True, slots=True)
class SearchResults:
    """Hits plus how the search actually ran.

    Attributes:
        hits: The results, best first.
        mode: The mode that ran (``hybrid`` falls back to ``keyword`` without models).
        note: Explanation when the mode was changed; empty otherwise.
    """

    hits: tuple[SearchHit, ...]
    mode: SearchMode
    note: str = ""


class Minime:
    """minime's single entry point for MCP tools and CLI commands."""

    def __init__(
        self,
        layout: DataLayout,
        *,
        jobs: JobRunner,
        search_backend: SearchBackend | None = None,
        qmd: QmdCli | None = None,
        model_cache_dir: Path | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Assemble minime for one data folder.

        Args:
            layout: The data folder; it must have been created by ``minime init``.
            jobs: Runs ingest and index jobs.
            search_backend: The search engine; search is unavailable without one.
            qmd: qmd CLI runner for index maintenance; skipped when ``None`` (tests).
            model_cache_dir: qmd's model cache; the default location when omitted.
            clock: Returns the current aware time (tests pass a fixed one).

        Raises:
            ConfigError: If there is no minime data folder at ``layout.root``.
        """
        if not layout.config_file.is_file():
            message = f"No minime data folder at {str(layout.root)!r}; run `minime init`."
            raise ConfigError(message)
        self.layout = layout
        self.jobs = jobs
        self._search_backend = search_backend
        self._qmd = qmd
        self._model_cache_dir = model_cache_dir or find_model_cache_dir()
        self._clock = clock
        self._config_lock = threading.Lock()
        self.store = GitStore(layout)
        self.skills = SkillLibrary(layout, self.store)
        self.notes = NoteBook(layout, self.store, now=self._now)

    @classmethod
    def open(cls, root: Path, *, jobs: JobRunner, **kwargs: Any) -> Minime:
        """Build minime for the data folder at ``root``.

        Args:
            root: Location of the data folder.
            jobs: Runs ingest and index jobs.
            **kwargs: Passed on to the constructor.

        Returns:
            The assembled service.
        """
        return cls(build_layout(root), jobs=jobs, **kwargs)

    def load_config(self) -> Config:
        """Read ``config.yaml`` afresh, so hand edits apply without a restart.

        Returns:
            The parsed config.
        """
        return load_config(self.layout.config_file)

    # --- knowledge, read ---------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        mode: SearchMode = "hybrid",
        collection: str | None = None,
        limit: int = 10,
        profile: str | None = None,
    ) -> SearchResults:
        """Search the mirror, the notes and the skills.

        Args:
            query: What to look for, in any language.
            mode: ``keyword`` (exact terms), ``semantic`` (meaning) or ``hybrid`` (both).
            collection: Restrict to ``mirror``, ``notes`` or ``skills``.
            limit: Maximum number of results.
            profile: Client profile; skills it cannot see are left out.

        Returns:
            The hits, and the mode that actually ran.

        Raises:
            QmdError: If the search daemon is not available, or semantic search is
                asked for while the models are missing.
        """
        if self._search_backend is None:
            raise QmdError("Search is not available: start it with `minime serve`.")
        effective, note = mode, ""
        if mode != "keyword" and not are_models_ready(self.model_statuses()):
            if mode == "semantic":
                raise QmdError("Semantic search needs the models; run `minime setup-models`.")
            effective, note = "keyword", "models missing; ran keyword search instead"
        body = build_query_body(
            query, mode=effective, collections=[collection] if collection else [], limit=limit
        )
        allowed = self._allowed(profile)
        hits = tuple(
            hit
            for hit in parse_hits(self._search_backend.query(body))
            if hit.collection != "skills" or self.skills.is_visible_path(hit.path, allowed=allowed)
        )
        return SearchResults(hits=hits, mode=effective, note=note)

    def get(self, reference: str, *, profile: str | None = None) -> Document:
        """Read one document by ``qmd://`` URI or ``<collection>/<path>``.

        Args:
            reference: The document reference, as returned by ``search``.
            profile: Client profile; skills it cannot see are reported as missing.

        Returns:
            The document.

        Raises:
            DocumentNotFoundError: If the document is a skill the profile cannot see.
        """
        collection, path = parse_reference(reference)
        if collection == "skills" and not self.skills.is_visible_path(
            path.as_posix(), allowed=self._allowed(profile)
        ):
            raise DocumentNotFoundError(f"No document at {reference!r}.")
        return read_document(self.layout, reference)

    def multi_get(
        self, references: Sequence[str], *, profile: str | None = None
    ) -> list[dict[str, Any]]:
        """Read several documents; a failure for one does not fail the others.

        Args:
            references: Up to ``MAX_MULTI_GET`` document references.
            profile: Client profile, as for ``get``.

        Returns:
            One entry per reference: the document fields, or ``{"uri", "error"}``.

        Raises:
            ConfigError: If too many references are given.
        """
        if len(references) > MAX_MULTI_GET:
            message = f"multi_get takes at most {MAX_MULTI_GET} references, got {len(references)}."
            raise ConfigError(message)
        results: list[dict[str, Any]] = []
        for reference in references:
            try:
                results.append(asdict(self.get(reference, profile=profile)))
            except MinimeError as exc:
                results.append({"uri": reference, "error": str(exc)})
        return results

    def model_statuses(self) -> tuple[ModelStatus, ...]:
        """Check the search models configured in qmd's index.

        Returns:
            One status per model role; empty if the index does not exist yet.
        """
        index = read_index_config(self.layout)
        if index is None:
            return ()
        return check_models(index.models, cache_dir=self._model_cache_dir)

    def status(self) -> dict[str, Any]:
        """Describe the data folder, sources, search, jobs and external services.

        Returns:
            A JSON-ready status report.
        """
        config = self.load_config()
        models = self.model_statuses()
        return {
            "data_folder": str(self.layout.root),
            "sources": self.list_sources(),
            "external_services": {
                "enabled": list(config.external_services.enabled),
                "calls_logged": _count_lines(self.layout.external_calls_log),
                "log": str(self.layout.external_calls_log),
            },
            "search": {
                "daemon_up": bool(self._search_backend and self._search_backend.is_healthy()),
                "models_ready": are_models_ready(models),
                "models": [asdict(model) for model in models],
                "remote_models": [m.uri for m in models if m.uri and not m.is_local],
            },
            "jobs": self.jobs.snapshot(),
        }

    # --- sources ----------------------------------------------------------------

    def list_sources(self) -> list[dict[str, Any]]:
        """List the source folders with their mirror counts.

        Returns:
            One entry per source: name, path, filters, availability and counts per status.
        """
        config = self.load_config()
        manifest = load_manifest(self.layout.manifest_file)
        sources = []
        for source in config.sources:
            entries = manifest.sources.get(source.name, {})
            counts: dict[str, int] = {}
            for entry in entries.values():
                counts[entry.status] = counts.get(entry.status, 0) + 1
            sources.append(
                {
                    "name": source.name,
                    "path": str(source.path),
                    "include": list(source.include),
                    "exclude": list(source.exclude),
                    "available": source.path.expanduser().is_dir(),
                    "files": len(entries),
                    "by_status": counts,
                }
            )
        return sources

    def add_source(
        self,
        folder: str,
        *,
        name: str | None = None,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Register a folder (read-only) and start mirroring it in the background.

        Args:
            folder: The folder to mirror; ``~`` is expanded.
            name: Source name; derived from the folder name when omitted.
            include: Glob patterns of which at least one must match, if any are given.
            exclude: Glob patterns of which none may match.

        Returns:
            The new source and whether its ingest was queued.
        """
        with self._config_lock:
            config = self.load_config()
            source = build_source(
                Path(folder),
                layout=self.layout,
                taken_names={existing.name for existing in config.sources},
                name=name,
                include=include,
                exclude=exclude,
            )
            write_config(add_source(config, source), layout=self.layout)
        queued = self.schedule_ingest(source.name)
        return {"name": source.name, "path": str(source.path), **queued}

    def remove_source(self, name: str) -> dict[str, Any]:
        """Stop mirroring a source and delete its mirror copies (never the originals).

        Args:
            name: Source name.

        Returns:
            What was removed.
        """
        with self._config_lock:
            write_config(remove_source(self.load_config(), name), layout=self.layout)
            forget_source(self.layout, name)
        self.schedule_reindex()
        return {"removed": name, "originals_touched": False}

    # --- notes and versioning ---------------------------------------------------

    def add_note(
        self, title: str, content: str, *, tags: Sequence[str] = (), reason: str, profile: str
    ) -> dict[str, Any]:
        """Create a note in ``store/notes/`` as one versioned change.

        Args:
            title: The note's title; its id is derived from it.
            content: Markdown body.
            tags: Optional tags.
            reason: Why the note is added (kept in history).
            profile: Client profile making the change.

        Returns:
            The change id, note id and uri.
        """
        change, note_id = self.notes.add(title, content, tags=tags, reason=reason, profile=profile)
        return self._after_note_change(change, note_id=note_id)

    def edit_note(
        self,
        note: str,
        *,
        content: str | None = None,
        title: str | None = None,
        tags: Sequence[str] | None = None,
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Change a note's content, title or tags as one versioned change.

        Args:
            note: Note id or uri.
            content: New markdown body, or ``None`` to keep it.
            title: New title, or ``None`` to keep it (the id stays the same).
            tags: New tags, or ``None`` to keep them.
            reason: Why the note is changed.
            profile: Client profile making the change.

        Returns:
            The change id, note id and uri.
        """
        change, note_id = self.notes.edit(
            note, content=content, title=title, tags=tags, reason=reason, profile=profile
        )
        return self._after_note_change(change, note_id=note_id)

    def delete_note(self, note: str, *, reason: str, profile: str) -> dict[str, Any]:
        """Delete a note as one versioned change (``revert`` brings it back).

        Args:
            note: Note id or uri.
            reason: Why the note is deleted.
            profile: Client profile making the change.

        Returns:
            The change id and the deleted note id.
        """
        change, note_id = self.notes.delete(note, reason=reason, profile=profile)
        return self._after_note_change(change, note_id=note_id)

    def history(self, *, path: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """List versioned changes to notes and skills, newest first.

        Args:
            path: Only changes to this path (relative to ``store/``, e.g. ``notes/plan.md``)
                or uri.
            limit: Maximum number of changes.

        Returns:
            The changes.
        """
        return [
            asdict(change) for change in self.store.history(path=_store_path(path), limit=limit)
        ]

    def revert(self, change_id: str, *, reason: str = "", profile: str) -> dict[str, Any]:
        """Undo one change with a new change, which can itself be reverted.

        Args:
            change_id: The change to undo, from ``history``.
            reason: Why it is undone.
            profile: Client profile asking.

        Returns:
            The new change.
        """
        change = self.store.revert(change_id, reason=reason, profile=profile)
        self.schedule_reindex()
        return asdict(change)

    def _after_note_change(self, change: Change, *, note_id: str) -> dict[str, Any]:
        """Queue a reindex and describe a note change for the caller.

        Args:
            change: The committed change.
            note_id: The note concerned.

        Returns:
            The change id, note id and uri.
        """
        self.schedule_reindex()
        return {"change_id": change.change_id, "id": note_id, "uri": f"qmd://notes/{note_id}.md"}

    def _now(self) -> datetime:
        """Return the current aware time.

        Returns:
            Now, from the injected clock or UTC.
        """
        return self._clock() if self._clock else datetime.now(UTC)

    # --- skills -----------------------------------------------------------------

    def list_skills(self, *, profile: str | None = None) -> list[dict[str, Any]]:
        """List the skills a profile may see.

        Args:
            profile: Client profile; ``None`` (local CLI) sees every skill.

        Returns:
            Name, description and tags per skill.
        """
        return self.skills.list(allowed=self._allowed(profile))

    def get_skill(self, name: str, *, profile: str | None = None) -> dict[str, Any]:
        """Return a skill's ``SKILL.md`` and file list.

        Args:
            name: Skill name.
            profile: Client profile.

        Returns:
            The skill.
        """
        return self.skills.get(name, allowed=self._allowed(profile))

    def get_skill_file(self, name: str, path: str, *, profile: str | None = None) -> dict[str, Any]:
        """Return one file of a skill.

        Args:
            name: Skill name.
            path: File path inside the skill.
            profile: Client profile.

        Returns:
            The file's text.
        """
        return self.skills.get_file(name, path, allowed=self._allowed(profile))

    def create_skill(
        self,
        name: str,
        *,
        description: str,
        content: str,
        tags: Sequence[str] = (),
        files: Mapping[str, str] | None = None,
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Create a skill package as one versioned change.

        Args:
            name: Skill name (lower case, digits, ``-``).
            description: When an agent should use it.
            content: Instructions (``SKILL.md`` body).
            tags: Tags that profiles can select on.
            files: Supporting text files, relative path to content.
            reason: Why it is added.
            profile: Client profile making the change.

        Returns:
            The change id and skill name.
        """
        change_id = self.skills.create(
            name,
            description=description,
            content=content,
            tags=tags,
            files=files or {},
            reason=reason,
            profile=profile,
        )
        self.schedule_reindex()
        return {"change_id": change_id, "name": name, "visible_to_you": self._sees(name, profile)}

    def update_skill(
        self,
        name: str,
        *,
        description: str | None = None,
        content: str | None = None,
        tags: Sequence[str] | None = None,
        files: Mapping[str, str] | None = None,
        remove_files: Sequence[str] = (),
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Change a skill the profile can see, as one versioned change.

        Args:
            name: Skill name.
            description: New description, or ``None``.
            content: New instructions, or ``None``.
            tags: New tags, or ``None``.
            files: Files to add or overwrite.
            remove_files: Files to delete.
            reason: Why it is changed.
            profile: Client profile making the change.

        Returns:
            The change id and skill name.
        """
        change_id = self.skills.update(
            name,
            description=description,
            content=content,
            tags=tags,
            files=files or {},
            remove_files=remove_files,
            reason=reason,
            profile=profile,
            allowed=self._allowed(profile),
        )
        self.schedule_reindex()
        return {"change_id": change_id, "name": name}

    def delete_skill(self, name: str, *, reason: str, profile: str) -> dict[str, Any]:
        """Delete a skill the profile can see (``revert`` restores it).

        Args:
            name: Skill name.
            reason: Why it is deleted.
            profile: Client profile making the change.

        Returns:
            The change id and skill name.
        """
        change_id = self.skills.delete(
            name, reason=reason, profile=profile, allowed=self._allowed(profile)
        )
        self.schedule_reindex()
        return {"change_id": change_id, "name": name}

    def _allowed(self, profile: str | None) -> Collection[str] | None:
        """Return a profile's skill entries; ``None`` for the local CLI (no profile).

        Args:
            profile: Client profile name, or ``None``.

        Returns:
            The entries; an unknown profile sees no skills.
        """
        if profile is None:
            return None
        return self.load_config().profiles.get(profile, ())

    def _sees(self, name: str, profile: str) -> bool:
        """Return whether a profile can see a skill after a change.

        Args:
            name: Skill name.
            profile: Client profile.

        Returns:
            Whether the skill is visible to the profile.
        """
        return self.skills.is_visible_path(f"{name}/SKILL.md", allowed=self._allowed(profile))

    # --- jobs -------------------------------------------------------------------

    def schedule_ingest(self, source: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """Queue an ingest of one source or of all sources, followed by a reindex.

        Args:
            source: Source name; all sources when ``None``.
            force: Convert every file again.

        Returns:
            The job key and whether it was queued.
        """
        only = (source,) if source else ()
        if source is not None and source not in {s.name for s in self.load_config().sources}:
            raise ConfigError(f"No source named {source!r}.")
        key = f"ingest:{source or '*'}{':force' if force else ''}"
        queued = self.jobs.submit(key, lambda: self.ingest_now(only, force=force))
        return {"job": key, "queued": queued}

    def schedule_store_sync(self) -> dict[str, Any]:
        """Queue committing hand edits in the store, followed by a reindex.

        Returns:
            The job key and whether it was queued.
        """
        queued = self.jobs.submit("store-sync", self.store_sync_now)
        return {"job": "store-sync", "queued": queued}

    def store_sync_now(self) -> str:
        """Commit hand edits in the store (as a user change) and refresh the index.

        Returns:
            A one-line summary.
        """
        change = self.store.commit_user_edits()
        committed = f"user edits committed as {change.change_id}" if change else "no hand edits"
        return f"{committed}; {self.reindex_now()}"

    def source_folders(self) -> dict[str, Path]:
        """Return each configured source's resolved folder (for the watcher).

        Returns:
            Source name to folder.
        """
        return {s.name: s.path.expanduser().resolve() for s in self.load_config().sources}

    def schedule_reindex(self) -> dict[str, Any]:
        """Queue a refresh of the search index.

        Returns:
            The job key and whether it was queued.
        """
        queued = self.jobs.submit("reindex", self.reindex_now)
        return {"job": "reindex", "queued": queued}

    def ingest_now(self, only: Sequence[str] = (), *, force: bool = False) -> str:
        """Ingest now (on the caller's thread) and refresh the index.

        Args:
            only: Source names; all when empty.
            force: Convert every file again.

        Returns:
            A one-line summary.
        """
        config = self.load_config()
        report = run_ingest(
            self.layout,
            config,
            only=only,
            force=force,
            clock=self._clock,
            converter=Converter(config.external_services),
        )
        index_note = self.reindex_now()
        return f"{summarise_ingest(report)}; {index_note}"

    def reindex_now(self) -> str:
        """Bring the search index in line with the mirror, notes and skills.

        Vectors are only computed when the models are present, so no model is
        ever fetched implicitly; keyword search works either way.

        Returns:
            A one-line summary.
        """
        if self._qmd is None:
            return "index: skipped (no qmd)"
        self._qmd.ensure_collections()
        self._qmd.ensure_embed_model(self.load_config().search.embed_model)
        self._qmd.update()
        if not are_models_ready(self.model_statuses()):
            return "index: updated (keyword only; models missing)"
        self._qmd.embed()
        return "index: updated and embedded"


def _store_path(reference: str | None) -> str | None:
    """Turn a uri like ``qmd://notes/a.md`` into a store path like ``notes/a.md``.

    Args:
        reference: A uri, a store path, or ``None``.

    Returns:
        The store-relative path, or ``None``.
    """
    if not reference:
        return None
    return reference.removeprefix("qmd://")


def summarise_ingest(report: IngestReport) -> str:
    """Return a one-line summary of an ingest report.

    Args:
        report: The report.

    Returns:
        E.g. ``"docs: 3 converted, 1 deleted, 10 unchanged"``.
    """
    parts = [f"{name}: removed" for name in report.removed_sources]
    for source in report.sources:
        if not source.available:
            parts.append(f"{source.name}: unavailable")
            continue
        parts.append(
            f"{source.name}: {source.count('converted')} converted, "
            f"{source.count('deleted')} deleted, {source.n_unchanged} unchanged"
        )
    return "; ".join(parts) or "no sources"


def _count_lines(path: Path) -> int:
    """Count the lines of a text file, or return 0 if it does not exist.

    Args:
        path: The file.

    Returns:
        The number of lines.
    """
    if not path.is_file():
        return 0
    with path.open("rb") as handle:
        return sum(1 for _ in handle)
