"""Converter tests. Real markitdown on tiny inline files; ``is_importable`` is the only seam."""

from __future__ import annotations

import zipfile
from pathlib import Path, PurePosixPath

import pytest

from minime.config import ExternalServices
from minime.errors import ExternalServiceError
from minime.ingest.convert import (
    MAX_FILE_BYTES,
    Converter,
    check_external_services,
    select_services,
)


def _all_importable(_: str) -> bool:
    return True


def _none_importable(_: str) -> bool:
    return False


def _convert(converter: Converter, path: Path) -> object:
    return converter.convert(path, rel_path=PurePosixPath(path.name), size=path.stat().st_size)


@pytest.mark.parametrize("service", ["llm_image_description", "azure_document_intelligence"])
def test_check_external_services_refuses_services_without_settings(service: str) -> None:
    services = ExternalServices.model_validate({service: True})

    with pytest.raises(ExternalServiceError, match=rf"external_services\.{service} is on"):
        check_external_services(services, is_importable=_all_importable)


def test_check_external_services_audio_without_packages_names_them() -> None:
    services = ExternalServices(audio_transcription=True)

    with pytest.raises(ExternalServiceError, match=r"'speech_recognition', 'pydub'"):
        check_external_services(services, is_importable=_none_importable)


def test_check_external_services_all_off_passes() -> None:
    check_external_services(ExternalServices(), is_importable=_none_importable)


def test_select_services_only_reports_audio_when_switched_on() -> None:
    song = PurePosixPath("song.mp3")

    assert select_services(song, ExternalServices()) == ()
    assert select_services(song, ExternalServices(audio_transcription=True)) == (
        "audio_transcription",
    )
    assert select_services(PurePosixPath("a.pdf"), ExternalServices(audio_transcription=True)) == ()


def test_fingerprint_changes_for_audio_when_transcription_is_switched_on() -> None:
    off = Converter(ExternalServices())
    on = Converter(ExternalServices(audio_transcription=True), is_importable=_all_importable)

    assert off.build_fingerprint(PurePosixPath("a.mp3")) != on.build_fingerprint(
        PurePosixPath("a.mp3")
    )
    assert off.build_fingerprint(PurePosixPath("a.pdf")) == on.build_fingerprint(
        PurePosixPath("a.pdf")
    )


def test_convert_text_file_returns_ok(tmp_path: Path) -> None:
    path = tmp_path / "note.txt"
    path.write_text("Bel klant Gamma terug.\n", encoding="utf-8")

    result = _convert(Converter(ExternalServices()), path)

    assert result.status == "ok"  # type: ignore[attr-defined]
    assert "Bel klant Gamma terug." in result.body  # type: ignore[attr-defined]


def test_convert_audio_with_transcription_off_skips_without_reading(tmp_path: Path) -> None:
    path = tmp_path / "song.mp3"
    path.write_bytes(b"not really audio")
    path.chmod(0o000)  # proves the converter never opens it
    try:
        result = _convert(Converter(ExternalServices()), path)
    finally:
        path.chmod(0o644)

    assert result.status == "skipped"  # type: ignore[attr-defined]
    assert "audio_transcription" in result.note  # type: ignore[attr-defined]


def test_convert_too_large_file_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    path.write_text("x", encoding="utf-8")

    result = Converter(ExternalServices()).convert(
        path, rel_path=PurePosixPath("big.txt"), size=MAX_FILE_BYTES + 1
    )

    assert result.status == "skipped"
    assert "larger than" in result.note


def test_convert_corrupt_pdf_is_recorded_as_failed(tmp_path: Path) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7\n" + bytes(range(256)) * 4)

    result = _convert(Converter(ExternalServices()), path)

    assert result.status == "failed"  # type: ignore[attr-defined]
    assert "PdfConverter threw PDFSyntaxError" in result.note  # type: ignore[attr-defined]
    assert "\n" not in result.note  # type: ignore[attr-defined]


def test_converter_has_no_zip_converter_so_archives_are_not_unpacked(tmp_path: Path) -> None:
    """markitdown's default ZipConverter would unpack the archive and convert what is inside."""
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("inner.txt", "secret inner text")

    result = _convert(Converter(ExternalServices()), path)

    assert "secret inner text" not in result.body  # type: ignore[attr-defined]
