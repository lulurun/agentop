"""A dialogue signals only the process it can show it started, and closes only tmux sessions it started."""

import json
import signal
import subprocess
import sys
from functools import partial
from types import SimpleNamespace

import pytest

from agentop import ops as agent_ops
from agentop import procid
from agentop.core.tmux import Session
from tests.support.children import IGNORE_TERM, running
from tests.support.dialogue import seed_dialogue

pytest.importorskip("agentop.plugins.dialogue")

from agentop.plugins.dialogue import ops  # noqa: E402

NAME = "debate_topic_abc12345"
RUNNER_TAIL = ("-m", "agentop.plugins.dialogue.runner")


def record(directory, **fields):
    path = directory / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def saved(directory):
    return json.loads((directory / "meta.json").read_text())


def runner_like(child, name=NAME):
    """A process whose command line ends as an orchestrator's does."""
    return child("import time; time.sleep(120)", *RUNNER_TAIL, name)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(ops.procid, "terminate", partial(procid.terminate, grace=0.4, kill_wait=2))


def test_a_stale_record_naming_an_unrelated_process_leaves_it_alone(child, tmux_server):
    directory = seed_dialogue(status="running")
    other = child()
    record(directory, pid=other.pid)

    result = ops.stop_dialogue(directory.name)

    assert result["ok"] is False and result["unverified"] is True
    assert str(other.pid) in result["error"] and "meta.json" in result["error"]
    assert running(other)
    assert saved(directory)["status"] == "running" and saved(directory)["pid"] == other.pid


def test_removal_keeps_the_dialogue_when_its_process_is_not_shown_to_be_its_own(child, tmux_server):
    directory = seed_dialogue(status="running")
    other = child()
    record(directory, pid=other.pid)

    assert ops.remove_dialogue(directory.name)["ok"] is False
    assert directory.exists() and running(other)


def test_a_reused_pid_means_the_orchestrator_ended_and_stop_finishes(child, tmux_server):
    directory = seed_dialogue(status="running")
    newcomer = child()
    record(directory, pid=newcomer.pid, pid_started=procid.started_of(newcomer.pid) - 3600)

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert running(newcomer)
    assert saved(directory)["status"] == "stopped" and saved(directory)["pid"] is None
    assert saved(directory)["pid_started"] is None


def test_a_gone_orchestrator_lets_removal_finish(child, tmux_server):
    directory = seed_dialogue(status="running")
    proc = child()
    started = procid.started_of(proc.pid)
    proc.kill()
    proc.wait()
    record(directory, pid=proc.pid, pid_started=started)

    assert ops.remove_dialogue(directory.name) == {"ok": True}
    assert not directory.exists()


def test_a_verified_orchestrator_is_stopped(child, tmux_server):
    directory = seed_dialogue(status="running")
    proc = child()
    record(directory, pid=proc.pid, pid_started=procid.started_of(proc.pid))

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert proc.wait(5) == -signal.SIGTERM
    assert saved(directory)["status"] == "stopped"


def test_a_verified_orchestrator_ignoring_sigterm_is_killed(child, tmux_server):
    directory = seed_dialogue(status="running")
    proc = child(IGNORE_TERM)
    record(directory, pid=proc.pid, pid_started=procid.started_of(proc.pid))

    assert ops.remove_dialogue(directory.name) == {"ok": True}
    assert proc.wait(5) == -signal.SIGKILL
    assert not directory.exists()


def test_a_record_without_a_start_time_is_verified_by_its_command_line(child, tmux_server):
    directory = seed_dialogue(status="running")
    proc = runner_like(child)
    record(directory, pid=proc.pid)

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert proc.wait(5) == -signal.SIGTERM


@pytest.mark.parametrize(
    "argv",
    [
        (*RUNNER_TAIL, "debate_topic_other0000"),
        ("-m", "other.runner", NAME),
        (f"{' '.join(RUNNER_TAIL)} {NAME}",),
        (NAME,),
    ],
)
def test_an_unrelated_command_line_never_verifies_a_record_without_a_start_time(child, tmux_server, argv):
    directory = seed_dialogue(status="running")
    other = child("import time; time.sleep(120)", *argv)
    record(directory, pid=other.pid)

    assert ops.stop_dialogue(directory.name)["ok"] is False
    assert running(other)


@pytest.mark.parametrize("pid", ["abc", True, 1, -7, 1.5])
@pytest.mark.parametrize("started", [None, "x", True])
def test_a_malformed_record_is_kept_and_nothing_is_signalled(tmux_server, pid, started):
    directory = seed_dialogue(status="running")
    record(directory, pid=pid, pid_started=started)

    assert ops.stop_dialogue(directory.name)["ok"] is False
    assert ops.remove_dialogue(directory.name)["ok"] is False
    assert directory.exists() and saved(directory)["status"] == "running"


def test_bulk_removal_goes_on_past_a_dialogue_it_cannot_remove(child, tmux_server):
    stuck = seed_dialogue("debate_topic_aaaa1111", status="error")
    fine = seed_dialogue("debate_topic_bbbb2222", status="error")
    other, ours = child(), child()
    record(stuck, pid=other.pid)
    record(fine, pid=ours.pid, pid_started=procid.started_of(ours.pid))

    result = ops.remove_dialogues_by_status("error")

    assert result["removed"] == ["bbbb2222"] and list(result["kept"]) == ["aaaa1111"]
    assert stuck.exists() and not fine.exists()
    assert running(other) and ours.wait(5) == -signal.SIGTERM


def test_stopping_all_goes_on_past_a_dialogue_it_cannot_stop(child, tmux_server):
    stuck = seed_dialogue("debate_topic_aaaa1111", status="running")
    fine = seed_dialogue("debate_topic_bbbb2222", status="running")
    other, ours = child(), child()
    record(stuck, pid=other.pid)
    record(fine, pid=ours.pid, pid_started=procid.started_of(ours.pid))

    stopped, left = ops.stop_running()

    assert stopped == ["debate_topic_bbbb2222"] and list(left) == ["debate_topic_aaaa1111"]
    assert running(other) and ours.wait(5) == -signal.SIGTERM


def test_a_save_without_an_identity_reads_as_a_record_without_one(tmux_server):
    directory = seed_dialogue(status="running")
    record(directory, pid=None)
    assert ops.stop_dialogue(directory.name)["ok"] is True


def test_the_orchestrator_started_by_a_launch_is_saved_with_its_identity(monkeypatch, child, tmux_server):
    directory = seed_dialogue(status="starting")
    meta = ops.DialogueMeta.load(directory.name)
    monkeypatch.setattr(ops.agent_ops, "start", lambda *a, **k: type("R", (), {"name": "x"})())
    monkeypatch.setattr(ops.Session, "fix_size", lambda *a: None)
    monkeypatch.setattr(ops, "time", SimpleNamespace(sleep=lambda s: None))
    launched = []
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        launched.append(real_popen([sys.executable, "-c", "import time; time.sleep(120)", *cmd[1:]], **kw))
        return launched[-1]

    monkeypatch.setattr(ops, "subprocess", SimpleNamespace(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired))
    try:
        assert ops.launch_dialogue(meta)["ok"] is True
        assert saved(directory)["pid"] == launched[0].pid
        assert saved(directory)["pid_started"] == procid.started_of(launched[0].pid)
        assert procid.standing(ops._claim(ops.DialogueMeta.load(directory.name))) is procid.Standing.VERIFIED
    finally:
        launched[0].kill()
        launched[0].wait()


def test_a_stop_during_the_launch_ends_the_orchestrator_just_started(monkeypatch, tmux_server):
    directory = seed_dialogue(status="starting")
    meta = ops.DialogueMeta.load(directory.name)
    monkeypatch.setattr(ops.agent_ops, "start", lambda *a, **k: type("R", (), {"name": "x"})())
    monkeypatch.setattr(ops.Session, "fix_size", lambda *a: None)
    monkeypatch.setattr(ops, "time", SimpleNamespace(sleep=lambda s: None))
    launched = []
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        launched.append(real_popen([sys.executable, "-c", "import time; time.sleep(120)"], **kw))
        record(directory, status="stopped")
        return launched[-1]

    monkeypatch.setattr(ops, "subprocess", SimpleNamespace(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired))
    try:
        assert ops.launch_dialogue(meta)["ok"] is False
        assert launched[0].wait(5) is not None
        assert saved(directory)["status"] == "stopped" and saved(directory)["pid"] is None
    finally:
        launched[0].kill()
        launched[0].wait()


def _agent(project, tool="fakeagent"):
    return agent_ops.start(tool, "/tmp", short_name="diaabc1", project=project, readonly=True, counted=False).name


def test_only_the_dialogues_own_tmux_sessions_are_closed(fake_agents):
    directory = seed_dialogue(status="running", session_a="x", session_b="diaabc12b-1")
    ours = _agent(directory.name)
    record(directory, session_a=ours)
    assert Session.new("diaabc12b-1", "/tmp")  # same name as the record's, in no project's records

    result = ops.stop_dialogue(directory.name)

    assert result == {"ok": True, "sessions_left": ["diaabc12b-1"]}
    assert not Session.has(ours)
    assert Session.has("diaabc12b-1")


def test_another_projects_session_is_not_closed_though_the_record_names_it(fake_agents):
    directory = seed_dialogue(status="completed", session_a="x", session_b="")
    elsewhere = _agent("default")
    record(directory, session_a=elsewhere)

    assert ops.remove_dialogue(directory.name) == {"ok": True}
    assert Session.has(elsewhere)
