from agentop.core.status.feed import SessionStatus, StatusFeed


def test_subscribers_receive_only_their_session_and_latest_value():
    feed = StatusFeed()
    first = feed.subscribe("one")
    second = feed.subscribe("one")
    other = feed.subscribe("two")
    feed.publish(SessionStatus.of("one", "working", 1, "hook"))
    feed.publish(SessionStatus.of("one", "done", 2, "hook", "Stop"))
    assert first.get_nowait().state == "idle"
    assert second.get_nowait().detail == "done"
    assert other.empty()
    late = feed.subscribe("one")
    assert late.get_nowait().detail == "done"
    feed.unsubscribe("one", late)
    feed.clear()
    cleared = first.get_nowait()
    assert (cleared.state, cleared.detail) == ("non_idle", "unknown")
    assert feed.subscribe("one").empty()
