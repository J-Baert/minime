from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from minime.config import Config, Source, dump_config, load_config
from minime.errors import ConfigError


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_default_config_has_every_external_service_off() -> None:
    assert Config().external_services.enabled == ()


def test_default_config_binds_loopback_only() -> None:
    assert Config().server.host == "127.0.0.1"


def test_dump_then_load_round_trips(tmp_path: Path) -> None:
    config = Config(sources=(Source(name="projects", path=Path("/somewhere/projects")),))

    loaded = load_config(_write(tmp_path, dump_config(config)))

    assert loaded == config


def test_load_config_with_empty_file_gives_defaults(tmp_path: Path) -> None:
    assert load_config(_write(tmp_path, "")) == Config()


@pytest.mark.parametrize(
    "text",
    ["server:\n  host: 0.0.0.0\n", "surprise: true\n", "external_services:\n  telepathy: true\n"],
    ids=["non-loopback-host", "unknown-top-level-key", "unknown-external-service"],
)
def test_load_config_with_invalid_content_raises(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError, match=r"Invalid config"):
        load_config(_write(tmp_path, text))


def test_load_config_with_broken_yaml_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"Cannot read config"):
        load_config(_write(tmp_path, "sources: [unclosed\n"))


def test_load_config_with_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"Cannot read config"):
        load_config(tmp_path / "absent.yaml")


@pytest.mark.parametrize(
    "name",
    ["", "../up", "a/b", ".hidden", "x" * 65],
    ids=["empty", "dotdot", "slash", "dot", "long"],
)
def test_source_name_must_be_folder_safe(name: str) -> None:
    with pytest.raises(ValidationError, match=r"String should match pattern"):
        Source(name=name, path=Path("/x"))


def test_config_with_duplicate_source_names_is_invalid() -> None:
    sources = [{"name": "docs", "path": "/a"}, {"name": "docs", "path": "/b"}]

    with pytest.raises(ValidationError, match=r"unique names, got duplicates \['docs'\]"):
        Config.model_validate({"sources": sources})
