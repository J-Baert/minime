"""``minime serve``: the background daemon behind every MCP client.

It starts one supervised qmd search daemon, the job runner, the sync machinery
(file watcher, startup and nightly rescans) and the MCP HTTP app on 127.0.0.1,
then keeps them running until interrupted.
"""

from __future__ import annotations

import logging
import signal
import threading
from pathlib import Path

import uvicorn

from minime.config import load_config
from minime.errors import ConfigError
from minime.jobs import JobRunner
from minime.mcp_server import build_http_app
from minime.paths import build_layout
from minime.qmd import QmdCli, QmdDaemon
from minime.service import Minime
from minime.sync import SyncManager

logger = logging.getLogger(__name__)

SUPERVISE_INTERVAL_S = 15.0


def run_serve(root: Path) -> None:
    """Run minime until interrupted (Ctrl-C or SIGTERM).

    Args:
        root: Location of the data folder.
    """
    layout = build_layout(root)
    if not layout.config_file.is_file():
        raise ConfigError(f"No minime data folder at {str(layout.root)!r}; run `minime init`.")
    config = load_config(layout.config_file)
    jobs = JobRunner()
    qmd = QmdCli(layout)
    qmd.ensure_collections()
    qmd.ensure_embed_model(config.search.embed_model)
    daemon = QmdDaemon(qmd, port=config.server.qmd_port)
    daemon.start()
    service = Minime(layout, jobs=jobs, qmd=qmd, search_backend=daemon.http)
    stop = threading.Event()
    supervisor = threading.Thread(
        target=_supervise, args=(daemon, stop), name="minime-qmd-supervisor", daemon=True
    )
    sync = SyncManager(
        layout,
        settings=config.sync,
        load_sources=service.source_folders,
        on_source_changed=service.schedule_ingest,
        on_store_changed=service.schedule_store_sync,
        on_full_rescan=service.schedule_ingest,
    )
    jobs.start()
    supervisor.start()
    sync.start()
    app = build_http_app(service, profiles=list(config.profiles))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=config.server.port, log_level="warning")
    )
    logger.info(
        "minime serving on http://127.0.0.1:%d/mcp/<profile> profiles=%s",
        config.server.port,
        ",".join(config.profiles),
    )
    # uvicorn re-raises SIGTERM after its graceful shutdown; with the default handler
    # that would kill the process before the finally block stops the qmd daemon.
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    try:
        server.run()
    finally:
        stop.set()
        sync.stop()
        jobs.stop()
        daemon.stop()


def _supervise(daemon: QmdDaemon, stop: threading.Event) -> None:
    """Check the qmd daemon periodically and restart it when it is down.

    Args:
        daemon: The daemon to watch.
        stop: Set to end supervision.
    """
    while not stop.wait(SUPERVISE_INTERVAL_S):
        try:
            daemon.ensure_running()
        except Exception:  # supervisor boundary: log and keep trying on the next tick
            logger.exception("qmd daemon restart failed")


def _exit_on_sigterm(signum: int, frame: object) -> None:
    """Turn SIGTERM into a normal exit so cleanup code runs.

    Args:
        signum: The signal number.
        frame: The interrupted frame.

    Raises:
        SystemExit: Always, with exit code 0.
    """
    raise SystemExit(0)
