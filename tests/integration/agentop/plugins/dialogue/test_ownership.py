"""A dialogue signals only the process it can show it started, and closes only tmux sessions it started."""

import json
import os
import shutil
import signal
import subprocess
import sys
from functools import partial
from types import SimpleNamespace

import psutil
import pytest

from agentop import ops as agent_ops
from agentop import procid
from agentop.core import records
from agentop.plugins.dialogue import scenarios
from agentop.plugins.dialogue.model import LOCK_FILE, Wrote
from agentop.core.tmux import Session
from tests.support.children import IGNORE_TERM, elsewhere, running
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
    record(directory, pid=newcomer.pid, pid_started=elsewhere(procid.started_of(newcomer.pid)))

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

    assert ops.remove_dialogue(directory.name) == {"ok": True, "sessions_left": []}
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

    assert ops.remove_dialogue(directory.name) == {"ok": True, "sessions_left": []}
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
    other_projects = _agent("default")
    record(directory, session_a=other_projects)

    assert ops.remove_dialogue(directory.name) == {"ok": True, "sessions_left": [other_projects]}
    assert Session.has(other_projects)


# -- a clock step (psutil's create_time moves with the boot time it adds)

REAL_CREATE = psutil.Process.create_time


@pytest.fixture
def clock_step(monkeypatch):
    monkeypatch.setattr(psutil.Process, "create_time", lambda self: REAL_CREATE(self) + 60)


def test_a_clock_step_does_not_stop_a_dialogue_being_removed_while_its_orchestrator_runs(child, tmux_server, clock_step):
    directory = seed_dialogue(status="running")
    proc = runner_like(child)
    record(directory, pid=proc.pid, pid_started=procid.started_of(proc.pid))

    result = ops.remove_dialogue(directory.name)

    assert result["ok"] is True and not directory.exists()
    assert proc.wait(5) == -signal.SIGTERM, "removed while it kept running"


def test_a_record_with_a_wall_clock_start_survives_a_clock_step_by_its_command_line(child, tmux_server, clock_step):
    directory = seed_dialogue(status="running")
    proc = runner_like(child)
    record(directory, pid=proc.pid, pid_started=REAL_CREATE(psutil.Process(proc.pid)))

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert proc.wait(5) == -signal.SIGTERM


def test_a_wall_clock_start_beside_another_command_line_is_a_reused_pid(child, tmux_server):
    directory = seed_dialogue(status="running")
    other = child()
    record(directory, pid=other.pid, pid_started=REAL_CREATE(psutil.Process(other.pid)) - 3600)

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert running(other)


# -- the launch and the runner both save the orchestrator's identity, in either order

def stub_launch(monkeypatch, popen):
    monkeypatch.setattr(ops.agent_ops, "start", lambda *a, **k: SimpleNamespace(name="x"))
    monkeypatch.setattr(ops.Session, "fix_size", lambda *a: None)
    monkeypatch.setattr(ops, "time", SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(ops, "subprocess", SimpleNamespace(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired))


@pytest.fixture
def launched():
    procs = []
    yield procs
    for proc in procs:
        proc.kill()
        proc.wait()


def launch(monkeypatch, launched, directory, *, in_the_window=None):
    meta = ops.DialogueMeta.load(directory.name)
    real = subprocess.Popen

    def popen(cmd, **kw):
        launched.append(real([sys.executable, "-c", "import time; time.sleep(120)"], **kw))
        if in_the_window:
            in_the_window(launched[-1])
        return launched[-1]

    stub_launch(monkeypatch, popen)
    return ops.launch_dialogue(meta)


def runner_writes(directory, proc, *, with_identity):
    """What the runner's first update does, before the launch has saved the PID."""
    fields = {"status": "running"}
    if with_identity:
        fields |= {"pid": proc.pid, "pid_started": procid.started_of(proc.pid)}
    assert ops.DialogueMeta.load(directory.name).update_when(lambda m: True, fields)


@pytest.mark.parametrize("with_identity", [True, False])
def test_a_runner_that_is_already_running_is_not_ended_by_the_launch(monkeypatch, tmux_server, launched, with_identity):
    directory = seed_dialogue(status="starting")

    result = launch(monkeypatch, launched, directory, in_the_window=lambda p: runner_writes(directory, p, with_identity=with_identity))

    assert result["ok"] is True
    assert running(launched[0])
    assert saved(directory)["status"] == "running"
    assert saved(directory)["pid"] == launched[0].pid
    assert saved(directory)["pid_started"] == procid.started_of(launched[0].pid)


def test_the_runners_first_update_keeps_the_identity_the_launch_saved(monkeypatch, tmux_server, launched):
    directory = seed_dialogue(status="starting")
    runner_copy = ops.DialogueMeta.load(directory.name)  # read before the launch saved anything

    assert launch(monkeypatch, launched, directory)["ok"] is True
    assert runner_copy.update_when(lambda m: m.status == "starting", {"status": "running"})

    assert saved(directory)["status"] == "running"
    assert saved(directory)["pid"] == launched[0].pid and saved(directory)["pid_started"]


def test_a_stop_in_the_launch_window_ends_the_process_just_started(monkeypatch, tmux_server, launched):
    directory = seed_dialogue(status="starting")

    result = launch(monkeypatch, launched, directory, in_the_window=lambda p: record(directory, status="stopped"))

    assert result["ok"] is False
    assert launched[0].wait(5) is not None
    assert saved(directory)["status"] == "stopped" and saved(directory)["pid"] is None


def test_a_stop_after_a_running_runner_wrote_its_identity_still_ends_it(monkeypatch, tmux_server, launched):
    directory = seed_dialogue(status="starting")
    assert launch(monkeypatch, launched, directory, in_the_window=lambda p: runner_writes(directory, p, with_identity=True))["ok"]

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert launched[0].wait(5) == -signal.SIGTERM
    assert saved(directory)["status"] == "stopped"


def test_a_remove_in_the_launch_window_ends_the_process_just_started(monkeypatch, tmux_server, launched):
    directory = seed_dialogue(status="starting")

    result = launch(monkeypatch, launched, directory, in_the_window=lambda p: ops.shutil.rmtree(directory))

    assert result["ok"] is False
    assert launched[0].wait(5) is not None
    assert not directory.exists()


def test_a_stop_whose_read_came_before_the_launch_saved_its_pid_ends_that_process_too(child, tmux_server, monkeypatch):
    directory = seed_dialogue(status="starting")
    proc = child()
    real = ops._end_orchestrator
    calls = []

    def end(meta):
        if not calls:  # the launch saves its PID after this stop read the dialogue with none
            ops.DialogueMeta.load(directory.name).update_when(
                lambda m: True, {"pid": proc.pid, "pid_started": procid.started_of(proc.pid)}
            )
        calls.append(meta.pid)
        return real(meta)

    monkeypatch.setattr(ops, "_end_orchestrator", end)

    assert ops.stop_dialogue(directory.name)["ok"] is True
    assert calls == [None, proc.pid]
    assert proc.wait(5) == -signal.SIGTERM
    assert saved(directory)["status"] == "stopped" and saved(directory)["pid"] is None


def test_a_remove_whose_read_came_before_the_launch_saved_its_pid_ends_that_process_too(child, tmux_server, monkeypatch):
    directory = seed_dialogue(status="starting")
    proc = child()
    real = ops._end_orchestrator
    calls = []

    def end(meta):
        if not calls:
            ops.DialogueMeta.load(directory.name).update_when(
                lambda m: True, {"pid": proc.pid, "pid_started": procid.started_of(proc.pid)}
            )
        calls.append(meta.pid)
        return real(meta)

    monkeypatch.setattr(ops, "_end_orchestrator", end)

    assert ops.remove_dialogue(directory.name)["ok"] is True
    assert proc.wait(5) == -signal.SIGTERM
    assert not directory.exists()


def test_a_dialogue_removed_meanwhile_is_not_brought_back_by_a_late_write(tmux_server):
    directory = seed_dialogue(status="running")
    meta = ops.DialogueMeta.load(directory.name)
    ops.shutil.rmtree(directory)

    assert meta.update_when(lambda m: True, {"status": "completed"}) is Wrote.MISSING
    assert not directory.exists()


def test_a_runner_started_after_a_stop_does_not_run(tmux_server):
    from agentop.plugins.dialogue.model import Dialogue
    from agentop.plugins.dialogue.orchestrator import DialogueOrchestrator

    directory = seed_dialogue(status="stopped")
    shutil.copy(scenarios.default_path(), directory / "scenario.toml")
    orchestrator = DialogueOrchestrator(Dialogue.from_meta(ops.DialogueMeta.load(directory.name)))
    orchestrator.run()
    assert saved(directory)["status"] == "stopped"


def test_a_running_runner_saves_its_own_identity_with_its_first_update(tmux_server, monkeypatch):
    from agentop.plugins.dialogue.model import Dialogue
    from agentop.plugins.dialogue.orchestrator import DialogueOrchestrator

    directory = seed_dialogue(status="starting")
    shutil.copy(scenarios.default_path(), directory / "scenario.toml")
    orchestrator = DialogueOrchestrator(Dialogue.from_meta(ops.DialogueMeta.load(directory.name)))
    seen = {}

    def loop():
        seen.update(saved(directory))

    monkeypatch.setattr(orchestrator, "_loop", loop)
    orchestrator.run()

    assert seen["status"] == "running"
    assert seen["pid"] == os.getpid() and seen["pid_started"] == procid.started_of(os.getpid())
    assert saved(directory)["pid"] is None  # and clears them on the way out


# -- tmux sessions are the dialogue's by agentop's record, whether or not an agent runs in them

def stray_session(directory, name, project=None):
    assert Session.new(name, "/tmp")
    records.upsert_session(name, {"project": project or directory.name, "managed": True, "status": "starting"})


def test_a_session_whose_agent_never_came_up_is_closed_by_its_record(tmux_server):
    directory = seed_dialogue(status="running", session_a="diaabc12a-1", session_b="diaabc12b-1")
    stray_session(directory, "diaabc12a-1")
    assert Session.new("diaabc12b-1", "/tmp")
    records.upsert_session("diaabc12b-1", {"project": directory.name, "managed": True, "status": "running"})  # its agent exited

    assert ops.stop_dialogue(directory.name) == {"ok": True, "sessions_left": []}
    assert not Session.has("diaabc12a-1") and not Session.has("diaabc12b-1")


def test_an_interrupted_launch_closes_its_sessions(tmux_server):
    directory = seed_dialogue(status="starting", session_a="diaabc12a-1", session_b="")
    record(directory, start_time="2020-01-01T00:00:00+00:00")
    stray_session(directory, "diaabc12a-1")

    ops.list_dialogues()

    assert saved(directory)["status"] == "error"
    assert not Session.has("diaabc12a-1")


def test_a_session_the_records_put_elsewhere_or_nowhere_is_left_open(tmux_server):
    directory = seed_dialogue(status="completed", session_a="diaabc12a-1", session_b="diaabc12b-1")
    stray_session(directory, "diaabc12a-1", project="default")
    assert Session.new("diaabc12b-1", "/tmp")

    assert ops.remove_dialogue(directory.name) == {"ok": True, "sessions_left": ["diaabc12a-1", "diaabc12b-1"]}
    assert Session.has("diaabc12a-1") and Session.has("diaabc12b-1")


def test_bulk_removal_names_the_sessions_it_left_open(tmux_server):
    directory = seed_dialogue(status="stopped", session_a="diaabc12a-1", session_b="")
    assert Session.new("diaabc12a-1", "/tmp")

    result = ops.remove_dialogues_by_status("stopped")

    assert result == {"ok": True, "removed": ["abc12345"], "kept": {}, "sessions_left": {"abc12345": ["diaabc12a-1"]}}
    assert not directory.exists() and Session.has("diaabc12a-1")


def test_the_command_prints_the_sessions_removal_left_open(tmux_server):
    from tests.integration.agentop.plugins.dialogue.test_cli import agentop

    directory = seed_dialogue(status="stopped", session_a="diaabc12a-1", session_b="")
    assert Session.new("diaabc12a-1", "/tmp")

    one = agentop("dialogue", "remove", "--id", directory.name)
    assert one.returncode == 0 and "Left open" in one.stdout and "diaabc12a-1" in one.stdout

    seed_dialogue(status="stopped", session_a="diaabc12a-1", session_b="")
    many = agentop("dialogue", "remove", "--status", "stopped", "--yes")
    assert many.returncode == 0 and "left open" in many.stdout and "diaabc12a-1" in many.stdout


# -- meta.json is replaced whole: a reader never sees half of it

def test_a_read_in_the_middle_of_a_write_sees_the_old_meta(monkeypatch, tmux_server):
    directory = seed_dialogue(status="running")
    meta = ops.DialogueMeta.load(directory.name)
    seen = []
    real_dump = json.dump

    def dump_with_a_reader(data, fp, **kw):
        text = json.dumps(data, **kw)
        fp.write(text[: len(text) // 2])
        fp.flush()
        seen.append(ops.DialogueMeta.read(directory.name))  # a reader arrives with the write half done
        fp.write(text[len(text) // 2 :])

    monkeypatch.setattr("agentop.jsonfile.json.dump", dump_with_a_reader)
    assert meta.update_when(lambda m: True, {"status": "completed"}) is Wrote.SAVED
    monkeypatch.setattr("agentop.jsonfile.json.dump", real_dump)

    (found, state), = seen
    assert state == "ok" and found.status == "running", "a reader saw a half-written meta.json"
    assert saved(directory)["status"] == "completed"


def test_the_lock_is_a_file_of_its_own_that_is_not_listed_nor_content(tmux_server):
    directory = seed_dialogue(status="running")
    (directory / "progress.md").write_text("notes")
    meta = ops.DialogueMeta.load(directory.name)
    assert meta.update_when(lambda m: True, {"status": "completed"})

    assert (directory / LOCK_FILE).exists()
    assert [row["path"] for row in ops.list_files(directory.name)] == ["brief.md", "progress.md"]
    assert ops.read_file(directory.name, LOCK_FILE) is None
    assert oct((directory / "meta.json").stat().st_mode & 0o777) == "0o600"
    assert ops.DialogueMeta.load(directory.name).status == "completed"  # the owner reads it as before


def test_a_late_write_neither_brings_back_a_removed_folder_nor_its_lock(tmux_server):
    directory = seed_dialogue(status="completed")
    meta = ops.DialogueMeta.load(directory.name)
    assert ops.remove_dialogue(directory.name)["ok"]

    assert meta.update_when(lambda m: True, {"status": "stopped"}) is Wrote.MISSING
    assert not directory.exists()


# -- unreadable is not removed

def damage(directory):
    (directory / "meta.json").write_text('{"id": "abc')


def test_an_unreadable_meta_during_the_launch_check_does_not_end_the_orchestrator(monkeypatch, tmux_server, launched):
    directory = seed_dialogue(status="starting")

    result = launch(monkeypatch, launched, directory, in_the_window=lambda p: damage(directory))

    assert result["ok"] is False and str(launched[0].pid) in result["error"] and "left running" in result["error"]
    assert running(launched[0])


@pytest.mark.parametrize("act", [ops.stop_dialogue, ops.remove_dialogue])
def test_stop_and_remove_do_not_call_an_unreadable_dialogue_not_found(tmux_server, act):
    directory = seed_dialogue(status="running")
    damage(directory)

    result = act(directory.name)

    assert result["ok"] is False and result["unverified"] is True and "cannot be read" in result["error"]
    assert directory.exists()
