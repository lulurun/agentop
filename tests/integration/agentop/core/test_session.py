"""Stopping an agent: clear its input, ask it to exit, and force it only when it won't."""

import os
import subprocess
import sys
import time

import pytest

from agentop import ops
from agentop.core import Sessions, StopResult, tmux
from agentop.core import records as registry
from agentop.core import session as core_session
from agentop.core.session import agent_running, quit_agent, stop_agent
from agentop.core.tmux import CapturePane, PasteError, Session, StopPane
from agentop.harnesses.base import Harness
from tests.support.clear import raw_pane
from tests.support.history import DAY, NOW

__all__ = ["raw_pane"]


class RawAgent(Harness):
    name = "raw"
    clear_command = "/clear"
    prompt_mark = ">"
    input_tail = None


def test_the_command_and_enter_arrive_as_separate_pastes(raw_pane):
    name, pid, log = raw_pane()
    RawAgent().clear_context(name, pid, lambda: True)
    deadline = time.monotonic() + 5
    while not log.exists() or not log.read_bytes().endswith(b"\r"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert log.read_bytes() == b"\x1b[200~/clear\x1b[201~\r"


@pytest.mark.parametrize("command", ["split-window", "split-window -Z", "new-window"])
def test_clear_and_send_reach_the_agent_when_another_pane_is_active(raw_pane, command):
    name, pid, log = raw_pane()
    assert tmux.run(*command.split(), "-t", tmux.pane_target(name), "cat").returncode == 0
    RawAgent().clear_context(name, pid, lambda: True)
    RawAgent().deliver(name, "hello")
    expected = b"\x1b[200~/clear\x1b[201~\r\x1b[200~hello\x1b[201~\r"
    deadline = time.monotonic() + 5
    while not log.exists() or len(log.read_bytes()) < len(expected):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert log.read_bytes() == expected
    assert tmux.Session.first_pane(name) == str(pid)


@pytest.mark.parametrize("case", ["busy", "another process", "exited"])
def test_nothing_is_typed_when_unsafe(raw_pane, case):
    name, pid, log = raw_pane("esc to interrupt" if case == "busy" else "")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(PasteError):
            RawAgent().clear_context(name, other.pid if case == "another process" else pid, lambda: case != "exited")
    finally:
        other.kill()
        other.wait()
    time.sleep(0.3)
    assert not log.exists() or log.read_bytes() == b""


def test_a_start_records_the_agent_and_any_id_it_was_given(fake_agents, tmp_path, monkeypatch):
    from agentop import ops

    agent = fake_agents["fakeagent"]
    name = ops.start("fakeagent", str(tmp_path), "plain").name
    record = registry.load()["sessions"][name]
    assert record["agent_pid"] and record["agent_started"] > NOW - 10 * 365 * DAY
    assert "agent_session_id" not in record

    monkeypatch.setattr(agent, "new_session_id", lambda: "picked-1")
    monkeypatch.setattr(agent, "start_cmd", lambda session_id: f"fakeagent {session_id}")
    name = ops.start("fakeagent", str(tmp_path), "given").name
    assert registry.load()["sessions"][name]["agent_session_id"] == "picked-1"

    name = ops.resume_session("fakeagent", "resumed-1", str(tmp_path), "again").name
    assert registry.load()["sessions"][name]["agent_session_id"] == "resumed-1"


POLITE = """trap '' INT
echo ready
while read line; do
  echo "$line" >> {log}
  [ "$line" = /exit ] && exit 0
done
"""


STUBBORN = """trap '' INT
echo ready
while read line; do :; done
"""


def launch(tmp_path, name, script):
    path = tmp_path / f"{name}.sh"
    path.write_text(script.format(log=tmp_path / f"{name}.log"))
    assert Session.new(name, str(tmp_path))
    Session.send_keys(name, f"sh {path}", "Enter")
    deadline = time.monotonic() + 5
    # Not agent_running: a command of the shell's own startup files would do for it.
    while "ready" not in CapturePane.screen(name).splitlines():
        assert time.monotonic() < deadline, "the agent never started"
        time.sleep(0.05)
    assert agent_running(name)


def test_a_draft_is_cleared_before_exit(tmux_server, tmp_path):
    launch(tmp_path, "polite", POLITE)
    Session.send_keys("polite", "half a draft")

    result = stop_agent("polite")

    assert result == StopResult(sent_exit=True, exited=True, forced=False, tmux_killed=True)
    assert (tmp_path / "polite.log").read_text().splitlines() == ["/exit"]
    assert not Session.has("polite")


def test_quit_ends_the_agent_and_keeps_its_tmux_session(tmux_server, tmp_path):
    launch(tmp_path, "polite", POLITE)

    assert quit_agent("polite") == StopResult(sent_exit=True, exited=True, forced=False, tmux_killed=False)
    assert not agent_running("polite") and Session.has("polite")


def test_an_agent_that_wont_exit_is_forced(tmux_server, tmp_path, monkeypatch):
    monkeypatch.setattr(core_session, "_EXIT_TIMEOUT", 1.0)
    launch(tmp_path, "stubborn", STUBBORN)

    result = stop_agent("stubborn")

    assert result == StopResult(sent_exit=True, exited=False, forced=True, tmux_killed=True)
    assert not Session.has("stubborn")


def test_an_agent_that_quits_on_ctrl_c_is_not_sent_exit(fake_agents, tmp_path):
    assert Session.new("quick", str(tmp_path))
    Session.send_keys("quick", "fakeagent", "Enter")
    deadline = time.monotonic() + 5
    while not agent_running("quick"):
        assert time.monotonic() < deadline
        time.sleep(0.1)

    result = stop_agent("quick")

    assert result == StopResult(sent_exit=False, exited=True, forced=False, tmux_killed=True)


def test_a_session_with_no_agent_is_just_closed(tmux_server, tmp_path):
    assert Session.new("idle", str(tmp_path))
    result = stop_agent("idle")
    assert result == StopResult(sent_exit=False, exited=True, forced=False, tmux_killed=True)


def test_a_session_stopped_from_a_process_of_its_own_still_goes(tmux_server, tmp_path):
    launch(tmp_path, "self", POLITE)
    ops.stop_detached("self", [{"name": "self", "managed": True, "tool": "claude"}])
    deadline = time.monotonic() + 20
    while Session.has("self"):
        assert time.monotonic() < deadline, "the detached stop never closed the session"
        time.sleep(0.2)
    assert "/exit" in (tmp_path / "self.log").read_text()


@pytest.mark.parametrize("pinned", [False, True])
def test_stop_ignores_other_panes_and_closes_them(tmux_server, tmp_path, pinned):
    launch(tmp_path, "shared", POLITE)
    for command in ("split-window", "new-window"):
        assert tmux.run(command, "-t", tmux.pane_target("shared"), "sh -c 'sleep 60; true'").returncode == 0
    pane = StopPane.active("shared") if pinned else None

    result = stop_agent("shared", pane=pane, agent_alive=lambda: agent_running("shared"))

    assert result == StopResult(sent_exit=True, exited=True, forced=False, tmux_killed=True)
    assert (tmp_path / "shared.log").read_text().splitlines() == ["/exit"]
    assert not Session.has("shared")


def test_pinned_stop_quits_the_original_pane_and_refuses_a_replacement(tmux_server, tmp_path):
    launch(tmp_path, "original", POLITE)
    pane = StopPane.active("original")
    assert pane is not None and pane.present()
    alive = lambda: agent_running("original")  # noqa: E731
    assert stop_agent("original", pane=pane, agent_alive=alive) == StopResult(True, True, False, True)
    assert (tmp_path / "original.log").read_text().splitlines() == ["/exit"]
    assert not Session.has("original") and pane.present() is False

    launch(tmp_path, "original", POLITE)
    renamed = StopPane.active("original")
    assert renamed is not None and renamed != pane
    assert tmux.run("rename-session", "-t", "=original", "renamed").returncode == 0
    assert renamed.present()
    launch(tmp_path, "original", POLITE)
    for action in (pane.interrupt, pane.exit, pane.kill):
        with pytest.raises(PasteError):
            action()
    for action in (renamed.interrupt, renamed.exit, renamed.kill):
        with pytest.raises(PasteError):
            action()
    assert Session.has("original") and Session.has("renamed")
    assert (tmp_path / "original.log").read_text().splitlines() == ["/exit"]


def test_a_stop_which_was_asked_for_is_told_from_an_agent_that_ended(fake_agents, tmp_path):
    for name in ("asked", "died"):
        Sessions.start("fakeagent", str(tmp_path), name=name)
    panes = Sessions.panes()
    assert {"asked", "died"} <= set(panes) and all(pid > 0 for found in panes.values() for pid in found.values())
    pid = registry.load()["sessions"]["died"]["agent_pid"]
    assert Sessions.agent_identity("died", pid) and Sessions.agent_identity("died", pid + 1) is None
    os.kill(pid, 9)
    Sessions.get("asked").stop()
    assert Sessions.stop_asked("asked") and Sessions.stop_asked("died") is None
    # A session started again under its name is not one somebody closed.
    Sessions.start("fakeagent", str(tmp_path), name="asked")
    assert Sessions.stop_asked("asked") is None
