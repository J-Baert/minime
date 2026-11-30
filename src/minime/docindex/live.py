"""Read source documents live from their original location; the text stays in memory.

Snippets, ``get`` and (re-)embedding all convert the original again instead of
reading a stored copy. A small in-memory cache, keyed by the file's size and
mtime, keeps repeated reads in one session cheap; it is never written to disk.

Before reading, ``probe`` says whether the original can be read at all:
- ``missing``: gone (deleted, moved or renamed);
- ``unreadable``: there, but minime may not read it (permissions);
- ``cloud_only``: a OneDrive/iCloud placeholder; reading it downloads it first;
- ``offline``: the whole source folder is missing (unmounted drive, signed out).
"""

from __future__ import annotations

import os
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from minime.errors import DocumentNotFoundError
from minime.external_log import log_external_call
from minime.ingest.convert import Conversion, Converter
from minime.paths import DataLayout

Availability = Literal["ok", "missing", "unreadable", "cloud_only", "offline"]
SF_DATALESS = 0x40000000
"""macOS ``st_flags`` bit of a cloud placeholder whose bytes are not on this Mac."""
_CACHE_ENTRIES = 16


@dataclass(frozen=True, slots=True)
class LiveText:
    """A conversion of an original, made just now and kept only in memory.

    Attributes:
        conversion: The conversion result.
        size: Size of the original when it was read.
        mtime_ns: Modification time of the original when it was read.
    """

    conversion: Conversion
    size: int
    mtime_ns: int


def probe(path: Path, *, source_folder: Path) -> Availability:
    """Classify how readable an original is, without reading (or downloading) it.

    Args:
        path: The original file.
        source_folder: Its source folder.

    Returns:
        The availability; see the module docstring.
    """
    if not source_folder.is_dir():
        return "offline"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(info.st_mode):
        return "missing"
    if getattr(info, "st_flags", 0) & SF_DATALESS:
        return "cloud_only"
    return "ok" if os.access(path, os.R_OK) else "unreadable"


class LiveReader:
    """Converts originals on demand, with a small in-memory cache."""

    def __init__(
        self,
        layout: DataLayout,
        *,
        build_converter: Callable[[], Converter],
        clock: Callable[[], datetime],
    ) -> None:
        """Prepare the reader.

        Args:
            layout: The data folder (for the external-calls log).
            build_converter: Returns a converter for the current config.
            clock: Returns the current aware time.
        """
        self._layout = layout
        self._build_converter = build_converter
        self._clock = clock
        self._cache: OrderedDict[tuple[str, int, int], LiveText] = OrderedDict()
        self._lock = threading.Lock()

    def read(self, path: Path, *, rel_path: str) -> LiveText:
        """Convert an original now (or take the cached conversion of the same version).

        Args:
            path: The original file; it is only read.
            rel_path: Its POSIX path relative to the source folder.

        Returns:
            The conversion.

        Raises:
            DocumentNotFoundError: If the file cannot be read.
        """
        try:
            info = path.stat()
        except OSError as exc:
            raise DocumentNotFoundError(
                f"The original {str(path)!r} is not reachable: {exc}"
            ) from exc
        key = (str(path), info.st_size, info.st_mtime_ns)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached
        started_at = self._clock()
        conversion = self._build_converter().convert(
            path, rel_path=PurePosixPath(rel_path), size=info.st_size
        )
        for service in conversion.external_services:
            log_external_call(self._layout, service=service, subject=str(path), at=started_at)
        live = LiveText(conversion=conversion, size=info.st_size, mtime_ns=info.st_mtime_ns)
        with self._lock:
            self._cache[key] = live
            while len(self._cache) > _CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return live

    def clear(self) -> None:
        """Forget every cached conversion."""
        with self._lock:
            self._cache.clear()
