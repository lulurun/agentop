"""Stopping an agent: clear its input, ask it to exit, and force it only when it won't."""

import time

import pytest

from agentop import ops
from agentop.core import session as core_session
from agentop.core import StopResult, tmux
from agentop.core.session import agent_running, quit_agent, stop_agent
from agentop.core.tmux import PasteError, Session, StopPane

# Ignores Ctrl-C like a real agent CLI, logs each line it reads, and quits on /exit.
POLITE = """trap '' INT
echo ready
while read line; do
  echo "$line" >> {log}
  [ "$line" = /exit ] && exit 0
done
"""

# Ignores Ctrl-C and /exit alike.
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
    while not agent_running(name):
        assert time.monotonic() < deadline, "the agent never started"
        time.sleep(0.1)
    time.sleep(0.3)  # let it reach `read`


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
