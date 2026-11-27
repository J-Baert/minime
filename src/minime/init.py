"""Create (or repair) a minime data folder: directories, ``config.yaml`` and the git store."""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from minime.config import Config, dump_config
from minime.errors import InitError
from minime.paths import DataLayout, build_layout, resolve_inside

logger = logging.getLogger(__name__)

_GIT_IDENTITY = ("-c", "user.name=minime", "-c", "user.email=minime@localhost")
_GIT_NO_SIGNING = ("-c", "commit.gpgsign=false")
_GIT_TIMEOUT_S = 30
_STORE_GITIGNORE = ".DS_Store\n"


@dataclass(frozen=True, slots=True)
class InitResult:
    """What ``initialize_root`` did.

    Attributes:
        layout: The data folder's layout.
        created: Paths that did not exist before, in creation order.
        was_initialized: Whether the folder already held a minime config.
    """

    layout: DataLayout
    created: tuple[Path, ...]
    was_initialized: bool


def initialize_root(root: Path, *, home: Path) -> InitResult:
    """Create the data folder at ``root``, or fill in whatever is missing from it.

    Running it twice is safe: an existing ``config.yaml`` and git store are kept as
    they are. Every path it writes is checked by the path guard first.

    Args:
        root: Requested location of the data folder.
        home: The user's home directory; the data folder may not be it or contain it.

    Returns:
        The layout plus a record of what was created.

    Raises:
        InitError: If ``root`` is unsafe (home, an ancestor of home, a file, or a
            non-empty folder that is not a minime data folder) or git fails.
    """
    layout = build_layout(root)
    _check_root_is_safe(layout, home=home.expanduser().resolve())
    was_initialized = layout.config_file.is_file()

    created = [*_create_directories(layout), *_write_default_config(layout)]
    created += _initialize_store_repo(layout)
    logger.info(
        "Init root=%s created=%d was_initialized=%s", layout.root, len(created), was_initialized
    )
    return InitResult(layout=layout, created=tuple(created), was_initialized=was_initialized)


def _check_root_is_safe(layout: DataLayout, *, home: Path) -> None:
    """Refuse locations where creating a data folder could mix with user files.

    Args:
        layout: Layout of the requested data folder.
        home: Resolved home directory.

    Raises:
        InitError: If the location is home, above home, a file, or a foreign folder.
    """
    root = layout.root
    if home.is_relative_to(root):
        raise InitError(
            f"Data folder must be a dedicated folder below your home, got {str(root)!r}."
        )
    if root.exists() and not root.is_dir():
        raise InitError(f"Data folder {str(root)!r} exists and is not a folder.")
    if root.is_dir() and any(root.iterdir()) and not layout.config_file.is_file():
        raise InitError(
            f"Folder {str(root)!r} is not empty and has no {layout.config_file.name}; "
            "choose an empty or new folder so minime never mixes with your own files."
        )


def _create_directories(layout: DataLayout) -> list[Path]:
    """Create every layout directory that is missing.

    Args:
        layout: The data folder's layout.

    Returns:
        The directories that were newly created.
    """
    created = []
    for directory in layout.directories:
        target = resolve_inside(directory, root=layout.root)
        if not target.is_dir():
            target.mkdir(parents=True)
            created.append(target)
    return created


def _write_default_config(layout: DataLayout) -> list[Path]:
    """Write a default ``config.yaml`` unless one already exists.

    Args:
        layout: The data folder's layout.

    Returns:
        The config path if it was written, else an empty list.
    """
    target = resolve_inside(layout.config_file, root=layout.root)
    if target.exists():
        return []
    target.write_text(dump_config(Config()), encoding="utf-8")
    return [target]


def _initialize_store_repo(layout: DataLayout) -> list[Path]:
    """Turn ``store/`` into a git repository with one initial commit, if it is not one yet.

    The identity and signing settings are passed per command so the user's global git
    config (e.g. mandatory signing) can neither block nor leak into the store.

    Args:
        layout: The data folder's layout.

    Returns:
        The ``.git`` directory if it was created, else an empty list.
    """
    store = resolve_inside(layout.store, root=layout.root)
    git_dir = store / ".git"
    if git_dir.exists():
        return []
    gitignore = resolve_inside(store / ".gitignore", root=layout.root)
    gitignore.write_text(_STORE_GITIGNORE, encoding="utf-8")
    _run_git(store, "init", "--quiet", "--initial-branch=main")
    _run_git(store, "add", ".gitignore")
    _run_git(
        store,
        *_GIT_IDENTITY,
        *_GIT_NO_SIGNING,
        "commit",
        "--quiet",
        "-m",
        "minime: initialize store",
    )
    return [git_dir]


def _run_git(repo: Path, *args: str) -> None:
    """Run one git command inside ``repo``.

    Args:
        repo: Working directory of the repository.
        *args: Arguments after ``git``.

    Raises:
        InitError: If git is missing, times out, or exits non-zero.
    """
    command = ["git", "-C", str(repo), *args]
    try:
        subprocess.run(command, capture_output=True, text=True, check=True, timeout=_GIT_TIMEOUT_S)
    except FileNotFoundError as exc:
        raise InitError("git is not installed or not on PATH; minime needs it.") from exc
    except subprocess.CalledProcessError as exc:
        raise InitError(
            f"git {' '.join(args)!r} failed in {str(repo)!r}: {exc.stderr.strip()}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise InitError(f"git {' '.join(args)!r} timed out in {str(repo)!r}.") from exc
