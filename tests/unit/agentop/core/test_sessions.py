from agentop import core
from agentop.core import (
    Sessions,
    SessionState,
    StateInfo,
    records,
)
from agentop.core.status import feed
from agentop.core.tmux import Session
from tests.support.core_sessions import local_feed

__all__ = ["local_feed"]


def test_a_question_on_screen_is_not_idle(local_feed):
    local_feed.publish(feed.SessionStatus.of("s", "input", 1, "hook", "PermissionRequest"))
    assert Sessions.state_info("s") == StateInfo(SessionState.NON_IDLE, 1, "hook", "input")
    assert Sessions.state_info("unseen").state == SessionState.NON_IDLE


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
