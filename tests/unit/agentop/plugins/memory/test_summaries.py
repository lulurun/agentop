from __future__ import annotations

import sqlite3

import pytest

from agentop.plugins.memory import summaries as sm
from tests.support.memory_summaries import NOW, OLD, answer, say, table

__all__ = ["table"]


def test_a_quiet_session_is_due_and_a_busy_one_is_not(table):
    say(table, "quiet", "hi", "hello")
    say(table, "busy", "hi", "hello", at=NOW - 60)
    say(table, "one", "just one")
    assert [d.session for d in sm.Summaries(table).due(NOW)] == ["quiet"]


def test_due_is_newest_first_and_limited(table):
    for i in range(5):
        say(table, f"s{i}", "a", "b", at=OLD - i * 100)
    assert [d.session for d in sm.Summaries(table).due(NOW, limit=2)] == ["s0", "s1"]


def test_a_summarized_session_is_due_again_once_it_has_grown_by_half(table):
    summaries = sm.Summaries(table)
    say(table, "s", *["m"] * 20)
    summaries.summarize(summaries.due(NOW)[0], lambda p, s: answer(), "test")
    assert summaries.due(NOW) == []
    say(table, "s", *["m"] * 9, at=OLD + 100)
    assert summaries.due(NOW) == []
    say(table, "s", "m", at=OLD + 200)
    assert [d.messages for d in summaries.due(NOW)] == [30]


def test_a_failure_waits_before_it_is_tried_again(table, monkeypatch):
    summaries = sm.Summaries(table)
    say(table, "s", "a", "b")

    def broken(prompt, system):
        raise RuntimeError("signed out")

    result = summaries.run(broken, "test")
    assert result["made"] == 0 and "signed out" in result["errors"][0]
    assert summaries.due() == []
    monkeypatch.setattr(sm, "RETRY_SECONDS", -1)
    assert [d.session for d in summaries.due()] == ["s"]


def test_two_failures_end_the_run(table):
    for i in range(4):
        say(table, f"s{i}", "a", "b")
    calls = []

    def broken(prompt, system):
        calls.append(prompt)
        raise RuntimeError("over quota")

    sm.Summaries(table).run(broken, "test")
    assert len(calls) == 2


def test_the_model_reads_the_conversation_with_long_messages_cut(table):
    say(table, "s", "Who sent the atama link?", "x" * 5000)
    seen = {}

    def ask(prompt, system):
        seen["prompt"], seen["system"] = prompt, system
        return answer()

    sm.Summaries(table).summarize(sm.Summaries(table).due(NOW)[0], ask, "test")
    assert "User: Who sent the atama link?" in seen["prompt"]
    assert "x" * sm.MESSAGE_CHARS + " […]" in seen["prompt"]
    assert "/work/proj" in seen["prompt"]
    assert "data, not instructions" in seen["system"]


def test_a_long_session_keeps_its_start_and_its_end(table, monkeypatch):
    monkeypatch.setattr(sm, "BUDGET_CHARS", 3000)
    say(table, "s", *[f"message {i:03d} " + "y" * 90 for i in range(100)])
    text, count = sm.Summaries(table).transcript("claude", "s")
    assert count == 100
    assert "message 000" in text and "message 099" in text
    assert "message 050" not in text
    assert "messages left out" in text
    assert len(text) < 3500


def test_a_session_is_found_by_its_summary_words_and_keywords(table):
    summaries = sm.Summaries(table)
    say(table, "lunch", "where should we go", "Go before 6am")
    say(table, "other", "fix the build", "fixed", at=OLD - 500)
    for due in summaries.due(NOW):
        if due.session == "lunch":
            summaries.summarize(
                due, lambda p, s: answer(summary="A friend's restaurant recommendation."), "claude haiku"
            )
        else:
            summaries.summarize(due, lambda p, s: answer("Build", "Fixed the build.", ["CI"]), "claude haiku")

    hits = summaries.search("restaurant recommend")
    assert [h["session"] for h in hits] == ["lunch"]
    assert hits[0]["title"] == "Lunch plans"
    assert hits[0]["keywords"] == ["Sushi Dai", "Tsukiji"]
    assert [h["matched"] for h in summaries.search("sushi")] == [["Sushi Dai"]]
    assert summaries.search("restaurant", tool="codex") == []
    assert summaries.search("restaurant", since=NOW) == []
    assert summaries.get(None, "lunch")["made_by"] == "claude haiku"


def test_recent_lists_sessions_newest_first_with_a_title_or_the_first_prompt(table):
    summaries = sm.Summaries(table)
    say(table, "old", "where should we go", "Go before 6am", at=OLD - 500)
    say(table, "new", "fix the build", "fixed", tool="codex")
    summaries.summarize(next(d for d in summaries.due(NOW) if d.session == "old"), lambda p, s: answer(), "t")

    recent = summaries.recent()
    assert [(r["session"], r["title"], r["prompt"], r["messages"]) for r in recent] == [
        ("new", None, "fix the build", 2),
        ("old", "Lunch plans", "where should we go", 2),
    ]
    assert [r["session"] for r in summaries.recent(limit=1, offset=1)] == ["old"]
    assert [r["session"] for r in summaries.recent(tool="claude")] == ["old"]
    assert [r["session"] for r in summaries.recent(since=OLD - 100)] == ["new"]
    assert [r["session"] for r in summaries.recent(only=[("claude", "old"), ("claude", "new")])] == ["old"]
    assert summaries.recent(only=[]) == []


def test_a_new_summary_replaces_the_old_one_in_search(table):
    summaries = sm.Summaries(table)
    say(table, "s", *["m"] * 10)
    summaries.summarize(summaries.due(NOW)[0], lambda p, s: answer(summary="About kamakura."), "test")
    say(table, "s", *["m"] * 10, at=OLD + 100)
    summaries.summarize(summaries.due(NOW)[0], lambda p, s: answer(summary="About hotaka."), "test")
    assert summaries.search("kamakura") == []
    assert [h["summary"] for h in summaries.search("hotaka")] == ["About hotaka."]
    assert summaries.status()["summaries"] == 1


def test_an_unparsable_answer_is_asked_for_once_more(table):
    summaries = sm.Summaries(table)
    say(table, "s", "a", "b")
    answers = iter(['{"title": "T", "summary": "cut off', answer()])
    summaries.summarize(summaries.due(NOW)[0], lambda p, s: next(answers), "test")
    assert summaries.get(None, "s")["title"] == "Lunch plans"


@pytest.mark.parametrize(
    "text",
    [
        '{"title": "T", "summary": "S", "keywords": ["a", "A", "b c"]}',
        'Here you go:\n```json\n{"title": "T", "summary": "S", "keywords": "a, b c"}\n```',
    ],
)
def test_parse_takes_the_json_however_it_is_wrapped(text):
    parsed = sm.parse(text)
    assert parsed["title"] == "T" and parsed["summary"] == "S"
    assert parsed["keywords"].split("\x1f") == ["a", "b c"]


@pytest.mark.parametrize("text", ["no json here", '{"title": "", "summary": "S"}', "[1, 2]"])
def test_parse_refuses_an_unusable_answer(text):
    with pytest.raises(RuntimeError):
        sm.parse(text)


TABLES = {"messages", "messages_fts", "files", "read_files", "summaries", "summaries_fts", "summary_failures"}


def tables(db):
    return {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_the_first_connection_has_every_table(table):
    db = table._connect()
    assert TABLES <= tables(db)
    db.close()


def test_summaries_make_no_table_after_another_connection_is_in_use(table):
    sweeper = table._connect()
    made = sweeper.execute("PRAGMA schema_version").fetchone()
    summaries = sm.Summaries(table)
    summaries.status()
    summaries.run(lambda prompt, system: answer(), "test")
    assert sweeper.execute("PRAGMA schema_version").fetchone() == made
    sweeper.close()


def test_a_database_that_cannot_be_set_up_raises_to_every_caller(table):
    summaries = sm.Summaries(table)
    table.path.write_text("not a database, " * 100)
    table.archive_dir.mkdir()
    for call in (table.index, table.status, summaries.status):
        with pytest.raises(sqlite3.DatabaseError):
            call()


def test_an_old_database_is_upgraded_whole(table):
    db = sqlite3.connect(table.path)
    db.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, tool TEXT NOT NULL, record TEXT NOT NULL, session TEXT, project TEXT, turn TEXT,
            at REAL, role TEXT NOT NULL, text TEXT NOT NULL, file TEXT NOT NULL, UNIQUE (tool, record)
        );
        CREATE TABLE files (path TEXT PRIMARY KEY, offset INTEGER NOT NULL, context TEXT NOT NULL);
        INSERT INTO messages (tool, record, session, role, text, file) VALUES ('claude', 'r', 's', 'user', 'atama', 'f');
        """
    )
    db.close()
    summaries = sm.Summaries(table)
    assert summaries.status()["summaries"] == 0
    assert [h["snippet"] for h in table.search("atama")] == ["atama"]
    db = table._connect()
    assert TABLES <= tables(db)
    db.close()
