"""How minime runs git: isolated from the user's git configuration and environment.

The store is minime's own repository, so nothing from outside may change what a
git command does there. The user's global and system config are not read (they
could require signing, set ``init.templateDir`` with hooks, or run a program via
``core.fsmonitor``), ``GIT_*`` variables are dropped (``GIT_DIR`` or
``GIT_WORK_TREE`` would point git at another folder), hooks are off, and the
identity is fixed. Every git call in minime goes through ``git_command`` and
``git_env``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

GIT_SAFETY_ARGS = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "user.name=minime",
    "-c",
    "user.email=minime@localhost",
    "-c",
    "core.quotepath=false",
)
"""Settings passed on every git call, ahead of the subcommand."""
_KEPT_GIT_VARIABLES = frozenset({"GIT_TERMINAL_PROMPT"})


def git_command(repo: Path, *args: str) -> list[str]:
    """Return the argv for a hardened git call in ``repo``.

    Args:
        repo: The repository's working directory.
        *args: The subcommand and its arguments.

    Returns:
        The full command.
    """
    return ["git", "-C", str(repo), *GIT_SAFETY_ARGS, *args]


def git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment in which git reads no user or system configuration.

    Args:
        base: The environment to start from; the current one when omitted.

    Returns:
        The environment: ``GIT_*`` variables removed, global and system config
        pointed at ``/dev/null``, and terminal prompts off.
    """
    source = os.environ if base is None else base
    env = {
        key: value
        for key, value in source.items()
        if not key.startswith("GIT_") or key in _KEPT_GIT_VARIABLES
    }
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env
