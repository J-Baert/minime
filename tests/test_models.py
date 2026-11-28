from __future__ import annotations

from pathlib import Path

from minime.models import (
    are_models_ready,
    build_model_cache_path,
    check_models,
    find_model_cache_dir,
)

_EMBED = "hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf"
_MODELS = {
    "embed": _EMBED,
    "generate": "hf:tobil/qmd-query-expansion-1.7B-gguf/qmd-query-expansion-1.7B-q4_k_m.gguf",
    "rerank": "hf:ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF/qwen3-reranker-0.6b-q8_0.gguf",
}


def _download_all(cache: Path) -> None:
    cache.mkdir(parents=True)
    for uri in _MODELS.values():
        path = build_model_cache_path(uri, cache_dir=cache)
        assert path is not None
        path.write_bytes(b"gguf")


def test_build_model_cache_path_uses_qmd_naming() -> None:
    path = build_model_cache_path(_EMBED, cache_dir=Path("/c"))

    assert path == Path("/c/hf_ggml-org_embeddinggemma-300M-Q8_0.gguf")


def test_build_model_cache_path_rejects_remote_uris() -> None:
    assert build_model_cache_path("https://api.example/embed", cache_dir=Path("/c")) is None
    assert build_model_cache_path("typesafe:rerank", cache_dir=Path("/c")) is None
    assert build_model_cache_path("hf:incomplete", cache_dir=Path("/c")) is None


def test_check_models_when_downloaded_is_ready(tmp_path: Path) -> None:
    _download_all(tmp_path / "models")

    statuses = check_models(_MODELS, cache_dir=tmp_path / "models")

    assert [s.role for s in statuses] == ["embed", "generate", "rerank"]
    assert are_models_ready(statuses)


def test_check_models_missing_file_or_remote_uri_is_not_ready(tmp_path: Path) -> None:
    _download_all(tmp_path / "models")
    remote = {**_MODELS, "embed": "https://embeddings.example/v1"}

    statuses = check_models(remote, cache_dir=tmp_path / "models")

    assert statuses[0].is_local is False
    assert not are_models_ready(statuses)
    assert not are_models_ready(check_models(_MODELS, cache_dir=tmp_path / "empty"))


def test_find_model_cache_dir_honours_xdg_cache_home() -> None:
    assert find_model_cache_dir({"XDG_CACHE_HOME": "/x"}) == Path("/x/qmd/models")
