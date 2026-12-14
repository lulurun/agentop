"""Tidying the default project: which sessions idle long enough are closed."""

import json
import time
from types import SimpleNamespace

import pytest

from agentop import ops
from agentop.core import (
    OpsError,
    Projects,
)
from agentop.core.tmux import Session
from agentop.harnesses import catalogue
from tests.support.clear import row


@pytest.mark.parametrize(("sessions", "message"), [
    ([], "don't see"),
    ([row("eiger-1"), row("eiger-2")], "Several"),
    ([row("eiger-1", managed=False)], "not started by agentop"),
    ([row("eiger-1", readonly=True)], "read-only"),
    ([row("eiger-1", tmux=None)], "no tmux session"),
    ([row("eiger-1", pid=2**22 + 1)], "has exited"),
])
def test_unsafe_targets_are_refused(sessions, message):
    with pytest.raises(OpsError, match=message):
        ops.clear("eiger", sessions)


def test_the_target_is_looked_up_in_the_given_project():
    sessions = [row("dev-a", project="alpha", display_name="dev", readonly=True),
                row("dev-b", project="beta", display_name="dev", tmux=None)]
    with pytest.raises(OpsError, match="dev-b has no tmux"):
        ops.clear("dev", sessions, "beta")
    with pytest.raises(OpsError, match="dev-a is read-only"):
        ops.clear("alpha/dev", sessions, "beta")


def test_after_turn_helper_rechecks_open_workers_before_clearing(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOP_HOME', str(tmp_path))
    guard = tmp_path / 'relay.json'
    guard.write_text(json.dumps({'workers': {}}))
    job = ops._after_turn_job('fox')
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({'id':'one','since':time.time(),'then':'Continue','guard_file':str(guard)}))

    def wait_for_end(then, *, since, wanted):
        assert wanted()
        guard.write_text(json.dumps({'workers': {'W1': {'status':'open'}}}))
        assert not wanted()
        for invalid in (None, {'storage': 'pointer'}, {'workers': []}, {'workers': {'W1': {}}}):
            guard.write_text(json.dumps(invalid))
            assert not wanted()
        return False

    monkeypatch.setattr(ops.Sessions, 'get', lambda sid: SimpleNamespace(clear_after_turn=wait_for_end))
    ops._clear_after_turn_now('fox', 'one')
    assert not job.exists()
    assert json.loads(ops.after_turn_result_path('fox').read_text()) == {'id':'one','cleared':False}


def test_after_turn_guard_can_count_only_the_callers_workers(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOP_HOME', str(tmp_path))
    guard = tmp_path / 'relay.json'
    guard.write_text(json.dumps({'workers': {'expert': {'status':'open','coordinator':'paxton'}}}))
    job = ops._after_turn_job('fox')
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({'id':'one','since':time.time(),'then':'Continue','guard_file':str(guard),'guard_role':'fox'}))
    def clear(then, *, since, wanted):
        assert wanted()
        return True
    monkeypatch.setattr(ops.Sessions, 'get', lambda sid: SimpleNamespace(clear_after_turn=clear))
    ops._clear_after_turn_now('fox', 'one')
    assert json.loads(ops.after_turn_result_path('fox').read_text())['cleared']


def idle_row(name, last, status="running", project="default", counted=True):
    return {"id": name, "project": project, "managed": True, "counted": counted, "status": status,
            "created_at": last, "tmux": {"session": name}}


def test_tidying_closes_only_idle_default_sessions():
    now = 1_000_000.0
    rows = [idle_row("old", 0), idle_row("fresh", 0), idle_row("coord", 0, project="big"), idle_row("agent", 0, counted=False), idle_row("boot", 0, status="starting")]
    activity = {"old": now - 25 * 3600, "fresh": now - 3600, "coord": now - 99 * 3600, "agent": now - 99 * 3600}
    assert [r["id"] for r in ops.idle_to_close(rows, activity, 24, now)] == ["old"]
    assert ops.idle_to_close(rows, activity, 0, now) == []


def test_idle_hours_are_the_hosts_setting_or_a_day(monkeypatch):
    assert ops.idle_hours() == 24
    catalogue.settings_path().parent.mkdir(parents=True, exist_ok=True)
    for saved, hours in ((12, 12), (0, 0), (-1, 24), ("x", 24), (True, 24)):
        catalogue.settings_path().write_text(json.dumps({"idle_hours": saved}))
        assert ops.idle_hours() == hours


def test_a_session_inside_the_project_needs_no_extra_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    repo = Projects.folder("alpha") / "code" / "app"
    repo.mkdir()

    assert ops._launch_params({}, str(Projects.folder("alpha")), "alpha") == {}
    assert ops._launch_params({}, str(repo), "alpha") == {}
    assert ops._launch_params({}, str(tmp_path / "outside"), "alpha") == {
        "add_dir": str(Projects.folder("alpha"))
    }


def test_only_default_sessions_get_remote_control(tmp_path, monkeypatch):
    from agentop.harnesses.claude import ClaudeHarness

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    Projects.create("alpha", owner="plugin")
    assert ops._launch_params({}, str(tmp_path / "repo"), Projects.DEFAULT) == {"remote_control": True}
    assert "remote_control" not in ops._launch_params({}, str(tmp_path / "repo"), "alpha")
    assert ops._launch_params({"remote_control": False}, "/tmp", "default")["remote_control"] is False
    assert ops._launch_params(None, "/tmp", "default")["remote_control"] is True
    claude = ClaudeHarness()
    assert "--remote-control" not in claude.launch_cmd and "--remote-control" not in claude.get_resume_cmd("S")
    assert claude._build_cmd(claude.launch_cmd, {"remote_control": True}).endswith(" --remote-control")
    assert "--remote-control" not in claude._build_cmd(claude.launch_cmd, {"add_dir": "/x"})


def session(name, managed=True, **fields):
    return {"name": name, "tool": "fakeagent", "managed": managed, "tmux": {"session": name}, **fields}


def test_a_name_matches_ignoring_case_and_suffix():
    sessions = [session("Eiger-2953204"), session("Akimoto-9isl7o")]
    for target in ("eiger", "#Eiger", "EIGER-2953204"):
        assert ops.find_session(target, sessions)["name"] == "Eiger-2953204"


def test_a_full_name_wins_over_a_bare_one():
    sessions = [session("eiger"), session("eiger-e7")]
    assert ops.find_session("eiger", sessions)["name"] == "eiger"


def test_no_active_session_says_so():
    with pytest.raises(OpsError) as error:
        ops.find_session("Eiger", [session("Akimoto-9isl7o")])
    assert str(error.value) == "I don't see an active session called 'Eiger'"
    assert error.value.matches == []


def test_several_matches_are_listed():
    with pytest.raises(OpsError) as error:
        ops.find_session("eiger", [session("Eiger-1"), session("eiger-2")])
    assert error.value.matches == ["Eiger-1", "eiger-2"]


def test_a_session_agentop_did_not_start_gets_nothing():
    with pytest.raises(OpsError, match="not started by agentop"):
        ops.send("eiger", "deploy", [session("eiger-1", managed=False)])


def test_a_read_only_session_gets_nothing():
    # A dialogue's agents are read-only, as in the app's input bar.
    with pytest.raises(OpsError, match="is read-only"):
        ops.send("eiger", "deploy", [session("eiger-1", readonly=True)])


def test_a_name_is_looked_up_in_the_senders_project():
    sessions = [
        session("dev-a1", project="alpha", display_name="dev"),
        session("dev-b2", project="beta", display_name="dev"),
    ]
    assert ops.find_session("dev", sessions, "alpha")["name"] == "dev-a1"
    assert ops.find_session("Dev", sessions, "beta")["name"] == "dev-b2"
    assert ops.find_session("beta/dev", sessions, "alpha")["name"] == "dev-b2"
    with pytest.raises(OpsError, match="in gamma"):
        ops.find_session("dev", sessions, "gamma")


def test_prompts_into_one_session_queue_so_none_lands_between_a_paste_and_its_enter(monkeypatch):
    import threading

    from agentop.harnesses.base import Harness

    typed = []

    class Slow(Harness):
        name = "slow"

        def send_text(self, session, text):
            typed.append(text)
            time.sleep(0.05)
            typed.append("Enter")

    monkeypatch.setattr(Session, "leave_mode", staticmethod(lambda name: None))
    agent = Slow()
    threads = [threading.Thread(target=agent.deliver, args=("lead", f"p{n}")) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert typed[1::2] == ["Enter"] * 4
    assert sorted(typed[0::2]) == ["p0", "p1", "p2", "p3"]
