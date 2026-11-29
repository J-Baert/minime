"""``minime doctor``: check that minime has what it needs, and say how to fix what is missing.

Each check is ``ok``, ``warn`` (minime works, but something is missing or worth
knowing) or ``fail`` (minime cannot work until it is fixed). The tools it calls
(``which``, version lookups, the health probe) are injectable for tests.
"""

from __future__ import annotations

import shutil
import subprocess
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from minime.cloud import detect_cloud_sync, read_icloud_synced_folders
from minime.config import Config, load_config
from minime.errors import ConfigError
from minime.models import are_models_ready, check_models, find_model_cache_dir
from minime.paths import build_layout, is_private
from minime.qmd import read_index_config

QMD_TESTED_VERSION = "2.9"
"""The qmd minor version minime was built and tested against."""
_VERSION_TIMEOUT_S = 10

Level = Literal["ok", "warn", "fail"]


@dataclass(frozen=True, slots=True)
class Check:
    """The outcome of one check.

    Attributes:
        name: What was checked.
        level: ``ok``, ``warn`` or ``fail``.
        detail: What was found.
        fix: What to do about it; empty when nothing needs doing.
    """

    name: str
    level: Level
    detail: str
    fix: str = ""


@dataclass(frozen=True, slots=True)
class Probes:
    """The outside world, as the checks see it (replaced in tests).

    Attributes:
        which: Finds an executable on ``PATH``.
        version_of: Returns the first line of ``<exe> --version``, or ``""``.
        is_up: Returns whether ``http://127.0.0.1:<port>/health`` answers.
    """

    which: Callable[[str], str | None]
    version_of: Callable[[str], str]
    is_up: Callable[[int], bool]


def run_checks(
    root: Path, *, home: Path, probes: Probes | None = None, model_cache_dir: Path | None = None
) -> list[Check]:
    """Run every check for the data folder at ``root``.

    Args:
        root: Location of the data folder.
        home: The user's home folder (for the cloud-sync check).
        probes: Tool lookups; the real ones when omitted.
        model_cache_dir: qmd's model cache; the default location when omitted.

    Returns:
        The checks, in a fixed order.
    """
    tools = probes or Probes(which=shutil.which, version_of=_version_of, is_up=_is_up)
    checks = [_check_git(tools), _check_qmd(tools)]
    layout = build_layout(root)
    try:
        config = load_config(layout.config_file) if layout.config_file.is_file() else None
    except ConfigError as exc:
        return [*checks, Check("data folder", "fail", str(exc), "Fix config.yaml by hand.")]
    if config is None:
        fix = f"Run `minime init --root {root}`."
        return [*checks, Check("data folder", "fail", f"No minime data folder at {root}.", fix)]
    checks.append(_check_data_folder(layout.root))
    checks.append(_check_cloud(layout.root, home=home))
    index = read_index_config(layout)
    if index is None:
        checks.append(
            Check(
                "search index",
                "warn",
                "Not created yet.",
                "It is created by `minime serve` (or `minime setup-models`).",
            )
        )
    else:
        checks.append(Check("search index", "ok", str(layout.state / ".qmd")))
        checks.append(
            _check_models(index.models, cache_dir=model_cache_dir or find_model_cache_dir())
        )
    checks.append(_check_serve(config, tools))
    checks.append(_check_external_services(config))
    claude_agents = _check_claude_agents(layout.agents, home=home)
    if claude_agents is not None:
        checks.append(claude_agents)
    return checks


def has_failures(checks: Sequence[Check]) -> bool:
    """Return whether any check failed.

    Args:
        checks: The checks.

    Returns:
        Whether at least one is ``fail``.
    """
    return any(check.level == "fail" for check in checks)


def _check_git(tools: Probes) -> Check:
    """Check that git is installed (the store is a git repository).

    Args:
        tools: Tool lookups.

    Returns:
        The check.
    """
    executable = tools.which("git")
    if executable is None:
        return Check("git", "fail", "Not found on PATH.", "Install it: `xcode-select --install`.")
    return Check("git", "ok", tools.version_of(executable) or executable)


def _check_qmd(tools: Probes) -> Check:
    """Check that qmd is installed, and warn when its version differs from the tested one.

    Args:
        tools: Tool lookups.

    Returns:
        The check.
    """
    executable = tools.which("qmd")
    if executable is None:
        return Check(
            "qmd", "fail", "Not found on PATH.", "Install it: `npm install -g @tobilu/qmd@2.9`."
        )
    found = tools.version_of(executable)
    version = found.split()[1] if len(found.split()) > 1 else ""
    if not version.startswith(f"{QMD_TESTED_VERSION}."):
        return Check(
            "qmd",
            "warn",
            f"{found or 'unknown version'} (minime was tested with {QMD_TESTED_VERSION}.x)",
            f"If search misbehaves: `npm install -g @tobilu/qmd@{QMD_TESTED_VERSION}`.",
        )
    return Check("qmd", "ok", found)


def _check_data_folder(root: Path) -> Check:
    """Check that only the owner can open the data folder.

    Args:
        root: The data folder.

    Returns:
        The check.
    """
    if is_private(root):
        return Check("data folder", "ok", f"{root} (owner only)")
    mode = oct(root.stat().st_mode & 0o777)[2:]
    return Check(
        "data folder",
        "warn",
        f"{root} has mode {mode}: other users of this Mac can read your mirror, notes and logs.",
        f"Run `chmod 700 {root}` (or `minime init`, which repairs it).",
    )


def _check_cloud(root: Path, *, home: Path) -> Check:
    """Warn when the data folder is synced to a cloud service.

    Args:
        root: The data folder.
        home: The user's home folder.

    Returns:
        The check.
    """
    provider = detect_cloud_sync(
        root, home=home, icloud_synced_folders=read_icloud_synced_folders()
    )
    if provider is None:
        return Check("cloud sync", "ok", "The data folder is not in a synced location.")
    return Check(
        "cloud sync",
        "warn",
        f"The data folder is synced by {provider}: notes, mirror and index leave this machine.",
        "Move it: run `minime init --root <local folder>` and add the sources again.",
    )


def _check_models(models: dict[str, str], *, cache_dir: Path) -> Check:
    """Check that the search models are local and downloaded.

    Args:
        models: Role to model URI, from the index config.
        cache_dir: qmd's model cache.

    Returns:
        The check.
    """
    statuses = check_models(models, cache_dir=cache_dir)
    remote = [s.uri for s in statuses if s.uri and not s.is_local]
    if remote:
        return Check(
            "search models",
            "warn",
            f"Remote model(s) configured: {', '.join(remote)}. "
            "Queries or content leave this machine.",
            "Use local hf: models in state/.qmd/index.yml.",
        )
    if not are_models_ready(statuses):
        missing = ", ".join(s.role for s in statuses if not s.is_downloaded)
        return Check(
            "search models",
            "warn",
            f"Not downloaded ({missing}): only keyword search works.",
            "Run `minime setup-models` (one time, about 2 GB).",
        )
    return Check("search models", "ok", "Downloaded; search runs offline.")


def _check_serve(config: Config, tools: Probes) -> Check:
    """Report on ``minime serve``: running or not.

    Args:
        config: The parsed config.
        tools: Tool lookups.

    Returns:
        The check.
    """
    port = config.server.port
    if tools.is_up(port):
        return Check("minime serve", "ok", f"Running on http://127.0.0.1:{port}/mcp/<profile>.")
    return Check(
        "minime serve",
        "warn",
        f"Not running on port {port}: Claude cannot reach minime and the watcher is off.",
        "Start it: `minime serve` (see the README for starting it at login).",
    )


def _check_external_services(config: Config) -> Check:
    """Report which external services are switched on.

    Args:
        config: The parsed config.

    Returns:
        The check.
    """
    enabled = config.external_services.enabled
    if not enabled:
        return Check("external services", "ok", "All off: no content leaves this machine.")
    return Check(
        "external services",
        "warn",
        f"Switched on: {', '.join(enabled)}. Affected files are sent to that service.",
        "Turn them off under external_services in config.yaml if that was not intended.",
    )


def _check_claude_agents(agents: Path, *, home: Path) -> Check | None:
    """Report whether Claude Code loads minime's agents (a link in ``~/.claude/agents/``).

    Only reads: minime never creates the link itself (principle 2).

    Args:
        agents: minime's agent folder (``store/agents``).
        home: The user's home folder.

    Returns:
        The check, or ``None`` when Claude Code is not set up for this user.
    """
    claude_dir = home / ".claude"
    if not claude_dir.is_dir():
        return None
    target = agents.resolve()
    folder = claude_dir / "agents"
    linked = folder.is_dir() and (
        folder.resolve() == target
        or any(e.is_symlink() and e.resolve() == target for e in folder.iterdir())
    )
    if linked:
        return Check(
            "claude code agents", "ok", "Linked: minime's agents are Claude Code subagents."
        )
    return Check(
        "claude code agents",
        "warn",
        "Not linked: Claude Code does not offer minime's agents as subagents "
        "(they are still available through list_agents).",
        f"Link them: `mkdir -p ~/.claude/agents && ln -s {agents} ~/.claude/agents/minime`.",
    )


def _version_of(executable: str) -> str:
    """Return the first line of ``<executable> --version``.

    Args:
        executable: Path of the program.

    Returns:
        The version line, or ``""`` if it cannot be determined.
    """
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=_VERSION_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = (completed.stdout or completed.stderr).strip().splitlines()
    return lines[0] if lines else ""


def _is_up(port: int) -> bool:
    """Return whether ``minime serve`` answers its health check (proxies ignored).

    Args:
        port: minime's port on ``127.0.0.1``.

    Returns:
        Whether it answered with HTTP 200.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return bool(response.status == 200)
    except OSError:
        return False
