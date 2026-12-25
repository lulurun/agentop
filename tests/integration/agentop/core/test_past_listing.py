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


def walk(project, limit, query=""):
    """Every page of the project's listing: the lists of ids, and the cursors used."""
    pages, cursors, cursor = [], [], None
    while True:
        page = ops.past_session_page(project, limit, cursor, query)
        pages.append(ids(page["items"]))
        cursor = page["next_cursor"]
        if cursor is None:
            return pages, cursors
        cursors.append(cursor)
        assert len(pages) < 100


def test_pages_walk_the_whole_list_once_each_with_equal_times_across_the_cut(world):
    names = past(world, "alpha", 45)
    for n in range(15, 26):
        tool = registry.load()["sessions"][names[n]]["tool"]
        transcript(world, tool, f"alpha-thread-{n:04d}", BASE + 100)
    whole = ids(ops.list_past_sessions("alpha"))

    pages, cursors = walk("alpha", 20)

    assert [len(p) for p in pages] == [20, 20, 5] and len(cursors) == 2
    assert sum(pages, []) == whole and len(set(whole)) == 45
    assert pages[0] == ids(ops.list_past_sessions("alpha", 20)), "the first page is the latest 20"
    assert ops.past_session_page("alpha", 20)["next_cursor"] == cursors[0]


def test_no_cursor_when_the_list_ends_exactly_on_a_page(world):
    past(world, "alpha", 40)
    pages, cursors = walk("alpha", 20)
    assert [len(p) for p in pages] == [20, 20] and len(cursors) == 1


def test_pages_neither_repeat_nor_skip_when_sessions_end_resume_or_are_deleted_between_them(world, monkeypatch):
    names = past(world, "alpha", 60)
    newest_first = names[::-1]
    first = ops.past_session_page("alpha", 20)
    assert ids(first["items"]) == newest_first[:20]

    registry.remove_agent_session("claude", "alpha-thread-0000")  # an unseen one, deleted
    deleted_seen = registry.load()["sessions"][newest_first[3]]
    registry.upsert_session(newest_first[3], {**deleted_seen, "agent_session_id": None})  # a seen one leaves
    running = type("Running", (), {"id": "elsewhere", "row": {"session_id": "alpha-thread-0030"}})()
    monkeypatch.setattr(past_session.session, "running", lambda **_: [running])  # an unseen one resumed
    past(world, "alpha", 1, prefix="fresh", at=BASE + 1000)  # one just ended: newer than everything

    second = ops.past_session_page("alpha", 20, first["next_cursor"])
    third = ops.past_session_page("alpha", 20, second["next_cursor"])
    seen = ids(first["items"]) + ids(second["items"]) + ids(third["items"])

    assert len(seen) == len(set(seen)), "no repeat"
    unseen_before = newest_first[20:]
    expected = [n for n in unseen_before if n not in ("alpha-0000", newest_first[29])]
    assert ids(second["items"]) + ids(third["items"]) == expected, "every one still there, none skipped"
    assert "fresh-0000" not in seen, "the one that ended meanwhile is above the cursor: a refresh shows it"
    assert ids(ops.past_session_page("alpha", 20)["items"])[0] == "fresh-0000"


def test_a_cursor_whose_session_is_gone_still_continues_after_its_place(world):
    names = past(world, "alpha", 30)
    cursor = ops.past_session_page("alpha", 20)["next_cursor"]
    registry.remove_agent_session("claude", f"alpha-thread-{int(names[::-1][19][-4:]):04d}")
    assert ids(ops.past_session_page("alpha", 20, cursor)["items"]) == names[::-1][20:]


@pytest.mark.parametrize("cursor", ["", "x", "!!!!", "bm90LWpzb24", "W10", "WzIsImFscGhhIiwiIiwxLCJhIl0",
                                    "WzEsImFscGhhIiwiIiwiMSIsImEiXQ", "A" * 2000, "WzEsImFscGhhIiwiIiwxLDVd"])
def test_an_invalid_cursor_is_refused(world, cursor):
    past(world, "alpha", 30)
    with pytest.raises(OpsError, match="cursor"):
        ops.past_session_page("alpha", 20, cursor)


def test_a_cursor_of_another_project_or_search_is_refused(world):
    past(world, "alpha", 30)
    past(world, "beta", 30)
    mine = ops.past_session_page("alpha", 20)["next_cursor"]
    searched = ops.past_session_page("alpha", 5, None, "alpha")["next_cursor"]
    with pytest.raises(OpsError, match="another"):
        ops.past_session_page("beta", 20, mine)
    with pytest.raises(OpsError, match="another"):
        ops.past_session_page("alpha", 20, mine, "alpha1")
    with pytest.raises(OpsError, match="another"):
        ops.past_session_page("alpha", 20, searched)


def test_search_finds_a_session_outside_the_newest_20_by_its_records_and_reads_no_transcripts(world, looked):
    names = past(world, "alpha", 50)
    registry.upsert_session(names[2], {"ai_title": "Fix the Billing import", "description": "quarterly", "model": "opus-9"})
    assert names[2] not in ids(ops.past_session_page("alpha", 20)["items"])
    looked.clear()

    for text in ("billing", "BILLING IMPORT", "quarterly", "opus-9", names[2]):
        assert ids(ops.past_session_page("alpha", 20, None, text)["items"]) == [names[2]], text
    one = ops.past_session_page("alpha", 20, None, "billing opus-9")
    assert ids(one["items"]) == [names[2]] and one["next_cursor"] is None
    assert set(looked) == {"alpha-thread-0002"}, "only the match's transcript is looked for"


def test_search_matches_the_folder_and_the_tool_and_ignores_what_a_transcript_says(world):
    names = past(world, "alpha", 6)
    path = world.claude_log("alpha-thread-0000", {"n": 1, "text": "zebra-secret"})
    os.utime(path, (BASE, BASE))
    work = ops.list_past_sessions("alpha")[0]["work_dir"]
    assert ids(ops.past_session_page("alpha", 20, None, "zebra-secret")["items"]) == []
    assert names[0] in ids(ops.past_session_page("alpha", 20, None, work[-8:])["items"])
    assert set(ids(ops.past_session_page("alpha", 20, None, "codex")["items"])) == {names[n] for n in (1, 3, 5)}


@pytest.mark.parametrize("text", ["no-such-thing", "%", "_", "*", "[", "(", "\\", "a.*", "' OR 1=1 --", "日本語", "\x00", "💥"])
def test_search_with_no_match_or_special_characters_answers_an_empty_page(world, text):
    past(world, "alpha", 5)
    assert ops.past_session_page("alpha", 20, None, text) == {"items": [], "next_cursor": None}


def test_a_search_with_a_pattern_character_matches_it_literally(world):
    names = past(world, "alpha", 4)
    registry.upsert_session(names[1], {"description": "100% (done) [x] a.b"})
    for text in ("100%", "(done)", "[x]", "a.b"):
        assert ids(ops.past_session_page("alpha", 20, None, text)["items"]) == [names[1]]
    assert ops.past_session_page("alpha", 20, None, "a.*b")["items"] == []


def test_search_pages_are_pages_of_the_matches_and_a_session_without_a_transcript_is_not_one(world):
    names = past(world, "alpha", 50)
    (world.claude / "projects" / "-work" / "alpha-thread-0048.jsonl").unlink()
    pages, _ = walk("alpha", 20, "alpha")
    assert sum(pages, []) == [n for n in names[::-1] if n != names[48]]
    assert [len(p) for p in pages] == [20, 20, 9]
    evens, _ = walk("alpha", 7, "alpha1")
    assert sum(evens, []) == [n for n in names[::-1] if n.startswith("alpha-001") or n == "alpha-0001"]


def test_a_search_stays_within_its_project(world):
    past(world, "alpha", 5)
    past(world, "beta", 5)
    assert ops.past_session_page("alpha", 20, None, "beta")["items"] == []


def forged(*fields, raw=None):
    import base64
    import json

    text = raw if raw is not None else json.dumps(list(fields))
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize("query", ["💥" * 100, "日本語" * 33 + "日", "a" * 100])
def test_the_next_cursor_stays_within_the_limit_for_the_longest_query_and_a_long_id(world, query):
    names = past(world, "alpha", 5, prefix="n" * 150)
    for name in names:
        registry.upsert_session(name, {"description": query})
    first = ops.past_session_page("alpha", 2, None, query)
    assert len(first["items"]) == 2 and first["next_cursor"] and len(first["next_cursor"]) <= 1024
    pages, _ = walk("alpha", 2, query)
    assert sum(pages, []) == names[::-1]


def test_the_cursor_does_not_grow_with_the_project_name_or_the_query(world):
    Projects.create("p" * 60, owner="core", fresh=True)
    past(world, "p" * 60, 3, prefix="s")
    short = ops.past_session_page("p" * 60, 1)["next_cursor"]
    longer = ops.past_session_page("p" * 60, 1, None, "s-0")["next_cursor"]
    assert len(short) == len(longer) < 150, "a query adds nothing to it"


@pytest.mark.parametrize("cursor", [
    forged(1, "0" * 16, 10 ** 400, "a"),
    forged(1, "0" * 16, 1e999, "a"),
    forged(raw='[1,"0000000000000000",NaN,"a"]'),
    forged(raw='[1,"0000000000000000",Infinity,"a"]'),
    forged(raw='[1,"0000000000000000",-Infinity,"a"]'),
    forged(1, "0" * 16, True, "a"),
    forged(1, "0" * 16, 5, ["a"]),
    forged(1, ["x"], 5, "a"),
])
def test_a_forged_cursor_is_refused_not_a_crash(world, cursor):
    past(world, "alpha", 3)
    with pytest.raises(OpsError, match="cursor"):
        ops.past_session_page("alpha", 20, cursor)
