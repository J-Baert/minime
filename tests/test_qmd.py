"""qmd adapter tests against a fake ``qmd`` (fake at our own seam); real qmd is ``slow``."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from conftest import FakeQmd
from minime.errors import QmdError
from minime.paths import DataLayout, build_layout
from minime.qmd import (
    CLOSED_HF_ENDPOINT,
    EMBEDDED_MODEL_FILENAME,
    QMD_CONFIG_DIRNAME,
    QmdCli,
    read_index_config,
)
from minime.qmd_search import QmdSearchProcess

_OTHER_MODEL = "hf:example/Other-Embedding-GGUF/other-embedding-q8_0.gguf"


def _layout(tmp_path: Path) -> DataLayout:
    layout = build_layout(tmp_path / "minime")
    for directory in layout.directories:
        directory.mkdir(parents=True, exist_ok=True)
    return layout


def test_ensure_collections_creates_local_index_with_skills(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)

    added = cli.ensure_collections()
    again = cli.ensure_collections()

    assert added == ("skills",)
    assert again == ()
    config = read_index_config(layout)
    assert config is not None
    assert config.collections == {"skills": layout.skills}


def test_legacy_mirror_collection_is_removed_and_qmd_cleaned_up(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    """qmd kept the text of every mirrored document; cleanup drops it and vacuums."""
    layout = _layout(tmp_path)
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    cli.run("collection", "add", str(layout.mirror), "--name", "mirror", "--mask", "**/*.md")

    cli.ensure_collections()

    commands = [c["argv"] for c in fake_qmd.calls()]
    assert ["collection", "remove", "mirror"] in commands
    assert commands.index(["cleanup"]) > commands.index(["collection", "remove", "mirror"])
    config = read_index_config(layout)
    assert config is not None
    assert sorted(config.collections) == ["skills"]


def test_legacy_notes_collection_is_removed_without_deleting_note_files(
    tmp_path: Path, fake_qmd: FakeQmd
) -> None:
    layout = _layout(tmp_path)
    note = layout.notes / "plan.md"
    note.write_text("# Plan\nKeep this note", encoding="utf-8")
    cli = QmdCli(layout, executable=fake_qmd.executable)
    cli.ensure_index()
    cli.run("collection", "add", str(layout.notes), "--name", "notes", "--mask", "**/*.md")
    cli.ensure_collections()
    commands = [c["argv"] for c in fake_qmd.calls()]
    assert ["collection", "remove", "notes"] in commands
    assert commands.index(["cleanup"]) > commands.index(["collection", "remove", "notes"])
    assert note.read_text(encoding="utf-8") == "# Plan\nKeep this note"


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
    cli.run("collection", "add", "/old/place", "--name", "skills", "--mask", "**/*.md")

    added = cli.ensure_collections()

    assert "skills" in added
    config = read_index_config(layout)
    assert config is not None
    assert config.collections["skills"] == layout.skills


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
    (layout.skills / "Plan X.md").write_text(
        "---\ntitle: Plan X\n---\n\n# Plan X\n\nDe datamigratie start in maart.\n", encoding="utf-8"
    )
    cli = QmdCli(layout)
    cli.ensure_collections()
    cli.update()
    search = QmdSearchProcess(cli)
    search.start()
    try:
        payload = search.query(
            {"searches": [{"type": "lex", "query": "datamigratie"}], "rerank": False}
        )
    finally:
        search.stop()

    assert [r["file"] for r in payload["results"]] == ["skills/Plan X.md"]
    assert (layout.state / ".qmd" / "index.yml").is_file()
    assert not (tmp_path / "global-config").exists()


@pytest.mark.slow
@requires_qmd
def test_real_qmd_keeps_indexing_skills_after_embed_model_change(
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
    (layout.skills / "a.md").write_text("# A\n\nverlof\n", encoding="utf-8")

    output = cli.run("update")

    assert "Skipping" not in output
    assert "Indexed: 1 new" in output
    assert not (tmp_path / "global-config").exists()
