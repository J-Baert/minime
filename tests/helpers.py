"""Builders shared by service, MCP and shim tests (plain functions, no fixtures)."""

from __future__ import annotations

import re
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from minime.config import DEFAULT_EMBED_MODEL
from minime.init import initialize_root
from minime.jobs import JobRunner
from minime.paths import DataLayout
from minime.service import Minime

MODELS = {
    "embed": DEFAULT_EMBED_MODEL,
    "generate": "hf:tobil/qmd-query-expansion-1.7B-gguf/qmd-query-expansion-1.7B-q4_k_m.gguf",
    "rerank": "hf:ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF/qwen3-reranker-0.6b-q8_0.gguf",
}
"""What ``index.yml`` holds once minime has set the configured embedding model."""


class FakeEmbedder:
    """Embedder fake at our own seam: a bag of hashed words, so shared words mean similar."""

    def __init__(self, model: str = DEFAULT_EMBED_MODEL, *, dim: int = 64) -> None:
        self.model = model
        self.dim = dim
        self.document_calls = 0

    def embed_documents(self, texts: Sequence[str], *, title: str) -> list[np.ndarray]:
        self.document_calls += len(texts)
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return self._vector(text)

    def _vector(self, text: str) -> np.ndarray:
        vector = np.zeros(self.dim, dtype=np.float32)
        for word in re.findall(r"\w+", text.lower()):
            vector[zlib.crc32(word.encode()) % self.dim] += 1.0
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm else vector


class FakeSearch:
    """Search backend fake at our own seam: records request bodies, returns canned hits."""

    def __init__(
        self, results: list[dict[str, Any]] | None = None, *, healthy: bool = True
    ) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.results = (
            results
            if results is not None
            else [
                {
                    "file": "qmd://notes/plan.md",
                    "title": "Plan",
                    "score": 0.9,
                    "snippet": "1: plan",
                },
                {
                    "file": "qmd://skills/writing/SKILL.md",
                    "title": "Writing",
                    "score": 0.5,
                    "snippet": "",
                },
            ]
        )
        self.healthy = healthy

    def is_healthy(self) -> bool:
        return self.healthy

    def query(self, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        return {"results": self.results}


def build_data_folder(tmp_path: Path) -> DataLayout:
    """Create an initialised data folder (with git store) under ``tmp_path``."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return initialize_root(home / "minime", home=home).layout


def write_index_config(layout: DataLayout, *, models: dict[str, str] | None = None) -> None:
    """Write a qmd index.yml as ``qmd init`` would."""
    index = layout.state / ".qmd" / "index.yml"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(
        yaml.safe_dump({"collections": {}, "models": models or MODELS}), encoding="utf-8"
    )


def download_models(cache: Path) -> None:
    """Create the cached model files qmd would have downloaded."""
    cache.mkdir(parents=True, exist_ok=True)
    for uri in MODELS.values():
        parts = uri.removeprefix("hf:").split("/")
        (cache / f"hf_{parts[0]}_{parts[-1]}").write_bytes(b"gguf")


def build_service(
    tmp_path: Path,
    *,
    search: FakeSearch | None = None,
    models_ready: bool = True,
    embedder: FakeEmbedder | None = None,
) -> Minime:
    """Build a service on a fresh data folder with inline jobs, no qmd and a fake embedder."""
    layout = build_data_folder(tmp_path)
    cache = tmp_path / "models"
    write_index_config(layout)
    if models_ready:
        download_models(cache)
    fake = embedder or FakeEmbedder()
    return Minime(
        layout,
        jobs=JobRunner(inline=True),
        search_backend=search if search is not None else FakeSearch(),
        model_cache_dir=cache,
        build_embedder=lambda model, path: fake,
    )
