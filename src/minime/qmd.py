"""Adapter for the qmd CLI (index maintenance); search runs in ``minime.qmd_search``.

Every qmd process runs in ``state/`` with ``PWD`` set to match: qmd locates its
project-local index (``state/.qmd/``) through ``$PWD``, not the real working
directory, and otherwise falls back to the user's global index. As a second
safeguard, no qmd command except ``init`` runs before ``state/.qmd/index.yml`` exists.

qmd's own config folder (normally ``~/.config/qmd``) is redirected to
``state/qmd-config/``. qmd records approvals of project-local configs there
(``trusted.json``), and would otherwise write to the user's global folder every
time minime adds a collection. minime writes ``state/.qmd/index.yml`` itself, so
it tells qmd to trust it (``QMD_TRUST_LOCAL_CONFIG``). Without that, qmd would
silently fall back to its default models and skip the collections outside
``state/`` as soon as the configured embedding model changes.

The embedding model comes from minime's ``config.yaml`` and is written into
``index.yml``. Vectors from different models do not mix, so ``state/embedded-model.txt``
records which model the current vectors were made with, and a change forces a
full re-embed.

Except for ``setup-models``, qmd runs with ``HF_ENDPOINT`` pointed
at a closed local port: if a model is missing, qmd fails locally instead of
downloading it behind the user's back (the download is the one sanctioned
outbound call and goes through ``minime setup-models``).
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from minime.errors import QmdError
from minime.paths import DataLayout, write_text_inside

logger = logging.getLogger(__name__)

QMD_DIRNAME = ".qmd"
INDEX_CONFIG_FILENAME = "index.yml"
QMD_CONFIG_DIRNAME = "qmd-config"
EMBEDDED_MODEL_FILENAME = "embedded-model.txt"
COLLECTION_MASK = "**/*.md"
LEGACY_COLLECTIONS = ("mirror",)
"""Collections earlier versions kept in qmd; removed on the next reindex."""
CLOSED_HF_ENDPOINT = "http://127.0.0.1:9"
"""Port 9 (discard) is closed on macOS: a stray model download fails at once, locally."""
_CLI_TIMEOUT_S = 600


@dataclass(frozen=True, slots=True)
class QmdIndexConfig:
    """What ``state/.qmd/index.yml`` declares.

    Attributes:
        collections: Collection name to indexed folder.
        models: Model role (``embed``, ``generate``, ``rerank``) to model URI.
    """

    collections: dict[str, Path]
    models: dict[str, str]


def find_qmd() -> str:
    """Return the path of the ``qmd`` executable.

    Returns:
        Absolute path of ``qmd`` on ``PATH``.

    Raises:
        QmdError: If qmd is not installed.
    """
    executable = shutil.which("qmd")
    if executable is None:
        raise QmdError("qmd is not installed or not on PATH. Install it with: npm i -g @tobilu/qmd")
    return executable


def build_qmd_env(
    cwd: Path, *, allow_downloads: bool = False, extra_ca: Path | None = None
) -> dict[str, str]:
    """Return the environment for a qmd child process that runs in ``cwd``.

    Args:
        cwd: The child's working directory (``state/``); also exported as ``PWD``.
        allow_downloads: Whether qmd may reach Hugging Face (only ``setup-models``).
        extra_ca: A PEM bundle Node should trust in addition to its own CAs.

    Returns:
        A copy of the current environment with minime's overrides.
    """
    env = dict(os.environ)
    env["PWD"] = str(cwd)
    env["QMD_CONFIG_DIR"] = str(cwd / QMD_CONFIG_DIRNAME)
    env["QMD_TRUST_LOCAL_CONFIG"] = "1"
    if not allow_downloads:
        env["HF_ENDPOINT"] = CLOSED_HF_ENDPOINT
    if extra_ca is not None:
        env["NODE_EXTRA_CA_CERTS"] = str(extra_ca)
    return env


def read_index_config(layout: DataLayout) -> QmdIndexConfig | None:
    """Read qmd's project-local index configuration.

    Args:
        layout: The data folder.

    Returns:
        The parsed configuration, or ``None`` if the index was not created yet.

    Raises:
        QmdError: If the file exists but is not valid YAML.
    """
    path = layout.state / QMD_DIRNAME / INDEX_CONFIG_FILENAME
    if not path.is_file():
        return None
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise QmdError(f"Cannot read qmd index config {str(path)!r}: {exc}") from exc
    collections = {
        str(name): Path(str(entry.get("path", "")))
        for name, entry in (raw.get("collections") or {}).items()
        if isinstance(entry, Mapping)
    }
    models = {str(role): str(uri) for role, uri in (raw.get("models") or {}).items()}
    return QmdIndexConfig(collections=collections, models=models)


class QmdCli:
    """Runs qmd CLI commands against the data folder's project-local index."""

    def __init__(
        self,
        layout: DataLayout,
        *,
        executable: str | None = None,
        timeout_s: float = _CLI_TIMEOUT_S,
    ) -> None:
        """Bind the runner to a data folder.

        Args:
            layout: The data folder.
            executable: Path of ``qmd``; looked up on ``PATH`` when omitted.
            timeout_s: Time limit per command.
        """
        self._layout = layout
        self._executable = executable
        self._timeout_s = timeout_s

    @property
    def executable(self) -> str:
        """Return the qmd executable, looking it up on first use.

        Returns:
            Path of ``qmd``.
        """
        if self._executable is None:
            self._executable = find_qmd()
        return self._executable

    @property
    def layout(self) -> DataLayout:
        """Return the data folder this runner works on.

        Returns:
            The layout.
        """
        return self._layout

    def run(self, *args: str, env: Mapping[str, str] | None = None) -> str:
        """Run one qmd command in ``state/`` and return its standard output.

        Args:
            *args: Arguments after ``qmd``.
            env: Environment for the child; ``build_qmd_env()`` when omitted.

        Returns:
            The command's standard output.

        Raises:
            QmdError: If qmd is missing, times out or exits non-zero, or the
                project-local index does not exist yet (for any command but ``init``).
        """
        if args[:1] != ("init",) and read_index_config(self._layout) is None:
            message = (
                f"qmd index missing in {str(self._layout.state)!r}; refusing to run "
                f"'qmd {' '.join(args)}' against qmd's global index."
            )
            raise QmdError(message)
        command = [self.executable, *args]
        logger.debug("qmd run: %s", " ".join(args))
        try:
            completed = subprocess.run(
                command,
                cwd=self._layout.state,
                env=dict(env) if env is not None else build_qmd_env(self._layout.state),
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise QmdError(f"qmd {' '.join(args)} failed: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()[-1_000:]
            message = f"qmd {' '.join(args)} exited with {completed.returncode}: {detail}"
            raise QmdError(message)
        return completed.stdout

    def ensure_index(self) -> bool:
        """Create the project-local index in ``state/.qmd/`` if it does not exist.

        Returns:
            Whether the index was created.

        Raises:
            QmdError: If ``qmd init`` did not create ``state/.qmd/index.yml``.
        """
        if read_index_config(self._layout) is not None:
            return False
        self.run("init")
        if read_index_config(self._layout) is None:
            raise QmdError(f"qmd init did not create its index in {str(self._layout.state)!r}.")
        return True

    def ensure_collections(self) -> tuple[str, ...]:
        """Register the ``notes`` and ``skills`` collections where missing.

        A collection that points at the wrong folder (e.g. after the data folder
        moved) is removed and added again. The ``mirror`` collection of earlier
        versions is removed, and ``qmd cleanup`` then drops the text qmd kept of it
        and vacuums the database, so no copy is left in free pages.

        Returns:
            Names of the collections that were (re)added.
        """
        self.ensure_index()
        config = read_index_config(self._layout)
        existing = config.collections if config else {}
        legacy = [name for name in LEGACY_COLLECTIONS if name in existing]
        for name in legacy:
            logger.info("Removing qmd collection %s; documents are indexed by minime now", name)
            self.run("collection", "remove", name)
        if legacy:
            self.run("cleanup")
        added = []
        for name, folder in self._layout.collections.items():
            current = existing.get(name)
            if current is not None and current.resolve() == folder.resolve():
                continue
            if current is not None:
                self.run("collection", "remove", name)
            self.run("collection", "add", str(folder), "--name", name, "--mask", COLLECTION_MASK)
            added.append(name)
        return tuple(added)

    def ensure_embed_model(self, uri: str) -> bool:
        """Point the index at the configured embedding model.

        Args:
            uri: The model URI from ``config.yaml`` (``search.embed_model``).

        Returns:
            Whether ``index.yml`` was changed. A running daemon keeps the old
            model until it restarts.
        """
        self.ensure_index()
        path = self._index_config_path()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        models = raw.get("models") or {}
        if models.get("embed") == uri:
            return False
        raw["models"] = {**models, "embed": uri}
        text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
        write_text_inside(path, text, root=self._layout.state)
        logger.info("qmd embedding model set to %s", uri)
        return True

    def update(self) -> None:
        """Re-scan every collection's folder into the index (fast, no models)."""
        self.run("update")

    def embed(self) -> None:
        """Compute vectors for new and changed documents (loads the embedding model).

        When the index's embedding model differs from the one the existing vectors
        were made with, every document is embedded again (``qmd embed -f``).
        """
        config = read_index_config(self._layout)
        model = config.models.get("embed", "") if config else ""
        marker = self._layout.state / EMBEDDED_MODEL_FILENAME
        previous = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
        if previous == model:
            self.run("embed")
            return
        logger.info("qmd re-embedding everything: model %r -> %r", previous, model)
        self.run("embed", "-f")
        write_text_inside(marker, f"{model}\n", root=self._layout.state)

    def _index_config_path(self) -> Path:
        """Return the location of qmd's project-local ``index.yml``.

        Returns:
            ``state/.qmd/index.yml``.
        """
        return self._layout.state / QMD_DIRNAME / INDEX_CONFIG_FILENAME


def is_port_free(port: int) -> bool:
    """Return whether nothing listens on ``127.0.0.1:<port>``.

    Args:
        port: The port to probe.

    Returns:
        Whether binding the port succeeds.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # Same option Node sets: lingering TIME_WAIT connections must not count as "in use".
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True
