"""Typed ``config.yaml``: parsed strictly at the boundary, frozen afterwards."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from minime.errors import ConfigError

DEFAULT_PORT = 8765

_HEADER = """\
# minime configuration.
# External services are OFF by default. Turning one on sends the affected files' content
# to that service; every call is labelled in the mirror front-matter and logged in
# state/external-calls.log.
"""


def _build_default_profiles() -> dict[str, tuple[str, ...]]:
    """Build the default skill profiles: Claude sees every skill.

    Returns:
        Mapping of client profile name to the skills (or ``"all"``) it may see.
    """
    return {"claude": ("all",)}


class ExternalServices(BaseModel):
    """Opt-in switches for markitdown features that call services outside the machine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_transcription: bool = False
    llm_image_description: bool = False
    azure_document_intelligence: bool = False
    youtube_transcription: bool = False

    @property
    def enabled(self) -> tuple[str, ...]:
        """Return the names of the services that are switched on.

        Returns:
            Field names of the enabled services, in declaration order.
        """
        return tuple(name for name, is_on in self.model_dump().items() if is_on)


class Source(BaseModel):
    """One read-only folder that minime mirrors and indexes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    path: Path
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class ServerSettings(BaseModel):
    """Network settings for ``minime serve``; the host is fixed to loopback on purpose."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=DEFAULT_PORT, ge=1024, le=65_535)


class Config(BaseModel):
    """The whole ``config.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    sources: tuple[Source, ...] = ()
    external_services: ExternalServices = ExternalServices()
    profiles: dict[str, tuple[str, ...]] = Field(default_factory=_build_default_profiles)
    server: ServerSettings = ServerSettings()


def load_config(path: Path) -> Config:
    """Load and validate a ``config.yaml`` file.

    Args:
        path: Location of the config file.

    Returns:
        The parsed config.

    Raises:
        ConfigError: If the file cannot be read, is not YAML, or breaks the schema.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read config {str(path)!r}: {exc}") from exc
    try:
        return Config.model_validate(raw or {})
    except ValidationError as exc:
        raise ConfigError(f"Invalid config {str(path)!r}: {exc}") from exc


def dump_config(config: Config) -> str:
    """Render a config as commented YAML text.

    Args:
        config: The config to render.

    Returns:
        YAML text that ``load_config`` reads back to an equal config.
    """
    data = config.model_dump(mode="json")
    return _HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
