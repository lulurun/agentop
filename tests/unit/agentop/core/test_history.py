import pytest

from agentop.core import history
from agentop.core import records as registry
from tests.support.history import DAY, NOW


def record(**fields):
    return {"managed": True, "tool": "fakeagent", "work_dir": "/tmp", "created_at": NOW - 5 * DAY, **fields}


@pytest.fixture
def used(monkeypatch):
    """When each agent session's transcript was last written, by ID. Missing means it has none."""
    times: dict[str, float] = {}
    monkeypatch.setattr(history, "last_active", lambda tool, agent_id: times.get(agent_id))
    return times


def ids(items):
    return [i["id"] for i in items]


def test_only_sessions_used_within_the_window_newest_first(used):
    records = {
        "a-1": record(agent_session_id="A", display_name="alpha"),
        "b-2": record(agent_session_id="B"),
        "old-3": record(agent_session_id="OLD"),
        "gone-4": record(agent_session_id="GONE"),
    }
    used.update(A=NOW - 2 * DAY, B=NOW - 3600, OLD=NOW - 31 * DAY)
    items = history.list_history(records, set(), set(), 30 * DAY, now=NOW)
    assert ids(items) == ["b-2", "a-1"]
    assert items[1]["name"] == "alpha" and items[1]["session_id"] == "A"
    assert items[0]["name"] == "b"


def test_not_history_unless_agentop_started_it_and_it_has_ended(used):
    records = {
        "external": {"tool": "fakeagent", "agent_session_id": "E"},
        "dialogue-1": record(agent_session_id="D", readonly=True),
        "no-id-2": record(),
        "listed-3": record(agent_session_id="L"),
        "running-4": record(agent_session_id="R"),
        # Resumed: the old record's agent session is in use by a listed one.
        "before-5": record(agent_session_id="X"),
        "resumed-6": record(agent_session_id="X"),
    }
    used.update(E=NOW, D=NOW, L=NOW, R=NOW, X=NOW)
    items = history.list_history(records, {"listed-3", "resumed-6"}, {"R"}, 30 * DAY, now=NOW)
    assert items == []


def test_a_session_resumed_twice_is_listed_once_as_its_latest(used):
    records = {
        "first-1": record(agent_session_id="S", display_name="fix", created_at=NOW - 9 * DAY),
        "second-2": record(agent_session_id="S", display_name="fix 2026-01-01 10:00", created_at=NOW - DAY),
    }
    used["S"] = NOW - 3600
    items = history.list_history(records, set(), set(), 30 * DAY, now=NOW)
    assert ids(items) == ["second-2"]
    assert items[0]["name"] == "fix"


def test_an_ended_session_without_an_id_gets_it_from_the_tools_records(monkeypatch):
    class Agent:
        def session_id_after(self, pid, started):
            return {(11, 100.0): "T-11"}.get((pid, started))

    monkeypatch.setattr(history.harnesses, "get", lambda tool: Agent() if tool == "codex" else None)
    records = {
        "ended-1": record(tool="codex", agent_pid=11, agent_started=100.0),
        "unknown-2": record(tool="codex", agent_pid=12, agent_started=100.0),
        "listed-3": record(tool="codex", agent_pid=11, agent_started=100.0),
        "known-4": record(tool="codex", agent_pid=11, agent_started=100.0, agent_session_id="K"),
        "old-5": {"managed": True, "ended_at": NOW},
    }
    assert history.resolve_agent_ids(records, {"listed-3"}) == {"ended-1": {"agent_session_id": "T-11"}}


def test_a_past_session_is_found_by_its_name_for_its_files(monkeypatch):
    records = {"a-1": record(agent_session_id="A"), "dialogue-2": record(agent_session_id="D", readonly=True), "new-3": record()}
    monkeypatch.setattr(registry, "load", lambda: {"sessions": records})
    assert history.record("a-1") == {"id": "a-1", "tool": "fakeagent", "session_id": "A", "cwd": "/tmp"}
    assert [history.record(n) for n in ("dialogue-2", "new-3", "missing")] == [None, None, None]
