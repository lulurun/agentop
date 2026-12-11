

def test_event_subscribers_get_only_their_topics():
    from agentop.core import SessionState, StateInfo
    from agentop.core.events import Event
    from agentop.service.v3.common.stream import SessionStream

    stream = SessionStream()
    stream._sessions = {"one": {"id": "one", "status": "running"}}
    assert stream.snapshot_event()["states"]["one"]["state"] == "NON_IDLE"
    from agentop.core.status import feed

    stream.feed.publish(feed.SessionStatus.of("one", "done", 4.0, "hook", "Stop"))
    assert stream.snapshot_event()["states"] == {"one": {"id": "one", "state": "IDLE", "since": 4.0, "source": "hook", "detail": "done"}}
    everything, plugins_only = stream.subscribe(), stream.subscribe({"plugin"})
    assert everything.get_nowait()["type"] == "snapshot" and plugins_only.empty()
    stream.publish({"type": "plugin", "id": "x", "data": 1})
    stream._on_change(Event("change", "one", {"new": StateInfo(SessionState.IDLE, 5.0, "hook", "done")}))
    assert [everything.get_nowait()["type"] for _ in range(2)] == ["plugin", "session.state"]
    assert plugins_only.get_nowait()["type"] == "plugin" and plugins_only.empty()
    stream.resubscribe(plugins_only, {"session"})
    assert plugins_only.get_nowait()["type"] == "snapshot"
    stream._on_change(Event("change", "one", {"new": StateInfo(SessionState.NON_IDLE, 6.0, "hook", "working")}))
    assert plugins_only.get_nowait() == {"type": "session.state", "id": "one", "state": "NON_IDLE", "since": 6.0,
                                         "source": "hook", "detail": "working"}
