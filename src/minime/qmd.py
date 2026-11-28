"""Adapter for qmd: the CLI for index maintenance, a supervised HTTP daemon for search.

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

The HTTP client ignores proxy environment variables, so a search request can never
be routed through a corporate proxy on its way to ``127.0.0.1``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from minime.errors import QmdError
from minime.paths import DataLayout, delete_inside, open_append_inside, write_text_inside

logger = logging.getLogger(__name__)

QMD_DIRNAME = ".qmd"
INDEX_CONFIG_FILENAME = "index.yml"
DAEMON_LOG_FILENAME = "qmd-daemon.log"
DAEMON_PID_FILENAME = "qmd-daemon.pid"
QMD_CONFIG_DIRNAME = "qmd-config"
EMBEDDED_MODEL_FILENAME = "embedded-model.txt"
COLLECTION_MASK = "**/*.md"
CLOSED_HF_ENDPOINT = "http://127.0.0.1:9"
"""Port 9 (discard) is closed on macOS: a stray model download fails at once, locally."""
_CLI_TIMEOUT_S = 600
_HTTP_TIMEOUT_S = 120
_START_TIMEOUT_S = 30.0
_STOP_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2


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
        """Register the ``mirror``, ``notes`` and ``skills`` collections where missing.

        A collection that points at the wrong folder (e.g. after the data folder
        moved) is removed and added again.

        Returns:
            Names of the collections that were (re)added.
        """
        self.ensure_index()
        config = read_index_config(self._layout)
        existing = config.collections if config else {}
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


class QmdHttp:
    """JSON client for qmd's HTTP daemon on ``127.0.0.1``; ignores proxy settings."""

    def __init__(self, *, port: int, timeout_s: float = _HTTP_TIMEOUT_S) -> None:
        """Point the client at a daemon.

        Args:
            port: The daemon's port on ``127.0.0.1``.
            timeout_s: Time limit per request.
        """
        self._base_url = f"http://127.0.0.1:{port}"
        self._timeout_s = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def is_healthy(self) -> bool:
        """Return whether the daemon answers ``GET /health``.

        Returns:
            Whether the daemon is up.
        """
        try:
            with self._opener.open(f"{self._base_url}/health", timeout=2) as response:
                return bool(json.load(response).get("status") == "ok")
        except (OSError, ValueError):
            return False

    def query(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Run ``POST /query`` and return the decoded response.

        Args:
            body: The request (``searches``, ``collections``, ``limit``, ...).

        Returns:
            The JSON response, e.g. ``{"results": [...]}``.

        Raises:
            QmdError: If the daemon is unreachable or answers with an error.
        """
        request = urllib.request.Request(
            f"{self._base_url}/query",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self._timeout_s) as response:
                payload: dict[str, Any] = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise QmdError(f"qmd search failed with HTTP {exc.code}: {detail}") from exc
        except (OSError, ValueError) as exc:
            message = f"qmd search daemon on {self._base_url} is not reachable: {exc}"
            raise QmdError(message) from exc
        return payload


class QmdDaemon:
    """Starts, health-checks and restarts one ``qmd mcp --http`` process."""

    def __init__(self, cli: QmdCli, *, port: int) -> None:
        """Prepare a daemon for a data folder.

        Args:
            cli: The CLI runner (provides the executable and the data folder).
            port: Port on ``127.0.0.1`` to bind.
        """
        self._cli = cli
        self._port = port
        self._process: subprocess.Popen[bytes] | None = None
        self.http = QmdHttp(port=port)

    @property
    def port(self) -> int:
        """Return the daemon's port.

        Returns:
            The port on ``127.0.0.1``.
        """
        return self._port

    def start(self) -> None:
        """Start the daemon and wait until it answers ``/health``.

        A daemon left over from a previous minime run (recorded in the PID file)
        is stopped first. ``--host 127.0.0.1`` is passed explicitly: without it,
        qmd binds "localhost", which on macOS meant ``[::1]`` only.

        Raises:
            QmdError: If the port is taken by another process or the daemon does
                not come up in time.
        """
        layout = self._cli.layout
        self._stop_leftover()
        if self.http.is_healthy() or not _is_port_free(self._port):
            message = (
                f"Port {self._port} on 127.0.0.1 is already in use. Stop that process or set "
                "server.qmd_port in config.yaml."
            )
            raise QmdError(message)
        command = [
            self._cli.executable,
            "mcp",
            "--http",
            "--host",
            "127.0.0.1",
            "--port",
            str(self._port),
        ]
        log = open_append_inside(layout.state / DAEMON_LOG_FILENAME, root=layout.state)
        try:
            self._process = subprocess.Popen(
                command,
                cwd=layout.state,
                env=build_qmd_env(layout.state),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        finally:
            log.close()
        write_text_inside(
            layout.state / DAEMON_PID_FILENAME, f"{self._process.pid}\n", root=layout.state
        )
        self._wait_until_healthy()
        logger.info("qmd daemon started pid=%d port=%d", self._process.pid, self._port)

    def ensure_running(self) -> bool:
        """Restart the daemon if its process died or stopped answering.

        Returns:
            Whether a restart happened.
        """
        if self._process is not None and self._process.poll() is None and self.http.is_healthy():
            return False
        logger.warning("qmd daemon down; restarting port=%d", self._port)
        self.stop()
        self.start()
        return True

    def stop(self) -> None:
        """Stop the daemon if it runs, and remove its PID file."""
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=_STOP_TIMEOUT_S)
        layout = self._cli.layout
        delete_inside(layout.state / DAEMON_PID_FILENAME, root=layout.state)

    def _wait_until_healthy(self) -> None:
        """Poll ``/health`` until the daemon answers or the start timeout passes.

        Raises:
            QmdError: If the process exits or never becomes healthy.
        """
        deadline = time.monotonic() + _START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.http.is_healthy():
                return
            if self._process is not None and self._process.poll() is not None:
                break
            time.sleep(_POLL_INTERVAL_S)
        self.stop()
        log_path = self._cli.layout.state / DAEMON_LOG_FILENAME
        tail = (
            log_path.read_text(encoding="utf-8", errors="replace")[-1_000:]
            if log_path.exists()
            else ""
        )
        raise QmdError(f"qmd daemon did not start on port {self._port}. Log tail:\n{tail}")

    def _stop_leftover(self) -> None:
        """Stop a qmd daemon recorded by a previous run that did not shut down cleanly."""
        layout = self._cli.layout
        pid_file = layout.state / DAEMON_PID_FILENAME
        if not pid_file.is_file():
            return
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = 0
        if pid > 0 and _is_qmd_process(pid):
            logger.warning("qmd daemon from a previous run still alive; stopping pid=%d", pid)
            os.kill(pid, signal.SIGTERM)
            _wait_for_exit(pid)
        delete_inside(pid_file, root=layout.state)


def find_free_port() -> int:
    """Return a TCP port on ``127.0.0.1`` that is free right now.

    Returns:
        The port number.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _is_port_free(port: int) -> bool:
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


def _is_qmd_process(pid: int) -> bool:
    """Return whether a process exists and its command line mentions qmd.

    Args:
        pid: Process id.

    Returns:
        Whether it looks like a qmd process.
    """
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and "qmd" in completed.stdout


def _wait_for_exit(pid: int) -> None:
    """Wait briefly for a process to exit, then kill it.

    Args:
        pid: Process id.
    """
    deadline = time.monotonic() + _STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # reap it if it is our own child (else a zombie lingers)
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(_POLL_INTERVAL_S)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        return
