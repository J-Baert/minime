"""markitdown behind a converter allowlist, with external services gated by config.

minime never calls ``MarkItDown()`` with its built-in defaults. It registers an
explicit list of local converters instead, so a converter that can reach the
network is only present when its ``external_services`` switch is on:

- ``AudioConverter`` transcribes through Google whenever ``speech_recognition``
  is importable (spike report §3.4). It is registered only when
  ``audio_transcription`` is on, which also keeps audio inside other files out.
- URL converters (YouTube, Wikipedia, Bing, RSS) and ``ZipConverter`` are never
  registered: minime indexes local files, and archives are out of scope for v1.
- ``ImageConverter`` gets no ``llm_client`` and no ``exiftool``, so it stays local.
- Mail (``.msg``, ``.eml``) goes through minime's own converters in
  ``minime.ingest.mail``, which keep CC, date, names and HTML-only bodies.

Files are only ever passed by path to ``convert_local``, which opens them read-only.
"""

from __future__ import annotations

import importlib.util
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from markitdown import PRIORITY_GENERIC_FILE_FORMAT, MarkItDown
from markitdown import __version__ as markitdown_version
from markitdown.converters import (
    AudioConverter,
    CsvConverter,
    DocxConverter,
    EpubConverter,
    HtmlConverter,
    ImageConverter,
    IpynbConverter,
    PdfConverter,
    PlainTextConverter,
    PptxConverter,
    XlsConverter,
    XlsxConverter,
)

from minime.config import ExternalServices
from minime.errors import ExternalServiceError
from minime.ingest.mail import (
    MAIL_CONVERTER_VERSION,
    MAIL_EXTENSIONS,
    EmlMailConverter,
    MsgMailConverter,
)
from minime.ingest.vocabulary import ConversionStatus

logger = logging.getLogger(__name__)

CONVERTER_ID = f"markitdown {markitdown_version}"
INDEX_FORMAT_VERSION = 2
"""Bumped when the way a conversion is indexed changes; every file is converted again.
Version 2 (phase 9): no mirror copy, chunk offsets and vectors in ``state/docindex.sqlite``."""
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".m4a", ".mp4"})
SUPPORTED_EXTENSIONS = (
    frozenset(
        {
            ".pdf",
            ".docx",
            ".pptx",
            ".xlsx",
            ".xls",
            ".msg",
            ".eml",
            ".epub",
            ".ipynb",
            ".txt",
            ".text",
            ".md",
            ".markdown",
            ".json",
            ".jsonl",
            ".csv",
            ".html",
            ".htm",
            ".jpg",
            ".jpeg",
            ".png",
        }
    )
    | AUDIO_EXTENSIONS
)
MAX_FILE_BYTES = 100 * 1024 * 1024
AUDIO_TRANSCRIPTION = "audio_transcription"
_AUDIO_MODULES = ("speech_recognition", "pydub")
_UNSUPPORTED_SERVICES = {
    "llm_image_description": "an LLM client and model",
    "azure_document_intelligence": "an Azure endpoint and credentials",
}
_MAX_NOTE_CHARS = 300


@dataclass(frozen=True, slots=True)
class Conversion:
    """Outcome of converting one file.

    Attributes:
        status: What happened; see ``ConversionStatus``.
        body: Converted markdown; empty unless ``status`` is ``"ok"``.
        title: Title the converter found (e.g. a mail subject), if any.
        external_services: External services that saw the file's content.
        note: Why the file was skipped or failed; empty otherwise.
    """

    status: ConversionStatus
    body: str = ""
    title: str | None = None
    external_services: tuple[str, ...] = ()
    note: str = ""


class Converter:
    """markitdown configured for minime: local converters plus opted-in services only."""

    def __init__(
        self,
        services: ExternalServices,
        *,
        is_importable: Callable[[str], bool] | None = None,
    ) -> None:
        """Check the external-service switches and build the markitdown instance.

        Args:
            services: The ``external_services`` section of the config.
            is_importable: Whether a module can be imported; injectable for tests.

        Raises:
            ExternalServiceError: If a switched-on service cannot be used.
        """
        check_external_services(services, is_importable=is_importable or _is_importable)
        self._services = services
        self._markitdown = build_markitdown(services)

    def build_fingerprint(self, rel_path: PurePosixPath) -> str:
        """Return what a file's conversion depends on besides its bytes.

        A file whose stored fingerprint differs is converted again, e.g. after a
        markitdown upgrade or after its external service was switched on.

        Args:
            rel_path: Path of the file relative to its source folder.

        Returns:
            Converter version, index format and the services that apply to the file.
        """
        services = ",".join(select_services(rel_path, self._services))
        fingerprint = f"{CONVERTER_ID}|index-v{INDEX_FORMAT_VERSION}|services={services}"
        if rel_path.suffix.lower() in MAIL_EXTENSIONS:
            fingerprint += f"|mail-v{MAIL_CONVERTER_VERSION}"
        if rel_path.suffix.lower() == ".pdf":
            fingerprint += "|pdf-page-locations-v1"
        return fingerprint

    def convert(self, path: Path, *, rel_path: PurePosixPath, size: int) -> Conversion:
        """Convert one source file to markdown.

        Any exception from markitdown or the parsers below it is recorded as a
        ``failed`` conversion, so one broken file never stops an ingest run.

        Args:
            path: Absolute path of the original file; it is only read.
            rel_path: Path of the file relative to its source folder.
            size: File size in bytes, from the scan.

        Returns:
            The conversion outcome.
        """
        if size > MAX_FILE_BYTES:
            return Conversion(status="skipped", note=f"larger than {MAX_FILE_BYTES} bytes")
        if is_audio(rel_path) and not self._services.audio_transcription:
            return Conversion(
                status="skipped",
                note="audio is only converted when external_services.audio_transcription is on",
            )
        services = select_services(rel_path, self._services)
        try:
            result = self._markitdown.convert_local(str(path))
        except Exception as exc:  # third-party parsers raise arbitrary types; recorded, not lost
            logger.warning("Convert %s failed: %s: %s", path, type(exc).__name__, exc)
            note = " ".join(f"{type(exc).__name__}: {exc}".split())[:_MAX_NOTE_CHARS]
            return Conversion(status="failed", external_services=services, note=note)
        body = result.markdown or ""
        status: ConversionStatus = "ok" if body.strip() else "empty"
        return Conversion(
            status=status,
            body=body if status == "ok" else "",
            title=result.title,
            external_services=services,
        )


def check_external_services(
    services: ExternalServices, *, is_importable: Callable[[str], bool]
) -> None:
    """Check that every switched-on external service can actually be used.

    Args:
        services: The ``external_services`` section of the config.
        is_importable: Whether a module can be imported.

    Raises:
        ExternalServiceError: If a service needs settings minime does not have yet,
            or its packages are not installed.
    """
    for name in services.enabled:
        if name in _UNSUPPORTED_SERVICES:
            message = (
                f"external_services.{name} is on, but minime has no settings yet for "
                f"{_UNSUPPORTED_SERVICES[name]}. Turn it off in config.yaml to ingest."
            )
            raise ExternalServiceError(message)
        if name == "youtube_transcription":
            logger.warning(
                "Config external_services.youtube_transcription has no effect: "
                "minime ingests local files only"
            )
    if services.audio_transcription:
        missing = [module for module in _AUDIO_MODULES if not is_importable(module)]
        if missing:
            message = (
                "external_services.audio_transcription is on, but these packages are "
                f"missing: {missing!r}. Install markitdown's audio-transcription extra "
                "or turn the switch off."
            )
            raise ExternalServiceError(message)


def build_markitdown(services: ExternalServices) -> MarkItDown:
    """Build a markitdown instance with an explicit, local-first converter list.

    Args:
        services: The ``external_services`` section of the config.

    Returns:
        markitdown with plugins off and only the allowed converters registered.
    """
    markitdown = MarkItDown(enable_builtins=False, enable_plugins=False)
    markitdown.register_converter(PlainTextConverter(), priority=PRIORITY_GENERIC_FILE_FORMAT)
    markitdown.register_converter(HtmlConverter(), priority=PRIORITY_GENERIC_FILE_FORMAT)
    for converter in (
        DocxConverter(),
        XlsxConverter(),
        XlsConverter(),
        PptxConverter(),
        ImageConverter(),
        IpynbConverter(),
        PdfConverter(),
        MsgMailConverter(),
        EmlMailConverter(),
        EpubConverter(),
        CsvConverter(),
    ):
        markitdown.register_converter(converter)
    if services.audio_transcription:
        markitdown.register_converter(AudioConverter())
    return markitdown


def select_services(rel_path: PurePosixPath, services: ExternalServices) -> tuple[str, ...]:
    """Return the switched-on external services that would see this file's content.

    Args:
        rel_path: Path of the file relative to its source folder.
        services: The ``external_services`` section of the config.

    Returns:
        Service names, empty when the file stays on the machine.
    """
    if is_audio(rel_path) and services.audio_transcription:
        return (AUDIO_TRANSCRIPTION,)
    return ()


def is_audio(rel_path: PurePosixPath) -> bool:
    """Return whether a file is handled by markitdown's audio converter.

    Args:
        rel_path: Path of the file.

    Returns:
        Whether its extension is an audio (or video) extension.
    """
    return rel_path.suffix.lower() in AUDIO_EXTENSIONS


def _is_importable(module: str) -> bool:
    """Return whether a top-level module can be imported, without importing it.

    Args:
        module: Module name.

    Returns:
        Whether the module is installed.
    """
    return importlib.util.find_spec(module) is not None
