"""The busy/idle spec's reading of the feed, and the adapters' screen checks it depends on, without live CLIs."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentop import harnesses

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "spec"))
import containment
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
    agent = harnesses.get_agent("antigravity")
    assert agent.busy("● running\n? for shortcuts   low · 1 task(s) · /tasks\n\n")
    assert agent.busy("Generating...\nesc to cancel   low")
    assert not agent.busy("I started 1 task(s) · earlier\n>\n? for shortcuts   low")


def test_claude_uncoloured_placeholder_is_an_empty_input_line():
    agent = harnesses.get_agent("claude")
    below = "\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    assert agent.input_problem('❯\xa0\x1b[7mT\x1b[0mry "create a util logging.py that…"' + below) is None
    assert agent.input_problem('❯\xa0Try "refactor <filepath>"' + below) is None
    assert agent.input_problem('❯\xa0Try "this" please\x1b[7m \x1b[0m' + below) is not None
    # In colour the placeholder is dim, so the same words unstyled were typed.
    assert agent.input_problem('\x1b[38;5;244m────\x1b[39m\n❯\xa0Try "this"' + below) is not None


def listed_with(monkeypatch, home=None):
    asked = []

    def run(args, stdin):
        asked.append(args)
        return "gemini-x\tGemini X\n"

    if home:
        monkeypatch.setenv("AGENTOP_GEMINI_DIR", str(home))
    else:
        monkeypatch.delenv("AGENTOP_GEMINI_DIR", raising=False)
    harnesses.get_agent("antigravity").list_models(run)
    return asked


def test_antigravity_lists_models_from_the_moved_folder(monkeypatch, tmp_path):
    home = tmp_path / "with space"
    assert listed_with(monkeypatch, home) == [[f"--gemini_dir={home}", "models"]]
    assert listed_with(monkeypatch) == [["models"]]


@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_containment_lets_only_the_workspace_be_written(tmp_path, monkeypatch):
    workspace, elsewhere = tmp_path / "workspace", tmp_path / "host"
    workspace.mkdir()
    elsewhere.mkdir()
    tool = elsewhere / "faketool"
    tool.write_text("#!/bin/sh\necho host\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{elsewhere}{os.pathsep}{os.environ['PATH']}")
    sandbox = containment.Containment(workspace, workspace / "scratch", binary="faketool")
    sandbox.prepare()
    before = sandbox.host_state()
    assert sandbox.verify()["host_binary"] == str(tool)
    # An updater's two ways: write the binary in place, or rename a new one over it.
    script = f"echo 'echo updated' >> {tool}; echo new > {elsewhere}/new; mv {workspace}/scratch/tmp/x {tool}; touch /tmp/x"
    subprocess.run(sandbox.command("sh", "-c", script), timeout=30, check=False, capture_output=True)
    assert sandbox.host_state() == before and not (elsewhere / "new").exists()
    assert "updated" in sandbox.copy.read_text() and (workspace / "scratch" / "tmp" / "x").exists()
