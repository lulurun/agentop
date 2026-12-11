import time

import pytest

from agentop import ops
from agentop.core import OpsError, Projects, Sent, StartFailed
from agentop.core import records as registry
from agentop.core.tmux import CapturePane, PasteError, Session
from testsupport.clear import raw_pane as raw_pane
from testsupport.clear import row
from testsupport.screen import wait_for_screen
from testsupport.start import cwd as cwd


def test_the_helper_runs_under_tmux_and_only_the_last_call_counts(tmp_path, monkeypatch, raw_pane):
    raw_pane()  # a tmux server
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "a #{pid} 'b'"))
    monkeypatch.setattr(ops, "find_session", lambda target, project=None: row(target))
    ops.clear_after_turn("gone-1", then="first")
    ops.clear_after_turn("gone-1", then="second")
    log = tmp_path / "a #{pid} 'b'" / "logs" / "after-turn.log"
    deadline = time.monotonic() + 10
    while not log.exists() or not log.read_text():
        assert time.monotonic() < deadline
        time.sleep(0.1)
    time.sleep(1)
    assert log.read_text().count("No running session called gone-1") == 1
    assert not list((tmp_path / "a #{pid} 'b'" / "state" / "after_turn").iterdir())


@pytest.fixture
def quick_boot(fake_agents):
    for agent in fake_agents.values():
        agent.boot_seconds = 0.2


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


def test_the_prompt_is_typed_into_the_target(fake_agents, tmp_path):
    name = ops.start("fakeagent", str(tmp_path), "eiger").name

    assert ops.send("Eiger", "deploy akimoto") == Sent(name, name)
    deadline = time.monotonic() + 5
    while "got: deploy akimoto" not in CapturePane.screen(name):
        assert time.monotonic() < deadline, "the prompt never arrived"
        time.sleep(0.1)


def test_read_only_comes_from_the_registry(fake_agents, tmp_path):
    name = ops.start("fakeagent", str(tmp_path), "eiger", readonly=True, counted=False).name
    with pytest.raises(OpsError, match="is read-only"):
        ops.send("Eiger", "deploy akimoto")
    time.sleep(0.5)
    assert "got: deploy akimoto" not in CapturePane.screen(name)


def test_a_failed_paste_is_an_error(fake_agents, tmp_path, monkeypatch):
    ops.start("fakeagent", str(tmp_path), "eiger")

    def fail(name, payload, bracketed=False):
        raise PasteError("paste-buffer failed")

    monkeypatch.setattr(Session, "_load_and_paste", staticmethod(fail))
    with pytest.raises(OpsError, match="paste-buffer failed"):
        ops.send("Eiger", "deploy akimoto")


def test_start_uses_the_same_name_throughout(fake_agents, cwd):
    steps = []
    result = ops.start("fakeagent", cwd, "demo", on_progress=steps.append)
    assert result.pid
    assert result.name.startswith("demo-")
    assert Session.has(result.name)
    assert steps == ["creating", "launching", "waiting", "confirming"]


def test_a_chosen_name_is_used(fake_agents, cwd):
    assert ops.start("fakeagent", cwd, "demo", name="demo-abc123").name == "demo-abc123"


def test_start_registers_the_session(fake_agents, cwd):
    name = ops.start("fakeagent", cwd, "demo").name
    record = registry.load()["sessions"][name]
    assert record["managed"] and record["status"] == "running"
    assert record["tool"] == "fakeagent" and record["work_dir"] == cwd
    assert record["display_name"] == "demo"
    assert time.time() - record["created_at"] < 10


def test_missing_binary_fails_fast_and_keeps_the_error_visible(fake_agents, cwd):
    started = time.monotonic()
    with pytest.raises(StartFailed, match="not installed") as failed:
        ops.start("brokenagent", cwd, "demo")
    assert time.monotonic() - started < 3
    assert "not found" in CapturePane.screen(failed.value.name)
    assert registry.load()["sessions"][failed.value.name]["status"] == "failed"


def test_no_agent_process_is_a_timeout_not_a_success(fake_agents, cwd):
    with pytest.raises(StartFailed, match="did not start") as failed:
        ops.start("slowagent", cwd, "demo")
    assert Session.has(failed.value.name)


def test_mouse_is_set_on_the_session(fake_agents, cwd):
    from agentop.core import tmux

    name = ops.start("fakeagent", cwd, "demo").name
    assert b"mouse on" in tmux.run("show-options", "-t", f"={name}:", "mouse").stdout


def test_get_sessions_finds_the_agent(fake_agents, cwd):
    name = ops.start("fakeagent", cwd, "demo").name
    rows = {s["name"]: s for s in ops.get_sessions()}
    assert rows[name]["managed"] and rows[name]["tool"] == "fakeagent"


def test_stop_ends_the_session(fake_agents, cwd):
    name = ops.start("fakeagent", cwd, "demo").name
    assert ops.stop(name).tmux_killed
    assert not Session.has(name)


def test_resume_goes_through_the_same_start(fake_agents, cwd):
    result = ops.resume_session("fakeagent", "abc", cwd, "demo")
    assert result.agent_session_id == "abc"
    assert registry.load()["sessions"][result.name]["status"] == "running"


def test_an_unknown_tool_is_an_error(fake_agents, cwd):
    with pytest.raises(OpsError, match="Unknown tool"):
        ops.start("nosuchtool", cwd, "demo")
