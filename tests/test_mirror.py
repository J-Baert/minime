from __future__ import annotations

from datetime import UTC, datetime
from pathlib import PurePosixPath

import yaml

from minime.ingest.mirror import (
    MirrorDocument,
    build_heading,
    build_mirror_rel_path,
    render_mirror_document,
)
from minime.ingest.vocabulary import ConversionStatus

_AT = datetime(2026, 11, 28, 9, 30, tzinfo=UTC)


def _document(
    *,
    rel_path: str = "sub/plan.pdf",
    status: ConversionStatus = "ok",
    title: str | None = None,
    body: str = "Some text.",
    external_services: tuple[str, ...] = (),
    note: str = "",
) -> MirrorDocument:
    return MirrorDocument(
        source="docs",
        source_path=f"/src/{rel_path}",
        rel_path=PurePosixPath(rel_path),
        source_hash="sha256:abc",
        source_size=10,
        source_mtime=_AT,
        converted_at=_AT,
        converter="markitdown 0.1.9",
        status=status,
        title=title,
        body=body,
        external_services=external_services,
        note=note,
    )


def _split(rendered: str) -> tuple[dict[str, object], str]:
    _, front, rest = rendered.split("---\n", 2)
    return yaml.safe_load(front), rest


def test_build_mirror_rel_path_keeps_extension_to_avoid_collisions() -> None:
    pdf = build_mirror_rel_path("docs", PurePosixPath("a/plan.pdf"))
    docx = build_mirror_rel_path("docs", PurePosixPath("a/plan.docx"))

    assert pdf == PurePosixPath("docs/a/plan.pdf.md")
    assert docx == PurePosixPath("docs/a/plan.docx.md")


def test_render_mirror_document_writes_front_matter_heading_and_body() -> None:
    front, rest = _split(render_mirror_document(_document()))

    assert front["source"] == "docs"
    assert front["source_rel_path"] == "sub/plan.pdf"
    assert front["status"] == "ok"
    assert front["external_services"] == []
    assert "empty" not in front
    assert rest == "\n# plan.pdf\n\nSome text.\n"


def test_render_mirror_document_qmd_metadata_has_no_empty_lists_or_nulls() -> None:
    front, _ = _split(render_mirror_document(_document()))

    metadata = front["qmd"]["metadata"]  # type: ignore[index]
    assert metadata == {
        "source": "docs",
        "source_name": "plan.pdf",
        "source_ext": "pdf",
        "status": "ok",
        "empty": False,
        "uses_external_services": False,
    }


def test_render_mirror_document_lists_external_services_when_used() -> None:
    front, _ = _split(render_mirror_document(_document(external_services=("audio_transcription",))))

    assert front["external_services"] == ["audio_transcription"]
    assert front["qmd"]["metadata"]["external_services"] == ["audio_transcription"]  # type: ignore[index]
    assert front["qmd"]["metadata"]["uses_external_services"] is True  # type: ignore[index]


def test_render_mirror_document_marks_empty_conversion_and_keeps_heading() -> None:
    rendered = render_mirror_document(_document(rel_path="scan.pdf", status="empty", body=""))
    front, rest = _split(rendered)

    assert front["empty"] is True
    assert front["qmd"]["metadata"]["empty"] is True  # type: ignore[index]
    assert rest == "\n# scan.pdf\n"


def test_render_mirror_document_records_note_for_skipped_file() -> None:
    document = _document(rel_path="a.mp3", status="skipped", body="", note="audio is off")

    front, _ = _split(render_mirror_document(document))

    assert front["note"] == "audio is off"
    assert front["status"] == "skipped"


def test_build_heading_prefers_converter_title_flattened_to_one_line() -> None:
    assert build_heading(_document(title="  Offerte\n Gamma  ")) == "Offerte Gamma"


def test_build_heading_falls_back_to_file_name_for_blank_title() -> None:
    assert build_heading(_document(title=" # ")) == "plan.pdf"
