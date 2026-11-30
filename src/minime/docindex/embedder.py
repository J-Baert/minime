"""Embedding vectors for chunks and queries, computed in minime's own process.

minime reuses the GGUF model qmd already downloaded (``search.embed_model`` in
``config.yaml``, cached in ``~/.cache/qmd/models``) and runs it through llama.cpp,
so notes (in qmd) and documents (here) are embedded by the same model and nothing
new is downloaded. The model is loaded on first use and kept; it never reaches
the network.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import numpy as np

logger = logging.getLogger(__name__)

_CONTEXT_TOKENS = 2_048
"""Chunks are about 500 tokens; longer input is truncated by llama.cpp."""
_QWEN_EMBED_RE = re.compile(r"qwen.*embed|embed.*qwen", re.IGNORECASE)


class Embedder(Protocol):
    """Turns text into unit-length vectors (llama.cpp in production, a fake in tests)."""

    @property
    def model(self) -> str:
        """Return the model URI, recorded with every stored vector.

        Returns:
            The URI from ``config.yaml``.
        """
        ...

    def embed_documents(self, texts: Sequence[str], *, title: str) -> list[np.ndarray]:
        """Embed the chunks of one document.

        Args:
            texts: The chunk texts.
            title: The document's title (its file name).

        Returns:
            One unit vector per text.
        """
        ...

    def embed_query(self, text: str) -> np.ndarray:
        """Embed a search query.

        Args:
            text: The query.

        Returns:
            A unit vector.
        """
        ...


class LlamaEmbedder:
    """An ``Embedder`` running a local GGUF model through llama-cpp-python."""

    def __init__(self, *, model: str, model_path: Path) -> None:
        """Prepare the embedder; the model is loaded on first use.

        Args:
            model: The model URI (``hf:…``), recorded with the vectors.
            model_path: The downloaded GGUF file.
        """
        self._model = model
        self._model_path = model_path
        self._llama: object | None = None
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        """Return the model URI.

        Returns:
            The URI.
        """
        return self._model

    def embed_documents(self, texts: Sequence[str], *, title: str) -> list[np.ndarray]:
        """Embed the chunks of one document, in the format the model expects.

        Args:
            texts: The chunk texts.
            title: The document's title (its file name).

        Returns:
            One unit vector per text.
        """
        return [
            self._embed(format_document(text, title=title, model=self._model)) for text in texts
        ]

    def embed_query(self, text: str) -> np.ndarray:
        """Embed a search query, in the format the model expects.

        Args:
            text: The query.

        Returns:
            A unit vector.
        """
        return self._embed(format_query(text, model=self._model))

    def _embed(self, text: str) -> np.ndarray:
        """Embed one prepared input.

        Args:
            text: Prompt prefix plus text.

        Returns:
            A unit vector.
        """
        with self._lock:
            llama = self._load()
            raw = llama.embed(text, truncate=True)  # type: ignore[attr-defined]
        return normalise(np.asarray(raw, dtype=np.float32).reshape(-1))

    def _load(self) -> object:
        """Load the model once; the caller holds the lock.

        Returns:
            The llama.cpp model.
        """
        if self._llama is None:
            from llama_cpp import Llama

            logger.info("Loading embedding model %s", self._model_path.name)
            self._llama = Llama(
                model_path=str(self._model_path),
                embedding=True,
                n_ctx=_CONTEXT_TOKENS,
                n_batch=_CONTEXT_TOKENS,
                n_ubatch=_CONTEXT_TOKENS,
                n_gpu_layers=-1,  # Metal on Apple silicon: ~2.7x faster than CPU only
                verbose=False,
            )
        return self._llama


def format_document(text: str, *, title: str, model: str) -> str:
    """Return a chunk as the embedding model expects it (same format as qmd). Pure.

    Args:
        text: The chunk text.
        title: The document's title.
        model: The model URI.

    Returns:
        The prepared input.
    """
    if _QWEN_EMBED_RE.search(model):
        return f"{title}\n{text}" if title else text
    return f"title: {title or 'none'} | text: {text}"


def format_query(text: str, *, model: str) -> str:
    """Return a query as the embedding model expects it (same format as qmd). Pure.

    Args:
        text: The query.
        model: The model URI.

    Returns:
        The prepared input.
    """
    if _QWEN_EMBED_RE.search(model):
        return f"Instruct: Retrieve relevant documents for the given query\nQuery: {text}"
    return f"task: search result | query: {text}"


def normalise(vector: np.ndarray) -> np.ndarray:
    """Scale a vector to unit length (a zero vector stays zero). Pure.

    Args:
        vector: The vector.

    Returns:
        The unit vector, as float32.
    """
    norm = float(np.linalg.norm(vector))
    return (vector / norm if norm else vector).astype(np.float32)
