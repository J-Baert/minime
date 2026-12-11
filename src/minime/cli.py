"""Command-line shell: parses arguments, talks to the user, maps errors to exit codes."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from minime.agents import install_builtin_agents
from minime.cloud import detect_cloud_sync, read_icloud_synced_folders
from minime.config import Config, load_config, write_config
from minime.docindex.store import DocIndex
from minime.doctor import has_failures, run_checks
from minime.errors import ConfigError, MinimeError, ModelDownloadError, QmdError
from minime.gitstore import GitStore
from minime.ingest.pipeline import IngestReport, SourceReport, forget_source, run_ingest
from minime.init import InitResult, initialize_root
from minime.jobs import JobRunner
from minime.paths import DEFAULT_ROOT, PRIVATE_UMASK, DataLayout, build_layout
from minime.qmd import QmdCli, read_index_config
from minime.qmd_search import QmdSearchProcess
from minime.routines import install_routines
from minime.search import SearchMode
from minime.serve import run_serve
from minime.service import Minime
from minime.setup_models import export_system_certificates, setup_models
from minime.shim import check_daemon, is_serve_running, run_shim
from minime.sources import add_source, build_source, remove_source

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ABORTED = 2
EXIT_INTERNAL = 70
"""``EX_SOFTWARE`` from sysexits.h: an internal error (a bug)."""
EXIT_INTERRUPTED = 130


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``minime`` command.

    Args:
        argv: Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    os.umask(PRIVATE_UMASK)  # everything minime and its qmd/git children create is owner-only
    parser = _build_parser()
    args = parser.parse_args(argv)
    default_level = logging.INFO if args.command == "serve" else logging.WARNING
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else default_level,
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
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as exc:  # shell boundary: a bug, not a user error
        if args.verbose:
            raise
        print(
            f"internal error: {type(exc).__name__}: {exc}\n"
            "This is a bug in minime. Run the command again with -v for the full traceback.",
            file=sys.stderr,
        )
        return EXIT_INTERNAL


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
        description="Create the minime data folder (store/, state/, config.yaml). "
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
        help="index the configured source folders",
        description="Index new and changed files in the source folders and forget deleted "
        "ones. Files are converted in memory; no copy of their text is kept. Unchanged files "
        "are skipped. Original files are only read.",
    )
    ingest.add_argument(
        "--source", action="append", default=[], metavar="NAME", help="only this source"
    )
    ingest.add_argument("--force", action="store_true", help="convert every file again")
    ingest.set_defaults(handler=_run_ingest)

    check = commands.add_parser(
        "check",
        parents=[root_option],
        help="remove index entries whose original is gone or unreadable",
        description="Probe every indexed original without reading it. Entries whose original "
        "was deleted, moved or cannot be read are removed. A source whose whole folder is "
        "missing (unmounted drive, OneDrive signed out) is only reported; check it, then use "
        "--prune-offline to remove its entries.",
    )
    check.add_argument("--source", metavar="NAME", help="only this source")
    check.add_argument(
        "--prune-offline",
        action="store_true",
        help="also remove the entries of sources whose folder is missing",
    )
    check.set_defaults(handler=_run_check)

    _add_source_commands(commands, root_option)
    _add_service_commands(commands, root_option)
    return parser


def _add_service_commands(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    root_option: argparse.ArgumentParser,
) -> None:
    """Add ``serve``, ``mcp``, ``setup-models``, ``status`` and ``search``.

    Args:
        commands: The top-level sub-command registry.
        root_option: Parent parser that contributes ``--root``.
    """
    serve = commands.add_parser(
        "serve",
        parents=[root_option],
        help="run the minime daemon (MCP over HTTP on 127.0.0.1)",
        description="Run minime in the foreground: the qmd search daemon, background jobs "
        "and MCP over HTTP at http://127.0.0.1:<server.port>/mcp/<profile>.",
    )
    serve.set_defaults(handler=_run_serve)

    shim = commands.add_parser(
        "mcp",
        parents=[root_option],
        help="stdio MCP shim that forwards to `minime serve`",
        description="Speak MCP on stdin/stdout for clients that only launch stdio servers. "
        "Every call is forwarded to the running `minime serve`.",
    )
    shim.add_argument("--profile", default="claude", help="client profile (default: claude)")
    shim.set_defaults(handler=_run_shim)

    models = commands.add_parser(
        "setup-models",
        parents=[root_option],
        help="download the local search models (one-time, ~2 GB)",
        description="Download qmd's three local search models from Hugging Face. No file "
        "content is sent. The download is logged in state/external-calls.log.",
    )
    models.add_argument(
        "--trust-system-certificates",
        action="store_true",
        help="if the download stalls, export the certificates the Mac trusts system-wide "
        "and retry (for TLS-inspecting networks); never disables certificate checks",
    )
    models.set_defaults(handler=_run_setup_models)

    status = commands.add_parser("status", parents=[root_option], help="show minime's status")
    status.set_defaults(handler=_run_status)

    doctor = commands.add_parser(
        "doctor",
        parents=[root_option],
        help="check that everything minime needs is in place",
        description="Check git, qmd, the data folder, the search models and the daemon, "
        "and say how to fix what is missing. Exits with 1 if something blocks minime.",
    )
    doctor.set_defaults(handler=_run_doctor)

    search = commands.add_parser("search", parents=[root_option], help="search from the shell")
    search.add_argument("query", help="what to look for")
    search.add_argument(
        "--mode", choices=["keyword", "semantic", "hybrid"], default="hybrid", help="search mode"
    )
    search.add_argument(
        "--collection", required=True, choices=["documents", "notes", "skills"], help="collection"
    )
    search.add_argument("-n", "--limit", type=int, default=10, help="maximum results")
    search.set_defaults(handler=_run_search)

    history = commands.add_parser(
        "history", parents=[root_option], help="list changes to notes and skills"
    )
    history.add_argument("path", nargs="?", help="only changes to this path, e.g. notes/a.md")
    history.add_argument("-n", "--limit", type=int, default=20, help="maximum changes")
    history.set_defaults(handler=_run_history)

    revert = commands.add_parser(
        "revert", parents=[root_option], help="undo one change by its change id"
    )
    revert.add_argument("change_id", help="change id from `minime history`")
    revert.add_argument("--reason", default="", help="why the change is undone")
    revert.set_defaults(handler=_run_revert)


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
        help="register a folder to index (read-only)",
        description="Register a folder to index. minime only ever reads it. "
        "Run `minime ingest` afterwards.",
    )
    add.add_argument("folder", type=Path, help="folder to index")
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
        help="stop indexing a folder",
        description="Unregister a source and delete its index entries. "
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
    store = GitStore(result.layout)
    installed = install_routines(result.layout, store)
    if installed:
        print(f"Installed built-in routines (as skills): {', '.join(installed)}")
    agents = install_builtin_agents(result.layout, store)
    if agents:
        print(f"Installed built-in agents: {', '.join(agents)}")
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
        f"WARNING: {root} is synced by {provider}. Your notes and search index "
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
    qmd = QmdCli(layout) if read_index_config(layout) is not None else None
    service = Minime(layout, jobs=JobRunner(inline=True), qmd=qmd)
    report = run_ingest(
        layout,
        config,
        index=service.index,
        only=args.source,
        force=args.force,
        embedder=service.embedder(),
    )
    _report_ingest(report)
    print(service.reindex_now())
    return EXIT_OK


def _run_check(args: argparse.Namespace) -> int:
    """Handle ``minime check``.

    Args:
        args: Parsed arguments with ``root``, ``source`` and ``prune_offline``.

    Returns:
        The exit code: 0, or 1 when a source is offline and was kept.
    """
    layout, _ = _open_data_folder(args.root)
    service = Minime(layout, jobs=JobRunner(inline=True))
    report = service.check_now(args.source, prune_offline=args.prune_offline)
    for name, count in report.unconfigured_removed:
        print(f"{name}: no longer configured, {count} entries removed")
    for source in report.sources:
        if source.offline:
            if source.offline_pruned:
                print(f"{source.name}: folder missing, {source.checked} entries removed")
            else:
                print(
                    f"{source.name}: FOLDER MISSING, {source.checked} entries kept. Check the "
                    "folder (drive, OneDrive sign-in); if it is gone for good, run "
                    f"`minime check --source {source.name} --prune-offline`."
                )
            continue
        print(
            f"{source.name}: {source.checked} checked, {len(source.removed)} removed, "
            f"{len(source.changed)} changed, {len(source.cloud_only)} cloud-only"
        )
        for rel_path, reason in source.removed:
            print(f"  removed  {rel_path} ({reason})")
    if report.needs_ingest:
        print(f"Changed originals: run `minime ingest` ({', '.join(report.needs_ingest)}).")
    return EXIT_ERROR if report.offline else EXIT_OK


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
    print("Run `minime ingest` to index it.")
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
    index = DocIndex(layout.doc_index_file, root=layout.state)
    forget_source(index, args.name)
    index.close()
    print(f"Removed source {args.name!r} and its index entries. The original folder is untouched.")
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
        print(f"{name}: no longer configured, index entries removed")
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
        return f"{source.name}: folder not found, index kept as it was"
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


def _run_serve(args: argparse.Namespace) -> int:
    """Handle ``minime serve``.

    Args:
        args: Parsed arguments with ``root``.

    Returns:
        The exit code.
    """
    _open_data_folder(args.root)
    run_serve(args.root)
    return EXIT_OK


def _run_shim(args: argparse.Namespace) -> int:
    """Handle ``minime mcp``.

    Args:
        args: Parsed arguments with ``root`` and ``profile``.

    Returns:
        The exit code.
    """
    _, config = _open_data_folder(args.root)
    if args.profile not in config.profiles:
        known = sorted(config.profiles)
        raise ConfigError(f"Unknown profile {args.profile!r}; config.yaml defines {known!r}.")
    check_daemon(config.server.port)
    asyncio.run(run_shim(port=config.server.port, profile=args.profile))
    return EXIT_OK


def _run_setup_models(args: argparse.Namespace) -> int:
    """Handle ``minime setup-models``.

    Args:
        args: Parsed arguments with ``root`` and ``trust_system_certificates``.

    Returns:
        The exit code.
    """
    layout, config = _open_data_folder(args.root)
    cli = QmdCli(layout)
    embed_model = config.search.embed_model
    print("Downloading the search models from Hugging Face (one time, about 2 GB).")
    print("No file content is sent; the download is logged in state/external-calls.log.")
    try:
        result = setup_models(cli, embed_model=embed_model, on_output=_echo)
    except ModelDownloadError as exc:
        if not exc.is_certificate_problem:
            raise
        print(f"\n{exc}", file=sys.stderr)
        print(_TLS_EXPLANATION, file=sys.stderr)
        if not (args.trust_system_certificates or _ask_yes("Export and retry?")):
            return EXIT_ABORTED
        print(f"Exported system certificates to {export_system_certificates(layout)}")
        result = setup_models(cli, embed_model=embed_model, on_output=_echo)
    if result.downloaded:
        print("\nModels downloaded. Search now runs fully offline.")
    else:
        print("Models already present; nothing downloaded.")
    return EXIT_OK


_TLS_EXPLANATION = """\
This usually means the network inspects HTTPS traffic with its own root certificate.
macOS trusts that certificate, but Node (which qmd uses) does not, so the download hangs.
minime can export the certificates your Mac already trusts system-wide (System keychain)
to state/system-ca.pem and let qmd trust them too. Certificate checking stays on."""


def _run_status(args: argparse.Namespace) -> int:
    """Handle ``minime status``.

    Args:
        args: Parsed arguments with ``root``.

    Returns:
        The exit code.
    """
    layout, config = _open_data_folder(args.root)
    service = Minime(layout, jobs=JobRunner(inline=True))
    status = service.status()
    status["search"]["serve_running"] = is_serve_running(config.server.port)
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return EXIT_OK


def _run_doctor(args: argparse.Namespace) -> int:
    """Handle ``minime doctor``.

    Args:
        args: Parsed arguments with ``root``.

    Returns:
        ``EXIT_ERROR`` if a check failed, else ``EXIT_OK``.
    """
    checks = run_checks(args.root.expanduser(), home=Path.home().resolve())
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    for check in checks:
        print(f"[{marks[check.level]}] {check.name}: {check.detail}")
        if check.fix:
            print(f"       -> {check.fix}")
    return EXIT_ERROR if has_failures(checks) else EXIT_OK


def _run_search(args: argparse.Namespace) -> int:
    """Handle ``minime search`` with a temporary qmd search process of its own.

    ``serve``'s qmd is reachable only through its pipes, so the CLI starts its own
    (fast for keyword search; semantic search loads the models first).

    Args:
        args: Parsed arguments with ``root``, ``query``, ``mode``, ``collection``, ``limit``.

    Returns:
        The exit code.
    """
    layout, _ = _open_data_folder(args.root)
    if read_index_config(layout) is None:
        raise QmdError("No search index yet; run `minime serve` or `minime ingest` first.")
    search = QmdSearchProcess(QmdCli(layout), pid_file=False)
    search.start()
    try:
        service = Minime(layout, jobs=JobRunner(inline=True), search_backend=search)
        mode: SearchMode = args.mode
        results = service.search(
            args.query,
            mode=mode,
            collection="mirror" if args.collection == "documents" else args.collection,
            limit=args.limit,
        )
    finally:
        search.stop()
    if results.note:
        print(f"({results.note})", file=sys.stderr)
    for hit in results.hits:
        print(f"{hit.score:.2f}  {hit.uri}  {hit.title}")
    if not results.hits:
        print("No results.")
    return EXIT_OK


def _echo(text: str) -> None:
    """Print download progress as it arrives.

    Args:
        text: A chunk of qmd's output.
    """
    print(text, end="", flush=True)


def _ask_yes(question: str) -> bool:
    """Ask a yes/no question on an interactive terminal; non-interactive means no.

    Args:
        question: The question.

    Returns:
        Whether the user answered yes.
    """
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def _run_history(args: argparse.Namespace) -> int:
    """Handle ``minime history``.

    Args:
        args: Parsed arguments with ``root``, ``path`` and ``limit``.

    Returns:
        The exit code.
    """
    layout, _ = _open_data_folder(args.root)
    service = Minime(layout, jobs=JobRunner(inline=True))
    changes = service.history(path=args.path, limit=args.limit)
    if not changes:
        print("No changes yet.")
    for change in changes:
        who = change["author"] + (f"/{change['profile']}" if change["profile"] else "")
        print(f"{change['change_id']}  {change['time']}  {who:14}  {change['summary']}")
        if change["reason"]:
            print(f"    {change['reason'].splitlines()[0]}")
    return EXIT_OK


def _run_revert(args: argparse.Namespace) -> int:
    """Handle ``minime revert``.

    Args:
        args: Parsed arguments with ``root``, ``change_id`` and ``reason``.

    Returns:
        The exit code.
    """
    layout, _ = _open_data_folder(args.root)
    service = Minime(layout, jobs=JobRunner(inline=True))
    change = service.revert(args.change_id, reason=args.reason, profile="cli")
    print(f"Reverted {args.change_id} as {change['change_id']}: {change['summary']}")
    return EXIT_OK
