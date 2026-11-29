"""qmd search over stdio: started, called, supervised and stopped, against the fake qmd."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeQmd
from minime.errors import QmdError
from minime.paths import DataLayout, build_layout
from minime.qmd import QmdCli
from minime.qmd_search import SEARCH_PID_FILENAME, QmdSearchProcess
from minime.search import parse_hits


def _cli(tmp_path: Path, fake_qmd: FakeQmd) -> tuple[DataLayout, QmdCli]:
    layout = build_layout(tmp_path / "minime")
    for directory in layout.directories:
        directory.mkdir(parents=True, exist_ok=True)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    return layout, cli


def test_search_process_queries_over_stdio_without_a_network_port(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    _, cli = _cli(tmp_path, fake_qmd)
    search = QmdSearchProcess(cli)

    search.start()
    try:
        payload = search.query({"searches": [{"type": "lex", "query": "plan"}], "limit": 3})
    finally:
        search.stop()

    assert [h.uri for h in parse_hits(payload)] == ["qmd://mirror/docs/Plan X.docx.md"]
    mcp_calls = [c["argv"] for c in fake_qmd.calls() if c.get("argv", [""])[0] == "mcp"]
    assert mcp_calls == [["mcp"]]
    queries = [c["query"] for c in fake_qmd.calls() if "query" in c]
    assert queries == [{"searches": [{"type": "lex", "query": "plan"}], "limit": 3}]


def test_search_process_restarts_after_crash_and_cleans_up(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout, cli = _cli(tmp_path, fake_qmd)
    search = QmdSearchProcess(cli)
    search.start()
    try:
        assert search.ensure_running() is False
        assert search._process is not None
        search._process.kill()
        search._process.wait()
        assert search.is_healthy() is False
        assert search.ensure_running() is True
        assert search.is_healthy() is True
    finally:
        search.stop()

    assert search.is_healthy() is False
    assert not (layout.state / SEARCH_PID_FILENAME).exists()


def test_search_process_stops_leftover_from_previous_run(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    _, cli = _cli(tmp_path, fake_qmd)
    crashed = QmdSearchProcess(cli)
    crashed.start()
    leftover = crashed._process
    crashed._process = None  # simulate a minime that died without cleaning up

    fresh = QmdSearchProcess(cli)
    fresh.start()
    try:
        assert leftover is not None
        assert leftover.wait(timeout=10) is not None
        assert fresh.is_healthy()
    finally:
        fresh.stop()


def test_short_lived_search_process_leaves_serves_process_alone(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout, cli = _cli(tmp_path, fake_qmd)
    serve_side = QmdSearchProcess(cli)
    serve_side.start()
    try:
        cli_side = QmdSearchProcess(cli, pid_file=False)
        cli_side.start()
        cli_side.stop()

        assert serve_side.is_healthy()
        assert (layout.state / SEARCH_PID_FILENAME).is_file()
    finally:
        serve_side.stop()


def test_search_error_from_qmd_is_reported(
    tmp_path: Path, fake_qmd: FakeQmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_QMD_MCP", "error")
    _, cli = _cli(tmp_path, fake_qmd)
    search = QmdSearchProcess(cli)
    search.start()
    try:
        with pytest.raises(QmdError, match=r"qmd search failed: Error: broken"):
            search.query({"searches": []})
    finally:
        search.stop()


def test_search_that_times_out_kills_qmd_so_it_can_be_restarted(
    tmp_path: Path, fake_qmd: FakeQmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_QMD_MCP", "hang")
    _, cli = _cli(tmp_path, fake_qmd)
    search = QmdSearchProcess(cli, call_timeout_s=0.5)
    search.start()
    try:
        with pytest.raises(QmdError, match=r"did not answer within 0 s \(call 'tools/call'\)"):
            search.query({"searches": []})
        assert search._process is not None
        search._process.wait(timeout=10)
        assert search.is_healthy() is False
    finally:
        search.stop()


def test_query_without_a_running_process_says_so(tmp_path: Path, fake_qmd: FakeQmd) -> None:
    _, cli = _cli(tmp_path, fake_qmd)

    with pytest.raises(QmdError, match=r"qmd search is not running"):
        QmdSearchProcess(cli).query({"searches": []})
