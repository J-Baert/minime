"""qmd adapter tests against a fake ``qmd`` (fake at our own seam); real qmd is ``slow``."""

from __future__ import annotations

import http.server
import json
import shutil
import threading
from pathlib import Path

import pytest

from conftest import FakeQmd
from minime.errors import QmdError
from minime.paths import DataLayout, build_layout
from minime.qmd import (
    CLOSED_HF_ENDPOINT,
    DAEMON_PID_FILENAME,
    EMBEDDED_MODEL_FILENAME,
    QMD_CONFIG_DIRNAME,
    QmdCli,
    QmdDaemon,
    QmdHttp,
    find_free_port,
    read_index_config,
)

_OTHER_MODEL = "hf:example/Other-Embedding-GGUF/other-embedding-q8_0.gguf"


def _layout(tmp_path: Path) -> DataLayout:
    layout = build_layout(tmp_path / "minime")
    for directory in layout.directories:
        directory.mkdir(parents=True, exist_ok=True)
    return layout


def test_ensure_collections_creates_local_index_and_three_collections(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)

    added = cli.ensure_collections()
    again = cli.ensure_collections()

    assert added == ("mirror", "notes", "skills")
    assert again == ()
    config = read_index_config(layout)
    assert config is not None
    assert config.collections == dict(layout.collections.items())


def test_every_qmd_call_runs_in_state_with_matching_pwd_and_closed_hf_endpoint(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)

    QmdCli(layout, executable=fake_qmd.executable).ensure_collections()

    calls = fake_qmd.calls()
    assert calls
    assert {(c["pwd"], c["hf_endpoint"]) for c in calls} == {
        (str(layout.state), CLOSED_HF_ENDPOINT)
    }
    assert {Path(str(c["cwd"])).resolve() for c in calls} == {layout.state.resolve()}
    assert {(c["config_dir"], c["trust_local"]) for c in calls} == {
        (str(layout.state / QMD_CONFIG_DIRNAME), "1")
    }


def test_qmd_commands_refuse_to_run_without_local_index(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    cli = QmdCli(_layout(tmp_path), executable=fake_qmd.executable)

    with pytest.raises(QmdError, match=r"refusing to run 'qmd update' against qmd's global index"):
        cli.update()
    assert fake_qmd.calls() == []


def test_collection_pointing_elsewhere_is_replaced(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    cli.run("collection", "add", "/old/place", "--name", "notes", "--mask", "**/*.md")

    added = cli.ensure_collections()

    assert "notes" in added
    config = read_index_config(layout)
    assert config is not None
    assert config.collections["notes"] == layout.notes


def test_ensure_embed_model_sets_model_once_and_keeps_the_others(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    before = read_index_config(layout)

    changed = cli.ensure_embed_model(_OTHER_MODEL)
    again = cli.ensure_embed_model(_OTHER_MODEL)

    after = read_index_config(layout)
    assert (changed, again) == (True, False)
    assert before is not None
    assert after is not None
    assert after.models == {**before.models, "embed": _OTHER_MODEL}


def test_embed_forces_full_reembed_only_when_model_changes(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()

    cli.embed()
    cli.embed()
    cli.ensure_embed_model(_OTHER_MODEL)
    cli.embed()

    embeds = [c["argv"] for c in fake_qmd.calls() if c["argv"][0] == "embed"]
    assert embeds == [["embed", "-f"], ["embed"], ["embed", "-f"]]
    marker = layout.state / EMBEDDED_MODEL_FILENAME
    assert marker.read_text(encoding="utf-8").strip() == _OTHER_MODEL


def test_failed_qmd_command_raises_with_its_stderr(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    cli = QmdCli(_layout(tmp_path), executable=fake_qmd.executable)
    cli.ensure_index()

    with pytest.raises(QmdError, match=r"exited with 2: fake qmd: unsupported"):
        cli.run("frobnicate")


class _Echo(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        data = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        return


def test_qmd_http_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    server = http.server.HTTPServer(("127.0.0.1", 0), _Echo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    try:
        assert QmdHttp(port=server.server_address[1]).is_healthy()
    finally:
        server.shutdown()


def test_daemon_starts_restarts_and_stops(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    daemon = QmdDaemon(cli, port=find_free_port())

    daemon.start()
    try:
        assert daemon.http.query({"searches": []})["results"][0]["title"] == "Plan X"
        assert daemon.ensure_running() is False
        assert daemon._process is not None
        daemon._process.kill()
        daemon._process.wait()
        assert daemon.ensure_running() is True
        assert daemon.http.is_healthy()
    finally:
        daemon.stop()

    assert not daemon.http.is_healthy()
    assert not (layout.state / DAEMON_PID_FILENAME).exists()
    mcp_calls = [c["argv"] for c in fake_qmd.calls() if c.get("argv", [""])[0] == "mcp"]
    assert mcp_calls[0][:4] == ["mcp", "--http", "--host", "127.0.0.1"]


def test_daemon_start_stops_leftover_from_previous_run(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    port = find_free_port()
    crashed = QmdDaemon(cli, port=port)
    crashed.start()
    crashed._process = None  # simulate a minime that died without cleaning up

    fresh = QmdDaemon(cli, port=port)
    fresh.start()
    try:
        assert fresh.http.is_healthy()
    finally:
        fresh.stop()


def test_daemon_refuses_port_taken_by_someone_else(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    server = http.server.HTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(QmdError, match=r"already in use"):
            QmdDaemon(cli, port=server.server_address[1]).start()
    finally:
        server.shutdown()
        server.server_close()


# --- real qmd (slow) ---------------------------------------------------------

requires_qmd = pytest.mark.skipif(shutil.which("qmd") is None, reason="qmd not installed")


@pytest.mark.slow
@requires_qmd
def test_real_qmd_indexes_locally_and_finds_document_by_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves the index stays in state/: qmd's global config dir is redirected and stays empty."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "global-config"))
    layout = _layout(tmp_path)
    (layout.mirror / "Mijn Docs").mkdir()
    (layout.mirror / "Mijn Docs" / "Plan X.docx.md").write_text(
        "---\nsource: docs\n---\n\n# Plan X\n\nDe datamigratie start in maart.\n", encoding="utf-8"
    )
    cli = QmdCli(layout)
    cli.ensure_collections()
    cli.update()
    daemon = QmdDaemon(cli, port=find_free_port())
    daemon.start()
    try:
        payload = daemon.http.query(
            {"searches": [{"type": "lex", "query": "datamigratie"}], "rerank": False}
        )
    finally:
        daemon.stop()

    assert [r["file"] for r in payload["results"]] == ["qmd://mirror/Mijn%20Docs/Plan%20X.docx.md"]
    assert (layout.state / ".qmd" / "index.yml").is_file()
    assert not (tmp_path / "global-config").exists()


@pytest.mark.slow
@requires_qmd
def test_real_qmd_keeps_indexing_mirror_after_embed_model_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """qmd re-arms its trust gate when a local model URI changes; minime must stay trusted.

    Without that, qmd skips every collection outside ``state/`` (all of them) without
    failing. No model is loaded: ``update`` only scans files.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "global-config"))
    layout = _layout(tmp_path)
    cli = QmdCli(layout)
    cli.ensure_collections()
    cli.ensure_embed_model(_OTHER_MODEL)
    (layout.mirror / "a.md").write_text("# A\n\nverlof\n", encoding="utf-8")

    output = cli.run("update")

    assert "Skipping" not in output
    assert "Indexed: 1 new" in output
    assert not (tmp_path / "global-config").exists()
