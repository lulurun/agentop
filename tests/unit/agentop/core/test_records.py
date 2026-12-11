from pathlib import Path

import pytest

from agentop.core import Projects
from agentop.core import records as registry
from tests.support.history import DAY, NOW


def test_each_project_keeps_its_newest_ended_records(tmp_path, monkeypatch):

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    for i in range(102):
        registry.upsert_session(f"d-{i}", {"managed": True, "ended_at": NOW - DAY + i})
    for i in range(52):
        registry.upsert_session(f"a-{i}", {"managed": True, "project": "alpha", "ended_at": NOW - DAY + i})
    registry.upsert_session("live", {"managed": True, "ended_at": NOW - 400 * DAY})
    assert sorted(registry.mark_ended_and_prune({"live"}, now=NOW)) == ["a-0", "a-1", "d-0", "d-1"]
    assert "live" in registry.load()["sessions"]


def test_removing_an_agent_session_drops_all_its_records(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    registry.upsert_session("a", {"tool": "fakeagent", "agent_session_id": "S"})
    registry.upsert_session("b", {"tool": "fakeagent", "agent_session_id": "S"})
    registry.upsert_session("c", {"tool": "fakeagent", "agent_session_id": "T"})
    assert sorted(registry.remove_agent_session("fakeagent", "S")) == ["a", "b"]
    assert list(registry.load()["sessions"]) == ["c"]


def test_upsert_merges_and_none_removes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    registry.upsert_session("a", {"x": 1, "y": 2})
    registry.upsert_session("a", {"x": None, "z": 3})
    assert registry.load()["sessions"]["a"] == {"y": 2, "z": 3, "project": "default"}


def test_prune_stamps_then_removes_dead_records(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    registry.upsert_session("live", {"managed": True})
    registry.upsert_session("dead", {"managed": True})
    registry.upsert_session("failed", {"status": "failed"})

    assert registry.mark_ended_and_prune({"live"}, now=1000.0) == []
    sessions = registry.load()["sessions"]
    assert sessions["dead"]["ended_at"] == 1000.0
    assert "ended_at" not in sessions["live"]

    assert registry.mark_ended_and_prune({"live"}, now=2000.0) == []
    assert registry.load()["sessions"]["dead"]["ended_at"] == 1000.0


def test_a_corrupt_registry_is_moved_aside_not_saved_over(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    registry.upsert_session("a", {"managed": True})
    registry.upsert_session("b", {"managed": True})
    path = registry.path()
    damaged = path.read_text()[:-10]
    path.write_text(damaged)

    assert registry.load() == {"sessions": {}}  # a reader sees nothing, and changes nothing
    assert path.read_text() == damaged

    with pytest.raises(registry.RegistryError):
        registry.upsert_session("c", {"managed": True})
    [aside] = path.parent.glob("sessions.json.corrupt-*")
    assert aside.read_text() == damaged

    registry.upsert_session("c", {"managed": True})  # the next write starts a new registry
    assert registry.load()["sessions"] == {"c": {"managed": True, "project": "default"}}


def test_a_registry_that_cannot_be_read_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    registry.upsert_session("a", {"managed": True})
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(registry.RegistryError):
        registry.upsert_session("b", {"managed": True})
    monkeypatch.undo()
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    assert registry.load()["sessions"] == {"a": {"managed": True, "project": "default"}}
    assert not list(registry.path().parent.glob("*.corrupt-*"))


def test_each_project_keeps_its_own_records(tmp_path, monkeypatch):

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    registry.upsert_session("a-1", {"managed": True, "project": "alpha"})
    registry.upsert_session("d-1", {"managed": True})
    registry.upsert_session("a-1", {"display_name": "dev", "project": "default"})  # a record stays where it is
    assert registry.load()["sessions"]["a-1"] == {"managed": True, "display_name": "dev", "project": "alpha"}
    with pytest.raises(registry.RegistryError):
        registry.upsert_session("n-1", {"project": "nope"})
    Projects.get("alpha").close(while_running=True)
    assert "a-1" not in registry.load()["sessions"]
    assert registry.load(closed=True)["sessions"]["a-1"]["project"] == "alpha"


def test_each_projects_own_file_moves_into_the_one_file(tmp_path, monkeypatch):
    import json

    from agentop.core import Projects

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    for project, name in (("alpha", "a-1"), ("default", "d-1")):
        old = Projects.meta_dir(project) / "sessions.json"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(json.dumps({"sessions": {name: {"managed": True, "cwd": "/w"}}}))
    sessions = registry.load()["sessions"]
    assert sessions["a-1"]["project"] == "alpha" and sessions["d-1"]["project"] == "default"
    assert sessions["a-1"]["work_dir"] == "/w" and "cwd" not in sessions["a-1"]
    assert (Projects.meta_dir("alpha") / "sessions.json.migrated").exists()
    assert json.loads(registry.path().read_text())["version"] == registry.VERSION


def test_the_registry_from_before_projects_moves_into_the_default_project(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    legacy = tmp_path / "state" / "sessions.json"
    legacy.parent.mkdir(parents=True)
    old = {
        "fix-1": {"managed": True, "display_name": "fix-auth 2026-11-01 10:00"},
        "dia-a": {"managed": True, "owner": "dialogue"},
    }
    legacy.write_text(json.dumps({"sessions": old}))
    sessions = registry.load()["sessions"]
    assert sessions["fix-1"]["display_name"] == "fix-auth"
    assert sessions["dia-a"] == {"managed": True, "readonly": True, "counted": False, "project": "default"}
    assert (legacy.parent / "sessions.json.migrated").exists()
    assert json.loads(legacy.read_text())["version"] == registry.VERSION
