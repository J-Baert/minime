"""Shared value types for the ingest stages."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

ConversionStatus = Literal["ok", "empty", "failed", "skipped"]
"""``ok``: text came out. ``empty``: converted but no text (scans, images).
``failed``: the converter raised. ``skipped``: deliberately not handed to the converter."""


@dataclass(frozen=True, slots=True)
class SourceFile:
    """One file found in a source folder, as seen by a scan.

    Attributes:
        rel_path: Path relative to the source folder.
        abs_path: Absolute path of the original (opened read-only, never written).
        size: Size in bytes at scan time.
        mtime_ns: Modification time in nanoseconds at scan time.
    """

    rel_path: PurePosixPath
    abs_path: Path
    size: int
    mtime_ns: int
