import time

import pytest

from agentop import core
from agentop.core import (
    Projects,
    Sessions,
    SessionState,
    StateInfo,
    events,
    past_session,
    records,
)
from agentop.core.status import feed
from agentop.core.tmux import Session
from tests.test_projects import wait_for_screen


@pytest.fixture
def local_feed():
    status_feed = feed.StatusFeed()
    Sessions.use_feed(status_feed)
    yield status_feed
    Sessions.use_feed(None)


def started(tmp_path, name="core-dev", **fields):
    return Sessions.start("fakeagent", str(tmp_path), name=name, display_name="dev", **fields)


def test_a_started_session_is_listed_got_and_sent_to(fake_agents, tmp_path):
    heard = []
    off = Sessions.on("send_message", heard.append)
    agent = started(tmp_path, description="tries the core")
    try:
        assert (agent.id, agent.tool, agent.project, agent.work_dir) == ("core-dev", "fakeagent", "default", str(tmp_path))
        assert [a.id for a in Sessions.list()] == ["core-dev"] and Sessions.list(project="other") == []
        got = Sessions.get("core-dev")
        assert (got.display_name, got.description, got.pid) == ("dev", "tries the core", agent.pid)
        got.send("hello core")
        wait_for_screen("core-dev", "got: hello core")
        events.drain()
        assert [(e.name, e.session_id, e.payload["kind"]) for e in heard] == [("send_message", "core-dev", "message")]
        with pytest.raises(core.NotReady):
            got.send("   ")
    finally:
        off()


def test_get_refuses_a_session_that_is_not_running(fake_agents):
    with pytest.raises(core.SessionNotFound):
        Sessions.get("nobody")


def test_a_taken_name_is_refused_before_anything_is_written(fake_agents, tmp_path):
    started(tmp_path)
    with pytest.raises(core.StartFailed):
        started(tmp_path)
    assert records.load()["sessions"]["core-dev"]["display_name"] == "dev"


def test_a_failed_start_keeps_its_tmux_session_and_says_so_in_its_record(fake_agents, tmp_path):
    with pytest.raises(core.StartFailed):
        Sessions.start("brokenagent", str(tmp_path), name="broken-1")
    assert Session.has("broken-1")
    assert records.load()["sessions"]["broken-1"]["status"] == "failed"


def test_wait_returns_the_first_idle_after_the_send(fake_agents, tmp_path, local_feed):
    agent = started(tmp_path)
    sent = time.time()
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", sent - 5, "hook", "Stop"))
    with pytest.raises(TimeoutError):
        agent.wait(SessionState.IDLE, after=sent, timeout=0.3, poll=0.05)
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", sent + 1, "hook", "Stop"))
    state = agent.wait(SessionState.IDLE, after=sent, timeout=2, poll=0.05)
    assert (state.state, state.detail, state.source) == (SessionState.IDLE, "done", "hook")
    assert agent.state is SessionState.IDLE


def test_a_question_on_screen_is_not_idle(local_feed):
    local_feed.publish(feed.SessionStatus.of("s", "input", 1, "hook", "PermissionRequest"))
    assert Sessions.state_info("s") == StateInfo(SessionState.NON_IDLE, 1, "hook", "input")
    assert Sessions.state_info("unseen").state == SessionState.NON_IDLE


def test_update_changes_the_fields_a_caller_owns(fake_agents, tmp_path):

    Projects.create("alpha", owner="projects")
    started(tmp_path)
    Sessions.update("core-dev", display_name="renamed", description="d", project="alpha")
    agent = Sessions.get("core-dev")
    assert (agent.display_name, agent.description, agent.project) == ("renamed", "d", "alpha")
    with pytest.raises(ValueError):
        Sessions.update("core-dev", tool="codex")
    with pytest.raises(core.SessionNotFound):
        Sessions.update("nobody", description="x")


def test_an_ended_session_leaves_the_list_and_is_history(fake_agents, tmp_path, monkeypatch):
    agent = started(tmp_path)
    records.upsert_session(agent.id, {"agent_session_id": "conv-1"})
    monkeypatch.setattr(past_session.history, "last_active", lambda tool, conversation: 1000.0)
    assert Sessions.list_past() == []
    agent.stop()
    assert Sessions.list() == []
    [past] = Sessions.list_past()
    assert (past.id, past.conversation_id, past.work_dir, past.display_name) == ("core-dev", "conv-1", str(tmp_path), "dev")
    assert Sessions.get_past("core-dev") == past
    assert Sessions.list_past(project="other") == []


def test_current_id_is_only_an_agentop_session(monkeypatch):
    monkeypatch.setattr(Session, "current", staticmethod(lambda: "core-dev"))
    assert Sessions.current_id() is None
    records.upsert_session("core-dev", {"managed": True})
    assert Sessions.current_id() == "core-dev"


def test_attach_is_read_only_when_asked():
    assert Sessions.attach_argv("dev", read_only=True)[-5:] == ["attach-session", "-f", "read-only,ignore-size", "-t", "=dev"]


def test_the_core_exports_what_its_api_does():
    from agentop.core import _API

    assert all(getattr(core, name) for name in _API)
    assert {"Sessions", "Projects", "Session", "PastSession", "Project", "SessionState", "ProjectState", "SessionInfo", "ProjectInfo"} <= _API


def test_the_reply_is_read_once_the_turn_it_started_ends(fake_agents, tmp_path, local_feed):
    import threading

    agent = started(tmp_path)
    local_feed.publish(feed.SessionStatus.of("core-dev", "done", time.time() - 60, "hook", "Stop"))

    def turn_ends():
        wait_for_screen("core-dev", "got: what now")
        local_feed.publish(feed.SessionStatus.of("core-dev", "done", time.time(), "hook", "Stop"))

    threading.Thread(target=turn_ends, daemon=True).start()
    sent = time.time()
    Sessions.send_to(agent.id, "what now", sender="tests")
    agent.wait(SessionState.IDLE, after=sent, timeout=5, poll=0.05)
    reply = agent.last_reply()
    assert "[agentop send from tests]" in reply and "got: what now" in reply


def test_a_wait_ends_when_its_caller_stops_it(fake_agents, tmp_path, local_feed):
    agent = started(tmp_path)
    asked = []
    assert agent.wait(SessionState.IDLE, after=time.time() + 60, timeout=5, poll=0.01,
                      stop=lambda: asked.append(1) or len(asked) > 3) is None
    assert len(asked) == 4


def test_agentop_past_session_list_shows_only_agentops_ended_sessions(fake_agents, tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from agentop import cli

    agent = started(tmp_path)
    records.upsert_session(agent.id, {"agent_session_id": "conv-1", "ai_title": "Tries the core"})
    monkeypatch.setattr(past_session.history, "last_active", lambda tool, conversation: 1000.0)
    Sessions.stop(agent.id)
    args = argparse.Namespace(json=False, project="default", limit=50)
    cli.cmd_past_list(args)
    out = capsys.readouterr().out
    assert "dev" in out and "Tries the core" in out
    cli.cmd_past_list(argparse.Namespace(**{**vars(args), "json": True}))
    [item] = json.loads(capsys.readouterr().out)
    assert (item["id"], item["conversation_id"]) == ("core-dev", "conv-1")


def test_stop_ends_a_session_whose_agent_already_exited(fake_agents, tmp_path):
    import os
    import signal

    agent = started(tmp_path)
    os.kill(agent.pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while Sessions.list() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert Sessions.list() == [] and Session.has(agent.id)
    assert Sessions.stop(agent.id).tmux_killed and not Session.has(agent.id)
    with pytest.raises(core.SessionNotFound):
        Sessions.stop(agent.id)


def test_send_to_says_which_session_a_prompt_is_from(fake_agents, tmp_path):
    from agentop.core import NotReady

    sender = started(tmp_path, name="core-a", description="")
    target = Sessions.start("fakeagent", str(tmp_path), name="core-b", display_name="b")
    assert Sessions.send_to("core-b", "from a", sender=sender) == target
    wait_for_screen("core-b", "[agentop send from default/dev]")
    Sessions.send_to("core-b", "from a person")
    wait_for_screen("core-b", "got: from a person")
    watcher = Sessions.start("fakeagent", str(tmp_path), name="core-c", display_name="c", readonly=True)
    with pytest.raises(NotReady):
        Sessions.send_to(watcher.id, "not to a read-only one")
    with pytest.raises(core.SessionNotFound):
        Sessions.send_to("nobody", "hi")


def test_read_is_the_screen_and_the_scrollback(fake_agents, tmp_path):
    agent = started(tmp_path)
    agent.send("read me")
    wait_for_screen("core-dev", "got: read me")
    assert "got: read me" in agent.read() and "got: read me" in agent.read(scrollback=True)
