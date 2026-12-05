"""The busy/idle spec's reading of the feed, and the adapters' screen checks it depends on, without live CLIs."""

import sys
from pathlib import Path

import pytest

from agentop import agentclis

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "spec"))
import status_support


def seen(*items):
    return [{"at": at, "state": state, "since": at} for at, state in items]


def check(observations):
    return status_support.check_transition(observations, sent=10, began=15, ended=35, margin=3)


def test_idle_busy_for_the_whole_command_then_idle_passes():
    found = check(seen((1, "idle"), (12, "working"), (37, "done")))
    assert (found["initial"], found["final"], found["busy_observed_at"]) == ("idle", "done", 12)


@pytest.mark.parametrize("observations", [
    seen((1, "unknown"), (12, "working"), (37, "done")),
    seen((1, "idle"), (37, "done")),
    # Idle shortly before the command ends is still a false idle.
    seen((1, "idle"), (12, "working"), (33, "done"), (36, "working"), (39, "done")),
    seen((1, "idle"), (12, "working"), (20, "input"), (21, "working"), (37, "done")),
    seen((1, "idle"), (12, "working")),
    seen((1, "done"), (12, "working"), (34, "done")),
])
def test_anything_else_fails(observations):
    with pytest.raises(AssertionError):
        check(observations)


def test_antigravity_background_task_is_busy():
    agent = agentclis.get_agent("antigravity")
    assert agent.busy("● running\n? for shortcuts   low · 1 task(s) · /tasks\n\n")
    assert agent.busy("Generating...\nesc to cancel   low")
    assert not agent.busy("I started 1 task(s) · earlier\n>\n? for shortcuts   low")


def test_claude_uncoloured_placeholder_is_an_empty_input_line():
    agent = agentclis.get_agent("claude")
    below = "\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    assert agent.input_problem('❯\xa0\x1b[7mT\x1b[0mry "create a util logging.py that…"' + below) is None
    assert agent.input_problem('❯\xa0Try "this" please\x1b[7m \x1b[0m' + below) is not None
