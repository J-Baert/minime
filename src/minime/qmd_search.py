"""qmd's search engine as a child process that speaks MCP over its stdin and stdout.

minime keeps one ``qmd mcp`` process running (models stay loaded between searches)
and talks to it over pipes, so the index is **not reachable over the network at
all**, not even on ``127.0.0.1``: other local processes and users can only search
through minime, with its profile filtering. (Earlier versions ran ``qmd mcp --http``
on a loopback port, which had no authentication.)

The protocol is MCP's stdio transport: one JSON-RPC message per line. minime only
needs ``initialize``, ``ping`` and ``tools/call`` of qmd's ``query`` tool, so a small
synchronous client is enough. Calls are serialised by a lock; a reader thread
moves qmd's stdout lines into a queue so a call can time out. A call that times
out kills the process (its state is unknown); the supervisor starts a new one.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from importlib.metadata import version
from typing import IO, Any

from minime.errors import QmdError
from minime.paths import delete_inside, open_append_inside, write_text_inside
from minime.qmd import QmdCli, build_qmd_env

logger = logging.getLogger(__name__)

SEARCH_LOG_FILENAME = "qmd-daemon.log"
SEARCH_PID_FILENAME = "qmd-daemon.pid"
MCP_PROTOCOL_VERSION = "2025-06-18"
_START_TIMEOUT_S = 30.0
_CALL_TIMEOUT_S = 120.0
_PING_TIMEOUT_S = 5.0
_STOP_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_METHOD_NOT_FOUND = -32_601


class QmdSearchProcess:
    """Starts, calls, health-checks and restarts one ``qmd mcp`` (stdio) process."""

    def __init__(
        self, cli: QmdCli, *, pid_file: bool = True, call_timeout_s: float = _CALL_TIMEOUT_S
    ) -> None:
        """Prepare a search process for a data folder.

        Args:
            cli: The CLI runner (provides the executable and the data folder).
            pid_file: Record the process in ``state/qmd-daemon.pid`` (``serve``'s
                process). A short-lived one (``minime search``) passes ``False``, so
                it neither stops nor replaces the one ``serve`` runs.
            call_timeout_s: Time limit per search.
        """
        self._cli = cli
        self._pid_file = pid_file
        self._call_timeout_s = call_timeout_s
        self._process: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._lock = threading.Lock()
        self._next_id = 0

    def start(self) -> None:
        """Start ``qmd mcp`` and complete the MCP handshake.

        A process left over from a previous minime run (recorded in the PID file)
        is stopped first.

        Raises:
            QmdError: If qmd does not start or does not answer the handshake in time.
        """
        layout = self._cli.layout
        if self._pid_file:
            self._stop_leftover()
        log = open_append_inside(layout.state / SEARCH_LOG_FILENAME, root=layout.state)
        try:
            process = subprocess.Popen(
                [self._cli.executable, "mcp"],
                cwd=layout.state,
                env=build_qmd_env(layout.state),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
            )
        finally:
            log.close()
        self._process = process
        self._lines = queue.Queue()
        threading.Thread(
            target=_pump_lines,
            args=(process.stdout, self._lines),
            name="minime-qmd-reader",
            daemon=True,
        ).start()
        if self._pid_file:
            write_text_inside(
                layout.state / SEARCH_PID_FILENAME, f"{process.pid}\n", root=layout.state
            )
        try:
            with self._lock:
                self._request(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "minime", "version": version("minime")},
                    },
                    timeout_s=_START_TIMEOUT_S,
                )
                self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except QmdError as exc:
            self.stop()
            raise QmdError(f"qmd search did not start: {exc}{self._log_tail()}") from exc
        logger.info("qmd search started pid=%d (stdio, no network port)", process.pid)

    def is_healthy(self) -> bool:
        """Return whether the process runs and answers a ``ping``.

        While a search is running the ping waits for it, so a busy process is not
        mistaken for a dead one; only its being alive is checked then.

        Returns:
            Whether search is available.
        """
        if self._process is None or self._process.poll() is not None:
            return False
        if not self._lock.acquire(blocking=False):
            return True
        try:
            self._request("ping", {}, timeout_s=_PING_TIMEOUT_S)
        except QmdError:
            return False
        finally:
            self._lock.release()
        return True

    def query(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Run a search with qmd's ``query`` tool.

        Args:
            body: The request (``searches``, ``collections``, ``limit``, ``rerank``).

        Returns:
            ``{"results": [...]}``; each ``file`` is ``<collection>/<path>``.

        Raises:
            QmdError: If qmd is not running, times out or reports an error.
        """
        if self._process is None or self._process.poll() is not None:
            raise QmdError("qmd search is not running; is `minime serve` running?")
        with self._lock:
            result = self._request(
                "tools/call",
                {"name": "query", "arguments": dict(body)},
                timeout_s=self._call_timeout_s,
            )
        if result.get("isError"):
            texts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)]
            raise QmdError(f"qmd search failed: {' '.join(texts)[:500]}")
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            raise QmdError("qmd search returned no structured results.")
        return structured

    def ensure_running(self) -> bool:
        """Restart the process if it died or stopped answering.

        Returns:
            Whether a restart happened.
        """
        if self.is_healthy():
            return False
        logger.warning("qmd search down; restarting")
        self.stop()
        self.start()
        return True

    def stop(self) -> None:
        """Stop the process if it runs, and remove its PID file."""
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError):
                if process.stdin is not None:
                    process.stdin.close()
            process.terminate()
            try:
                process.wait(timeout=_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=_STOP_TIMEOUT_S)
        if self._pid_file:
            layout = self._cli.layout
            delete_inside(layout.state / SEARCH_PID_FILENAME, root=layout.state)

    def _request(
        self, method: str, params: Mapping[str, Any], *, timeout_s: float
    ) -> dict[str, Any]:
        """Send one JSON-RPC request and wait for its response (caller holds the lock).

        Args:
            method: The JSON-RPC method.
            params: Its parameters.
            timeout_s: How long to wait for the response.

        Returns:
            The response's ``result``.

        Raises:
            QmdError: On a timeout (the process is then killed), a closed pipe or an
                error response.
        """
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)})
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            try:
                line = self._lines.get(timeout=max(remaining, 0.0)) if remaining > 0 else None
            except queue.Empty:
                line = None
            if line is None:
                exited = self._process is None or self._process.poll() is not None
                self._kill()
                reason = "exited" if exited else f"did not answer within {timeout_s:.0f} s"
                raise QmdError(f"qmd {reason} (call {method!r}).")
            message = _decode(line)
            if message is None:
                continue
            if "method" in message:
                self._answer_server_message(message)
                continue
            if message.get("id") != request_id:
                continue  # a late answer to a call that already timed out
            if "error" in message:
                raise QmdError(f"qmd answered {method!r} with an error: {message['error']}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _send(self, message: Mapping[str, Any]) -> None:
        """Write one JSON-RPC message to qmd's stdin.

        Args:
            message: The message.

        Raises:
            QmdError: If the pipe is closed.
        """
        process = self._process
        if process is None or process.stdin is None:
            raise QmdError("qmd search is not running.")
        try:
            process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
            process.stdin.flush()
        except OSError as exc:
            raise QmdError(f"qmd search pipe closed: {exc}") from exc

    def _answer_server_message(self, message: Mapping[str, Any]) -> None:
        """Refuse requests qmd sends to minime; ignore its notifications.

        Args:
            message: A message from qmd with a ``method``.
        """
        if "id" not in message:
            return
        self._send(
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": _METHOD_NOT_FOUND, "message": "Not supported by minime."},
            }
        )

    def _kill(self) -> None:
        """Kill the process after a timeout; the supervisor starts a new one."""
        if self._process is not None and self._process.poll() is None:
            self._process.kill()

    def _log_tail(self) -> str:
        """Return the end of qmd's log, for error messages.

        Returns:
            A newline and the last 1 000 characters, or ``""``.
        """
        path = self._cli.layout.state / SEARCH_LOG_FILENAME
        if not path.exists():
            return ""
        return "\nLog tail:\n" + path.read_text(encoding="utf-8", errors="replace")[-1_000:]

    def _stop_leftover(self) -> None:
        """Stop a qmd process recorded by a previous run that did not shut down cleanly."""
        layout = self._cli.layout
        pid_file = layout.state / SEARCH_PID_FILENAME
        if not pid_file.is_file():
            return
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = 0
        if pid > 0 and _is_qmd_process(pid):
            logger.warning("qmd from a previous run still alive; stopping pid=%d", pid)
            os.kill(pid, signal.SIGTERM)
            _wait_for_exit(pid)
        delete_inside(pid_file, root=layout.state)


def _pump_lines(stream: IO[bytes] | None, lines: queue.Queue[bytes | None]) -> None:
    """Move lines from qmd's stdout into a queue; ``None`` marks the end.

    Args:
        stream: qmd's stdout.
        lines: Where the lines go.
    """
    if stream is None:
        lines.put(None)
        return
    for line in stream:
        lines.put(line)
    lines.put(None)


def _decode(line: bytes) -> dict[str, Any] | None:
    """Decode one JSON-RPC line; anything else (e.g. a stray log line) is skipped.

    Args:
        line: One line of qmd's stdout.

    Returns:
        The message, or ``None``.
    """
    try:
        message = json.loads(line)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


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
