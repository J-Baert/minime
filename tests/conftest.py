"""Shared test helpers that need setup: a fake ``qmd`` executable on disk."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_FAKE_QMD = Path(__file__).parent / "support" / "fake_qmd.py"


class FakeQmd:
    """Handle on the fake qmd: its executable path and its call log."""

    def __init__(self, executable: Path, log: Path) -> None:
        self.executable = str(executable)
        self.log = log

    def calls(self) -> list[dict[str, object]]:
        """Return every recorded call, oldest first."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def fake_qmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeQmd:
    """Provide a ``qmd`` stand-in (a shell wrapper around ``support/fake_qmd.py``)."""
    log = tmp_path / "fake-qmd.log"
    wrapper = tmp_path / "bin" / "qmd"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE_QMD}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_QMD_LOG", str(log))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return FakeQmd(wrapper, log)


@pytest.fixture(autouse=True)
def _isolated_model_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point qmd's model cache at ``tmp_path``, so no test ever loads the user's real models."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
