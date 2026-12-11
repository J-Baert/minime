"""``minime serve``: the background daemon behind every MCP client.

It starts one supervised qmd search process (over pipes, no port), the job runner,
the sync machinery (file watcher, startup and nightly rescans) and the MCP HTTP app
on 127.0.0.1, then keeps them running until interrupted.
"""

from __future__ import annotations

import logging
import signal
import threading
from pathlib import Path

import uvicorn

from minime.config import load_config
from minime.docindex.embedder import Embedder
from minime.errors import ConfigError
from minime.jobs import JobRunner
from minime.mcp_server import build_http_app
from minime.paths import DataLayout, build_layout, open_log_handler_inside, restrict_to_owner
from minime.qmd import QmdCli, is_port_free
from minime.qmd_search import QmdSearchProcess
from minime.service import Minime
from minime.sync import SyncManager

logger = logging.getLogger(__name__)

SUPERVISE_INTERVAL_S = 15.0
LOG_FILE = Path("logs") / "minime.log"
"""Below ``state/``; rotated at 1 MB, three old files kept."""
_LOG_MAX_BYTES = 1_000_000
_LOG_BACKUPS = 3
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def run_serve(root: Path) -> None:
    """Run minime until interrupted (Ctrl-C or SIGTERM).

    Args:
        root: Location of the data folder.
    """
    layout = build_layout(root)
    if not layout.config_file.is_file():
        raise ConfigError(f"No minime data folder at {str(layout.root)!r}; run `minime init`.")
    config = load_config(layout.config_file)
    if not is_port_free(config.server.port):
        message = (
            f"Port {config.server.port} on 127.0.0.1 is already in use (is another `minime serve` "
            "running?). Stop that process, or set server.port in config.yaml."
        )
        raise ConfigError(message)
    if restrict_to_owner(layout.root):
        logger.warning("Data folder %s was readable by other users; now owner-only", layout.root)
    log_handler = _attach_log_file(layout)
    jobs = JobRunner()
    qmd = QmdCli(layout)
    qmd.ensure_collections()
    qmd.ensure_embed_model(config.search.embed_model)
    search = QmdSearchProcess(qmd)
    search.start()
    service = Minime(layout, jobs=jobs, qmd=qmd, search_backend=search)
    embedder = service.embedder()
    if embedder is not None:
        threading.Thread(
            target=_warm_embedder, args=(embedder,), name="minime-model-warmup", daemon=True
        ).start()
    stop = threading.Event()
    supervisor = threading.Thread(
        target=_supervise, args=(search, stop), name="minime-qmd-supervisor", daemon=True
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
    # that would kill the process before the finally block stops qmd.
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    try:
        server.run()
    finally:
        stop.set()
        sync.stop()
        jobs.stop()
        search.stop()
        logging.getLogger().removeHandler(log_handler)
        log_handler.close()


def _warm_embedder(embedder: Embedder) -> None:
    """Load the local query model in the background.

    Args:
        embedder: The configured document query embedder.
    """
    try:
        embedder.embed_query("warmup")
        logger.info("Document embedding model ready")
    except Exception:
        logger.exception("Document embedding model warmup failed; search will retry")


def _supervise(search: QmdSearchProcess, stop: threading.Event) -> None:
    """Check the qmd search process periodically and restart it when it is down.

    Args:
        search: The process to watch.
        stop: Set to end supervision.
    """
    while not stop.wait(SUPERVISE_INTERVAL_S):
        try:
            search.ensure_running()
        except Exception:  # supervisor boundary: log and keep trying on the next tick
            logger.exception("qmd search restart failed")


def _exit_on_sigterm(signum: int, frame: object) -> None:
    """Turn SIGTERM into a normal exit so cleanup code runs.

    Args:
        signum: The signal number.
        frame: The interrupted frame.

    Raises:
        SystemExit: Always, with exit code 0.
    """
    raise SystemExit(0)


def _attach_log_file(layout: DataLayout) -> logging.Handler:
    """Also write minime's log to ``state/logs/minime.log``, so a background serve can be debugged.

    Args:
        layout: The data folder.

    Returns:
        The handler, attached to the root logger.
    """
    handler = open_log_handler_inside(
        layout.state / LOG_FILE, root=layout.state, max_bytes=_LOG_MAX_BYTES, backups=_LOG_BACKUPS
    )
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)
    return handler
