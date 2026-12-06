"""Tidying the default project: which sessions idle long enough are closed."""

import json

from agentop import ops
from agentop.harnesses import catalogue


def row(name, last, status="running", project="default", counted=True):
    return {"id": name, "project": project, "managed": True, "counted": counted, "status": status,
            "created_at": last, "tmux": {"session": name}}


def test_tidying_closes_only_idle_default_sessions():
    now = 1_000_000.0
    rows = [row("old", 0), row("fresh", 0), row("coord", 0, project="big"), row("agent", 0, counted=False), row("boot", 0, status="starting")]
    activity = {"old": now - 25 * 3600, "fresh": now - 3600, "coord": now - 99 * 3600, "agent": now - 99 * 3600}
    assert [r["id"] for r in ops.idle_to_close(rows, activity, 24, now)] == ["old"]
    assert ops.idle_to_close(rows, activity, 0, now) == []


def test_idle_hours_are_the_hosts_setting_or_a_day(monkeypatch):
    assert ops.idle_hours() == 24
    catalogue.settings_path().parent.mkdir(parents=True, exist_ok=True)
    for saved, hours in ((12, 12), (0, 0), (-1, 24), ("x", 24), (True, 24)):
        catalogue.settings_path().write_text(json.dumps({"idle_hours": saved}))
        assert ops.idle_hours() == hours
