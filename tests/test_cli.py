"""CLI shell tests. ``HOME`` points at ``tmp_path`` so the default ``~/minime`` is never real.

``read_icloud_synced_folders`` is faked at the shell seam so tests neither read the
developer's Finder preferences nor depend on them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from minime import cli


def _fake_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, icloud: frozenset[str] = frozenset()
) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "read_icloud_synced_folders", lambda: icloud)
    return home


def test_python_m_minime_help_lists_init() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "minime", "--help"], capture_output=True, text=True, check=True
    )

    assert "init" in result.stdout
    assert "personal knowledge layer" in result.stdout


def test_main_without_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == cli.EXIT_OK
    assert "usage: minime" in capsys.readouterr().out


def test_init_with_default_root_creates_minime_in_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch)

    code = cli.main(["init"])

    assert code == cli.EXIT_OK
    assert (home / "minime" / "config.yaml").is_file()
    assert "Created minime data folder" in capsys.readouterr().out


def test_init_twice_reports_already_set_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_home(tmp_path, monkeypatch)
    cli.main(["init"])
    capsys.readouterr()

    assert cli.main(["init"]) == cli.EXIT_OK
    assert "already set up" in capsys.readouterr().out


def test_init_in_cloud_folder_without_yes_aborts_non_interactively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdin", open("/dev/null"))  # noqa: SIM115 - non-tty stdin for the test
    root = home / "Library/CloudStorage/OneDrive-Contoso/minime"

    code = cli.main(["init", "--root", str(root)])

    assert code == cli.EXIT_ABORTED
    assert not root.exists()
    assert "synced by OneDrive-Contoso" in capsys.readouterr().err


def test_init_in_icloud_documents_with_yes_warns_and_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch, icloud=frozenset({"Documents"}))
    root = home / "Documents" / "minime"

    code = cli.main(["init", "--root", str(root), "--yes"])

    assert code == cli.EXIT_OK
    assert (root / "config.yaml").is_file()
    assert "iCloud Drive (Desktop & Documents)" in capsys.readouterr().err


def test_init_on_foreign_folder_exits_with_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    (home / "Projects").mkdir()
    (home / "Projects" / "plan.docx").write_bytes(b"original")

    code = cli.main(["init", "--root", str(home / "Projects")])

    assert code == cli.EXIT_ERROR
    assert "is not empty" in capsys.readouterr().err
