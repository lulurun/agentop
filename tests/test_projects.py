"""Core projects: names, folders, close and the first prompt of their sessions (docs/0_13_projects.md)."""

import time

import pytest

from agentop import ops, projects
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
    assert projects.is_valid_name("my-app_2") and not projects.is_valid_name("My App") and not projects.is_valid_name("")
    assert projects.ensure_default()["owner"] == projects.CORE
    projects.create("alpha", "plugin")
    assert (projects.folder("alpha") / "code").is_dir()
    with pytest.raises(projects.ProjectError):
        projects.create("alpha", "plugin")
    assert [p["name"] for p in projects.list_projects("plugin")] == ["alpha"]
    with pytest.raises(projects.ProjectError):
        projects.close(projects.DEFAULT)
    assert not projects.kept("alpha")
    projects.close("alpha")
    assert projects.get("alpha") is None and projects.folder("alpha").is_dir() and projects.kept("alpha")
    assert [p["name"] for p in projects.list_closed("plugin")] == ["alpha"]
    assert projects.list_closed("dialogue") == []
    projects.create("alpha", "plugin")
    assert projects.list_closed("plugin") == []
    assert not hasattr(projects, "remove")


def test_a_session_inside_the_project_needs_no_extra_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    projects.create("alpha", "plugin")
    repo = projects.folder("alpha") / "code" / "app"
    repo.mkdir()

    assert ops._launch_params({}, str(projects.folder("alpha")), "alpha") == {}
    assert ops._launch_params({}, str(repo), "alpha") == {}
    assert ops._launch_params({}, str(tmp_path / "outside"), "alpha") == {
        "add_dir": str(projects.folder("alpha"))
    }


def test_only_default_sessions_get_remote_control(tmp_path, monkeypatch):
    from agentop.harnesses.claude import ClaudeHarness

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    projects.create("alpha", "plugin")
    assert ops._launch_params({}, str(tmp_path / "repo"), projects.DEFAULT) == {"remote_control": True}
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
    projects.create("alpha", projects.CORE)
    projects.create("beta", "plugin")
    name = ops.start("fakeagent", str(tmp_path), "dev", project="alpha").name
    ops.first_prompt(name, "build it")
    wait_for_screen(name, "[agentop project alpha] You are `dev`")
    wait_for_screen(name, "got: build it")
    other = ops.start("fakeagent", str(tmp_path), "dev", project="beta").name
    ops.first_prompt(other, "build it")
    wait_for_screen(other, "got: build it")
    assert "[agentop project" not in CapturePane.scrollback(other)
    assert registry.load()["sessions"][name]["project"] == "alpha"
