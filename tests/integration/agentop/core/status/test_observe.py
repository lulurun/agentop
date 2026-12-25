"""The observer against a private tmux: what it asks, what it remembers, and what each way of ending looks like."""

import os
import time
from pathlib import Path

import pytest

from agentop import procid
from agentop.core import tmux
from agentop.core.status import observe
from agentop.core.status.observe import HealthObserver, HealthTarget
from tests.support.tmux import _new

SCREENS = Path(__file__).parents[4] / "support/agent_screens"
READS = {"list-panes", "capture-pane", "display-message"}


@pytest.fixture
def asked(monkeypatch):
    """The tmux commands run, by their verbs."""
    calls, run = [], tmux.run

    def recording(*args, **kwargs):
        calls.append([args[0], *(args[i + 1] for i, a in enumerate(args[:-1]) if a == ";")])
        return run(*args, **kwargs)

    monkeypatch.setattr(tmux, "run", recording)
    return calls


def show(name, screen):
    """A session whose agent process, a `cat`, drew one of the captured screens."""
    _new(name)
    width, _, height = screen.rsplit("-", 1)[1].partition("x")
    tmux.run("resize-window", "-t", f"={name}:", "-x", width, "-y", height)
    text = "\n".join((SCREENS / f"{screen}.ansi").read_text().rstrip().splitlines())
    source = Path(os.environ["AGENTOP_HOME"]) / f"{name}.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("\x1b[2J\x1b[H" + text)
    tmux.run("respawn-pane", "-k", "-t", f"={name}:", f"cat {source}; exec cat")
    last = text.splitlines()[-1].split("\x1b")[0].strip()[:12]
    deadline = time.time() + 10
    while time.time() < deadline:
        pid = int(tmux.first_panes("#{pane_pid}")[name])
        if last in tmux.CapturePane.screen(name) and Path(f"/proc/{pid}/comm").read_text().strip() == "cat":
            return HealthTarget(name, screen.split("-")[0], pid, procid.started_of(pid))
        time.sleep(0.05)
    pytest.fail(f"{screen} was not drawn")


def test_several_sessions_take_one_listing_and_one_capture(tmux_server, asked):
    # Pane ids of every last digit: tmux took "%3" in a mark for a time format.
    for n in range(8):
        _new(f"other-{n}")
    targets = [show("a", "claude-trust-44x40"), show("b", "codex-limit-100x40"), show("c", "claude-decoy-100x40")]
    asked.clear()
    observer = HealthObserver()
    now = time.time() + 2
    found = observer.look(targets, now=now)
    assert {k: v.state for k, v in found.items()} == {"a": "waiting_permission", "b": "quota_exhausted", "c": "active"}
    assert [calls[0] for calls in asked] == ["list-panes", "capture-pane"]
    assert {verb for calls in asked for verb in calls} == READS
    asked.clear()
    assert observer.look(targets, found, now + 10)["a"].since == found["a"].since
    assert [calls[0] for calls in asked] == ["list-panes"]  # nothing printed since
    # Another size draws the screen anew.
    tmux.run("resize-window", "-t", "=c:", "-x", "80")
    asked.clear()
    observer.look(targets, found, now + 20)
    assert asked[1].count("capture-pane") == 1


def test_the_ways_to_end(tmux_server):
    killed, dead, exited = (show(name, "claude-decoy-100x40") for name in ("killed", "dead", "exited"))
    tmux.run("set-option", "-w", "-t", "=dead:", "remain-on-exit", "on")
    tmux.run("kill-session", "-t", "=killed")
    os.kill(dead.pid, 9)
    # The shell of a session lives on after its agent.
    exited = HealthTarget("exited", "claude", 2 ** 22 + 1, exited.started)
    deadline = time.time() + 5
    while tmux.first_panes("#{pane_dead}")["dead"] != "1" and time.time() < deadline:
        time.sleep(0.05)
    unnamed = [HealthTarget(t.session, "claude") for t in (killed, dead)]
    assert {k: v.detail for k, v in HealthObserver().look([killed, dead, exited]).items()} == dict.fromkeys(
        ("killed", "dead", "exited"), "agent_gone")
    assert {k: v.detail for k, v in HealthObserver().look(unnamed).items()} == {"killed": "session_gone", "dead": "pane_dead"}


def test_no_answer_from_tmux_is_not_an_end(tmux_server, monkeypatch):
    target = show("a", "claude-decoy-100x40")
    # The two listings of a pass disagree: the session came or went between them.
    monkeypatch.setattr(tmux, "first_panes", lambda *_: {})
    assert HealthObserver().look([target], live={"a": 0})["a"].state == "unknown"
    monkeypatch.setattr(tmux, "first_panes", lambda *_: None)
    assert HealthObserver().look([target], live={})["a"].detail == "tmux_no_answer"


def test_a_pane_gone_before_its_capture_leaves_the_rest_unread(tmux_server):
    show("a", "claude-trust-44x40")
    show("b", "claude-trust-44x40")
    panes = tmux.first_panes("#{pane_id}")
    shown = observe.captures([panes["a"], "%99999", panes["b"]])
    assert "Trust this folder?" in shown[0] and shown[1:] == [None, None]


def test_what_a_pane_prints_cannot_pass_for_the_end_of_its_capture(tmux_server):
    show("a", "claude-trust-44x40")
    show("b", "claude-decoy-100x40")
    panes = tmux.first_panes("#{pane_id}")
    tmux.run("send-keys", "-t", "=a:", "agentop-0", "Enter")
    time.sleep(0.2)
    first, second = observe.captures([panes["a"], panes["b"]])
    assert "agentop-0" in first and "The brief quotes" in second and "agentop-" not in second


def test_only_the_end_of_a_long_event_file_is_read_first(tmux_server, monkeypatch):
    from agentop.core.status import hooks
    path = hooks.event_path("a")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = '{"event": "UserPromptSubmit", "at": 1.0, "tool": "claude"}\n'
    path.write_text(line * 20_000 + '{"event": "Stop", "at": 2.0, "tool": "claude"}\n')
    applied = []
    apply = hooks.Status.apply
    monkeypatch.setattr(hooks.Status, "apply", lambda self, item: (applied.append(1), apply(self, item)))
    reader = hooks.EventReader("a", observe.EVENT_TAIL)
    assert (reader.read().state, reader.read().cause) == ("done", "Stop")
    assert len(applied) <= observe.EVENT_TAIL // len(line) + 1
