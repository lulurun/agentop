"""Launch stages on real login shells: a slow shell, a missing tool, a late shell, an interrupted start."""

import json
import threading
import time

import pytest

from agentop.core import Sessions, StartFailed, records
from agentop.core import harness as core_harness
from agentop.core import launch as launcher
from agentop.core.session import settle_interrupted
from agentop.core.tmux import CapturePane
from agentop.core.tmux import Session as TmuxSession
from tests.support.launch_shells import Agent, agents_in, settle, shell, starter

__all__ = ["shell"]

STALE = ("No such file", "no such file", "can't open", "not found", "Unknown command")


def wait_until(check, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(0.05)
    return check()


@pytest.mark.parametrize("tool", ["fakeagent", "claude"])
def test_a_shell_ready_after_the_limit_starts_nothing_and_runs_no_stale_script(shell, tmp_path, tool):
    name = f"late-{tool}"
    with pytest.raises(StartFailed) as failed:
        launcher.launch(Agent(shell_timeout=1.0, start_timeout=1.0, name=tool), "fakeagent", str(tmp_path), name=name)
    shell.open_gate()
    screen = settle(name, "LATE")
    time.sleep(0.5)
    assert agents_in(name) == [], screen
    assert not any(word in screen for word in STALE), screen
    error = failed.value
    assert (error.reason, error.confirmed) == ("shell_not_ready", True)
    assert "withdrawn" in error.why
    assert error.evidence["stage"] == "shell" and error.evidence["seconds"]["shell"] >= 1.0
    assert "pyenv-rehash" in error.evidence["running"]
    assert any(row["name"] == "pyenv-rehash" for row in error.evidence["slow"])
    assert any("pyenv-shim" in remedy for remedy in error.evidence["remedies"])
    assert "pyenv-rehash" in str(error)
    assert not launcher.launch_dir(name).exists()


@pytest.mark.parametrize("offset", [-0.6, 0.0, 0.6])
def test_a_shell_ready_around_the_limit_starts_one_agent_or_none(shell, tmp_path, offset):
    if shell.name not in ("bash", "zsh"):
        pytest.skip("the boundary is the same code for every shell")
    limit = 2.0
    timer = shell.open_gate(after=limit + offset)
    try:
        started = launcher.launch(Agent(shell_timeout=limit, start_timeout=3.0), "fakeagent", str(tmp_path), name="edge")
    except StartFailed as exc:
        started = None
        assert (exc.reason, exc.confirmed) == ("shell_not_ready", True)
    finally:
        timer.join()
    if started:
        time.sleep(0.5)
        assert agents_in("edge") == [started.pid]
        TmuxSession.send_keys("edge", "/exit", "Enter")
        assert wait_until(lambda: agents_in("edge") == [])
    screen = settle("edge", "EDGE")
    time.sleep(0.5)
    assert agents_in("edge") == [], screen
    assert not any(word in screen for word in STALE), screen
    if offset < 0:
        assert started, "a shell ready before the limit starts the agent"
    if offset > 0:
        assert not started, "a shell ready after the limit starts nothing"


def test_a_launch_withdrawn_by_another_process_during_the_shell_stage_starts_nothing(shell, tmp_path):
    """As Relay does when a Worker is ended while its shell is slow: the end need not wait for the shell limit."""
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    outcome = {}

    def run():
        try:
            outcome["started"] = launcher.launch(Agent(shell_timeout=30.0), "fakeagent", str(tmp_path), name="ended")
        except StartFailed as exc:
            outcome["failed"], outcome["at"] = exc, time.monotonic()

    thread = threading.Thread(target=run)
    thread.start()
    assert wait_until(lambda: (launcher.launch_dir("ended") / "cmd").exists())
    asked = time.monotonic()
    assert Sessions.withdraw_start("ended")
    thread.join(10)
    assert "started" not in outcome and outcome["at"] - asked < 2.0
    error = outcome["failed"]
    assert (error.reason, error.confirmed) == ("withdrawn", True)
    assert error.evidence["stage"] == "shell"
    shell.open_gate()
    screen = settle("ended", "ENDED")
    time.sleep(0.5)
    assert agents_in("ended") == [], screen
    assert not any(word in screen for word in STALE), screen
    assert not Sessions.start_pending("ended")


def test_a_start_within_a_budget_gives_the_shell_and_agent_no_more_than_it(shell, tmp_path):
    """Relay's roles start under its state lock: their start keeps a total budget whatever the shell limit is."""
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    began = time.monotonic()
    with launcher.start_within(1.5), pytest.raises(StartFailed) as failed:
        launcher.launch(Agent(shell_timeout=90.0, start_timeout=30.0), "fakeagent", str(tmp_path), name="budget")
    assert time.monotonic() - began < 4.0
    assert (failed.value.reason, failed.value.confirmed) == ("shell_not_ready", True)
    limits = failed.value.evidence["limits"]
    assert 1.0 <= limits["shell"] <= 1.5 and limits["total"] == 1.5
    shell.open_gate()
    settle("budget", "BUDGET")
    time.sleep(0.5)
    assert agents_in("budget") == []


def test_a_budget_covers_the_shell_and_agent_stages_together(shell, tmp_path):
    """The shell takes part of the budget; the agent, never seen, gets only what is left, not the budget again."""
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    timer = shell.open_gate(after=2.0)
    began = time.monotonic()
    try:
        with launcher.start_within(3.0), pytest.raises(StartFailed) as failed:
            launcher.launch(Agent(launch="sleep 30", shell_timeout=90.0, start_timeout=30.0), "sleep 30",
                            str(tmp_path), name="cap")
    finally:
        timer.join()
    took = time.monotonic() - began
    assert failed.value.reason == "agent_not_seen"
    assert took < 3.5, f"the start took {took:.2f}s of a 3 s budget"
    evidence = failed.value.evidence
    assert evidence["seconds"]["shell"] >= 1.9
    # The agent limit recorded is the one that applied: what the shell left of the budget.
    assert evidence["limits"]["agent"] <= 1.1 and evidence["limits"]["total"] == 3.0
    assert f"within {evidence['limits']['agent']:g}s" in str(failed.value)
    assert sum(evidence["seconds"].values()) < 3.5


def test_a_missing_tool_is_a_confirmed_failure_with_the_shells_own_error(shell, tmp_path):
    shell.open_gate()
    began = time.monotonic()
    with pytest.raises(StartFailed, match="not installed") as failed:
        launcher.launch(Agent(launch="no-such-agent-binary --flag"), "no-such-agent-binary --flag", str(tmp_path),
                        name="missing")
    assert time.monotonic() - began < 3
    error = failed.value
    assert (error.reason, error.confirmed, error.evidence["stage"]) == ("tool_missing", True, "agent")
    assert any("no-such-agent-binary" in line for line in error.evidence["screen"]), "\n".join(error.evidence["screen"])
    assert any("Install no-such-agent-binary" in remedy for remedy in error.evidence["remedies"])
    assert not any("pyenv" in remedy for remedy in error.evidence["remedies"])


def test_command_not_found_from_a_startup_file_does_not_fail_a_tool_that_starts(shell, tmp_path):
    shell.open_gate()
    shell.startup("some-unrelated-helper-xyz\necho 'zsh: command not found: compdef'\n")
    started = launcher.launch(Agent(), "fakeagent", str(tmp_path), name="noisy")
    assert agents_in("noisy") == [started.pid]
    assert started.identity and started.stages["shell"] >= 0 and started.stages["agent"] >= 0


def test_an_agent_that_exits_at_once_is_confirmed_with_its_status(shell, tmp_path):
    shell.open_gate()
    with pytest.raises(StartFailed, match="exited at once") as failed:
        launcher.launch(Agent(launch="sh -c 'exit 3'"), "sh -c 'exit 3'", str(tmp_path), name="quits")
    error = failed.value
    assert (error.reason, error.confirmed, error.evidence["exit_status"]) == ("agent_exited", True, 3)


def test_an_agent_not_seen_in_time_is_uncertain_and_its_offer_is_kept(shell, tmp_path):
    if shell.name != "bash":
        pytest.skip("one shell is enough")
    shell.open_gate()
    with pytest.raises(StartFailed, match="did not start within") as failed:
        launcher.launch(Agent(launch="sleep 30", start_timeout=1.0), "sleep 30", str(tmp_path), name="unseen")
    error = failed.value
    assert (error.reason, error.confirmed) == ("agent_not_seen", False)
    assert "sleep" in error.evidence["running"]
    assert launcher.launch_dir("unseen").exists()


def test_the_typed_line_starts_the_agent_once_however_often_it_runs(shell, tmp_path, monkeypatch):
    shell.open_gate()
    typed = []
    send = TmuxSession.send_keys

    def keep(name, *keys):
        typed.append(keys[0])
        send(name, *keys)

    monkeypatch.setattr(TmuxSession, "send_keys", keep)
    started = launcher.launch(Agent(), "fakeagent", str(tmp_path), name="once")
    TmuxSession.send_keys("once", "/exit", "Enter")
    assert wait_until(lambda: agents_in("once") == [])
    send("once", typed[0], "Enter")
    screen = settle("once", "AGAIN")
    time.sleep(0.5)
    assert agents_in("once") == [], screen
    assert started.pid


def test_the_agent_runs_in_the_users_shell_with_its_aliases_and_the_pane_stays(shell, tmp_path):
    shell.open_gate()
    shell.startup("alias myagent='fakeagent --via-alias'\n" if shell.name != "fish"
                  else "alias myagent 'fakeagent --via-alias'\n")
    long_arg = "m" * 6000
    started = launcher.launch(Agent(launch="myagent"), "myagent", str(tmp_path), name="aliased",
                              params={"model": long_arg})
    import psutil

    argv = psutil.Process(started.pid).cmdline()
    assert "--via-alias" in argv and long_arg in argv
    TmuxSession.send_keys("aliased", "/exit", "Enter")
    assert wait_until(lambda: agents_in("aliased") == [])
    settle("aliased", "STILL")


def test_evidence_hides_secrets_and_stays_bounded(shell, tmp_path):
    if shell.name != "bash":
        pytest.skip("one shell is enough")
    shell.startup("echo 'export OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz123456'\n"
                  "echo 'Authorization: Bearer abc.def.ghi'\n" + "echo noise-line\n" * 40
                  + "echo " + "x" * 500 + "\n")
    with pytest.raises(StartFailed) as failed:
        launcher.launch(Agent(shell_timeout=0.5), "fakeagent", str(tmp_path), name="secret")
    shell.open_gate()
    settle("secret", "SHOWN")
    text = json.dumps(failed.value.evidence)
    assert "sk-abc" not in text and "abc.def.ghi" not in text
    assert len(failed.value.evidence["screen"]) <= 15
    assert all(len(line) <= 200 for line in failed.value.evidence["screen"])


def test_redaction_keeps_ordinary_lines():
    assert launcher.redact("token=abc123 and path /home/me/.pyenv/shims") == "token=[redacted] and path /home/me/.pyenv/shims"
    assert launcher.redact("pyenv: cannot rehash: /home/me/.pyenv/shims/.pyenv-shim exists") == (
        "pyenv: cannot rehash: /home/me/.pyenv/shims/.pyenv-shim exists")
    assert "[redacted]" in launcher.redact("ghp_" + "a" * 36)


START = """
import sys, time
from agentop.core import harness, Sessions
from tests.support.launch_shells import Agent
agent = Agent(shell_timeout=60, start_timeout=60, launch={launch!r})
if {hold!r}:
    # Killed once its agent runs, before the start records it.
    agent.post_start_hook = lambda name: time.sleep(60)
harness.register(agent)
Sessions.start("fakeagent", {cwd!r}, name={name!r})
print("STARTED", flush=True)
time.sleep(60)
"""


def interrupted(tmp_path, name, launch, at, hold=False):
    """Start in a child process and kill it when `at(record)` holds, as a service restart would. Returns the record."""
    child = starter(START.format(launch=launch, cwd=str(tmp_path), name=name, hold=hold))
    try:
        assert wait_until(lambda: at(records.load(closed=True)["sessions"].get(name) or {}), timeout=20), child
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    return records.load(closed=True)["sessions"][name]


def register_agent(monkeypatch, **kwargs):
    agent = Agent(**kwargs)
    monkeypatch.setattr(core_harness, "get", lambda tool: agent if tool == "fakeagent" else None)
    return agent


def test_a_start_killed_while_the_shell_is_slow_is_settled_as_confirmed(shell, tmp_path, monkeypatch):
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    register_agent(monkeypatch)
    record = interrupted(tmp_path, "cut-shell", "fakeagent",
                         lambda r: r.get("status") == "starting" and launcher.launch_dir("cut-shell").exists())
    assert record["starter"]
    fields = settle_interrupted("cut-shell", record)
    assert fields["status"] == "failed"
    assert (fields["failure"]["reason"], fields["failure"]["confirmed"]) == ("interrupted", True)
    shell.open_gate()
    screen = settle("cut-shell", "AFTER")
    time.sleep(0.5)
    assert agents_in("cut-shell") == [] and not any(word in screen for word in STALE), screen


def test_a_start_killed_once_the_agent_runs_is_adopted(shell, tmp_path, monkeypatch):
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    register_agent(monkeypatch)
    shell.open_gate()
    record = interrupted(tmp_path, "cut-agent", "fakeagent", lambda r: agents_in("cut-agent"), hold=True)
    assert record["status"] == "starting"
    fields = settle_interrupted("cut-agent", record)
    assert fields["status"] == "running" and fields["agent_pid"] == agents_in("cut-agent")[0]
    assert fields["agent_identity"]


def test_a_start_killed_after_the_shell_took_it_is_uncertain_until_the_agent_shows(shell, tmp_path, monkeypatch):
    if shell.name not in ("bash", "zsh"):
        pytest.skip("bash and zsh")
    register_agent(monkeypatch)
    shell.open_gate()
    slow = "sh -c 'sleep 1.5; exec fakeagent'"
    record = interrupted(tmp_path, "cut-took", slow,
                         lambda r: r.get("status") == "starting" and launcher.Offer("cut-took").taken())
    fields = settle_interrupted("cut-took", record)
    assert (fields["failure"]["reason"], fields["failure"]["confirmed"]) == ("interrupted", False)
    assert wait_until(lambda: agents_in("cut-took"))
    records.upsert_session("cut-took", fields)
    assert settle_interrupted("cut-took", records.load(closed=True)["sessions"]["cut-took"]) is None


def test_a_running_starter_is_never_settled(shell, tmp_path, monkeypatch):
    if shell.name != "bash":
        pytest.skip("one shell is enough")
    register_agent(monkeypatch)
    child = starter(START.format(launch="fakeagent", cwd=str(tmp_path), name="busy", hold=False))
    try:
        assert wait_until(lambda: (records.load(closed=True)["sessions"].get("busy") or {}).get("status") == "starting")
        assert settle_interrupted("busy", records.load(closed=True)["sessions"]["busy"]) is None
        shell.open_gate()
        assert wait_until(lambda: (records.load(closed=True)["sessions"].get("busy") or {}).get("status") == "running")
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    assert CapturePane.screen("busy")
