"""Render mirror documents: YAML front-matter, a heading minime chooses, then the converted text.

Pure functions only; writing the result to disk is the pipeline's job.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

import yaml

from minime.ingest.vocabulary import ConversionStatus

MIRROR_FORMAT_VERSION = 1
MIRROR_SUFFIX = ".md"


@dataclass(frozen=True, slots=True)
class MirrorDocument:
    """Everything that goes into one mirror file.

    Attributes:
        source: Name of the source folder the file belongs to.
        source_path: Absolute path of the original file.
        rel_path: Path of the original file relative to its source folder.
        source_hash: ``sha256:<hex>`` of the original file's bytes.
        source_size: Size of the original file in bytes.
        source_mtime: Last modification time of the original file (aware).
        converted_at: When minime converted it (aware).
        converter: Converter name and version, e.g. ``"markitdown 0.1.9"``.
        status: Outcome of the conversion.
        title: Title the converter found (e.g. a mail subject), if any.
        body: Converted markdown; empty unless ``status`` is ``"ok"``.
        external_services: External services that saw the file's content.
        note: Why the file was skipped or failed; empty otherwise.
    """

    source: str
    source_path: str
    rel_path: PurePosixPath
    source_hash: str
    source_size: int
    source_mtime: datetime
    converted_at: datetime
    converter: str
    status: ConversionStatus
    title: str | None
    body: str
    external_services: tuple[str, ...] = ()
    note: str = ""


def build_mirror_rel_path(source: str, rel_path: PurePosixPath) -> PurePosixPath:
    """Return where a source file's mirror document lives, relative to ``mirror/``.

    The full file name is kept and ``.md`` appended, so ``plan.pdf`` and
    ``plan.docx`` in the same folder never collide.

    Args:
        source: Name of the source folder.
        rel_path: Path of the original file relative to its source folder.

    Returns:
        ``<source>/<rel_path>.md``.
    """
    return PurePosixPath(source) / rel_path.parent / f"{rel_path.name}{MIRROR_SUFFIX}"


def render_mirror_document(document: MirrorDocument) -> str:
    """Render a mirror document as markdown with YAML front-matter.

    Top-level front-matter is for people. The ``qmd.metadata`` block is for
    filtered search and holds scalars and non-empty flat lists only, because qmd
    silently drops a document whose metadata contains an empty list, a null or a
    nested object (spike report §2.4).

    Args:
        document: The document to render.

    Returns:
        The full file content, ending in a newline.
    """
    front_matter = yaml.safe_dump(
        _build_front_matter(document), sort_keys=False, allow_unicode=True, width=1_000
    )
    heading = f"# {build_heading(document)}"
    parts = [f"---\n{front_matter}---", heading]
    if document.body.strip():
        parts.append(document.body.strip())
    return "\n\n".join(parts) + "\n"


def build_heading(document: MirrorDocument) -> str:
    """Return the first heading of a mirror document.

    qmd takes a document's title from its first heading, and markitdown's own
    first headings are generic ("Email Message", "Sheet1"). So minime writes its
    own: the converter's title (e.g. a mail subject) when there is one, otherwise
    the file name.

    Args:
        document: The document to title.

    Returns:
        A single-line heading text without the leading ``#``.
    """
    title = " ".join((document.title or "").split()).lstrip("#").strip()
    return title or document.rel_path.name


def _build_front_matter(document: MirrorDocument) -> dict[str, object]:
    """Build the front-matter mapping in a stable key order.

    Args:
        document: The document to describe.

    Returns:
        Mapping ready for YAML serialisation.
    """
    is_empty = not document.body.strip()
    data: dict[str, object] = {
        "source": document.source,
        "source_path": document.source_path,
        "source_rel_path": document.rel_path.as_posix(),
        "source_hash": document.source_hash,
        "source_size": document.source_size,
        "source_mtime": document.source_mtime.isoformat(timespec="seconds"),
        "converted_at": document.converted_at.isoformat(timespec="seconds"),
        "converter": document.converter,
        "mirror_format": MIRROR_FORMAT_VERSION,
        "status": document.status,
        "external_services": list(document.external_services),
    }
    if is_empty:
        data["empty"] = True
    if document.note:
        data["note"] = document.note
    data["qmd"] = {"metadata": _build_qmd_metadata(document, is_empty=is_empty)}
    return data


def _build_qmd_metadata(document: MirrorDocument, *, is_empty: bool) -> dict[str, object]:
    """Build the filterable ``qmd.metadata`` block: scalars and non-empty lists only.

    Args:
        document: The document to describe.
        is_empty: Whether the document has no converted text.

    Returns:
        Mapping without empty lists, nulls or nested objects.
    """
    metadata: dict[str, object] = {
        "source": document.source,
        "source_name": document.rel_path.name,
        "source_ext": document.rel_path.suffix.lower().lstrip(".") or "none",
        "status": document.status,
        "empty": is_empty,
        "uses_external_services": bool(document.external_services),
    }
    if document.external_services:
        metadata["external_services"] = list(document.external_services)
    return metadata
