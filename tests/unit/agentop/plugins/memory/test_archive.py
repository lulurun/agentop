import os
import shutil
import time

import pytest

from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from agentop.plugins.memory import archive as archive_mod
from agentop.plugins.memory.archive import Archive, Source
from tests.support.memory import home

__all__ = ["home"]


@pytest.fixture
def archive(home, tmp_path):
    return Archive(
        tmp_path / "memory",
        [
            Source("claude", home / ".claude" / "projects", ClaudeHarness().archive_files),
            Source("codex", home / ".codex", CodexHarness().archive_files),
        ],
    )


def archived(archive):
    return sorted(str(p.relative_to(archive.files_dir)) for p in archive.files_dir.rglob("*") if p.is_file())


def touch_later(path):
    """Move the modification time on, as a later write would."""
    later = path.stat().st_mtime + 5
    os.utime(path, (later, later))


def test_first_sweep_copies_every_transcript_and_nothing_else(archive):
    result = archive.sweep()
    assert result["copied"] == 3
    assert archived(archive) == [
        "claude/-proj/s1.jsonl",
        "claude/-proj/s1/subagents/a.jsonl",
        "codex/sessions/2026/rollout-1.jsonl",
    ]


def test_an_unchanged_file_is_left_alone(archive):
    archive.sweep()
    assert archive.sweep()["unchanged"] == 3


def test_a_grown_file_gets_only_its_new_bytes(archive, home, monkeypatch):
    archive.sweep()
    log = home / ".claude" / "projects" / "-proj" / "s1.jsonl"
    with log.open("a") as f:
        f.write('{"n": 2}\n')
    touch_later(log)
    copied = []
    monkeypatch.setattr(archive_mod, "_copy", lambda *a: copied.append(a) or 0)
    assert archive.sweep()["appended"] == 1
    assert copied == []
    assert (archive.files_dir / "claude/-proj/s1.jsonl").read_text() == '{"n": 1}\n{"n": 2}\n'


def test_a_rewritten_file_keeps_the_old_copy(archive, home, monkeypatch):
    archive.sweep()
    log = home / ".claude" / "projects" / "-proj" / "s1.jsonl"
    log.write_text('{"x": 0}\n')
    touch_later(log)
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000)
    assert archive.sweep()["replaced"] == 1
    folder = archive.files_dir / "claude" / "-proj"
    assert (folder / "s1.jsonl").read_text() == '{"x": 0}\n'
    assert (folder / "s1.jsonl.1800000000").read_text() == '{"n": 1}\n'


def test_a_file_the_tool_deletes_stays_in_the_archive(archive, home):
    archive.sweep()
    shutil.rmtree(home / ".claude" / "projects")
    archive.sweep()
    assert "claude/-proj/s1.jsonl" in archived(archive)
    assert archive.status()["tools"]["claude"]["files"] == 2


def test_state_survives_a_restart(archive, tmp_path):
    archive.sweep()
    again = Archive(archive.folder, archive.sources)
    assert again.sweep()["unchanged"] == 3


def test_a_missing_source_is_skipped(tmp_path):
    archive = Archive(tmp_path / "memory", [Source("antigravity", tmp_path / "nowhere", AntigravityHarness().archive_files)])
    assert archive.sweep()["copied"] == 0


def test_a_sweep_can_be_stopped(archive):
    result = archive.sweep(stop=lambda: True)
    assert result["copied"] == 0
    assert archive.sweep()["copied"] == 3


def test_status_counts_files_and_bytes(archive):
    archive.sweep()
    status = archive.status()
    assert status["files"] == 3
    assert status["tools"]["codex"] == {"files": 1, "bytes": 3}
    assert status["last_sweep"]["copied"] == 3


def test_each_tool_is_archived_from_where_its_module_says(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = {s.tool: s.root for s in archive_mod.default_sources()}
    assert roots == {
        "claude": tmp_path / ".claude" / "projects",
        "codex": tmp_path / ".codex",
        "antigravity": tmp_path / ".gemini" / "antigravity-cli" / "brain",
    }


def test_a_corrupt_state_is_moved_aside(archive, tmp_path):
    archive.sweep()
    archive.state_path.write_text('{"files": {"cla')
    again = Archive(archive.folder, archive.sources)
    assert again.state["files"] == {}
    [aside] = archive.folder.glob("state.json.corrupt-*")
    assert aside.read_text() == '{"files": {"cla'
