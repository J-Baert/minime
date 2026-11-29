"""git isolation: no user config, no GIT_* redirection, hooks off."""

from __future__ import annotations

import os
from pathlib import Path

from minime.git_safety import git_command, git_env


def test_git_env_drops_git_variables_and_user_config() -> None:
    env = git_env(
        {"PATH": "/usr/bin", "GIT_DIR": "/tmp/x", "GIT_WORK_TREE": "/", "GIT_CONFIG_GLOBAL": "/g"}
    )

    assert env == {
        "PATH": "/usr/bin",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def test_git_command_puts_safety_settings_before_the_subcommand() -> None:
    command = git_command(Path("/repo"), "commit", "-m", "x")

    assert command[:3] == ["git", "-C", "/repo"]
    assert "core.hooksPath=/dev/null" in command
    assert "core.fsmonitor=false" in command
    assert command[-3:] == ["commit", "-m", "x"]
