"""Mail converters: the fields markitdown drops (CC, date, names, HTML-only bodies) are kept."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from markitdown import StreamInfo

from minime.config import ExternalServices
from minime.ingest.convert import Converter
from minime.ingest.mail import (
    MailAddress,
    MailMessage,
    MsgMailConverter,
    filetime_to_datetime,
    parse_eml,
    render_mail,
)
from support.msg_builder import build_msg

_SAMPLE_MSG = Path(__file__).parent / "data" / "samples" / "offerte.msg"


def _eml(*, headers: str, body: str) -> bytes:
    """Build a MIME message from header lines and a body (CRLF line ends)."""
    return (headers.strip() + "\n\n" + body).replace("\n", "\r\n").encode("utf-8")


def _convert_msg(data: bytes) -> tuple[str, str | None]:
    result = MsgMailConverter().convert(io.BytesIO(data), StreamInfo(extension=".msg"))
    return result.markdown, result.title


# --- render_mail (pure) ------------------------------------------------------


def test_render_mail_writes_header_rows_then_body() -> None:
    message = MailMessage(
        subject="Offerte",
        sender=MailAddress("Peter De Vos", "p.devos@client.example"),
        to=(MailAddress("Jan", "jan@example.com"), MailAddress(name="Finance")),
        cc=(MailAddress(address="cc@example.com"),),
        sent_at=datetime(2026, 3, 14, 10, 22, tzinfo=timezone(timedelta(hours=1))),
        body="Hallo,\n\nzie bijlage.",
        attachments=("offerte.pdf", "planning.xlsx"),
    )

    text = render_mail(message)

    assert text == (
        "**From:** Peter De Vos <p.devos@client.example>\n"
        "**To:** Jan <jan@example.com>; Finance\n"
        "**Cc:** cc@example.com\n"
        "**Date:** 2026-03-14 10:22 +01:00\n"
        "**Attachments:** offerte.pdf, planning.xlsx\n"
        "\n"
        "Hallo,\n\nzie bijlage.\n"
    )


def test_render_mail_leaves_out_unknown_rows() -> None:
    text = render_mail(MailMessage(sender=MailAddress(address="a@example.com"), body="Hoi"))

    assert text == "**From:** a@example.com\n\nHoi\n"


def test_filetime_to_datetime_converts_windows_ticks_to_utc() -> None:
    """116444736000000000 is the Unix epoch as a FILETIME."""
    assert filetime_to_datetime(116_444_736_000_000_000) == datetime(1970, 1, 1, tzinfo=UTC)


# --- .eml ---------------------------------------------------------------------


def test_parse_eml_keeps_names_cc_date_and_attachment_names() -> None:
    data = (
        b"From: Peter De Vos <p.devos@client.example>\r\n"
        b"To: Jan <jan@example.com>, finance@example.com\r\n"
        b"Cc: =?utf-8?q?Ren=C3=A9e?= <renee@example.com>\r\n"
        b"Subject: Offerte ACME\r\n"
        b"Date: Sat, 14 Mar 2026 10:22:00 +0100\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b1"\r\n\r\n'
        b"--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nZie bijlage.\r\n"
        b"--b1\r\nContent-Type: application/pdf\r\n"
        b'Content-Disposition: attachment; filename="offerte.pdf"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0=\r\n"
        b"--b1--\r\n"
    )

    message = parse_eml(data)

    assert message.subject == "Offerte ACME"
    assert message.sender == MailAddress("Peter De Vos", "p.devos@client.example")
    assert message.to == (
        MailAddress("Jan", "jan@example.com"),
        MailAddress("", "finance@example.com"),
    )
    assert message.cc == (MailAddress("Renée", "renee@example.com"),)
    assert message.sent_at == datetime(2026, 3, 14, 10, 22, tzinfo=timezone(timedelta(hours=1)))
    assert message.body == "Zie bijlage."
    assert message.attachments == ("offerte.pdf",)


def test_parse_eml_html_only_body_becomes_markdown() -> None:
    data = _eml(
        headers="From: a@example.com\nSubject: Planning\nContent-Type: text/html; charset=utf-8",
        body="<html><body><p>De <b>planning</b> schuift naar mei.</p></body></html>",
    )

    message = parse_eml(data)

    assert message.body == "De **planning** schuift naar mei."


def test_parse_eml_leaves_out_inline_signature_images() -> None:
    data = (
        b"From: a@example.com\r\nSubject: S\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nHoi\r\n"
        b"--b\r\nContent-Type: image/png\r\nContent-ID: <logo@x>\r\n"
        b'Content-Disposition: attachment; filename="image001.png"\r\n\r\nx\r\n'
        b"--b\r\nContent-Type: text/plain\r\n"
        b'Content-Disposition: attachment; filename="notes.txt"\r\n\r\nx\r\n'
        b"--b--\r\n"
    )

    assert parse_eml(data).attachments == ("notes.txt",)


def test_parse_eml_with_unreadable_date_has_no_date() -> None:
    data = _eml(headers="From: a@example.com\nDate: someday soon", body="x")

    assert parse_eml(data).sent_at is None


# --- .msg ---------------------------------------------------------------------


def test_msg_sample_keeps_what_markitdown_dropped() -> None:
    """The phase 0 sample: markitdown lost CC, date, sender name and the attachment."""
    markdown, title = _convert_msg(_SAMPLE_MSG.read_bytes())

    assert title == "Offerte Gamma \u2013 versie 2"
    assert markdown.startswith(
        "**From:** Projectleider <projectleider@example.com>\n"
        "**To:** Jan Collega <collega@example.com>\n"
        "**Cc:** Finance Team\n"
        "**Date:** 2026-11-20 14:30 +00:00\n"
        "**Attachments:** offerte-v2.txt\n\n"
        "Hoi team,"
    )
    assert "Het totaal is 22.500 euro." in markdown


def test_msg_html_only_body_becomes_markdown() -> None:
    data = build_msg(
        strings={"0037": "Planning", "0C1F": "a@example.com"},
        html="<html><body><p>Café <b>morgen</b> om 9u.</p></body></html>".encode("cp1252"),
        internet_cpid=1252,
    )

    markdown, _ = _convert_msg(data)

    assert markdown.endswith("Café **morgen** om 9u.\n")


def test_msg_prefers_smtp_address_over_exchange_path() -> None:
    data = build_msg(
        strings={
            "0037": "S",
            "0C1A": "Peter De Vos",
            "0C1F": "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP/CN=RECIPIENTS/CN=PDEVOS",
            "5D01": "p.devos@client.example",
            "1000": "x",
        }
    )

    markdown, _ = _convert_msg(data)

    assert markdown.startswith("**From:** Peter De Vos <p.devos@client.example>\n")


def test_msg_without_display_to_lists_every_recipient() -> None:
    data = build_msg(
        strings={"0037": "S", "1000": "x"},
        recipients=(("Ann", "ann@example.com"), ("Bob", "bob@example.com")),
    )

    markdown, _ = _convert_msg(data)

    assert "**To:** Ann <ann@example.com>; Bob <bob@example.com>\n" in markdown
    assert "**Cc:**" not in markdown


def test_msg_leaves_out_hidden_and_inline_image_attachments() -> None:
    data = build_msg(
        strings={"0037": "S", "1000": "x"},
        attachments=(
            {"name": "image001.png", "content_id": "image001.png@01DA"},
            {"name": "secret.bin", "hidden": True},
            {"name": "contract.pdf"},
        ),
    )

    markdown, _ = _convert_msg(data)

    assert "**Attachments:** contract.pdf\n" in markdown


# --- through the minime converter ---------------------------------------------


def test_converter_handles_eml_files(tmp_path: Path) -> None:
    path = tmp_path / "planning.eml"
    path.write_bytes(_eml(headers="From: a@example.com\nSubject: Planning Q2", body="Mei."))

    conversion = Converter(ExternalServices()).convert(
        path, rel_path=PurePosixPath("planning.eml"), size=path.stat().st_size
    )

    assert (conversion.status, conversion.title) == ("ok", "Planning Q2")
    assert conversion.body == "**From:** a@example.com\n\nMei.\n"


def test_mail_fingerprint_changes_with_mail_converter_version_only() -> None:
    converter = Converter(ExternalServices())

    mail = converter.build_fingerprint(PurePosixPath("a/b.msg"))
    eml = converter.build_fingerprint(PurePosixPath("b.EML"))
    other = converter.build_fingerprint(PurePosixPath("a/b.docx"))

    assert mail.endswith("|mail-v1")
    assert eml.endswith("|mail-v1")
    assert "mail-v" not in other
