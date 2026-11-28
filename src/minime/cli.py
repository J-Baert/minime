"""Command-line shell: parses arguments, talks to the user, maps errors to exit codes."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from minime.cloud import detect_cloud_sync, read_icloud_synced_folders
from minime.config import Config, load_config, write_config
from minime.errors import ConfigError, MinimeError
from minime.ingest.pipeline import IngestReport, SourceReport, forget_source, run_ingest
from minime.init import InitResult, initialize_root
from minime.paths import DEFAULT_ROOT, DataLayout, build_layout
from minime.sources import add_source, build_source, remove_source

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

    root_option = argparse.ArgumentParser(add_help=False)
    root_option.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help=f"location of the data folder (default: {DEFAULT_ROOT})",
    )

    init = commands.add_parser(
        "init",
        parents=[root_option],
        help="create the minime data folder",
        description="Create the minime data folder (mirror/, store/, state/, config.yaml). "
        "Safe to re-run: existing config and store are kept.",
    )
    init.add_argument(
        "--yes",
        action="store_true",
        help="do not ask for confirmation, e.g. for a cloud-synced location",
    )
    init.set_defaults(handler=_run_init)

    ingest = commands.add_parser(
        "ingest",
        parents=[root_option],
        help="mirror the configured source folders",
        description="Convert new and changed files in the source folders to the mirror, and "
        "remove the mirror copies of deleted files. Unchanged files are skipped. "
        "Original files are only read.",
    )
    ingest.add_argument(
        "--source", action="append", default=[], metavar="NAME", help="only this source"
    )
    ingest.add_argument("--force", action="store_true", help="convert every file again")
    ingest.set_defaults(handler=_run_ingest)

    _add_source_commands(commands, root_option)
    return parser


def _add_source_commands(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    root_option: argparse.ArgumentParser,
) -> None:
    """Add the ``source add|list|remove`` sub-commands.

    Args:
        commands: The top-level sub-command registry.
        root_option: Parent parser that contributes ``--root``.
    """
    source = commands.add_parser(
        "source", help="manage source folders", description="Manage the source folders."
    )
    actions = source.add_subparsers(dest="source_command", title="actions", required=True)

    add = actions.add_parser(
        "add",
        parents=[root_option],
        help="register a folder to mirror (read-only)",
        description="Register a folder to mirror. minime only ever reads it. "
        "Run `minime ingest` afterwards.",
    )
    add.add_argument("folder", type=Path, help="folder to mirror")
    add.add_argument("--name", help="source name (default: derived from the folder name)")
    add.add_argument(
        "--include", action="append", default=[], metavar="GLOB", help="only matching files"
    )
    add.add_argument(
        "--exclude", action="append", default=[], metavar="GLOB", help="skip matching files"
    )
    add.set_defaults(handler=_run_source_add)

    list_ = actions.add_parser("list", parents=[root_option], help="list source folders")
    list_.set_defaults(handler=_run_source_list)

    remove = actions.add_parser(
        "remove",
        parents=[root_option],
        help="stop mirroring a folder",
        description="Unregister a source and delete its mirror copies. "
        "The original folder is not touched.",
    )
    remove.add_argument("name", help="source name")
    remove.set_defaults(handler=_run_source_remove)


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


def _run_ingest(args: argparse.Namespace) -> int:
    """Handle ``minime ingest``.

    Args:
        args: Parsed arguments with ``root``, ``source`` and ``force``.

    Returns:
        The exit code.
    """
    layout, config = _open_data_folder(args.root)
    if not config.sources:
        print("No sources configured. Add one with `minime source add <folder>`.")
        return EXIT_OK
    report = run_ingest(layout, config, only=args.source, force=args.force)
    _report_ingest(report)
    return EXIT_OK


def _run_source_add(args: argparse.Namespace) -> int:
    """Handle ``minime source add``.

    Args:
        args: Parsed arguments with ``root``, ``folder``, ``name``, ``include``, ``exclude``.

    Returns:
        The exit code.
    """
    layout, config = _open_data_folder(args.root)
    source = build_source(
        args.folder,
        layout=layout,
        taken_names={existing.name for existing in config.sources},
        name=args.name,
        include=args.include,
        exclude=args.exclude,
    )
    write_config(add_source(config, source), layout=layout)
    print(f"Added source {source.name!r}: {source.path} (read-only)")
    print("Run `minime ingest` to mirror it.")
    return EXIT_OK


def _run_source_list(args: argparse.Namespace) -> int:
    """Handle ``minime source list``.

    Args:
        args: Parsed arguments with ``root``.

    Returns:
        The exit code.
    """
    _, config = _open_data_folder(args.root)
    if not config.sources:
        print("No sources configured.")
    for source in config.sources:
        filters = "".join(
            [
                f" include={list(source.include)}" if source.include else "",
                f" exclude={list(source.exclude)}" if source.exclude else "",
            ]
        )
        print(f"{source.name}\t{source.path}{filters}")
    return EXIT_OK


def _run_source_remove(args: argparse.Namespace) -> int:
    """Handle ``minime source remove``.

    Args:
        args: Parsed arguments with ``root`` and ``name``.

    Returns:
        The exit code.
    """
    layout, config = _open_data_folder(args.root)
    write_config(remove_source(config, args.name), layout=layout)
    forget_source(layout, args.name)
    print(f"Removed source {args.name!r} and its mirror copies. The original folder is untouched.")
    return EXIT_OK


def _open_data_folder(root: Path) -> tuple[DataLayout, Config]:
    """Locate an initialised data folder and load its config.

    Args:
        root: Location of the data folder.

    Returns:
        The layout and the parsed config.

    Raises:
        ConfigError: If there is no minime data folder at ``root``.
    """
    layout = build_layout(root)
    if not layout.config_file.is_file():
        raise ConfigError(f"No minime data folder at {str(layout.root)!r}; run `minime init`.")
    return layout, load_config(layout.config_file)


def _report_ingest(report: IngestReport) -> None:
    """Tell the user what an ingest run did.

    Args:
        report: Outcome of ``run_ingest``.
    """
    for name in report.removed_sources:
        print(f"{name}: no longer configured, mirror removed")
    for source in report.sources:
        print(_summarise_source(source))
        for outcome in source.outcomes:
            if outcome.status in {"failed", "skipped"}:
                print(f"  {outcome.status:8} {outcome.rel_path}: {outcome.note}")


def _summarise_source(source: SourceReport) -> str:
    """Return a one-line summary of one source's ingest.

    Args:
        source: The source's report.

    Returns:
        The summary line.
    """
    if not source.available:
        return f"{source.name}: folder not found, mirror kept as it was"
    converted = source.count("converted")
    detail = ", ".join(
        f"{n} {status}"
        for status in ("ok", "empty", "failed", "skipped")
        if (n := source.count("converted", status))
    )
    parts = [
        f"{converted} converted" + (f" ({detail})" if detail else ""),
        f"{source.count('refreshed')} refreshed",
        f"{source.count('deleted')} deleted",
        f"{source.n_unchanged} unchanged",
    ]
    return f"{source.name}: " + ", ".join(parts)
