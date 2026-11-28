"""Build small Outlook ``.msg`` files (OLE compound files, MS-OXMSG) for tests.

Moved here from ``tests/data/make_samples.py`` so tests can build mails with
exactly the fields they need. Streams must stay below 4096 bytes (mini stream only).
"""

from __future__ import annotations

import itertools
import struct
from datetime import UTC, datetime

FREESECT, ENDOFCHAIN, FATSECT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD
NOSTREAM = 0xFFFFFFFF


def utf16(s: str) -> bytes:
    return s.encode("utf-16-le")


def build_cfb(tree: list) -> bytes:
    entries: list[dict] = [{"name": "Root Entry", "type": 5, "children": []}]
    ministream = bytearray()

    def add(nodes: list, parent_idx: int) -> None:
        for name, kind, payload in nodes:
            idx = len(entries)
            e = {"name": name, "type": kind, "children": []}
            entries.append(e)
            entries[parent_idx]["children"].append(idx)
            if kind == 2:
                assert len(payload) < 4096
                e["start"] = len(ministream) // 64
                e["size"] = len(payload)
                ministream.extend(payload + b"\0" * (-len(payload) % 64))
            else:
                add(payload, idx)

    add(tree, 0)
    for e in entries:  # sibling chain: sorted by (len, upper), linked as a right-leaning list
        kids = sorted(
            e["children"], key=lambda i: (len(entries[i]["name"]), entries[i]["name"].upper())
        )
        e["child"] = kids[0] if kids else NOSTREAM
        for a, b in itertools.pairwise([*kids, None]):
            entries[a]["right"] = b if b is not None else NOSTREAM

    n_mini = len(ministream) // 64
    minifat = [i + 1 for i in range(n_mini)]
    minifat[-1] = ENDOFCHAIN
    # per-stream chains: break the sequential chain at each stream end
    for e in entries:
        if e["type"] == 2:
            last = e["start"] + (e["size"] + 63) // 64 - 1
            minifat[last] = ENDOFCHAIN
    minifat_bytes = struct.pack(f"<{len(minifat)}I", *minifat)
    minifat_bytes += b"\xff" * (-len(minifat_bytes) % 512)
    ministream_bytes = bytes(ministream) + b"\0" * (-len(ministream) % 512)

    n_dir = (len(entries) * 128 + 511) // 512
    n_minifat = len(minifat_bytes) // 512
    n_ms = len(ministream_bytes) // 512
    fat_sector, dir_start = 0, 1
    minifat_start = dir_start + n_dir
    ms_start = minifat_start + n_minifat
    total = ms_start + n_ms
    assert total <= 128
    fat = [FREESECT] * 128
    fat[fat_sector] = FATSECT
    for start, count in [(dir_start, n_dir), (minifat_start, n_minifat), (ms_start, n_ms)]:
        for s in range(start, start + count):
            fat[s] = s + 1
        fat[start + count - 1] = ENDOFCHAIN

    entries[0]["start"], entries[0]["size"] = ms_start, len(ministream)
    dir_bytes = bytearray()
    for e in entries:
        name = utf16(e["name"]) + b"\0\0"
        dir_bytes += struct.pack(
            "<64sHBBIII16sIQQIQ",
            name,
            len(name),
            e["type"],
            1,
            NOSTREAM,
            e.get("right", NOSTREAM),
            e["child"],
            b"",
            0,
            0,
            0,
            e.get("start", ENDOFCHAIN if e["type"] == 1 else 0),
            e.get("size", 0),
        )
    dir_bytes += (
        b"\0" * 64 + struct.pack("<HBBIII", 0, 0, 0, NOSTREAM, NOSTREAM, NOSTREAM) + b"\0" * 48
    ) * ((n_dir * 512 - len(dir_bytes)) // 128)

    difat = [fat_sector] + [FREESECT] * 108
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        bytes.fromhex("D0CF11E0A1B11AE1"),
        b"",
        0x3E,
        3,
        0xFFFE,
        9,
        6,
        b"",
        0,
        1,
        dir_start,
        0,
        4096,
        minifat_start,
        n_minifat,
        ENDOFCHAIN,
        0,
    ) + struct.pack("<109I", *difat)
    return header + struct.pack("<128I", *fat) + bytes(dir_bytes) + minifat_bytes + ministream_bytes


def build_msg(
    *,
    strings: dict[str, str],
    html: bytes | None = None,
    sent: datetime | None = None,
    internet_cpid: int | None = None,
    recipients: tuple[tuple[str, str], ...] = (),
    attachments: tuple[dict[str, object], ...] = (),
) -> bytes:
    """Build a Unicode .msg.

    Args:
        strings: Top-level string properties, 4-hex-digit id to value (e.g. "0037": subject).
        html: HTML body bytes (PR_HTML, binary).
        sent: Client submit time.
        internet_cpid: PR_INTERNET_CPID (code page of the HTML body).
        recipients: (display name, SMTP address) per recipient.
        attachments: Dicts with "name" and optionally "content_id" and "hidden".
    """
    entries = b""
    if sent is not None:
        filetime = int((sent - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds() * 10_000_000)
        entries += struct.pack("<IIQ", (0x0039 << 16) | 0x0040, 6, filetime)
    if internet_cpid is not None:
        entries += struct.pack("<IIQ", (0x3FDE << 16) | 0x0003, 6, internet_cpid)
    tree: list = [("__properties_version1.0", 2, b"\0" * 32 + entries)]
    tree += [(f"__substg1.0_{tag}001F", 2, utf16(value)) for tag, value in strings.items()]
    if html is not None:
        tree.append(("__substg1.0_10130102", 2, html))
    for idx, (name, address) in enumerate(recipients):
        tree.append(
            (
                f"__recip_version1.0_#{idx:08X}",
                1,
                [
                    ("__properties_version1.0", 2, b"\0" * 8),
                    ("__substg1.0_3001001F", 2, utf16(name)),
                    ("__substg1.0_39FE001F", 2, utf16(address)),
                ],
            )
        )
    for idx, attachment in enumerate(attachments):
        hidden = (
            struct.pack("<IIQ", (0x7FFE << 16) | 0x000B, 6, 1) if attachment.get("hidden") else b""
        )
        children = [
            ("__properties_version1.0", 2, b"\0" * 8 + hidden),
            ("__substg1.0_3707001F", 2, utf16(str(attachment["name"]))),
        ]
        if attachment.get("content_id"):
            children.append(("__substg1.0_3712001F", 2, utf16(str(attachment["content_id"]))))
        tree.append((f"__attach_version1.0_#{idx:08X}", 1, children))
    return build_cfb(tree)
