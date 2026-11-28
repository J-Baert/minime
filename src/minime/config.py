"""Typed ``config.yaml``: parsed strictly at the boundary, frozen afterwards."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from minime.errors import ConfigError
from minime.paths import DataLayout, write_text_inside

DEFAULT_PORT = 8765
DEFAULT_QMD_PORT = 8766
DEFAULT_EMBED_MODEL = "hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf"
"""qmd's own default. It matched or beat Qwen3-Embedding-0.6B on cross-lingual NL/EN/FR/DE
queries at half the size; see PLAN.md Q6. Re-check on real documents."""
SOURCE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
"""Source names double as folder names under ``mirror/``, so they are kept filesystem-safe."""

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
    """One read-only folder that minime mirrors and indexes.

    ``include`` and ``exclude`` hold glob patterns. A pattern without ``/`` matches
    a file name anywhere in the folder; a pattern with ``/`` matches the path
    relative to the folder, where ``**`` spans any number of sub-folders.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=SOURCE_NAME_PATTERN)
    path: Path
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class ServerSettings(BaseModel):
    """Network settings for ``minime serve``; the host is fixed to loopback on purpose."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=DEFAULT_PORT, ge=1024, le=65_535)
    qmd_port: int = Field(default=DEFAULT_QMD_PORT, ge=1024, le=65_535)

    @model_validator(mode="after")
    def check_ports_differ(self) -> ServerSettings:
        """Check that minime and the qmd daemon it supervises use different ports.

        Returns:
            The validated settings.

        Raises:
            ValueError: If both ports are the same.
        """
        if self.port == self.qmd_port:
            raise ValueError(f"server.port and server.qmd_port must differ, both are {self.port}.")
        return self


class SyncSettings(BaseModel):
    """How ``minime serve`` keeps the mirror fresh: a file watcher plus a nightly rescan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    watch: bool = True
    nightly_at: str = Field(default="03:00", pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    debounce_s: float = Field(default=2.0, gt=0, le=60)

    @field_validator("nightly_at", mode="before")
    @classmethod
    def check_nightly_at_is_time(cls, value: object) -> object:
        """Accept a time YAML read as a number.

        YAML 1.1 reads an unquoted ``13:30`` as the base-60 number 810, so a time
        typed by hand without quotes arrives as minutes since midnight.

        Args:
            value: The raw value.

        Returns:
            ``HH:MM`` for such a number; anything else unchanged (the pattern checks it).
        """
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
            return f"{value // 60:02d}:{value % 60:02d}"
        return value


class SearchSettings(BaseModel):
    """Which local model computes the vectors for semantic search."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    embed_model: str = Field(default=DEFAULT_EMBED_MODEL, pattern=r"^hf:[^/\s]+/[^/\s]+/\S+\.gguf$")
    """A local GGUF model on Hugging Face (``hf:<user>/<repo>/<file>.gguf``). Remote
    embedding URIs are refused: they would send document content off the machine.
    Changing it needs ``minime setup-models``, then a full re-embed (automatic)."""


class Config(BaseModel):
    """The whole ``config.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    sources: tuple[Source, ...] = ()
    external_services: ExternalServices = ExternalServices()
    profiles: dict[str, tuple[str, ...]] = Field(default_factory=_build_default_profiles)
    server: ServerSettings = ServerSettings()
    sync: SyncSettings = SyncSettings()
    search: SearchSettings = SearchSettings()

    @model_validator(mode="after")
    def check_source_names_unique(self) -> Config:
        """Check that no two sources share a name, since a name is a mirror folder.

        Returns:
            The validated config.

        Raises:
            ValueError: If a source name appears more than once.
        """
        names = [source.name for source in self.sources]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"sources must have unique names, got duplicates {duplicates!r}.")
        return self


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


def write_config(config: Config, *, layout: DataLayout) -> Path:
    """Write ``config`` to the data folder's ``config.yaml``, through the path guard.

    Hand-written comments in the existing file are not kept; the standard header is.

    Args:
        config: The config to write.
        layout: The data folder to write into.

    Returns:
        The resolved path of the written file.
    """
    return write_text_inside(layout.config_file, dump_config(config), root=layout.root)
