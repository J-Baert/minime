"""Command-line shell: parses arguments, talks to the user, maps errors to exit codes."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from minime.cloud import detect_cloud_sync, read_icloud_synced_folders
from minime.errors import MinimeError
from minime.init import InitResult, initialize_root
from minime.paths import DEFAULT_ROOT

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ABORTED = 2


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``minime`` command.

    Args:
        argv: Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.command is None:
        parser.print_help()
        return EXIT_OK
    try:
        return int(args.handler(args))
    except MinimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with one sub-command per action.

    Returns:
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="minime",
        description="Your personal knowledge layer: a local MCP server for skills and knowledge.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('minime')}")
    parser.add_argument("-v", "--verbose", action="store_true", help="log debug output")
    commands = parser.add_subparsers(dest="command", title="commands")

    init = commands.add_parser(
        "init",
        help="create the minime data folder",
        description="Create the minime data folder (mirror/, store/, state/, config.yaml). "
        "Safe to re-run: existing config and store are kept.",
    )
    init.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help=f"location of the data folder (default: {DEFAULT_ROOT})",
    )
    init.add_argument(
        "--yes",
        action="store_true",
        help="do not ask for confirmation, e.g. for a cloud-synced location",
    )
    init.set_defaults(handler=_run_init)
    return parser


def _run_init(args: argparse.Namespace) -> int:
    """Handle ``minime init``.

    Args:
        args: Parsed arguments with ``root`` and ``yes``.

    Returns:
        The exit code.
    """
    home = Path.home().resolve()
    root = args.root.expanduser().resolve()
    provider = detect_cloud_sync(
        root, home=home, icloud_synced_folders=read_icloud_synced_folders()
    )
    if provider is not None and not _confirm_cloud_location(root, provider, assume_yes=args.yes):
        print("Aborted: nothing was created.", file=sys.stderr)
        return EXIT_ABORTED
    result = initialize_root(root, home=home)
    _report_init(result)
    return EXIT_OK


def _confirm_cloud_location(root: Path, provider: str, *, assume_yes: bool) -> bool:
    """Warn that ``root`` is cloud-synced and ask whether to continue.

    Args:
        root: The resolved data folder location.
        provider: Name of the sync service that covers it.
        assume_yes: Whether ``--yes`` was given.

    Returns:
        Whether to go ahead.
    """
    print(
        f"WARNING: {root} is synced by {provider}. Your notes, mirror and search index "
        "would leave this machine. Choose a local folder with --root to avoid this.",
        file=sys.stderr,
    )
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Refusing without --yes in a non-interactive session.", file=sys.stderr)
        return False
    return input("Continue anyway? [y/N] ").strip().lower() in {"y", "yes"}


def _report_init(result: InitResult) -> None:
    """Tell the user what ``init`` did.

    Args:
        result: Outcome of ``initialize_root``.
    """
    layout = result.layout
    if not result.created:
        print(f"minime data folder already set up at {layout.root}")
        return
    verb = "Repaired" if result.was_initialized else "Created"
    print(f"{verb} minime data folder at {layout.root}")
    for path in result.created:
        if path == layout.root:
            continue
        print(f"  + {path.relative_to(layout.root)}")
