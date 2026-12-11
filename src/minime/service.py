"""The front door: everything the MCP tools and the CLI can ask of minime.

``Minime`` ties the data folder, the config, the search backend and the job runner
together. Reads answer directly; ingest and index work goes through the job
runner, so it never blocks a tool call for long and never runs twice at once.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from minime.agent_desk import AgentDesk
from minime.catalog import Catalog
from minime.config import Config, load_config
from minime.docindex.check import CheckReport, check_documents, summarise_check
from minime.docindex.embedder import Embedder, LlamaEmbedder
from minime.docindex.live import LiveReader, probe
from minime.docindex.note_index import sync_notes
from minime.docindex.query import DocSearch, render_source_document, split_doc_path
from minime.docindex.store import ChunkRef, DocIndex
from minime.errors import ConfigError, DocumentNotFoundError, MinimeError, QmdError
from minime.gitstore import Change, GitStore
from minime.ingest.convert import Converter
from minime.ingest.pipeline import (
    embed_pending,
    forget_source,
    remove_legacy_copies,
    run_ingest,
    summarise_ingest,
)
from minime.jobs import JobRunner
from minime.models import (
    ModelStatus,
    are_models_ready,
    build_model_cache_path,
    check_models,
    find_model_cache_dir,
)
from minime.note_book import NoteBook
from minime.paths import DataLayout, build_layout, resolve_inside
from minime.qmd import QmdCli, read_index_config
from minime.search import (
    Document,
    SearchBackend,
    SearchHit,
    SearchMode,
    SearchResults,
    build_query_body,
    parse_reference,
    read_document,
)
from minime.skill_desk import SkillDesk
from minime.skill_library import SkillLibrary
from minime.source_desk import SourceDesk

logger = logging.getLogger(__name__)

MAX_MULTI_GET = 20
_SIMILAR_QUERY_CHARS = 500
_RRF_K = 60

EmbedderFactory = Callable[[str, Path], Embedder]
"""Builds an embedder from a model URI and its GGUF file (tests pass a fake)."""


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
        build_embedder: EmbedderFactory | None = None,
    ) -> None:
        """Assemble minime for one data folder.

        Args:
            layout: The data folder; it must have been created by ``minime init``.
            jobs: Runs ingest and index jobs.
            search_backend: The search engine; search is unavailable without one.
            qmd: qmd CLI runner for index maintenance; skipped when ``None`` (tests).
            model_cache_dir: qmd's model cache; the default location when omitted.
            clock: Returns the current aware time (tests pass a fixed one).
            build_embedder: Builds the document embedder; llama.cpp when omitted.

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
        self._build_embedder = build_embedder or _build_llama_embedder
        self._embedder: Embedder | None = None
        self._config_lock = threading.Lock()
        self.index = DocIndex(layout.doc_index_file, root=layout.state)
        self.note_index = DocIndex(layout.state / "notesindex.sqlite", root=layout.state)
        self.skill_index = DocIndex(layout.state / "skillsindex.sqlite", root=layout.state)
        self.reader = LiveReader(
            layout,
            build_converter=lambda: Converter(self.load_config().external_services),
            clock=self._now,
        )
        self.documents = DocSearch(
            self.index,
            reader=self.reader,
            source_folders=self.source_folders,
            embedder=self.embedder,
        )
        self.note_documents = DocSearch(
            self.note_index,
            reader=self.reader,
            source_folders=lambda: {"notes": self.layout.notes},
            embedder=self.embedder,
        )
        self.skill_documents = DocSearch(
            self.skill_index,
            reader=self.reader,
            source_folders=lambda: {"skills": self.layout.skills},
            embedder=self.embedder,
        )
        self.store = GitStore(layout)
        self.skills = SkillDesk(
            SkillLibrary(layout, self.store),
            allowed_for=self._allowed,
            on_change=self.schedule_reindex,
        )
        self.agents = AgentDesk(layout, self.store, allowed_for=self._allowed)
        self.notes = NoteBook(layout, self.store, now=self._now)
        self.catalog = Catalog(self.index, self.notes)
        self.sources = SourceDesk(
            layout,
            self.store,
            config_lock=self._config_lock,
            submit=self.jobs.submit,
            schedule_ingest=self.schedule_ingest,
            reindex_now=self.reindex_now,
            forget=lambda name: forget_source(self.index, name),
            now=self._now,
        )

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
        """Search the source documents, the notes and the skills.

        Documents, notes and skills use minime's local indexes. Without a collection
        their rankings are fused.

        Args:
            query: What to look for, in any language.
            mode: ``keyword`` (exact terms), ``semantic`` (meaning) or ``hybrid`` (both).
            collection: Restrict to ``mirror``, ``notes`` or ``skills``.
            limit: Maximum number of results.
            profile: Client profile; skills it cannot see are left out.

        Returns:
            The hits, and the mode that actually ran.

        Raises:
            QmdError: If the search daemon is needed but not available, or semantic
                search is asked for while the models are missing.
        """
        build_query_body(query, mode=mode, collections=[collection] if collection else [])
        effective, note = mode, ""
        if mode != "keyword" and not self._semantic_ready(collection):
            if mode == "semantic":
                raise QmdError("Semantic search needs the models; run `minime setup-models`.")
            effective, note = "keyword", "models missing; ran keyword search instead"
        rankings = []
        candidates: dict[str, ChunkRef] = {}
        if collection is None:
            with ThreadPoolExecutor(max_workers=2) as executor:
                document_search = executor.submit(
                    self.documents.search, query, mode=effective, limit=limit, candidates=candidates
                )
                store_search = executor.submit(
                    self._search_store,
                    query,
                    mode=effective,
                    collection=None,
                    limit=limit,
                    profile=profile,
                )
                rankings = [document_search.result(), store_search.result()]
        elif collection == "mirror":
            rankings = [
                self.documents.search(query, mode=effective, limit=limit, candidates=candidates)
            ]
        elif collection == "notes":
            rankings = [self._search_notes(query, mode=effective, limit=limit)]
        elif collection == "skills":
            rankings = [self._search_skills(query, mode=effective, limit=limit, profile=profile)]
        else:
            rankings = [
                self._search_store(
                    query, mode=effective, collection=collection, limit=limit, profile=profile
                )
            ]
        if collection != "mirror":
            rankings[-1] = tuple(
                hit
                for hit in rankings[-1]
                if hit.collection != "skills"
                or self.skills.is_visible_path(hit.path, profile=profile)
            )
        hits = rankings[0] if len(rankings) == 1 else fuse_hits(rankings)
        ranked = [
            replace(hit, relevance_bucket=rank // 5 + 1, modified_at=self._hit_modified_at(hit))
            for rank, hit in enumerate(hits)
        ]
        ranked.sort(
            key=lambda hit: (
                hit.relevance_bucket,
                hit.modified_at is None,
                -(datetime.fromisoformat(hit.modified_at).timestamp() if hit.modified_at else 0),
            )
        )
        return SearchResults(
            hits=self.documents.add_snippets(ranked[:limit], query, candidates),
            mode=effective,
            note=note,
        )

    def _hit_modified_at(self, hit: SearchHit) -> str | None:
        """Return the file modification time, or None when it is unavailable.

        Args:
            hit: The search result whose original is checked.

        Returns:
            The modification time in UTC, or None when unavailable.
        """
        try:
            if hit.collection == "mirror":
                source, relative = split_doc_path(PurePosixPath(hit.path))
                folder = self.source_folders().get(source)
                if folder is None:
                    return None
                target = resolve_inside(folder / relative, root=folder)
            else:
                folder = self.layout.collections[hit.collection]
                target = resolve_inside(folder / hit.path, root=folder)
            return datetime.fromtimestamp(target.stat().st_mtime, UTC).isoformat()
        except (OSError, ValueError, KeyError):
            return None

    def _semantic_ready(self, collection: str | None) -> bool:
        """Return whether every engine a search would use has its models.

        Args:
            collection: The collection searched; ``None`` for all.

        Returns:
            All collections use the local embedding model.
        """
        return self.embedder() is not None

    def _search_skills(
        self, query: str, *, mode: SearchMode, limit: int, profile: str | None
    ) -> tuple[SearchHit, ...]:
        """Search visible skill files through the local document search engine.

        Args:
            query: Search query.
            mode: Search mode.
            limit: Maximum results.
            profile: Profile controlling skill visibility.

        Returns:
            Ranked visible skill results with their original URIs.
        """
        candidates: dict[str, ChunkRef] = {}
        count = max(limit, len(self.skill_index.records("skills")))
        hits = self.skill_documents.search(query, mode=mode, limit=count, candidates=candidates)
        visible = [
            hit
            for hit in hits
            if self.skills.is_visible_path(
                hit.path.removeprefix("skills/").removesuffix(".md"), profile=profile
            )
        ][:limit]
        hits = self.skill_documents.add_snippets(visible, query, candidates)
        return tuple(
            replace(
                hit,
                uri=f"qmd://skills/{hit.path.removeprefix('skills/').removesuffix('.md')}",
                collection="skills",
                path=hit.path.removeprefix("skills/").removesuffix(".md"),
            )
            for hit in hits
        )

    def _search_notes(self, query: str, *, mode: SearchMode, limit: int) -> tuple[SearchHit, ...]:
        """Search notes with the document engine and retain their existing URIs.

        Args:
            query: Search query.
            mode: Search mode.
            limit: Maximum results.

        Returns:
            Ranked note results.
        """
        hits = self.note_documents.search(query, mode=mode, limit=limit)
        return tuple(
            replace(
                hit,
                uri=f"qmd://notes/{hit.path.removeprefix('notes/').removesuffix('.md')}",
                collection="notes",
                path=hit.path.removeprefix("notes/").removesuffix(".md"),
            )
            for hit in hits
        )

    def _search_store(
        self,
        query: str,
        *,
        mode: SearchMode,
        collection: str | None,
        limit: int,
        profile: str | None = None,
    ) -> tuple[SearchHit, ...]:
        """Search local skills and notes.

        Args:
            query: What to look for.
            mode: The mode to run.
            collection: ``notes`` or ``skills``; both when ``None``.
            limit: Maximum number of results.
            profile: Profile controlling skill visibility.

        Returns:
            The hits, best first.

        """
        skills = self._search_skills(query, mode=mode, limit=limit, profile=profile)
        if collection is None:
            return fuse_hits([self._search_notes(query, mode=mode, limit=limit), skills])
        return skills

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
            path.as_posix(), profile=profile
        ):
            raise DocumentNotFoundError(f"No document at {reference!r}.")
        if collection == "mirror":
            return self._read_source_document(path)
        return read_document(self.layout, reference)

    def _read_source_document(self, path: PurePosixPath) -> Document:
        """Convert a source document live from its original.

        A cloud-only original is downloaded by reading it. An original that changed
        since it was indexed is returned as it is now, marked ``stale``, and an
        ingest of its source is queued.

        Args:
            path: Path inside the ``mirror`` collection, e.g. ``docs/plan.pdf.md``.

        Returns:
            The document, with a front-matter header describing the original.

        Raises:
            DocumentNotFoundError: If it is not indexed or its original cannot be read.
        """
        source, rel_path = split_doc_path(path)
        record = self.index.record(source, rel_path)
        folder = self.source_folders().get(source)
        if record is None or folder is None:
            raise DocumentNotFoundError(f"No indexed source document 'qmd://mirror/{path}'.")
        original = folder / rel_path
        availability = probe(original, source_folder=folder)
        if availability not in ("ok", "cloud_only"):
            message = (
                f"The original of 'qmd://mirror/{path}' is {availability.replace('_', ' ')}: "
                f"{str(original)!r}. Run `check` to clean up entries that point nowhere."
            )
            raise DocumentNotFoundError(message)
        live = self.reader.read(original, rel_path=rel_path)
        stale = (live.size, live.mtime_ns) != (record.size, record.mtime_ns)
        if stale:
            self.schedule_ingest(source)
        return render_source_document(
            path, record=record, original=original, conversion=live.conversion, stale=stale
        )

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

        def read(reference: str) -> dict[str, Any]:
            try:
                return asdict(self.get(reference, profile=profile))
            except MinimeError as exc:
                return {"uri": reference, "error": str(exc)}

        # Avoid converting the same requested URI concurrently, and bound resource use.
        unique = tuple(dict.fromkeys(references))
        if not unique:
            return []
        with ThreadPoolExecutor(max_workers=min(4, len(unique))) as executor:
            results = dict(zip(unique, executor.map(read, unique), strict=True))
        return [dict(results[reference]) for reference in references]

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
        sources = self.list_sources()
        return {
            "data_folder": str(self.layout.root),
            "warnings": build_source_warnings(sources),
            "sources": sources,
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
        """List the source folders with their document counts.

        Returns:
            One entry per source: name, path, filters, availability and counts per status.
        """
        config = self.load_config()
        sources = []
        for source in config.sources:
            entries = self.index.records(source.name)
            counts: dict[str, int] = {}
            for entry in entries:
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
        reason: str = "",
        profile: str = "",
    ) -> dict[str, Any]:
        """Register a folder (read-only) as a versioned change and start indexing it.

        Args:
            folder: The folder to index; ``~`` is expanded.
            name: Source name; derived from the folder name when omitted.
            include: Glob patterns of which at least one must match, if any are given.
            exclude: Glob patterns of which none may match.
            reason: Why it is added; a default is used when blank.
            profile: Client profile making the change.

        Returns:
            The change id, the new source and whether its ingest was queued.
        """
        return self.sources.register(
            folder,
            name=name,
            include=include,
            exclude=exclude,
            reason=reason.strip() or f"add_source({folder!r}) requested",
            profile=profile,
        )

    def remove_source(self, name: str, *, reason: str = "", profile: str = "") -> dict[str, Any]:
        """Stop indexing a source as a versioned change (``revert`` adds it back).

        Its index entries are deleted by a background job; the originals never.

        Args:
            name: Source name.
            reason: Why it is removed; a default is used when blank.
            profile: Client profile making the change.

        Returns:
            The change id and what was removed.
        """
        return self.sources.unregister(
            name, reason=reason.strip() or f"remove_source({name!r}) requested", profile=profile
        )

    # --- notes and versioning ---------------------------------------------------

    def add_note(
        self,
        title: str,
        content: str,
        *,
        tags: Sequence[str] = (),
        sources: Sequence[str] = (),
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Create a note in ``store/notes/`` as one versioned change.

        Args:
            title: The note's title; its id is derived from it.
            content: Markdown body.
            tags: Optional tags.
            sources: ``qmd://mirror/…`` uris of the documents the note was written from.
            reason: Why the note is added (kept in history).
            profile: Client profile making the change.

        Returns:
            The change id, note id and uri.
        """
        change, note_id = self.notes.add(
            title,
            content,
            tags=tags,
            sources=self.catalog.resolve_sources(sources),
            reason=reason,
            profile=profile,
        )
        return self._after_note_change(change, note_id=note_id)

    def edit_note(
        self,
        note: str,
        *,
        content: str | None = None,
        title: str | None = None,
        tags: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Change a note's content, title, tags or sources as one versioned change.

        Args:
            note: Note id or uri.
            content: New markdown body, or ``None`` to keep it.
            title: New title, or ``None`` to keep it (the id stays the same).
            tags: New tags, or ``None`` to keep them.
            sources: New list of source uris (replaces the old list and records today's
                state of each original), or ``None`` to keep them.
            reason: Why the note is changed.
            profile: Client profile making the change.

        Returns:
            The change id, note id and uri.
        """
        change, note_id = self.notes.edit(
            note,
            content=content,
            title=title,
            tags=tags,
            sources=self.catalog.resolve_sources(sources) if sources is not None else None,
            reason=reason,
            profile=profile,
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
            The new change, plus ``sources`` when it re-added or removed a source.
        """
        change = self.store.revert(change_id, reason=reason, profile=profile)
        applied = self.sources.apply_reverted_records(change)
        self.schedule_reindex()
        return {**asdict(change), **({"sources": applied} if applied else {})}

    def revert_many(
        self, change_ids: Sequence[str], *, reason: str = "", profile: str
    ) -> dict[str, Any]:
        """Undo several changes (e.g. a whole routine run) as one new change; all or nothing.

        Args:
            change_ids: The changes to undo.
            reason: Why they are undone.
            profile: Client profile asking.

        Returns:
            The new change, plus ``sources`` when it re-added or removed a source.
        """
        change = self.store.revert_many(change_ids, reason=reason, profile=profile)
        applied = self.sources.apply_reverted_records(change)
        self.schedule_reindex()
        return {**asdict(change), **({"sources": applied} if applied else {})}

    def list_documents(
        self,
        *,
        source: str | None = None,
        without_notes: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List indexed source documents and the notes written from them.

        Args:
            source: Only this source.
            without_notes: Only documents that no note names as a source.
            limit: Page size.
            offset: Documents to skip.

        Returns:
            ``total`` and one page of ``documents``.
        """
        if source is not None and source not in {s.name for s in self.load_config().sources}:
            raise ConfigError(f"No source named {source!r}; see list_sources.")
        return self.catalog.list_documents(
            source=source, without_notes=without_notes, limit=limit, offset=offset
        )

    def list_notes(
        self, *, tag: str | None = None, stale_only: bool = False, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """List notes with the state of the documents they were written from.

        Args:
            tag: Only notes with this tag.
            stale_only: Only notes whose source changed or disappeared.
            limit: Page size.
            offset: Notes to skip.

        Returns:
            ``total`` and one page of ``notes``.
        """
        return self.catalog.list_notes(tag=tag, stale_only=stale_only, limit=limit, offset=offset)

    def find_similar_notes(self, note: str, *, limit: int = 5) -> dict[str, Any]:
        """Find the notes closest in meaning to one note (candidates for merging).

        Args:
            note: Note id or uri.
            limit: Maximum number of similar notes.

        Returns:
            The note's id, the search mode used, and the similar notes, best first.
        """
        target = self.notes.read(note)
        query = " ".join(f"{target.title} {target.body}".split())[:_SIMILAR_QUERY_CHARS]
        mode: SearchMode = "semantic" if self.embedder() is not None else "keyword"
        results = self.search(query, mode=mode, collection="notes", limit=limit + 1)
        own_uri = f"qmd://notes/{target.id}.md"
        similar = [asdict(hit) for hit in results.hits if hit.uri != own_uri][:limit]
        return {"id": target.id, "mode": results.mode, "similar": similar}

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

    def _allowed(self, profile: str | None) -> Collection[str] | None:
        """Return a profile's skill and agent entries; ``None`` for the local CLI (no profile).

        Args:
            profile: Client profile name, or ``None``.

        Returns:
            The entries; an unknown profile sees no skills and no agents.
        """
        if profile is None:
            return None
        return self.load_config().profiles.get(profile, ())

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
        check_note = ""
        if not only:
            check_note = f"check: {summarise_check(self.check_now())}; "
        report = run_ingest(
            self.layout,
            config,
            index=self.index,
            only=only,
            force=force,
            clock=self._clock,
            converter=Converter(config.external_services),
            embedder=self.embedder(),
        )
        self.reader.clear()
        index_note = self.reindex_now()
        return f"{check_note}{summarise_ingest(report)}; {index_note}"

    def check_now(self, source: str | None = None, *, prune_offline: bool = False) -> CheckReport:
        """Probe every indexed original and remove the entries that point nowhere.

        A missing or unreadable original loses its entry. A source whose whole
        folder is missing is only reported, unless ``prune_offline`` is set.

        Args:
            source: Check only this source.
            prune_offline: Also remove the entries of sources whose folder is missing.

        Returns:
            The report.

        Raises:
            ConfigError: If ``source`` is not configured.
        """
        folders = self.source_folders()
        if source is not None and source not in folders:
            raise ConfigError(f"No source named {source!r}; see list_sources.")
        report = check_documents(
            self.index, folders=folders, only=source, prune_offline=prune_offline
        )
        self.reader.clear()
        return report

    def embedder(self) -> Embedder | None:
        """Return the document embedder, or ``None`` while the embedding model is missing.

        Returns:
            The embedder for ``search.embed_model``; rebuilt when the setting changes.
        """
        uri = self.load_config().search.embed_model
        if self._embedder is not None and self._embedder.model == uri:
            return self._embedder
        path = build_model_cache_path(uri, cache_dir=self._model_cache_dir)
        if path is None or not path.is_file():
            return None
        self._embedder = self._build_embedder(uri, path)
        return self._embedder

    def reindex_now(self) -> str:
        """Bring the search indexes in line with the documents, notes and skills.

        Vectors are only computed when the models are present, so no model is
        ever fetched implicitly; keyword search works either way.

        Returns:
            A one-line summary.
        """
        remove_legacy_copies(self.layout)
        embedder = self.embedder()
        embedded = 0
        if embedder is not None:
            embedded = embed_pending(
                self.index, folders=self.source_folders(), reader=self.reader, embedder=embedder
            )
        sync_notes(self.note_index, self.layout.notes, self.reader, embedder)
        sync_notes(self.skill_index, self.layout.skills, self.reader, embedder, source="skills")
        documents = f"documents: {embedded} embedded" if embedded else "documents: up to date"
        if self._qmd is None:
            return f"{documents}; index: skipped (no qmd)"
        self._qmd.ensure_collections()
        self._qmd.ensure_embed_model(self.load_config().search.embed_model)
        self._qmd.update()
        if not are_models_ready(self.model_statuses()):
            return f"{documents}; index: updated (keyword only; models missing)"
        self._qmd.embed()
        return f"{documents}; index: updated and embedded"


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


def fuse_hits(rankings: Sequence[Sequence[SearchHit]]) -> tuple[SearchHit, ...]:
    """Merge rankings from different engines with reciprocal rank fusion. Pure.

    Scores from minime's index and from qmd are not comparable, so only ranks
    count; each hit keeps its own score.

    Args:
        rankings: Hit lists, best first.

    Returns:
        One list, best first; a uri found twice is kept once.
    """
    fused: dict[str, float] = {}
    hits: dict[str, SearchHit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            fused[hit.uri] = fused.get(hit.uri, 0.0) + 1.0 / (_RRF_K + rank)
            hits.setdefault(hit.uri, hit)
    return tuple(hits[uri] for uri in sorted(fused, key=lambda uri: -fused[uri]))


def build_source_warnings(sources: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return a warning for every source whose folder is missing but still has entries. Pure.

    Args:
        sources: Output of ``list_sources``.

    Returns:
        The warnings; empty when every source is reachable.
    """
    return [
        f"Source {s['name']!r} is offline ({s['path']} is missing); its {s['files']} "
        "entries are kept. Check the folder (drive, OneDrive sign-in) and, if it is gone "
        "for good, run `check` with prune_offline."
        for s in sources
        if not s["available"] and s["files"]
    ]


def _build_llama_embedder(model: str, path: Path) -> Embedder:
    """Build the production embedder.

    Args:
        model: The model URI.
        path: Its GGUF file.

    Returns:
        A llama.cpp embedder.
    """
    return LlamaEmbedder(model=model, model_path=path)
