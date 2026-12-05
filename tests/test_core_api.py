import time

import pytest

from agentop import core
from agentop.core import api, events, feed, records
from agentop.core.tmux import Session
from tests.test_projects import wait_for_screen


@pytest.fixture
def local_feed():
    status_feed = feed.StatusFeed()
    api.use_feed(status_feed)
    yield status_feed
    api.use_feed(None)


def started(tmp_path, name="core-dev", **fields):
    return core.start(core.StartSpec(tool="fakeagent", work_dir=str(tmp_path), name=name, display_name="dev", **fields))


def test_a_started_session_is_listed_got_and_sent_to(fake_agents, tmp_path):
    heard = []
    off = core.on("send_message", heard.append)
    agent = started(tmp_path, description="tries the core")
    try:
        assert (agent.id, agent.tool, agent.project, agent.work_dir) == ("core-dev", "fakeagent", "default", str(tmp_path))
        assert [a.id for a in core.list()] == ["core-dev"] and core.list(project="other") == []
        got = core.get("core-dev")
        assert (got.display_name, got.description, got.pid) == ("dev", "tries the core", agent.pid)
        core.send("core-dev", "hello core")
        wait_for_screen("core-dev", "got: hello core")
        events.drain()
        assert [(e.name, e.session_id, e.payload["kind"]) for e in heard] == [("send_message", "core-dev", "message")]
        with pytest.raises(core.NotReady):
            got.send_message("   ")
    finally:
        off()


def test_get_refuses_a_session_that_is_not_running(fake_agents):
    with pytest.raises(core.SessionNotFound):
        core.get("nobody")


def test_a_taken_name_is_refused_before_anything_is_written(fake_agents, tmp_path):
    started(tmp_path)
    with pytest.raises(core.StartFailed):
        started(tmp_path)
    assert records.load()["sessions"]["core-dev"]["display_name"] == "dev"


def test_a_failed_start_keeps_its_tmux_session_and_says_so_in_its_record(fake_agents, tmp_path):
    with pytest.raises(core.StartFailed):
        core.start(core.StartSpec(tool="brokenagent", work_dir=str(tmp_path), name="broken-1"))
    assert Session.has("broken-1")
    assert records.load()["sessions"]["broken-1"]["status"] == "failed"


def test_wait_returns_the_first_idle_after_the_send(fake_agents, tmp_path, local_feed):
    agent = started(tmp_path)
    sent = time.time()
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", sent - 5, "hook", "Stop"))
    with pytest.raises(TimeoutError):
        agent.wait(core.State.IDLE, after=sent, timeout=0.3, poll=0.05)
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", sent + 1, "hook", "Stop"))
    status = agent.wait(core.State.IDLE, after=sent, timeout=2, poll=0.05)
    assert (status.state, status.detail, status.source) == (core.State.IDLE, "done", "hook")


def test_a_question_on_screen_is_not_idle(local_feed):
    local_feed.publish(feed.SessionStatus.of("s", "input", 1, "hook", "PermissionRequest"))
    assert api._status("s") == core.Status(core.State.NON_IDLE, 1, "hook", "input")
    assert api._status("unseen").state == core.State.NON_IDLE


def test_update_changes_the_fields_a_caller_owns(fake_agents, tmp_path):
    from agentop import projects

    projects.create("alpha", "projects")
    started(tmp_path)
    core.update("core-dev", display_name="renamed", description="d", project="alpha")
    agent = core.get("core-dev")
    assert (agent.display_name, agent.description, agent.project) == ("renamed", "d", "alpha")
    with pytest.raises(ValueError):
        core.update("core-dev", tool="codex")
    with pytest.raises(core.SessionNotFound):
        core.update("nobody", description="x")


def test_an_ended_session_leaves_the_list_and_is_history(fake_agents, tmp_path, monkeypatch):
    agent = started(tmp_path)
    records.upsert_session(agent.id, {"agent_session_id": "conv-1"})
    monkeypatch.setattr(api.history, "last_active", lambda tool, conversation: 1000.0)
    assert core.history_list() == []
    core.stop(agent.id)
    assert core.list() == []
    [past] = core.history_list()
    assert (past.id, past.conversation_id, past.work_dir, past.display_name) == ("core-dev", "conv-1", str(tmp_path), "dev")
    assert core.history_get("core-dev") == past
    assert core.history_list(project="other") == []


def test_current_id_is_only_an_agentop_session(monkeypatch):
    monkeypatch.setattr(Session, "current", staticmethod(lambda: "core-dev"))
    assert core.current_id() is None
    records.upsert_session("core-dev", {"managed": True})
    assert core.current_id() == "core-dev"


def test_attach_is_read_only_when_asked():
    assert core.attach_argv("dev", read_only=True)[-5:] == ["attach-session", "-f", "read-only,ignore-size", "-t", "=dev"]


def test_the_core_exports_what_its_api_does():
    from agentop.core import _API

    assert _API == set(api.__all__)


def test_ask_returns_the_reply_once_the_turn_it_started_ends(fake_agents, tmp_path, local_feed):
    import threading

    from agentop import ops

    started(tmp_path)
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", time.time() - 60, "hook", "Stop"))

    def turn_ends():
        wait_for_screen("core-dev", "got: what now")
        local_feed.publish(feed.SessionStatus.of("core-dev", "done", time.time(), "hook", "Stop"))

    threading.Thread(target=turn_ends, daemon=True).start()
    reply = ops.ask("core-dev", "what now", sender="tests", timeout=5)
    assert "[agentop send from tests]" in reply and "got: what now" in reply


def test_agentop_history_lists_only_agentops_ended_sessions(fake_agents, tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from agentop import cli

    agent = started(tmp_path)
    records.upsert_session(agent.id, {"agent_session_id": "conv-1", "ai_title": "Tries the core"})
    monkeypatch.setattr(api.history, "last_active", lambda tool, conversation: 1000.0)
    core.stop(agent.id)
    args = argparse.Namespace(json=False, project=None, tool=None, limit=50)
    cli.cmd_history(args)
    out = capsys.readouterr().out
    assert "dev" in out and "Tries the core" in out
    cli.cmd_history(argparse.Namespace(**{**vars(args), "json": True}))
    [item] = json.loads(capsys.readouterr().out)
    assert (item["id"], item["conversation_id"]) == ("core-dev", "conv-1")


def test_stop_ends_a_session_whose_agent_already_exited(fake_agents, tmp_path):
    import os
    import signal

    agent = started(tmp_path)
    os.kill(agent.pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while core.list() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert core.list() == [] and Session.has(agent.id)
    assert core.stop(agent.id).tmux_killed and not Session.has(agent.id)
    with pytest.raises(core.SessionNotFound):
        core.stop(agent.id)
