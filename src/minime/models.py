"""Check qmd's search models: local GGUF URIs only, and downloaded into qmd's cache."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MODEL_ROLES = ("embed", "generate", "rerank")
_LOCAL_SCHEME = "hf:"


@dataclass(frozen=True, slots=True)
class ModelStatus:
    """One model role as configured in qmd's index.

    Attributes:
        role: ``embed``, ``generate`` or ``rerank``.
        uri: The configured model URI.
        is_local: Whether the URI is a downloadable GGUF (``hf:``) that runs locally.
            An ``http(s)://`` or ``typesafe:`` URI sends content to a remote service.
        is_downloaded: Whether the GGUF file is in qmd's model cache.
    """

    role: str
    uri: str
    is_local: bool
    is_downloaded: bool


def find_model_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return qmd's model cache folder (shared by every index on the machine).

    Args:
        env: Environment to read ``XDG_CACHE_HOME`` from; ``os.environ`` by default.

    Returns:
        ``$XDG_CACHE_HOME/qmd/models`` or ``~/.cache/qmd/models``.
    """
    environ = os.environ if env is None else env
    base = environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "qmd" / "models"


def check_models(models: Mapping[str, str], *, cache_dir: Path) -> tuple[ModelStatus, ...]:
    """Check every model role in qmd's index configuration.

    Args:
        models: Role to URI, from ``state/.qmd/index.yml``.
        cache_dir: qmd's model cache folder.

    Returns:
        One status per role in ``MODEL_ROLES``; a missing role counts as not local.
    """
    statuses = []
    for role in MODEL_ROLES:
        uri = models.get(role, "")
        expected = build_model_cache_path(uri, cache_dir=cache_dir)
        statuses.append(
            ModelStatus(
                role=role,
                uri=uri,
                is_local=expected is not None,
                is_downloaded=expected is not None and expected.is_file(),
            )
        )
    return tuple(statuses)


def are_models_ready(statuses: tuple[ModelStatus, ...]) -> bool:
    """Return whether every model is local and downloaded, so search can stay offline.

    Args:
        statuses: Output of ``check_models``.

    Returns:
        Whether semantic search may run.
    """
    return bool(statuses) and all(s.is_local and s.is_downloaded for s in statuses)


def build_model_cache_path(uri: str, *, cache_dir: Path) -> Path | None:
    """Return where qmd caches an ``hf:`` model, or ``None`` for any other URI.

    Args:
        uri: Model URI, e.g. ``hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf``.
        cache_dir: qmd's model cache folder.

    Returns:
        E.g. ``<cache>/hf_ggml-org_embeddinggemma-300M-Q8_0.gguf``.
    """
    if not uri.startswith(_LOCAL_SCHEME):
        return None
    parts = uri.removeprefix(_LOCAL_SCHEME).split("/")
    if len(parts) < 3 or not all(parts):
        return None
    return cache_dir / f"hf_{parts[0]}_{parts[-1]}"
