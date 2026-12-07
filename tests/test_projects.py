"""Core projects: names, folders, close and the first prompt of their sessions (docs/0_13_00_projects.md)."""

import time

import pytest

from agentop import ops
from agentop.core import ProjectError, Projects, ProjectState
from agentop.core import records as registry
from agentop.core.tmux import CapturePane


@pytest.fixture
def quick_boot(fake_agents):
    for agent in fake_agents.values():
        agent.boot_seconds = 0.2


def wait_for_screen(name, text, timeout=5.0):
    deadline = time.monotonic() + timeout
    while text not in CapturePane.scrollback(name):
        assert time.monotonic() < deadline, CapturePane.scrollback(name)
        time.sleep(0.1)


def test_names_and_the_default_project(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    assert Projects.is_valid_name("my-app_2") and not Projects.is_valid_name("My App") and not Projects.is_valid_name("")
    assert Projects.default().owner == Projects.CORE
    Projects.create("alpha", owner="plugin")
    assert (Projects.folder("alpha") / "code").is_dir()
    with pytest.raises(ProjectError):
        Projects.create("alpha", owner="plugin")
    assert [p.name for p in Projects.list(owner="plugin")] == ["alpha"]
    with pytest.raises(ProjectError):
        Projects.default().close(while_running=True)
    assert not Projects.kept("alpha")
    Projects.get("alpha").close(while_running=True)
    assert Projects.find("alpha") is None and Projects.folder("alpha").is_dir() and Projects.kept("alpha")
    assert [p.name for p in Projects.list(owner="plugin", state=ProjectState.CLOSED)] == ["alpha"]
    assert Projects.list(owner="dialogue", state=ProjectState.CLOSED) == []
    Projects.create("alpha", owner="plugin")
    assert Projects.list(owner="plugin", state=ProjectState.CLOSED) == []
    assert not hasattr(Projects, "remove")


def test_a_session_inside_the_project_needs_no_extra_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    repo = Projects.folder("alpha") / "code" / "app"
    repo.mkdir()

    assert ops._launch_params({}, str(Projects.folder("alpha")), "alpha") == {}
    assert ops._launch_params({}, str(repo), "alpha") == {}
    assert ops._launch_params({}, str(tmp_path / "outside"), "alpha") == {
        "add_dir": str(Projects.folder("alpha"))
    }


def test_only_default_sessions_get_remote_control(tmp_path, monkeypatch):
    from agentop.harnesses.claude import ClaudeHarness

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    assert ops._launch_params({}, str(tmp_path / "repo"), Projects.DEFAULT) == {"remote_control": True}
    assert "remote_control" not in ops._launch_params({}, str(tmp_path / "repo"), "alpha")
    claude = ClaudeHarness()
    assert "--remote-control" not in claude.launch_cmd and "--remote-control" not in claude.get_resume_cmd("S")
    assert claude._build_cmd(claude.launch_cmd, {"remote_control": True}).endswith(" --remote-control")
    assert "--remote-control" not in claude._build_cmd(claude.launch_cmd, {"add_dir": "/x"})


def test_a_default_session_gets_no_project_header(fake_agents, quick_boot, tmp_path):
    name = ops.start("fakeagent", str(tmp_path), "dev").name
    ops.first_prompt(name, "build it")
    wait_for_screen(name, "got: build it")
    assert "[agentop project" not in CapturePane.scrollback(name)


def test_a_session_outside_the_folder_is_told_about_its_project(fake_agents, quick_boot, tmp_path):
    Projects.create("alpha", owner=Projects.CORE)
    Projects.create("beta", owner="plugin")
    name = ops.start("fakeagent", str(tmp_path), "dev", project="alpha").name
    ops.first_prompt(name, "build it")
    wait_for_screen(name, "[agentop project alpha] You are `dev`")
    wait_for_screen(name, "got: build it")
    other = ops.start("fakeagent", str(tmp_path), "dev", project="beta").name
    ops.first_prompt(other, "build it")
    wait_for_screen(other, "got: build it")
    assert "[agentop project" not in CapturePane.scrollback(other)
    assert registry.load()["sessions"][name]["project"] == "alpha"
