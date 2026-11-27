"""Guards against third-party regressions found in the phase 0 spike."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml"
 ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""
_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Target="word/document.xml"
 Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
</Relationships>"""
_DOCUMENT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body><w:p><w:r><w:t>Hallo café</w:t></w:r></w:p></w:body>
</w:document>"""


def _minimal_docx(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("_rels/.rels", _RELS)
        archive.writestr("word/document.xml", _DOCUMENT)
    return path


@pytest.mark.slow
def test_markitdown_converts_minimal_docx(tmp_path: Path) -> None:
    """lxml 6.2 made markitdown fail on every .docx ("Could not find the body element")."""
    from markitdown import MarkItDown  # heavy import, only for this slow test

    result = MarkItDown().convert_local(str(_minimal_docx(tmp_path / "plain.docx")))

    assert result.markdown.strip() == "Hallo café"
