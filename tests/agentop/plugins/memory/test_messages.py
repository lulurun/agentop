from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import zstandard

from testsupport.memory_messages import CLAUDE, CODEX, claude, lines
from testsupport.memory_messages import archive as archive
from testsupport.memory_messages import table as table
from testsupport.memory_summaries import OLD, say
from testsupport.memory_summaries import table as message_store  # noqa: F401 (pytest fixture)


def rows(table, *columns):
    with sqlite3.connect(table.path) as db:
        return db.execute(f"SELECT {', '.join(columns)} FROM messages ORDER BY tool, id").fetchall()


def test_only_prompts_and_replies_are_kept(table):
    # Not: meta records, injected reminders and instructions, thinking, tool calls
    # and output, developer messages, subagents, or tool steps.
    assert table.index()["added"] == 7
    assert rows(table, "tool", "role", "text") == [
        ("antigravity", "user", "how do I add an ssh key?"),
        ("antigravity", "assistant", "Run ssh-keygen."),
        ("claude", "user", "Who sent me the atama link?"),
        ("claude", "assistant", "Yamada sent https://example.com/atama"),
        ("claude", "user", "/handoff deploy eiger"),
        ("codex", "user", "please restart influxdb"),
        ("codex", "assistant", "Restarted."),
    ]


def test_each_message_knows_its_session_project_turn_and_time(table):
    table.index()
    by_text = {r[0]: r[1:] for r in rows(table, "text", "session", "project", "turn", "at", "file")}
    assert by_text["Yamada sent https://example.com/atama"] == (
        "s1", "/work/proj", "u1", datetime(2026, 11, 1, 10, tzinfo=timezone.utc).timestamp(), "claude/-work-proj/s1.jsonl",
    )
    assert by_text["Restarted."][:3] == ("c1", "/work/hotaka", "t1")
    assert by_text["Run ssh-keygen."][:3] == ("g1", None, "0")


def test_a_grown_file_is_read_from_where_it_stopped(table, archive):
    table.index()
    log = archive / "claude" / "-work-proj" / "s1.jsonl"
    with log.open("a") as f:
        f.write(lines(claude("user", "u5", "one more thing")))
    result = table.index()
    assert (result["files"], result["added"]) == (1, 1)
    claude_texts = [t for (tool, t) in rows(table, "tool", "text") if tool == "claude"]
    assert claude_texts[-1] == "one more thing"


def test_a_line_still_being_written_waits_for_the_next_run(table, archive):
    log = archive / "codex" / "sessions" / "2026" / "11" / "rollout-1.jsonl"
    whole = lines({"type": "response_item", "payload": {"type": "message", "id": "m4", "role": "user", "content": [{"type": "input_text", "text": "half written"}]}})
    log.write_text(CODEX + whole[:20])
    table.index()
    assert ("half written",) not in rows(table, "text")
    log.write_text(CODEX + whole)
    assert table.index()["added"] == 1
    assert ("half written",) in rows(table, "text")


def test_a_record_seen_twice_is_stored_once(table, archive):
    # A rewritten transcript keeps its old copy beside it, and a resumed session repeats records.
    folder = archive / "claude" / "-work-proj"
    (folder / "s1.jsonl.1800000000").write_text(CLAUDE)
    (folder / "s2.jsonl").write_text(CLAUDE)
    assert table.index()["added"] == 7


def test_compressed_codex_transcripts_are_read(table, archive):
    folder = archive / "codex" / "sessions" / "2026" / "11"
    (folder / "rollout-1.jsonl").unlink()
    (folder / "rollout-1.jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(CODEX.encode()))
    table.index()
    assert ("please restart influxdb",) in rows(table, "text")
    assert table.index()["files"] == 0


def test_the_table_can_be_rebuilt_from_the_archive(table):
    table.index()
    before = rows(table, "tool", "record", "text")
    table.path.unlink()
    for extra in ("-wal", "-shm"):
        table.path.with_name(table.path.name + extra).unlink(missing_ok=True)
    table.index()
    assert rows(table, "tool", "record", "text") == before


def test_status_counts_messages_and_sessions(table):
    assert table.status() == {"messages": 0, "sessions": 0, "tools": {}}
    table.index()
    assert table.status()["tools"]["claude"] == {"messages": 3, "sessions": 1}
    assert table.status()["messages"] == 7


def test_search_finds_every_word_anywhere_in_a_message(table):
    table.index()
    hits = table.search("yamada ATAMA")
    assert [(h["tool"], h["role"]) for h in hits] == [("claude", "assistant")]
    assert hits[0]["snippet"] == "Yamada sent https://example.com/atama"
    # A reply carries the prompt it answered.
    assert hits[0]["prompt"] == "Who sent me the atama link?"
    # Part of a word, and a URL fragment.
    assert {h["role"] for h in table.search("amad")} == {"assistant"}
    assert len(table.search("example.com/atama")) == 1
    assert table.search("yamada nowhere") == []


def test_search_takes_phrases_short_words_and_filters(table):
    table.index()
    assert [h["snippet"] for h in table.search('"restart influxdb"')] == ["please restart influxdb"]
    assert table.search('"influxdb restart"') == []
    # Under three characters there are no trigrams; it is matched as plain text.
    assert {h["tool"] for h in table.search("ss")} == {"antigravity"}
    assert table.search("restart", tool="claude") == []
    assert len(table.search("restart", project="/work/hotaka")) == 2
    assert table.search("restart", since=2_000_000_000) == []


def test_search_works_on_a_table_built_before_the_index(table):
    table.index()
    with sqlite3.connect(table.path) as db:
        db.executescript("DROP TRIGGER messages_fts_insert; DROP TABLE messages_fts;")
    assert len(table.search("influxdb")) == 1


def test_a_conversation_reads_in_order_and_around_a_message(table):
    table.index()
    whole = table.conversation("claude", "s1")
    assert [m["text"] for m in whole] == [
        "Who sent me the atama link?",
        "Yamada sent https://example.com/atama",
        "/handoff deploy eiger",
    ]
    middle = whole[1]["id"]
    assert [m["id"] for m in table.conversation(None, "s1", around=middle, radius=0)] == [middle]


def test_sessions_are_found_by_their_mentions_most_first(message_store):
    say(message_store, "one", "sushi please", "ok")
    say(message_store, "two", "sushi again", "more sushi", at=OLD - 500)
    say(message_store, "none", "ramen", "ok")
    assert message_store.search_sessions("sushi") == [
        {"tool": "claude", "session": "two", "mentions": 2},
        {"tool": "claude", "session": "one", "mentions": 1},
    ]
    assert message_store.search_sessions("ok", tool="codex") == []
