"""``minime setup-models``: the one sanctioned download, of qmd's local search models.

``qmd pull`` fetches three GGUF files from Hugging Face. No file content is sent.
The download is logged in ``state/external-calls.log``.

On networks that inspect TLS, Node rejects the proxy's root certificate and
``qmd pull`` hangs without any error (spike report §2.5). minime therefore stops a
pull that shows no progress for a while, and explains the likely cause. With the
user's explicit OK it exports the certificates the Mac already trusts system-wide
(the System keychain) to ``state/system-ca.pem`` and retries with
``NODE_EXTRA_CA_CERTS``. That *adds* trusted roots; certificate checking stays on.
"""

from __future__ import annotations

import logging
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from minime.errors import ModelDownloadError
from minime.external_log import log_external_call
from minime.models import are_models_ready, check_models, find_model_cache_dir
from minime.paths import DataLayout, write_text_inside
from minime.qmd import QmdCli, build_qmd_env, read_index_config

logger = logging.getLogger(__name__)

SYSTEM_CA_FILENAME = "system-ca.pem"
SYSTEM_KEYCHAIN = "/Library/Keychains/System.keychain"
MODEL_DOWNLOAD_SERVICE = "model_download"
STALL_TIMEOUT_S = 90.0
_CERT_MARKERS = ("CERT", "certificate", "SSL", "TLS")
_READ_CHUNK = 4096
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SPINNER_GLYPHS = re.compile(r"[\u2800-\u28ff]")


@dataclass(frozen=True, slots=True)
class SetupResult:
    """Outcome of ``setup-models``.

    Attributes:
        downloaded: Whether a download ran (``False`` if the models were present).
        used_system_ca: Whether the exported system certificates were trusted.
    """

    downloaded: bool
    used_system_ca: bool


def system_ca_path(layout: DataLayout) -> Path:
    """Return where exported system certificates are kept.

    Args:
        layout: The data folder.

    Returns:
        ``state/system-ca.pem``.
    """
    return layout.state / SYSTEM_CA_FILENAME


def setup_models(
    cli: QmdCli,
    *,
    embed_model: str,
    model_cache_dir: Path | None = None,
    stall_timeout_s: float = STALL_TIMEOUT_S,
    on_output: Callable[[str], None] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> SetupResult:
    """Download qmd's models unless they are already present.

    The exported system certificates are used when ``state/system-ca.pem`` exists,
    i.e. after the user approved exporting them once.

    Args:
        cli: qmd CLI runner for the data folder.
        embed_model: The configured embedding model (``search.embed_model``).
        model_cache_dir: qmd's model cache; the default location when omitted.
        stall_timeout_s: Abort the pull after this long without any output.
        on_output: Receives qmd's progress output as it arrives.
        clock: Returns the current aware time; UTC now by default.

    Returns:
        What happened.

    Raises:
        ModelDownloadError: If the pull stalls or fails; ``is_certificate_problem``
            tells whether TLS inspection is the likely cause.
    """
    layout = cli.layout
    cli.ensure_embed_model(embed_model)
    cache_dir = model_cache_dir or find_model_cache_dir()
    if _models_present(layout, cache_dir):
        return SetupResult(downloaded=False, used_system_ca=False)
    extra_ca = system_ca_path(layout) if system_ca_path(layout).is_file() else None
    index = read_index_config(layout)
    uris = ", ".join(sorted(index.models.values())) if index else "default models"
    log_external_call(
        layout,
        service=MODEL_DOWNLOAD_SERVICE,
        subject=f"Hugging Face: {uris}",
        at=(clock or (lambda: datetime.now(UTC)))(),
    )
    _run_pull(cli, extra_ca=extra_ca, stall_timeout_s=stall_timeout_s, on_output=on_output)
    if not _models_present(layout, cache_dir):
        raise ModelDownloadError("qmd pull finished, but the model files are still missing.")
    return SetupResult(downloaded=True, used_system_ca=extra_ca is not None)


def export_system_certificates(layout: DataLayout) -> Path:
    """Export the certificates in the macOS System keychain to ``state/system-ca.pem``.

    These are the roots the Mac already trusts for every app (including any
    root an employer's TLS inspection installed). Call only with the user's OK.

    Args:
        layout: The data folder.

    Returns:
        The written PEM file.

    Raises:
        ModelDownloadError: If the keychain cannot be read or holds no certificates.
    """
    try:
        completed = subprocess.run(
            ["security", "find-certificate", "-a", "-p", SYSTEM_KEYCHAIN],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ModelDownloadError(f"Cannot read the System keychain: {exc}") from exc
    pem = completed.stdout
    if completed.returncode != 0 or "BEGIN CERTIFICATE" not in pem:
        raise ModelDownloadError("The System keychain holds no certificates to export.")
    return write_text_inside(system_ca_path(layout), pem, root=layout.state)


def _models_present(layout: DataLayout, cache_dir: Path) -> bool:
    """Return whether every configured model is local and downloaded.

    Args:
        layout: The data folder.
        cache_dir: qmd's model cache.

    Returns:
        Whether nothing needs downloading.
    """
    index = read_index_config(layout)
    return index is not None and are_models_ready(check_models(index.models, cache_dir=cache_dir))


def _run_pull(
    cli: QmdCli,
    *,
    extra_ca: Path | None,
    stall_timeout_s: float,
    on_output: Callable[[str], None] | None,
) -> None:
    """Run ``qmd pull --progress`` and stop it when it stalls.

    A spinner redraws the same line ("⠧ Gathering information") forever while a
    TLS-inspected download hangs, so only output with *new* text counts as progress.

    Args:
        cli: qmd CLI runner.
        extra_ca: Extra PEM bundle for Node, or ``None``.
        stall_timeout_s: Maximum silence before aborting.
        on_output: Receives output chunks.

    Raises:
        ModelDownloadError: If the pull stalls or exits non-zero.
    """
    process = subprocess.Popen(
        [cli.executable, "pull", "--progress"],
        cwd=cli.layout.state,
        env=build_qmd_env(cli.layout.state, allow_downloads=True, extra_ca=extra_ca),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert process.stdout is not None  # set by stdout=PIPE
    chunks: queue.Queue[bytes] = queue.Queue()
    reader = threading.Thread(target=_pump, args=(process.stdout, chunks), daemon=True)
    reader.start()
    output: list[str] = []
    seen: set[str] = set()
    last_progress = time.monotonic()
    while True:
        try:
            chunk = chunks.get(timeout=max(0.0, last_progress + stall_timeout_s - time.monotonic()))
        except queue.Empty:
            process.kill()
            process.wait()
            raise ModelDownloadError(
                f"qmd pull showed no progress for {stall_timeout_s:.0f} s and was stopped.",
                is_certificate_problem=True,
            ) from None
        if not chunk:
            break
        text = chunk.decode("utf-8", "replace")
        output.append(text)
        new_lines = set(extract_progress_lines(text)) - seen
        if new_lines:
            seen |= new_lines
            last_progress = time.monotonic()
        if on_output is not None:
            on_output(text)
    code = process.wait()
    if code != 0:
        tail = "".join(output)[-800:]
        raise ModelDownloadError(
            f"qmd pull exited with {code}: {tail}",
            is_certificate_problem=any(marker in tail for marker in _CERT_MARKERS),
        )


def extract_progress_lines(text: str) -> list[str]:
    """Return the text lines of a chunk of progress output, without spinner noise. Pure.

    Args:
        text: Raw terminal output (may contain ANSI escapes and spinner glyphs).

    Returns:
        Non-empty lines with escapes, spinner glyphs and extra whitespace removed.
    """
    cleaned = _SPINNER_GLYPHS.sub("", _ANSI_ESCAPE.sub("\n", text))
    lines = (" ".join(line.split()) for line in re.split(r"[\r\n]", cleaned))
    return [line for line in lines if line]


def _pump(stream: IO[bytes], chunks: queue.Queue[bytes]) -> None:
    """Copy a child's output into a queue; an empty chunk marks the end.

    Args:
        stream: The child's stdout.
        chunks: Destination queue.
    """
    while True:
        chunk = stream.read1(_READ_CHUNK)  # type: ignore[attr-defined]
        chunks.put(chunk)
        if not chunk:
            return
