"""Detect whether a folder is synced to a cloud service, so data would leave the machine."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_CLOUD_STORAGE_PARTS = ("Library", "CloudStorage")
_ICLOUD_DRIVE_PARTS = ("Library", "Mobile Documents")
_SYNCED_FOLDER_PREFIXES = ("OneDrive", "Dropbox", "Google Drive", "GoogleDrive", "Box")
_ICLOUD_FINDER_KEYS = {"Desktop": "FXICloudDriveDesktop", "Documents": "FXICloudDriveDocuments"}
_DEFAULTS_TIMEOUT_S = 5


def detect_cloud_sync(
    path: Path,
    *,
    home: Path,
    icloud_synced_folders: frozenset[str] = frozenset(),
) -> str | None:
    """Return the name of the sync service that covers ``path``, or None if it is local.

    The check is purely on path components, so pass already-resolved paths: a
    ``~/OneDrive`` symlink only reveals its provider once resolved into
    ``~/Library/CloudStorage``.

    Args:
        path: Resolved absolute folder to check.
        home: Resolved home directory of the user.
        icloud_synced_folders: Top-level home folders that iCloud "Desktop & Documents"
            syncs, e.g. ``{"Desktop", "Documents"}``; see ``read_icloud_synced_folders``.

    Returns:
        A human-readable provider name such as ``"OneDrive-AENV"``, or None.
    """
    if path.is_relative_to(home):
        parts = path.relative_to(home).parts
        if parts[:2] == _CLOUD_STORAGE_PARTS and len(parts) > 2:
            return parts[2]
        if parts[:2] == _ICLOUD_DRIVE_PARTS:
            return "iCloud Drive"
        if parts and parts[0] in icloud_synced_folders:
            return "iCloud Drive (Desktop & Documents)"
    for part in path.parts:
        if part.startswith(_SYNCED_FOLDER_PREFIXES):
            return part
    return None


def read_icloud_synced_folders() -> frozenset[str]:
    """Read which of Desktop and Documents iCloud syncs, from Finder's preferences.

    Returns:
        The synced folder names; empty when not on macOS or when the setting is off.
    """
    if sys.platform != "darwin":
        return frozenset()
    return frozenset(
        folder for folder, key in _ICLOUD_FINDER_KEYS.items() if _is_finder_flag_on(key)
    )


def _is_finder_flag_on(key: str) -> bool:
    """Return whether a boolean Finder preference is set to 1.

    Args:
        key: Preference key in the ``com.apple.finder`` domain.

    Returns:
        True only when ``defaults`` reports exactly ``1``.
    """
    try:
        result = subprocess.run(
            ["defaults", "read", "com.apple.finder", key],
            capture_output=True,
            text=True,
            timeout=_DEFAULTS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "1"
