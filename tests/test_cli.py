"""CLI shell tests. ``HOME`` points at ``tmp_path`` so the default ``~/minime`` is never real.

``read_icloud_synced_folders`` is faked at the shell seam so tests neither read the
developer's Finder preferences nor depend on them.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from minime import cli
from minime.docindex.store import DocIndex
from minime.jobs import JobRunner
from minime.service import Minime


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


def test_search_requires_an_explicit_collection() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["search", "plan"])
    assert exc.value.code == 2


def test_init_with_default_root_creates_minime_in_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch)

    code = cli.main(["init"])

    assert code == cli.EXIT_OK
    assert (home / "minime" / "config.yaml").is_file()
    assert "Created minime data folder" in capsys.readouterr().out


def test_cli_creates_files_readable_by_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    previous = os.umask(0o022)
    try:
        cli.main(["init"])
    finally:
        os.umask(previous)

    assert (home / "minime" / "config.yaml").stat().st_mode & 0o777 == 0o600
    assert (home / "minime" / "store").stat().st_mode & 0o777 == 0o700


def test_init_installs_builtin_routines_and_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _fake_home(tmp_path, monkeypatch)

    cli.main(["init"])

    out = capsys.readouterr().out
    assert "Installed built-in agents: minime-researcher" in out
    assert (home / "minime" / "store" / "agents" / "minime-researcher.md").is_file()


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


# --- ingest and source commands ----------------------------------------------


def _initialised_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = _fake_home(tmp_path, monkeypatch)
    root = home / "minime"
    assert cli.main(["init", "--root", str(root)]) == cli.EXIT_OK
    return root


def _docs_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "Mijn Docs"
    folder.mkdir()
    (folder / "a.txt").write_text("Alpha", encoding="utf-8")
    (folder / "song.mp3").write_bytes(b"x")
    return folder


def test_ingest_without_data_folder_tells_to_run_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_home(tmp_path, monkeypatch)

    code = cli.main(["ingest"])

    assert code == cli.EXIT_ERROR
    assert "run `minime init`" in capsys.readouterr().err


def test_ingest_without_sources_explains_how_to_add_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _initialised_root(tmp_path, monkeypatch)
    capsys.readouterr()

    assert cli.main(["ingest", "--root", str(root)]) == cli.EXIT_OK
    assert "minime source add" in capsys.readouterr().out


def test_source_add_ingest_list_remove_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _initialised_root(tmp_path, monkeypatch)
    folder = _docs_folder(tmp_path)

    assert cli.main(["source", "add", str(folder), "--root", str(root)]) == cli.EXIT_OK
    assert cli.main(["ingest", "--root", str(root)]) == cli.EXIT_OK
    assert cli.main(["source", "list", "--root", str(root)]) == cli.EXIT_OK
    out_before_remove = capsys.readouterr().out
    assert cli.main(["source", "remove", "Mijn-Docs", "--root", str(root)]) == cli.EXIT_OK

    assert "Added source 'Mijn-Docs'" in out_before_remove
    assert "Mijn-Docs: 2 converted (1 ok, 1 skipped)" in out_before_remove
    assert "skipped  song.mp3: audio is only converted" in out_before_remove
    assert f"Mijn-Docs\t{folder.resolve()}" in out_before_remove
    assert not (root / "mirror").exists()
    assert DocIndex(root / "state" / "docindex.sqlite", root=root / "state").records() == ()
    assert (folder / "a.txt").read_text(encoding="utf-8") == "Alpha"


def test_source_add_twice_exits_with_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _initialised_root(tmp_path, monkeypatch)
    folder = _docs_folder(tmp_path)
    cli.main(["source", "add", str(folder), "--root", str(root)])

    code = cli.main(["source", "add", str(folder), "--root", str(root), "--name", "other"])

    assert code == cli.EXIT_ERROR
    assert "is already source 'Mijn-Docs'" in capsys.readouterr().err


def test_ingest_with_unsupported_external_service_exits_with_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _initialised_root(tmp_path, monkeypatch)
    cli.main(["source", "add", str(_docs_folder(tmp_path)), "--root", str(root)])
    config = root / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "llm_image_description: false", "llm_image_description: true"
        ),
        encoding="utf-8",
    )

    code = cli.main(["ingest", "--root", str(root)])

    assert code == cli.EXIT_ERROR
    assert "external_services.llm_image_description is on" in capsys.readouterr().err
    assert not (root / "mirror").exists()


def test_history_and_revert_commands_undo_an_agent_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _initialised_root(tmp_path, monkeypatch)
    service = Minime.open(root, jobs=JobRunner(inline=True))
    change_id = service.add_note("Plan", "x", reason="test", profile="claude")["change_id"]
    capsys.readouterr()

    assert cli.main(["history", "--root", str(root)]) == cli.EXIT_OK
    listed = capsys.readouterr().out
    assert cli.main(["revert", change_id, "--root", str(root), "--reason", "undo"]) == cli.EXIT_OK

    assert f"{change_id}" in listed
    assert "agent/claude" in listed
    assert f"Reverted {change_id}" in capsys.readouterr().out
    assert not (root / "store" / "notes" / "plan.md").exists()


def test_unexpected_error_prints_short_message_and_exits_70(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bug must not dump a traceback on the user; -v shows it."""
    _fake_home(tmp_path, monkeypatch)

    def _boom(args: object) -> int:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "_run_status", _boom)

    code = cli.main(["status"])

    assert code == cli.EXIT_INTERNAL
    err = capsys.readouterr().err
    assert "internal error: RuntimeError: kaboom" in err
    assert "Traceback" not in err
    with pytest.raises(RuntimeError, match=r"kaboom"):
        cli.main(["-v", "status"])


def test_doctor_command_exits_1_without_data_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_home(tmp_path, monkeypatch)

    code = cli.main(["doctor", "--root", str(tmp_path / "nowhere")])

    assert code == cli.EXIT_ERROR
    assert "[FAIL] data folder" in capsys.readouterr().out
