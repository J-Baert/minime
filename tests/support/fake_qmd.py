"""A stand-in for the ``qmd`` CLI, used by tests through a tiny shell wrapper.

It records every call (argv, PWD, HF_ENDPOINT, NODE_EXTRA_CA_CERTS, QMD_CONFIG_DIR,
QMD_TRUST_LOCAL_CONFIG) as a JSON line in
``$FAKE_QMD_LOG`` and imitates just enough behaviour:

- ``init``: writes ``$PWD/.qmd/index.yml`` with three ``hf:`` models.
- ``collection add <path> --name N --mask M`` / ``collection remove N``: edit index.yml.
- ``update`` / ``embed`` / ``cleanup``: succeed.
- ``pull``: behaviour from ``$FAKE_QMD_PULL``: ``ok`` creates the files of the models
  named in index.yml in
  ``$XDG_CACHE_HOME/qmd/models``, ``stall`` sleeps, ``spin`` redraws a spinner
  forever (like a TLS-blocked ``qmd pull --progress``), ``cert`` fails with a TLS error.
- ``mcp``: MCP over stdio (one JSON-RPC message per line): ``initialize``, ``ping`` and
  ``tools/call`` of ``query`` (canned result). ``$FAKE_QMD_MCP=hang`` never answers a
  ``tools/call``; ``error`` answers it with ``isError``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import yaml

MODELS = {
    "embed": "hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf",
    "generate": "hf:tobil/qmd-query-expansion-1.7B-gguf/qmd-query-expansion-1.7B-q4_k_m.gguf",
    "rerank": "hf:ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF/qwen3-reranker-0.6b-q8_0.gguf",
}
CANNED = {
    "results": [
        {
            "docid": "#abc",
            "file": "mirror/docs/Plan X.docx.md",
            "title": "Plan X",
            "score": 0.9,
            "line": 3,
            "snippet": "3: datamigratie",
        }
    ]
}


def main(argv: list[str]) -> int:
    pwd = Path(os.environ.get("PWD", "."))
    with open(os.environ["FAKE_QMD_LOG"], "a", encoding="utf-8") as log:
        log.write(
            json.dumps(
                {
                    "argv": argv,
                    "pwd": str(pwd),
                    "cwd": os.getcwd(),
                    "hf_endpoint": os.environ.get("HF_ENDPOINT"),
                    "extra_ca": os.environ.get("NODE_EXTRA_CA_CERTS"),
                    "config_dir": os.environ.get("QMD_CONFIG_DIR"),
                    "trust_local": os.environ.get("QMD_TRUST_LOCAL_CONFIG"),
                }
            )
            + "\n"
        )
    index = pwd / ".qmd" / "index.yml"
    command = argv[:1]
    if command == ["init"]:
        index.parent.mkdir(exist_ok=True)
        index.write_text(yaml.safe_dump({"collections": {}, "models": MODELS}))
        return 0
    if command == ["collection"]:
        data = yaml.safe_load(index.read_text())
        if argv[1] == "add":
            name = argv[argv.index("--name") + 1]
            if name in data["collections"]:
                print(f"Collection '{name}' already exists.", file=sys.stderr)
                return 1
            data["collections"][name] = {"path": argv[2], "pattern": argv[argv.index("--mask") + 1]}
        else:
            data["collections"].pop(argv[2])
        index.write_text(yaml.safe_dump(data))
        return 0
    if command in (["update"], ["embed"], ["cleanup"]):
        return 0
    if command == ["pull"]:
        return _pull(os.environ.get("FAKE_QMD_PULL", "ok"), index)
    if command == ["mcp"]:
        if "--http" in argv:
            print("fake qmd: minime must not start qmd on a network port", file=sys.stderr)
            return 2
        _serve_stdio(os.environ.get("FAKE_QMD_MCP", "ok"))
        return 0
    print(f"fake qmd: unsupported {argv}", file=sys.stderr)
    return 2


def _pull(mode: str, index: Path) -> int:
    if mode == "stall":
        time.sleep(60)
        return 0
    if mode == "spin":
        for idx in range(600):
            print(f"\x1b[2K\x1b[1A\x1b[2K\x1b[G{'⠋⠙⠹⠸'[idx % 4]} Gathering information", flush=True)
            time.sleep(0.1)
        return 0
    if mode == "cert":
        print("Error: SELF_SIGNED_CERT_IN_CHAIN self-signed certificate in chain", flush=True)
        return 1
    cache = Path(os.environ["XDG_CACHE_HOME"]) / "qmd" / "models"
    cache.mkdir(parents=True, exist_ok=True)
    for uri in yaml.safe_load(index.read_text())["models"].values():
        user, file = uri.removeprefix("hf:").split("/")[0], uri.split("/")[-1]
        (cache / f"hf_{user}_{file}").write_bytes(b"gguf")
        print(f"downloaded {file}", flush=True)
    return 0


def _serve_stdio(mode: str) -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result: dict = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-qmd", "version": "0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            with open(os.environ["FAKE_QMD_LOG"], "a", encoding="utf-8") as log:
                log.write(json.dumps({"query": message["params"]["arguments"]}) + "\n")
            if mode == "hang":
                continue
            if mode == "error":
                result = {"isError": True, "content": [{"type": "text", "text": "Error: broken"}]}
            else:
                result = {
                    "content": [{"type": "text", "text": "1 result"}],
                    "structuredContent": CANNED,
                }
        else:
            result = {}
        sys.stdout.write(
            json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n"
        )
        sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
