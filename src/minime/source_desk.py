"""Adding and removing sources as versioned, revertable changes.

Sources live in ``config.yaml`` (hand-editable), which is outside the git store.
So every add or remove an agent makes is also recorded in the store, as
``store/sources/<name>.yaml`` (written on add, deleted on remove), in one change
with a ``change_id``. Reverting such a change brings the record back or removes
it again, and ``apply_reverted_records`` then applies the same to ``config.yaml``:
an undone removal re-adds the source and indexes it again, an undone add removes
it. A record is a log of what an agent did, not the configuration: editing one by
hand changes nothing (edit ``config.yaml`` instead).

Removing a source deletes its index entries. That runs as a job on the single
job worker, so it can never interleave with an ingest that is already running
(which could otherwise write the source's entries back).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from minime.config import Config, Source, load_config, write_config
from minime.errors import SourceError
from minime.gitstore import Change, GitStore
from minime.paths import DataLayout, delete_inside, write_text_inside
from minime.sources import add_source, build_source, remove_source

logger = logging.getLogger(__name__)

RECORDS_DIRNAME = "sources"
_RECORD_SUFFIX = ".yaml"

SubmitFn = Callable[[str, Callable[[], str]], bool]
"""Queues a job on the job worker: key and work, returns whether it was queued."""


class SourceDesk:
    """The source tools behind the MCP server: add, remove, and undo either."""

    def __init__(
        self,
        layout: DataLayout,
        store: GitStore,
        *,
        config_lock: threading.Lock,
        submit: SubmitFn,
        schedule_ingest: Callable[[str], dict[str, Any]],
        reindex_now: Callable[[], str],
        forget: Callable[[str], bool],
        now: Callable[[], datetime],
    ) -> None:
        """Bind the desk to a data folder.

        Args:
            layout: The data folder.
            store: The versioned store.
            config_lock: Serialises every read-modify-write of ``config.yaml``.
            submit: Queues a job on the job worker.
            schedule_ingest: Queues an ingest of one source.
            reindex_now: Refreshes the search index (run inside a job).
            forget: Removes one source's index entries (run inside a job).
            now: Returns the current aware time (stamped on each record).
        """
        self._layout = layout
        self._store = store
        self._config_lock = config_lock
        self._submit = submit
        self._schedule_ingest = schedule_ingest
        self._reindex_now = reindex_now
        self._forget = forget
        self._now = now

    @property
    def records(self) -> Path:
        """Return the folder of source records in the store.

        Returns:
            ``store/sources``.
        """
        return self._layout.store / RECORDS_DIRNAME

    def register(
        self,
        folder: str,
        *,
        name: str | None,
        include: Sequence[str],
        exclude: Sequence[str],
        reason: str,
        profile: str,
    ) -> dict[str, Any]:
        """Register a folder (read-only) as one versioned change, and queue its ingest.

        Args:
            folder: The folder to index; ``~`` is expanded.
            name: Source name; derived from the folder name when omitted.
            include: Glob patterns of which at least one must match, if any are given.
            exclude: Glob patterns of which none may match.
            reason: Why the source is added.
            profile: Client profile making the change.

        Returns:
            The change id, the new source and whether its ingest was queued.
        """
        with self._config_lock:
            config = self._load_config()
            source = build_source(
                Path(folder),
                layout=self._layout,
                taken_names={existing.name for existing in config.sources},
                name=name,
                include=include,
                exclude=exclude,
            )
            updated = add_source(config, source)
            with self._store.change(
                summary=f"add_source: {source.name}", reason=reason, profile=profile
            ) as done:
                self._write_record(source)
                write_config(updated, layout=self._layout)
        queued = self._schedule_ingest(source.name)
        return {
            "change_id": done[0].change_id,
            "name": source.name,
            "path": str(source.path),
            **queued,
        }

    def unregister(self, name: str, *, reason: str, profile: str) -> dict[str, Any]:
        """Stop indexing a source as one versioned change; its entries are removed by a job.

        Args:
            name: Source name.
            reason: Why the source is removed.
            profile: Client profile making the change.

        Returns:
            The change id and what was removed.
        """
        with self._config_lock:
            config = self._load_config()
            updated = remove_source(config, name)
            source = next(s for s in config.sources if s.name == name)
            if not self._record_path(name).exists():
                self._record_existing(source)
            with self._store.change(
                summary=f"remove_source: {name}", reason=reason, profile=profile
            ) as done:
                delete_inside(self._record_path(name), root=self.records)
                write_config(updated, layout=self._layout)
        self._queue_forget(name)
        return {"change_id": done[0].change_id, "removed": name, "originals_touched": False}

    def apply_reverted_records(self, change: Change) -> list[str]:
        """Bring ``config.yaml`` in line with the source records a revert changed.

        Args:
            change: The revert's change; its paths name the records it touched.

        Returns:
            One line per source that was re-added or removed.
        """
        prefix = f"{RECORDS_DIRNAME}/"
        names = [
            Path(p).stem
            for p in change.paths
            if p.startswith(prefix) and p.endswith(_RECORD_SUFFIX)
        ]
        applied = []
        for name in names:
            record = self._read_record(name)
            try:
                applied.extend(self._restore(record) if record else self._drop(name))
            except SourceError as exc:
                applied.append(f"source {name!r} not changed in config.yaml: {exc}")
        return applied

    def _restore(self, source: Source) -> list[str]:
        """Add a source back to the config (after an undone removal) and queue its ingest.

        Args:
            source: The recorded source.

        Returns:
            What happened, or nothing if it is configured already.
        """
        with self._config_lock:
            config = self._load_config()
            if any(s.name == source.name for s in config.sources):
                return []
            write_config(add_source(config, source), layout=self._layout)
        self._schedule_ingest(source.name)
        logger.info("Source %s restored by a revert", source.name)
        return [f"source {source.name!r} added back; indexing it again"]

    def _drop(self, name: str) -> list[str]:
        """Remove a source from the config (after an undone add) and queue its cleanup.

        Args:
            name: Source name.

        Returns:
            What happened, or nothing if it is not configured.
        """
        with self._config_lock:
            config = self._load_config()
            if not any(s.name == name for s in config.sources):
                return []
            write_config(remove_source(config, name), layout=self._layout)
        self._queue_forget(name)
        logger.info("Source %s removed by a revert", name)
        return [f"source {name!r} removed; its index entries are deleted"]

    def _queue_forget(self, name: str) -> None:
        """Queue deleting a removed source's index entries, then a reindex.

        Args:
            name: Source name.
        """
        self._submit(f"forget:{name}", lambda: self._forget_now(name))

    def _forget_now(self, name: str) -> str:
        """Delete a removed source's index entries, unless it was added again meanwhile.

        Args:
            name: Source name.

        Returns:
            A one-line summary.
        """
        with self._config_lock:
            if any(s.name == name for s in self._load_config().sources):
                return f"source {name}: configured again, index kept"
            self._forget(name)
        return f"source {name}: index entries removed; {self._reindex_now()}"

    def _record_existing(self, source: Source) -> None:
        """Record a source that was configured by hand, so its removal can be reverted.

        Args:
            source: The configured source.
        """
        with self._store.change(
            summary=f"record source: {source.name}",
            reason="Source configured outside minime's tools, recorded before a change.",
            profile="",
            author="minime",
        ):
            self._write_record(source)

    def _write_record(self, source: Source) -> None:
        """Write a source's record in the store.

        ``recorded_at`` makes every record new, so an add always is a change even
        when an identical record was left behind by a hand edit of ``config.yaml``.

        Args:
            source: The source.
        """
        data = {
            "name": source.name,
            "path": str(source.path),
            "include": list(source.include),
            "exclude": list(source.exclude),
            "recorded_at": self._now().isoformat(timespec="seconds"),
        }
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        write_text_inside(self._record_path(source.name), text, root=self.records)

    def _read_record(self, name: str) -> Source | None:
        """Read a source's record, if there is a valid one.

        Args:
            name: Source name.

        Returns:
            The recorded source, or ``None``.
        """
        path = self._record_path(name)
        if not path.is_file():
            return None
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            fields = {k: v for k, v in data.items() if k != "recorded_at"}
            return Source.model_validate(fields)
        except (yaml.YAMLError, ValueError, AttributeError):
            logger.warning("Source record %s is not valid; ignored", path)
            return None

    def _record_path(self, name: str) -> Path:
        """Return where a source's record lives.

        Args:
            name: Source name (already validated by the config model).

        Returns:
            ``store/sources/<name>.yaml``.
        """
        return self.records / f"{name}{_RECORD_SUFFIX}"

    def _load_config(self) -> Config:
        """Read ``config.yaml`` afresh.

        Returns:
            The parsed config.
        """
        return load_config(self._layout.config_file)
