"""Listing past sessions: one project's, only its own transcripts looked for, the newest few when asked."""

import asyncio
import os
import threading
from collections import Counter

import pytest

from agentop import ops
from agentop.core import OpsError, Projects, SessionNotFound, Sessions, history, past_session
from agentop.core import harness as harnesses
from agentop.core import records as registry
from agentop.service.v3.core import routes
from tests.support.relay_history import World

BASE = 1_700_000_000.0


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = World(tmp_path, monkeypatch)
    for name in ("alpha", "beta"):
        Projects.create(name, owner="core", fresh=True)
    return made


@pytest.fixture
def looked(monkeypatch):
    """The conversations whose transcripts were looked for, by any of the lookups."""
    seen = Counter()
    for tool in ("claude", "codex"):
        kind = type(harnesses.get(tool))
        one = kind.transcript_files
        if many := getattr(kind, "find_transcripts", None):
            def find_transcripts(self, ids, many=many):
                seen.update(ids)
                return many(self, ids)

            monkeypatch.setattr(kind, "find_transcripts", find_transcripts)

        def transcript_files(self, sid, root=None, one=one):
            seen[sid] += 1
            return one(self, sid, root)

        monkeypatch.setattr(kind, "transcript_files", transcript_files)
    return seen


def transcript(world, tool, thread, at):
    path = world.claude_log(thread, {"n": 1}) if tool == "claude" else world.rollout(thread)
    os.utime(path, (at, at))
    return path


def past(world, project, count, *, prefix=None, at=BASE):
    """`count` ended sessions, the higher numbered used later, alternating tools. Returns their ids."""
    prefix = prefix or project
    rows = {}
    for n in range(count):
        tool, thread = ("claude", "codex")[n % 2], f"{prefix}-thread-{n:04d}"
        transcript(world, tool, thread, at + n)
        rows[f"{prefix}-{n:04d}"] = {**world.saved(project, tool, thread, "ended"), "display_name": f"{prefix}{n}",
                                     "created_at": at + n}
    world.register(rows)
    return list(rows)


def ids(rows):
    return [row["id"] if isinstance(row, dict) else row.id for row in rows]


@pytest.mark.parametrize("count", [20, 320])
def test_the_newest_20_of_one_project_look_for_no_other_projects_transcripts(world, looked, count, monkeypatch):
    names = past(world, "alpha", count)
    past(world, "beta", 40)
    made = []
    real = ops.past_info
    monkeypatch.setattr(ops, "past_info", lambda item: made.append(item) or real(item))

    assert ids(ops.list_past_sessions("alpha")) == names[::-1], "without a limit, all of them"
    assert looked and all(thread.startswith("alpha-") for thread in looked)
    looked.clear()
    made.clear()

    rows = ops.list_past_sessions("alpha", 20)

    assert ids(rows) == names[::-1][:20]
    assert len(made) == 20, "the cut comes before anything is serialized"
    assert looked and all(thread.startswith("alpha-") for thread in looked)
    assert set(looked.values()) == {1} and len(looked) == count


def test_the_newest_are_the_first_of_the_whole_list_ties_and_gaps_included(world):
    names = past(world, "alpha", 30)
    # Six used at the same moment, straddling the cut; one gone and one that can't be read.
    for n in range(8, 14):
        tool, thread = registry.load()["sessions"][names[n]]["tool"], f"alpha-thread-{n:04d}"
        transcript(world, tool, thread, BASE + 10)
    (world.claude / "projects" / "-work" / "alpha-thread-0028.jsonl").unlink()
    unreadable = world.claude / "projects" / "-work" / "alpha-thread-0026.jsonl"
    unreadable.chmod(0)
    try:
        whole = ids(ops.list_past_sessions("alpha"))
        assert names[28] not in whole and names[26] in whole and len(whole) == 29
        assert ids(ops.list_past_sessions("alpha", 20)) == whole[:20]
        # The order one lookup at a time gives.
        times = {n: history.last_active(r["tool"], r["agent_session_id"])
                 for n, r in registry.load()["sessions"].items()}
        assert whole == sorted((n for n in names if times[n] is not None), key=lambda n: -times[n])
    finally:
        unreadable.chmod(0o600)


def test_a_conversation_resumed_elsewhere_is_listed_only_there_and_not_while_it_runs(world, monkeypatch):
    past(world, "alpha", 3)
    registry.upsert_session("resumed", {**world.saved("beta", "claude", "alpha-thread-0002", "ended"),
                                        "created_at": BASE + 100})
    assert ids(ops.list_past_sessions("alpha", 20)) == ["alpha-0001", "alpha-0000"]
    assert ids(ops.list_past_sessions("beta", 20)) == ["resumed"]

    running = type("Running", (), {"id": "elsewhere", "row": {"session_id": "alpha-thread-0001"}})()
    monkeypatch.setattr(past_session.session, "running", lambda **_: [running])
    assert ids(ops.list_past_sessions("alpha", 20)) == ["alpha-0000"]


def test_a_later_transcript_or_change_is_seen_by_the_next_listing(world):
    names = past(world, "alpha", 4)
    assert ids(ops.list_past_sessions("alpha", 20)) == names[::-1]
    child = world.subagent("alpha-thread-0000", "one", {"n": 1})
    os.utime(child, (BASE + 50, BASE + 50))
    assert ids(ops.list_past_sessions("alpha", 20))[0] == names[0]
    (world.claude / "projects" / "-work" / "alpha-thread-0002.jsonl").unlink()
    assert names[2] not in ids(ops.list_past_sessions("alpha", 20))


def test_agent_ids_are_looked_up_for_the_listed_project_only(world, monkeypatch):
    asked = []
    monkeypatch.setattr(type(harnesses.get("codex")), "session_id_after",
                        lambda self, pid, started: asked.append(pid) or f"found-{pid}")
    for project, pid in (("alpha", 11), ("beta", 12)):
        transcript(world, "codex", f"found-{pid}", BASE)
        registry.upsert_session(f"lost-{pid}", {"project": project, "tool": "codex", "managed": True,
                                                "agent_pid": pid, "agent_started": 1.0, "created_at": BASE})
    assert ids(ops.list_past_sessions("alpha", 20)) == ["lost-11"]
    assert asked == [11]


def test_one_session_is_found_by_id_or_name_without_the_others_transcripts(world, looked):
    names = past(world, "alpha", 40)
    past(world, "beta", 10)
    past(world, "beta", 1, prefix="alpha-twin")
    registry.upsert_session("alpha-twin-0000", {"display_name": "alpha7"})

    assert Sessions.get_past(names[5]).conversation_id == "alpha-thread-0005"
    assert ops._past(names[6]).id == names[6]
    assert Projects.get("alpha").get_past_session(names[4]).id == names[4]
    assert ops._past("alpha3", "alpha").id == names[3]
    assert ops._past("alpha/alpha7").id == names[7]
    assert sorted(looked) == [f"alpha-thread-{n:04d}" for n in (3, 4, 5, 6, 7)]

    with pytest.raises(OpsError) as several:
        ops._past("alpha7")
    assert sorted(several.value.matches) == ["alpha-0007", "alpha-twin-0000"]
    with pytest.raises(SessionNotFound):
        ops._past("alpha7", "default")
    with pytest.raises(SessionNotFound):
        Projects.get("beta").get_past_session(names[5])


class Request:
    def __init__(self, state, gone=False):
        self.app = type("App", (), {"state": state})()
        self.gone = gone

    async def is_disconnected(self):
        return self.gone


def test_the_route_lists_one_at_a_time_and_nothing_for_a_request_given_up_on(world, monkeypatch):
    past(world, "alpha", 30)
    running, most, calls = [], [], []
    release = threading.Event()

    def slow(name, limit=None):
        calls.append((name, limit))
        running.append(1)
        most.append(len(running))
        release.wait(5)
        running.pop()
        return []

    monkeypatch.setattr(ops, "list_past_sessions", slow)
    state = type("State", (), {})()

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("alpha", Request(state), 5))
        gone = asyncio.create_task(routes.past_sessions("beta", Request(state, gone=True), 500))
        last = asyncio.create_task(routes.past_sessions("beta", Request(state), 500))
        await asyncio.sleep(0.1)
        assert calls == [("alpha", 5)], "the others wait for their turn, holding no thread"
        release.set()
        await asyncio.gather(first, gone, last)

    asyncio.run(scenario())
    assert calls == [("alpha", 5), ("beta", 20)]
    assert max(most) == 1


def test_names_come_from_the_records_without_any_transcript(world, looked, monkeypatch):
    names = past(world, "alpha", 3)
    running = type("Running", (), {"id": names[1], "row": {}})()
    monkeypatch.setattr(past_session.session, "running", lambda **_: [running])

    found = ops.past_session_names([*names, "no-such"])

    assert found == [{"id": names[n], "name": f"alpha{n}", "cwd": found[0]["cwd"]} for n in (0, 2)]
    assert not looked


@pytest.mark.parametrize("route, op", [("get_past_session", "get_past_session"),
                                       ("past_session_conversation", "past_session_conversation")])
def test_transcripts_are_read_one_at_a_time_and_not_for_a_request_given_up_on(world, monkeypatch, route, op):
    running, most, calls = [], [], []
    release = threading.Event()

    def slow(session, project=None, **_):
        calls.append(session)
        running.append(1)
        most.append(len(running))
        release.wait(5)
        running.pop()
        return {}

    monkeypatch.setattr(ops, op, slow)
    state = type("State", (), {})()

    async def scenario():
        asks = [asyncio.create_task(getattr(routes, route)(name, Request(state, gone=name == "gone")))
                for name in ("a", "gone", "b", "c")]
        await asyncio.sleep(0.1)
        assert calls == ["a"], "the others wait, holding no thread"
        release.set()
        return await asyncio.gather(*asks, return_exceptions=True)

    answers = asyncio.run(scenario())
    assert calls == ["a", "b", "c"] and max(most) == 1
    assert answers[1].status_code == 408
