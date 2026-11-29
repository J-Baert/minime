"""`minime serve` startup: fails fast on a taken port, and logs to state/logs/minime.log."""

from __future__ import annotations

import logging
import socket
from pathlib import Path

import pytest

from helpers import build_data_folder
from minime.config import Config, ServerSettings, write_config
from minime.errors import ConfigError
from minime.serve import LOG_FILE, _attach_log_file, run_serve


def test_serve_log_file_receives_info_messages(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    handler = _attach_log_file(layout)
    try:
        logging.getLogger("minime.test").warning("Sync watching %s", "inbox")
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()

    text = (layout.state / LOG_FILE).read_text(encoding="utf-8")
    assert "WARNING minime.test: Sync watching inbox" in text


def test_serve_with_taken_port_fails_before_starting_anything(tmp_path: Path) -> None:
    layout = build_data_folder(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    write_config(Config(server=ServerSettings(port=port)), layout=layout)

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", port))
        taken.listen()
        with pytest.raises(ConfigError, match=rf"Port {port} on 127.0.0.1 is already in use"):
            run_serve(layout.root)

    assert not (layout.state / ".qmd").exists()
