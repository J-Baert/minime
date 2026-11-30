"""Mail converters for ``.msg`` (Outlook) and ``.eml`` (MIME) that keep what markitdown drops.

markitdown's own ``.msg`` converter keeps the sender address, the To names, the
subject and the plain-text body. These converters also keep the sender's name,
the recipients' addresses, CC, the date and the attachment names, and fall back
to the HTML body when a mail has no plain-text body (PLAN.md Q7, option b-light).
Attachment *content* is not converted.

Both parse the file locally (``olefile`` for ``.msg``, the standard library for
``.eml``) and render one shared header block, so a mail reads the same whatever
format it was saved in.
"""

from __future__ import annotations

import email.policy
import email.utils
import re
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any, BinaryIO

import olefile  # type: ignore[import-untyped]  # no stubs published
from markitdown import DocumentConverter, DocumentConverterResult, StreamInfo
from markitdown.converters import HtmlConverter, OutlookMsgConverter

MAIL_CONVERTER_VERSION = 1
"""Bump when the rendered mail text changes, so indexed mails are converted again."""
MAIL_EXTENSIONS = frozenset({".msg", ".eml"})
_EML_MIME_TYPES = ("message/rfc822",)
_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)
_PROPERTIES_STREAM = "__properties_version1.0"
_TOP_LEVEL_HEADER_BYTES = 32
_PROPERTY_ENTRY_BYTES = 16
_PT_SYSTIME = 0x0040
_PT_BOOLEAN = 0x000B
_PR_CLIENT_SUBMIT_TIME = 0x0039
_PR_MESSAGE_DELIVERY_TIME = 0x0E06
_PR_MESSAGE_CODEPAGE = 0x3FFD
_PR_INTERNET_CPID = 0x3FDE
_PR_ATTACHMENT_HIDDEN = 0x7FFE
_RECIPIENT_PREFIX = "__recip_version1.0_#"
_ATTACHMENT_PREFIX = "__attach_version1.0_#"
_INLINE_IMAGE_NAME = re.compile(r"^image\d+\.(png|jpe?g|gif)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class MailAddress:
    """One person on a mail.

    Attributes:
        name: Display name; may be empty.
        address: E-mail address; may be empty (e.g. an Exchange-only recipient).
    """

    name: str = ""
    address: str = ""

    def render(self) -> str:
        """Return ``Name <address>``, or whichever part is known.

        Returns:
            The rendered address.
        """
        if self.name and self.address and self.name != self.address:
            return f"{self.name} <{self.address}>"
        return self.name or self.address


@dataclass(frozen=True, slots=True)
class MailMessage:
    """The parts of a mail that minime indexes.

    Attributes:
        subject: Subject line; may be empty.
        sender: Who sent it.
        to: Direct recipients.
        cc: Recipients in copy.
        sent_at: When it was sent (aware), if known.
        body: Body as markdown: the plain-text body, else the converted HTML body.
        attachments: Attachment file names (inline signature images left out).
    """

    subject: str = ""
    sender: MailAddress = field(default_factory=MailAddress)
    to: tuple[MailAddress, ...] = ()
    cc: tuple[MailAddress, ...] = ()
    sent_at: datetime | None = None
    body: str = ""
    attachments: tuple[str, ...] = ()


def render_mail(message: MailMessage) -> str:
    """Render a mail as markdown: a header block, then the body. Pure.

    The subject is not repeated: it becomes the document's title (first heading in ``get``).

    Args:
        message: The parsed mail.

    Returns:
        Markdown text.
    """
    rows = [
        ("From", message.sender.render()),
        ("To", _join(message.to)),
        ("Cc", _join(message.cc)),
        ("Date", _format_date(message.sent_at)),
        ("Attachments", ", ".join(message.attachments)),
    ]
    header = "\n".join(f"**{label}:** {value}" for label, value in rows if value)
    return f"{header}\n\n{message.body.strip()}".strip() + "\n"


def html_to_markdown(html: str) -> str:
    """Convert an HTML mail body to markdown, locally.

    Args:
        html: The HTML body.

    Returns:
        Markdown text.
    """
    return HtmlConverter().convert_string(html).markdown or ""


def parse_eml(data: bytes) -> MailMessage:
    """Parse a MIME message (``.eml``).

    Args:
        data: The file's bytes.

    Returns:
        The mail.
    """
    parsed = BytesParser(policy=email.policy.default).parsebytes(data)
    assert isinstance(parsed, EmailMessage)  # guaranteed by policy.default
    return MailMessage(
        subject=" ".join(str(parsed.get("subject", "")).split()),
        sender=next(iter(_eml_addresses(parsed, "from")), MailAddress()),
        to=_eml_addresses(parsed, "to"),
        cc=_eml_addresses(parsed, "cc"),
        sent_at=_eml_date(parsed),
        body=_eml_body(parsed),
        attachments=tuple(
            name
            for part in parsed.iter_attachments()
            if (name := part.get_filename()) and not _is_inline_image(name, part["content-id"])
        ),
    )


class EmlMailConverter(DocumentConverter):
    """markitdown converter for ``.eml`` files."""

    def accepts(self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any) -> bool:
        """Return whether the file is an ``.eml`` mail.

        Args:
            file_stream: The file (not read here).
            stream_info: Extension and MIME type.
            **kwargs: markitdown options (unused).

        Returns:
            Whether this converter handles it.
        """
        extension = (stream_info.extension or "").lower()
        mimetype = (stream_info.mimetype or "").lower()
        return extension == ".eml" or mimetype.startswith(_EML_MIME_TYPES)

    def convert(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> DocumentConverterResult:
        """Convert an ``.eml`` mail.

        Args:
            file_stream: The file.
            stream_info: Extension and MIME type (unused).
            **kwargs: markitdown options (unused).

        Returns:
            The markdown and the subject as title.
        """
        message = parse_eml(file_stream.read())
        return DocumentConverterResult(markdown=render_mail(message), title=message.subject or None)


class MsgMailConverter(OutlookMsgConverter):
    """markitdown converter for Outlook ``.msg`` files, keeping CC, date, names and HTML.

    It inherits markitdown's file detection and its string-property decoding (the
    code-page handling for non-Unicode messages); only the extraction is replaced.
    """

    def convert(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> DocumentConverterResult:
        """Convert an Outlook mail.

        Args:
            file_stream: The file.
            stream_info: Extension and MIME type (unused).
            **kwargs: markitdown options (unused).

        Returns:
            The markdown and the subject as title.
        """
        ole = olefile.OleFileIO(file_stream)
        try:
            message = self._parse(ole)
        finally:
            ole.close()
        return DocumentConverterResult(markdown=render_mail(message), title=message.subject or None)

    def _parse(self, ole: olefile.OleFileIO) -> MailMessage:
        """Read the mail's fields from an open ``.msg``.

        Args:
            ole: The open compound file.

        Returns:
            The mail.
        """
        fixed = read_fixed_properties(_read_stream(ole, _PROPERTIES_STREAM))
        header_codec = self._get_codec_name(fixed.get(_PR_MESSAGE_CODEPAGE)) or (
            self._get_codec_name(fixed.get(_PR_INTERNET_CPID))
        )
        body_codec = self._get_codec_name(fixed.get(_PR_INTERNET_CPID)) or header_codec

        def text(tag: str, *, storage: str = "", codec: str | None = header_codec) -> str:
            return self._read_text(ole, tag, storage=storage, codec=codec)

        recipients = [
            MailAddress(
                name=text("3001", storage=s),
                address=_pick_address(text("39FE", storage=s), text("3003", storage=s)),
            )
            for s in _storages(ole, _RECIPIENT_PREFIX)
        ]
        sent = fixed.get(_PR_CLIENT_SUBMIT_TIME) or fixed.get(_PR_MESSAGE_DELIVERY_TIME)
        return MailMessage(
            subject=text("0037"),
            sender=MailAddress(
                name=text("0C1A"), address=_pick_address(text("5D01"), text("0C1F"), text("0065"))
            ),
            to=_resolve_display_list(text("0E04"), recipients, fallback_all=True),
            cc=_resolve_display_list(text("0E03"), recipients, fallback_all=False),
            sent_at=filetime_to_datetime(sent) if sent else None,
            body=text("1000", codec=body_codec) or html_to_markdown(self._read_html(ole, fixed)),
            attachments=tuple(self._attachment_names(ole, header_codec)),
        )

    def _read_text(
        self, ole: olefile.OleFileIO, tag: str, *, storage: str, codec: str | None
    ) -> str:
        """Read one string property (Unicode or 8-bit) from the message or a sub-storage.

        Args:
            ole: The open compound file.
            tag: Property id as 4 hex digits, e.g. ``"0037"``.
            storage: Sub-storage name (a recipient or attachment), or ``""``.
            codec: Codec for 8-bit strings, if the message declares one.

        Returns:
            The value, or ``""``.
        """
        prefix = f"{storage}/" if storage else ""
        value = self._get_stream_data(ole, f"{prefix}__substg1.0_{tag}001F")
        if not value:
            value = self._get_ansi_stream_data(ole, f"{prefix}__substg1.0_{tag}001E", codec)
        return (value or "").replace("\x00", "").strip()

    def _read_html(self, ole: olefile.OleFileIO, fixed: dict[int, int]) -> str:
        """Read the HTML body, stored as bytes in the mail's Internet code page.

        Args:
            ole: The open compound file.
            fixed: The message's fixed-width properties.

        Returns:
            The HTML text, or ``""``.
        """
        data = _read_stream(ole, "__substg1.0_10130102").rstrip(b"\x00")
        if not data:
            return self._read_text(ole, "1013", storage="", codec=None)
        codec = self._get_codec_name(fixed.get(_PR_INTERNET_CPID)) or "utf-8"
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            return data.decode("cp1252", errors="replace")

    def _attachment_names(self, ole: olefile.OleFileIO, codec: str | None) -> Iterable[str]:
        """Yield the names of the mail's attachments, leaving out inline signature images.

        Args:
            ole: The open compound file.
            codec: Codec for 8-bit strings.

        Yields:
            Attachment file names.
        """
        for storage in _storages(ole, _ATTACHMENT_PREFIX):
            hidden = read_fixed_properties(
                _read_stream(ole, f"{storage}/{_PROPERTIES_STREAM}"), header_bytes=8
            ).get(_PR_ATTACHMENT_HIDDEN)
            name = next(
                (
                    value
                    for tag in ("3707", "3704", "3001")
                    if (value := self._read_text(ole, tag, storage=storage, codec=codec))
                ),
                "",
            )
            content_id = self._read_text(ole, "3712", storage=storage, codec=codec)
            if name and not hidden and not _is_inline_image(name, content_id):
                yield name


def read_fixed_properties(
    data: bytes, *, header_bytes: int = _TOP_LEVEL_HEADER_BYTES
) -> dict[int, int]:
    """Read the fixed-width properties of a ``__properties_version1.0`` stream. Pure.

    Entries are 16 bytes: a tag (type in the low 16 bits, id in the high 16),
    4 bytes of flags and an 8-byte value. The header is 32 bytes for a top-level
    message and 8 bytes for a recipient or attachment.

    Args:
        data: The stream's bytes.
        header_bytes: Header size before the first entry.

    Returns:
        Property id to raw value, for the 32-bit, boolean and time types.
    """
    properties: dict[int, int] = {}
    for offset in range(header_bytes, len(data) - _PROPERTY_ENTRY_BYTES + 1, _PROPERTY_ENTRY_BYTES):
        tag, _flags, value = struct.unpack_from("<IIQ", data, offset)
        kind = tag & 0xFFFF
        if kind == _PT_SYSTIME:
            properties[tag >> 16] = value
        elif kind in (0x0003, _PT_BOOLEAN):
            properties[tag >> 16] = value & 0xFFFFFFFF
    return properties


def filetime_to_datetime(value: int) -> datetime:
    """Convert a Windows FILETIME (100 ns ticks since 1601, UTC) to an aware datetime. Pure.

    Args:
        value: The FILETIME.

    Returns:
        The time in UTC.
    """
    return _FILETIME_EPOCH + timedelta(microseconds=value // 10)


def _join(addresses: Sequence[MailAddress]) -> str:
    """Join addresses for a header row.

    Args:
        addresses: The addresses.

    Returns:
        ``"; "``-separated rendered addresses.
    """
    return "; ".join(rendered for a in addresses if (rendered := a.render()))


def _format_date(value: datetime | None) -> str:
    """Format a send time with its UTC offset, e.g. ``2026-11-20 14:30 +00:00``.

    Args:
        value: The time, if known.

    Returns:
        The formatted time, or ``""``.
    """
    if value is None:
        return ""
    offset = value.strftime("%z")
    return (
        f"{value:%Y-%m-%d %H:%M} {offset[:3]}:{offset[3:]}" if offset else f"{value:%Y-%m-%d %H:%M}"
    )


def _pick_address(*candidates: str) -> str:
    """Return the first candidate that looks like an SMTP address.

    Exchange senders often carry an X.500 path (``/O=EXCHANGELABS/...``) instead.

    Args:
        *candidates: Possible addresses, best first.

    Returns:
        The address, or ``""``.
    """
    return next((c for c in candidates if "@" in c and not c.startswith("/")), "")


def _resolve_display_list(
    display: str, recipients: Sequence[MailAddress], *, fallback_all: bool
) -> tuple[MailAddress, ...]:
    """Turn a display list (``"Ann; Bob"``) into addresses, using the recipient table.

    Outlook stores who is in To and in CC as these display lists; the recipient
    table adds the addresses.

    Args:
        display: The ``;``-separated display names.
        recipients: Every recipient with name and address.
        fallback_all: Return all recipients when the display list is missing.

    Returns:
        The addresses.
    """
    names = [name.strip() for name in display.split(";") if name.strip()]
    if not names:
        return tuple(recipients) if fallback_all else ()
    by_name = {r.name: r for r in recipients if r.name}
    return tuple(by_name.get(name, MailAddress(name=name)) for name in names)


def _storages(ole: olefile.OleFileIO, prefix: str) -> list[str]:
    """List the top-level sub-storages whose name starts with ``prefix``.

    Args:
        ole: The open compound file.
        prefix: E.g. the recipient or attachment prefix.

    Returns:
        Storage names, sorted.
    """
    return sorted(
        {
            entry[0]
            for entry in ole.listdir(streams=False, storages=True)
            if entry[0].startswith(prefix)
        }
    )


def _read_stream(ole: olefile.OleFileIO, path: str) -> bytes:
    """Read a stream, or return no bytes when it does not exist.

    Args:
        ole: The open compound file.
        path: ``/``-separated stream path.

    Returns:
        The stream's bytes.
    """
    if not ole.exists(path):
        return b""
    return bytes(ole.openstream(path).read())


def _eml_addresses(message: EmailMessage, header: str) -> tuple[MailAddress, ...]:
    """Read an address header of a MIME message.

    Args:
        message: The parsed message.
        header: ``from``, ``to`` or ``cc``.

    Returns:
        The addresses.
    """
    values = message.get_all(header) or []
    return tuple(
        MailAddress(name=name, address=address)
        for name, address in email.utils.getaddresses([str(value) for value in values])
        if name or address
    )


def _eml_date(message: EmailMessage) -> datetime | None:
    """Read the ``Date`` header of a MIME message.

    Args:
        message: The parsed message.

    Returns:
        The aware send time, or ``None`` when missing or unreadable.
    """
    raw = message.get("date")
    if raw is None:
        return None
    try:
        value = email.utils.parsedate_to_datetime(str(raw))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _eml_body(message: EmailMessage) -> str:
    """Return the plain-text body, else the HTML body converted to markdown.

    Args:
        message: The parsed message.

    Returns:
        The body, or ``""``.
    """
    plain = message.get_body(preferencelist=("plain",))
    if plain is not None and (text := str(plain.get_content()).strip()):
        return text
    html = message.get_body(preferencelist=("html",))
    return html_to_markdown(str(html.get_content())) if html is not None else ""


def _is_inline_image(name: str, content_id: object) -> bool:
    """Return whether an attachment is an image embedded in the body (e.g. a signature logo).

    Args:
        name: Attachment file name.
        content_id: Its Content-ID, if any.

    Returns:
        Whether to leave it out of the attachment list.
    """
    return bool(content_id) and bool(_INLINE_IMAGE_NAME.match(name))
