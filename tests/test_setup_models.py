from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import FakeQmd
from helpers import build_data_folder
from minime.config import DEFAULT_EMBED_MODEL
from minime.errors import ModelDownloadError
from minime.qmd import QmdCli, read_index_config
from minime.setup_models import extract_progress_lines, setup_models, system_ca_path


def _cli(tmp_path: Path, fake_qmd: FakeQmd) -> QmdCli:
    return QmdCli(build_data_folder(tmp_path), executable=fake_qmd.executable)


def test_setup_models_downloads_logs_and_allows_network_only_for_pull(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    cli = _cli(tmp_path, fake_qmd)
    output: list[str] = []

    result = setup_models(
        cli,
        embed_model=DEFAULT_EMBED_MODEL,
        model_cache_dir=tmp_path / "cache" / "qmd" / "models",
        on_output=output.append,
    )

    assert result.downloaded is True
    assert "downloaded" in "".join(output)
    log = [json.loads(line) for line in cli.layout.external_calls_log.read_text().splitlines()]
    assert [entry["service"] for entry in log] == ["model_download"]
    pull = next(c for c in fake_qmd.calls() if c["argv"][0] == "pull")
    assert pull["hf_endpoint"] is None
    assert pull["extra_ca"] is None


def test_setup_models_when_present_downloads_nothing(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    cli = _cli(tmp_path, fake_qmd)
    cache = tmp_path / "cache" / "qmd" / "models"
    setup_models(cli, embed_model=DEFAULT_EMBED_MODEL, model_cache_dir=cache)

    again = setup_models(cli, embed_model=DEFAULT_EMBED_MODEL, model_cache_dir=cache)

    assert again.downloaded is False
    assert len(cli.layout.external_calls_log.read_text().splitlines()) == 1


def test_setup_models_stall_is_stopped_and_flagged_as_certificate_problem(
    tmp_path: Path, fake_qmd: FakeQmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_QMD_PULL", "stall")
    cli = _cli(tmp_path, fake_qmd)

    with pytest.raises(ModelDownloadError, match=r"no progress for 1 s") as caught:
        setup_models(
            cli,
            embed_model=DEFAULT_EMBED_MODEL,
            model_cache_dir=tmp_path / "cache" / "qmd" / "models",
            stall_timeout_s=1,
        )

    assert caught.value.is_certificate_problem is True


def test_setup_models_spinner_without_new_text_counts_as_stall(
    tmp_path: Path, fake_qmd: FakeQmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a TLS-blocked pull redraws its spinner forever and was never stopped."""
    monkeypatch.setenv("FAKE_QMD_PULL", "spin")
    cli = _cli(tmp_path, fake_qmd)

    with pytest.raises(ModelDownloadError, match=r"no progress for 1 s") as caught:
        setup_models(
            cli,
            embed_model=DEFAULT_EMBED_MODEL,
            model_cache_dir=tmp_path / "cache" / "qmd" / "models",
            stall_timeout_s=1,
        )

    assert caught.value.is_certificate_problem is True


def test_extract_progress_lines_drops_escapes_and_spinner_glyphs() -> None:
    raw = "\x1b[2K\x1b[1A\x1b[2K\x1b[G⠧ Gathering information\n\x1b[G⠇ model.gguf  12%  40 MB\r"

    assert extract_progress_lines(raw) == ["Gathering information", "model.gguf 12% 40 MB"]


def test_setup_models_certificate_error_is_flagged(
    tmp_path: Path, fake_qmd: FakeQmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_QMD_PULL", "cert")
    cli = _cli(tmp_path, fake_qmd)

    with pytest.raises(ModelDownloadError, match=r"SELF_SIGNED_CERT_IN_CHAIN") as caught:
        setup_models(
            cli,
            embed_model=DEFAULT_EMBED_MODEL,
            model_cache_dir=tmp_path / "cache" / "qmd" / "models",
        )

    assert caught.value.is_certificate_problem is True


def test_setup_models_uses_previously_exported_certificates(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    cli = _cli(tmp_path, fake_qmd)
    system_ca_path(cli.layout).write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")

    result = setup_models(
        cli, embed_model=DEFAULT_EMBED_MODEL, model_cache_dir=tmp_path / "cache" / "qmd" / "models"
    )

    pull = next(c for c in fake_qmd.calls() if c["argv"][0] == "pull")
    assert result.used_system_ca is True
    assert pull["extra_ca"] == str(system_ca_path(cli.layout))


def test_setup_models_downloads_the_configured_embed_model(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    cli = _cli(tmp_path, fake_qmd)
    cache = tmp_path / "cache" / "qmd" / "models"
    model = "hf:example/Other-Embedding-GGUF/other-embedding-q8_0.gguf"

    setup_models(cli, embed_model=model, model_cache_dir=cache)

    index = read_index_config(cli.layout)
    assert index is not None
    assert index.models["embed"] == model
    assert (cache / "hf_example_other-embedding-q8_0.gguf").is_file()
