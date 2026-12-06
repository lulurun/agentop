"""Tidying the default project: which sessions idle long enough are closed, or closed to make room."""

from agentop import ops


def row(name, last, status="running", project="default", counted=True):
    return {"id": name, "project": project, "managed": True, "counted": counted, "status": status,
            "created_at": last, "tmux": {"session": name}}


def test_tidying_closes_only_idle_default_sessions():
    now = 1_000_000.0
    rows = [row("old", 0), row("fresh", 0), row("coord", 0, project="big"), row("agent", 0, counted=False), row("boot", 0, status="starting")]
    activity = {"old": now - 25 * 3600, "fresh": now - 3600, "coord": now - 99 * 3600, "agent": now - 99 * 3600}
    assert [r["id"] for r in ops.idle_to_close(rows, activity, 24, now)] == ["old"]
    assert ops.idle_to_close(rows, activity, 0, now) == []


def test_room_is_made_from_the_session_idle_longest_if_idle_long_enough():
    now = 1_000_000.0
    rows = [row("a", 0), row("b", 0)]
    assert ops.room_to_make(rows, {"a": now - 700, "b": now - 3000}, now)["id"] == "b"
    assert ops.room_to_make(rows, {"a": now - 60, "b": now - 120}, now) is None
