"""minime doctor: each check's verdict and fix, with the outside world faked at the probe seam."""

from __future__ import annotations

from pathlib import Path

from helpers import build_data_folder, download_models, write_index_config
from minime.config import Config, ExternalServices, write_config
from minime.doctor import Probes, has_failures, run_checks


def _probes(
    *, tools: dict[str, str] | None = None, versions: dict[str, str] | None = None, up: bool = False
) -> Probes:
    found = {"git": "/usr/bin/git", "qmd": "/opt/bin/qmd"} if tools is None else tools
    version_lines = versions or {
        "/usr/bin/git": "git version 2.50.1",
        "/opt/bin/qmd": "qmd 2.9.0 (aa247d0)",
    }
    return Probes(
        which=found.get, version_of=lambda exe: version_lines.get(exe, ""), is_up=lambda _: up
    )


def _by_name(checks: list) -> dict[str, tuple[str, str]]:
    return {c.name: (c.level, c.fix) for c in checks}


def test_doctor_on_complete_setup_reports_everything_ok(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    write_index_config(layout)
    cache = tmp_path / "models"
    download_models(cache)

    checks = run_checks(
        layout.root, home=tmp_path / "home", probes=_probes(up=True), model_cache_dir=cache
    )

    assert [c.level for c in checks] == ["ok"] * 8
    assert has_failures(checks) is False


def test_doctor_without_data_folder_fails_and_says_to_init(tmp_path: Path) -> None:
    checks = run_checks(tmp_path / "nowhere", home=tmp_path, probes=_probes())

    assert _by_name(checks)["data folder"] == (
        "fail",
        f"Run `minime init --root {tmp_path / 'nowhere'}`.",
    )
    assert has_failures(checks) is True


def test_doctor_without_qmd_fails_with_install_command(tmp_path: Path) -> None:
    checks = run_checks(tmp_path, home=tmp_path, probes=_probes(tools={"git": "/usr/bin/git"}))

    assert _by_name(checks)["qmd"] == ("fail", "Install it: `npm install -g @tobilu/qmd@2.9`.")


def test_doctor_warns_about_untested_qmd_version(tmp_path: Path) -> None:
    probes = _probes(versions={"/usr/bin/git": "git 2", "/opt/bin/qmd": "qmd 3.0.1 (x)"})

    checks = run_checks(tmp_path, home=tmp_path, probes=probes)

    level, fix = _by_name(checks)["qmd"]
    assert level == "warn"
    assert "@tobilu/qmd@2.9" in fix


def test_doctor_warns_about_missing_index_models_serve_and_services(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    write_config(
        Config(external_services=ExternalServices(audio_transcription=True)), layout=layout
    )

    checks = _by_name(run_checks(layout.root, home=tmp_path / "home", probes=_probes()))

    assert checks["search index"][0] == "warn"
    assert "search models" not in checks
    assert checks["minime serve"] == (
        "warn",
        "Start it: `minime serve` (see the README for starting it at login).",
    )
    assert checks["external services"][0] == "warn"


def test_doctor_warns_when_models_are_missing(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    write_index_config(layout)

    checks = run_checks(
        layout.root, home=tmp_path / "home", probes=_probes(), model_cache_dir=tmp_path / "none"
    )

    assert _by_name(checks)["search models"] == (
        "warn",
        "Run `minime setup-models` (one time, about 2 GB).",
    )


def test_doctor_warns_when_data_folder_is_open_to_other_users(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    layout.root.chmod(0o755)

    checks = run_checks(layout.root, home=tmp_path / "home", probes=_probes())

    level, fix = _by_name(checks)["data folder"]
    assert level == "warn"
    assert fix == f"Run `chmod 700 {layout.root}` (or `minime init`, which repairs it)."
