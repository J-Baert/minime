from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path, PurePosixPath

from helpers import build_service
from minime.config import ExternalServices
from minime.docindex.chunking import Span, split_spans
from minime.docindex.pdf_snippets import PdfLocation, locate_chunks, read_location
from minime.ingest.convert import Converter

SAMPLE = Path(__file__).parent / "data/samples/jaarverslag.pdf"


def test_page_location_returns_original_indexed_text() -> None:
    conversion = Converter(ExternalServices()).convert(
        SAMPLE, rel_path=PurePosixPath(SAMPLE.name), size=SAMPLE.stat().st_size
    )
    span = Span(0, len(conversion.body))
    (location,) = locate_chunks(SAMPLE, conversion.body, [span])
    assert location is not None
    text = read_location(SAMPLE, location)
    assert text is not None
    assert "datamigratie" in text.lower()
    corrupt = PdfLocation(location.page, location.start, location.end, "not-a-hash")
    assert read_location(SAMPLE, corrupt) is None


def test_search_uses_indexed_pdf_page_and_falls_back_when_invalid(
    tmp_path: Path, monkeypatch
) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    shutil.copyfile(SAMPLE, folder / "report.pdf")
    service.add_source(str(folder))
    reader = service.reader.read
    calls = []

    def read(*args, **kwargs):
        calls.append(True)
        return reader(*args, **kwargs)

    monkeypatch.setattr(service.reader, "read", read)
    hit = service.search("datamigratie", mode="keyword", collection="mirror").hits[0]
    assert "datamigratie" in hit.snippet.lower()
    assert calls == []

    original = service.index.pdf_location

    def invalid(chunk_id):
        location = original(chunk_id)
        assert location is not None
        return PdfLocation(location.page, location.start, location.end, "wrong")

    monkeypatch.setattr(service.index, "pdf_location", invalid)
    fallback = service.search("datamigratie", mode="keyword", collection="mirror").hits[0]
    assert "datamigratie" in fallback.snippet.lower()
    assert len(calls) == 1


def test_ambiguous_page_mapping_is_not_used(monkeypatch) -> None:
    from minime.docindex import pdf_snippets

    text = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    monkeypatch.setattr(pdf_snippets, "_pages", lambda path: [text, text])
    assert locate_chunks(Path("unused.pdf"), text, [Span(0, len(text))]) == (None,)


def test_pdf_page_locations_removed_with_document(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    shutil.copyfile(SAMPLE, folder / "report.pdf")
    service.add_source(str(folder))
    refs = service.index.search_keyword("datamigratie", limit=10)
    assert refs
    assert service.index.pdf_location(refs[0].chunk_id) is not None
    service.index.delete("docs", "report.pdf")
    assert service.index.pdf_location(refs[0].chunk_id) is None


def test_old_pdf_index_is_upgraded_on_rescan(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    shutil.copyfile(SAMPLE, folder / "report.pdf")
    service.add_source(str(folder))
    record = service.index.record("docs", "report.pdf")
    assert record is not None
    body = Converter(ExternalServices()).convert(
        folder / "report.pdf", rel_path=PurePosixPath("report.pdf"), size=record.size
    ).body
    service.index.put(
        replace(record, fingerprint=record.fingerprint.replace("|pdf-page-locations-v1", "")),
        name="report",
        text=body,
        spans=split_spans(body),
    )
    before = service.index.search_keyword("datamigratie", limit=1)[0]
    assert service.index.pdf_location(before.chunk_id) is None

    service.schedule_ingest("docs")

    after = service.index.search_keyword("datamigratie", limit=1)[0]
    assert service.index.pdf_location(after.chunk_id) is not None
