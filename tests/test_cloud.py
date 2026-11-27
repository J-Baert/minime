from __future__ import annotations

from pathlib import Path

import pytest

from minime.cloud import detect_cloud_sync

_HOME = Path("/Users/someone")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (_HOME / "minime", None),
        (_HOME / "Library/CloudStorage/OneDrive-Contoso/minime", "OneDrive-Contoso"),
        (_HOME / "Library/CloudStorage/Dropbox/minime", "Dropbox"),
        (_HOME / "Library/Mobile Documents/com~apple~CloudDocs/minime", "iCloud Drive"),
        (_HOME / "Dropbox/minime", "Dropbox"),
        (_HOME / "OneDrive - Contoso/minime", "OneDrive - Contoso"),
        (Path("/Volumes/data/minime"), None),
    ],
    ids=[
        "local",
        "onedrive",
        "dropbox-cloudstorage",
        "icloud-drive",
        "dropbox-legacy",
        "onedrive-legacy",
        "outside-home",
    ],
)
def test_detect_cloud_sync_recognises_providers(path: Path, expected: str | None) -> None:
    assert detect_cloud_sync(path, home=_HOME) == expected


def test_detect_cloud_sync_with_icloud_documents_on_flags_documents() -> None:
    provider = detect_cloud_sync(
        _HOME / "Documents/minime", home=_HOME, icloud_synced_folders=frozenset({"Documents"})
    )

    assert provider == "iCloud Drive (Desktop & Documents)"


def test_detect_cloud_sync_with_icloud_documents_off_keeps_documents_local() -> None:
    assert detect_cloud_sync(_HOME / "Documents/minime", home=_HOME) is None
