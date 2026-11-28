"""The ingest manifest: what minime last converted, per source file, in ``state/manifest.json``."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from minime.errors import ManifestError
from minime.ingest.vocabulary import ConversionStatus
from minime.paths import DataLayout, write_text_inside


class ManifestEntry(BaseModel):
    """What minime knows about one converted source file.

    ``size`` and ``mtime_ns`` let a rescan skip unchanged files without reading
    them; ``source_hash`` catches files that were touched but not changed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_hash: str
    size: int = Field(ge=0)
    mtime_ns: int
    fingerprint: str
    status: ConversionStatus
    mirror_path: str
    converted_at: datetime
    external_services: tuple[str, ...] = ()


class Manifest(BaseModel):
    """All entries, keyed by source name and then by POSIX path relative to the source.

    Treated as an immutable value: updates build a new manifest.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    sources: dict[str, dict[str, ManifestEntry]] = Field(default_factory=dict)

    def with_source(self, name: str, entries: dict[str, ManifestEntry]) -> Manifest:
        """Return a copy with one source's entries replaced.

        Args:
            name: Source name.
            entries: The source's new entries.

        Returns:
            The updated manifest.
        """
        return Manifest(sources={**self.sources, name: dict(entries)})

    def without_source(self, name: str) -> Manifest:
        """Return a copy without one source's entries.

        Args:
            name: Source name.

        Returns:
            The updated manifest.
        """
        return Manifest(sources={key: value for key, value in self.sources.items() if key != name})


def load_manifest(path: Path) -> Manifest:
    """Load the manifest, or return an empty one if it does not exist yet.

    Args:
        path: Location of ``manifest.json``.

    Returns:
        The parsed manifest.

    Raises:
        ManifestError: If the file exists but cannot be read or parsed.
    """
    if not path.exists():
        return Manifest()
    try:
        return Manifest.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        message = (
            f"Cannot read manifest {str(path)!r}: {exc}. Delete it to rebuild the "
            "mirror from scratch on the next ingest."
        )
        raise ManifestError(message) from exc


def save_manifest(manifest: Manifest, *, layout: DataLayout) -> Path:
    """Write the manifest atomically into ``state/``, through the path guard.

    Args:
        manifest: The manifest to write.
        layout: The data folder.

    Returns:
        The resolved path of the written file.
    """
    text = json.dumps(manifest.model_dump(mode="json"), indent=1, ensure_ascii=False)
    return write_text_inside(layout.manifest_file, text + "\n", root=layout.state)
