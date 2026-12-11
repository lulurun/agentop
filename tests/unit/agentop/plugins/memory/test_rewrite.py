"""A transcript the tool rewrote: the archive keeps the old copy and the table follows the new one."""

from __future__ import annotations

import json
import os
import sqlite3
import time

import pytest
import zstandard

from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from agentop.plugins.memory import archive as archive_mod
from agentop.plugins.memory.archive import Archive, Source
from agentop.plugins.memory.messages import Messages


def jsonl(*records):
    return "".join(json.dumps(r) + "\n" for r in records)


def claude_log(*messages):
    return jsonl(
        *(
            {
                "type": role,
                "uuid": f"r{n}",
                "sessionId": "s1",
                "cwd": "/w",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]},
            }
            for n, role, text in messages
        )
    )


def codex_log(*messages):
    return jsonl(
        {"type": "session_meta", "payload": {"id": "s1", "cwd": "/w"}},
        *(
            record
            for n, role, text in messages
            for record in (
                *([{"type": "turn_context", "payload": {"turn_id": f"r{n}"}}] if role == "user" else []),
                {
                    "type": "response_item",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "payload": {
                        "type": "message",
                        "id": f"r{n}",
                        "role": role,
                        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                    },
                },
            )
        ),
    )


def antigravity_log(*messages):
    return jsonl(
        *(
            {
                "step_index": n,
                "type": "USER_INPUT" if role == "user" else "PLANNER_RESPONSE",
                "created_at": "2026-01-01T00:00:00Z",
                "content": f"<USER_REQUEST>{text}</USER_REQUEST>" if role == "user" else text,
            }
            for n, role, text in messages
        )
    )


class Tool:
    def __init__(self, name, harness, relative, log, session="s1", turn="r{}"):
        self.name, self.harness, self.relative, self.log = name, harness, relative, log
        self.session, self.turn = session, turn


TOOLS = [
    Tool("claude", ClaudeHarness, "-w/s1.jsonl", claude_log),
    Tool("codex", CodexHarness, "sessions/2026/rollout-s1.jsonl", codex_log),
    Tool("antigravity", AntigravityHarness, "s1/.system_generated/logs/transcript.jsonl", antigravity_log, turn="{}"),
]

V1 = [(1, "user", "where should we eat tonight, anywhere near the station"), (2, "assistant", "Sushi Dai opens before six")]


class Rig:
    def __init__(self, folder, tool: Tool):
        self.tool = tool
        self.root = folder / "source"
        self.path = self.root / tool.relative
        self.path.parent.mkdir(parents=True)
        harness = tool.harness()
        self.archive = Archive(folder / "memory", [Source(tool.name, self.root, harness.archive_files)])
        self.table = Messages(folder / "memory" / "messages.sqlite", self.archive.files_dir)
        self.key = f"{tool.name}/{tool.relative}"
        self.copy = self.archive.files_dir / self.key
        self._mtime = 1_000_000_000

    def write(self, content, *, replace=False):
        """Write the source with a modification time of its own, in place or as a new file renamed over it."""
        target = self.path.with_name("new.tmp") if replace else self.path
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
        self._mtime += 10
        os.utime(target, (self._mtime, self._mtime))
        if replace:
            os.replace(target, self.path)

    def run(self):
        return self.archive.sweep(), self.table.index()

    def query(self, sql, *params):
        with sqlite3.connect(self.table.path) as db:
            return db.execute(sql, params).fetchall()

    def check_index(self):
        with sqlite3.connect(self.table.path) as db:
            db.execute("INSERT INTO messages_fts (messages_fts, rank) VALUES ('integrity-check', 1)")

    def snapshot(self):
        return self.query("SELECT id, record, text, turn, file FROM messages ORDER BY id")

    def texts(self):
        return sorted(m["text"] for m in self.table.conversation(self.tool.name, "s1"))

    def found(self, word):
        return len(self.table.search(word))

    def offset(self):
        return self.query("SELECT offset FROM files WHERE path = ?", self.key)[0][0]

    def backups(self):
        return [p.read_bytes() for p in sorted(self.copy.parent.glob(self.copy.name + ".*"))]


@pytest.fixture(params=TOOLS, ids=lambda t: t.name)
def rig(request, tmp_path):
    return Rig(tmp_path, request.param)


def padded(content, size):
    """The same records in exactly `size` bytes: JSON allows spaces before the newline."""
    assert len(content.encode()) <= size
    return content[:-1] + " " * (size - len(content.encode())) + "\n"


LARGER = [
    (7, "user", "a replacement question about the atama place, " + "with plenty of padding " * 12 + "and no more"),
    (8, "assistant", "Yamada recommends it"),
]
SHORTER = [(7, "user", "atama?"), (8, "assistant", "Yamada")]
SAME = [(7, "user", "the atama link please"), (8, "assistant", "Yamada has it")]


@pytest.mark.parametrize("shape", ["larger", "shorter", "same_size", "same_size_renamed"])
def test_a_replaced_transcript_is_read_again_from_the_start(rig, shape):
    v1 = rig.tool.log(*V1)
    rig.write(v1)
    rig.run()
    new = {"larger": LARGER, "shorter": SHORTER}.get(shape, SAME)
    v2 = rig.tool.log(*new)
    if shape.startswith("same_size"):
        v2 = padded(v2, len(v1.encode()))
    rig.write(v2, replace=shape == "same_size_renamed")

    assert rig.run()[0]["replaced"] == 1
    assert rig.copy.read_bytes() == v2.encode()
    assert rig.backups() == [v1.encode()]
    assert rig.found("atama") == 1 and rig.found("Yamada") == 1
    # Records only the old copy has stay searchable, beside the new ones.
    assert rig.found("Sushi Dai") == 1
    assert rig.texts() == sorted(t for _, _, t in V1 + new)
    # The reply's turn comes from the new file's prompt, not from what the old one left.
    assert rig.query("SELECT turn FROM messages WHERE text = ?", new[1][2]) == [(rig.tool.turn.format(7),)]
    assert rig.table.search("Yamada")[0]["prompt"].startswith(new[0][2][:20])
    assert rig.offset() == len(v2.encode())
    rig.check_index()

    before = rig.snapshot()
    sweep, index = rig.run()
    assert (sweep["unchanged"], index["files"], index["added"]) == (1, 0, 0)
    assert rig.snapshot() == before


def test_appended_records_are_added_from_the_last_offset(rig, monkeypatch):
    v1 = rig.tool.log(*V1)
    rig.write(v1)
    rig.run()
    ids = rig.query("SELECT id, text FROM messages ORDER BY id")
    v2 = rig.tool.log(*V1, (3, "user", "the atama link"))
    assert v2.startswith(v1)
    rig.write(v2)

    sweep, index = rig.run()
    assert (sweep["appended"], index["added"], index["files"]) == (1, 1, 1)
    assert rig.query("SELECT id, text FROM messages ORDER BY id")[:2] == ids
    assert rig.backups() == []
    assert rig.offset() == len(v2.encode())
    assert rig.run()[1]["files"] == 0
    rig.check_index()


@pytest.mark.parametrize("shape", ["larger", "shorter", "same_size"])
def test_an_edited_record_shows_its_latest_text(rig, shape):
    v1 = rig.tool.log(*V1)
    rig.write(v1)
    rig.run()
    prompt = {
        "larger": "where is the atama place that everyone keeps talking about, the one near the north exit",
        "shorter": "atama place?",
        "same_size": "where should we eat tonight, anywhere near the atama?",
    }[shape]
    edited = [(1, "user", prompt), V1[1]]
    v2 = rig.tool.log(*edited)
    if shape == "same_size":
        v2 = padded(v2, len(v1.encode()))
        assert len(v2) == len(v1)
    rig.write(v2)
    rig.run()

    assert rig.texts() == sorted(t.strip() for _, _, t in edited)
    assert rig.found("atama") == 1
    assert rig.found("station") == 0  # the old text is in the archived copy only
    assert rig.backups() == [v1.encode()]
    rig.check_index()
    before = rig.snapshot()
    assert rig.run()[1]["files"] == 0
    assert rig.snapshot() == before


def test_a_rebuilt_table_has_the_same_latest_text(rig):
    versions = [
        [(1, "user", "first wording"), (2, "assistant", "a reply only the first has")],
        [(1, "user", "second wording"), (3, "assistant", "a reply only the second has")],
        [(1, "user", "third wording")],
    ]
    for version in versions:
        rig.write(rig.tool.log(*version))
        rig.run()
    expected = ["a reply only the first has", "a reply only the second has", "third wording"]
    assert rig.texts() == sorted(expected)
    for path in rig.table.path.parent.glob("messages.sqlite*"):
        path.unlink()
    rig.table.index()
    assert rig.texts() == sorted(expected)
    rig.check_index()


def test_two_rewrites_between_index_runs_leave_the_latest_text(rig):
    rig.write(rig.tool.log((1, "user", "first wording")))
    rig.run()
    rig.write(rig.tool.log((1, "user", "second wording, which is longer")))
    rig.archive.sweep()
    rig.write(rig.tool.log((2, "user", "another record altogether")))
    rig.run()
    assert rig.texts() == ["another record altogether", "second wording, which is longer"]
    rig.check_index()


def test_rewrites_in_the_same_second_keep_every_old_copy(rig, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000)
    versions = [rig.tool.log((n, "user", f"wording number {n}")) for n in (1, 2, 3)]
    for content in versions:
        rig.write(content)
        rig.archive.sweep()
    assert rig.backups() == [versions[0].encode(), versions[1].encode()]


def middle_edit(tool, word):
    """A log whose second record, far from both ends, holds `word`."""
    filler = "filler " * 900
    return tool.log((1, "user", filler), (2, "assistant", f"the secret is {word}"), (3, "user", filler))


@pytest.mark.parametrize("renamed", [False, True], ids=["in_place", "renamed"])
def test_a_same_size_edit_beyond_the_sampled_ends_is_copied(rig, renamed):
    rig.write(middle_edit(rig.tool, "apple"))
    rig.run()
    rig.write(middle_edit(rig.tool, "mango"), replace=renamed)
    assert rig.run()[0]["replaced"] == 1
    assert rig.found("mango") == 1 and rig.found("apple") == 0
    rig.check_index()


def test_a_grown_file_renamed_into_place_has_its_whole_prefix_checked(rig):
    rig.write(middle_edit(rig.tool, "apple"))
    rig.run()
    grown = middle_edit(rig.tool, "mango") + rig.tool.log((4, "user", "and more")).splitlines(keepends=True)[-1]
    rig.write(grown, replace=True)
    assert rig.run()[0]["replaced"] == 1
    assert rig.found("mango") == 1 and rig.found("and more") == 1
    rig.check_index()


@pytest.mark.parametrize("renamed", [False, True], ids=["in_place", "renamed"])
def test_a_rewrite_with_the_same_size_and_modification_time_is_seen(rig, renamed):
    v1 = rig.tool.log(*V1)
    rig.write(v1)
    rig.run()
    old = rig.path.stat()
    v2 = padded(rig.tool.log(*SAME), len(v1.encode()))
    rig.write(v2, replace=renamed)
    os.utime(rig.path, ns=(old.st_atime_ns, old.st_mtime_ns))
    # A filesystem with coarse timestamps can give two writes in one tick the same change time.
    while not renamed and rig.path.stat().st_ctime_ns == old.st_ctime_ns:
        os.utime(rig.path, ns=(old.st_atime_ns, old.st_mtime_ns))
    new = rig.path.stat()
    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)

    assert rig.run()[0]["replaced"] == 1
    assert rig.found("atama") == 1
    assert rig.backups() == [v1.encode()]
    rig.check_index()


def test_a_touched_file_with_the_same_bytes_is_not_replaced(rig):
    rig.write(rig.tool.log(*V1))
    rig.run()
    rig.write(rig.tool.log(*V1), replace=True)
    sweep, index = rig.run()
    assert (sweep["unchanged"], sweep["replaced"], index["files"]) == (1, 0, 0)
    assert rig.backups() == []


def test_unchanged_files_are_not_opened(rig, monkeypatch):
    rig.write(rig.tool.log(*V1))
    rig.run()
    monkeypatch.setattr(archive_mod, "_read_at", lambda *a: pytest.fail("read an unchanged source"))
    monkeypatch.setattr(Messages, "_read", lambda *a: pytest.fail("read an unchanged archived file"))
    sweep, index = rig.run()
    assert (sweep["unchanged"], index["files"], index["errors"]) == (1, 0, [])


def test_a_state_saved_before_file_identity_was_kept_does_not_recopy(rig, monkeypatch):
    rig.write(rig.tool.log(*V1))
    rig.run()
    key = rig.key
    info = rig.archive.state["files"][key]
    rig.archive.state["files"][key] = {"size": info["size"], "mtime": info["mtime"]}
    monkeypatch.setattr(archive_mod, "_read_at", lambda *a: pytest.fail("read an unchanged source"))
    assert rig.archive.sweep()["unchanged"] == 1
    monkeypatch.undo()
    # From then on its identity is known.
    old = rig.path.stat()
    rig.write(padded(rig.tool.log(*SAME), old.st_size), replace=True)
    os.utime(rig.path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert rig.archive.sweep()["replaced"] == 1


# The schema as it was before rewrites were handled: no update trigger, no file identity.
OLD_SCHEMA = """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY, tool TEXT NOT NULL, record TEXT NOT NULL, session TEXT, project TEXT, turn TEXT,
    at REAL, role TEXT NOT NULL, text TEXT NOT NULL, file TEXT NOT NULL, UNIQUE (tool, record)
);
CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id', tokenize='trigram');
CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, text) VALUES (new.id, new.text);
END;
CREATE TABLE files (path TEXT PRIMARY KEY, offset INTEGER NOT NULL, context TEXT NOT NULL);
"""


def test_an_existing_database_left_stale_by_a_rewrite_is_repaired(rig):
    v1 = rig.tool.log(*V1)
    rig.write(v1)
    rig.archive.sweep()
    rig.table.index()
    stale = rig.query("SELECT tool, record, session, project, turn, at, role, text, file FROM messages ORDER BY id")
    context = rig.query("SELECT context FROM files")[0][0]
    for path in rig.table.path.parent.glob("messages.sqlite*"):
        path.unlink()
    # The same size, and one record edited: the old code skipped the file for good.
    v2 = padded(rig.tool.log((1, "user", "atama place?"), V1[1]), len(v1.encode()))
    rig.write(v2)
    rig.archive.sweep()
    with sqlite3.connect(rig.table.path) as db:
        db.executescript(OLD_SCHEMA)
        db.executemany(
            "INSERT INTO messages (tool, record, session, project, turn, at, role, text, file) VALUES (?,?,?,?,?,?,?,?,?)",
            stale,
        )
        db.execute("INSERT INTO files VALUES (?, ?, ?)", (rig.key, len(v2.encode()), context))
    ids = rig.query("SELECT id, record FROM messages ORDER BY id")

    assert rig.table.index()["errors"] == []
    assert rig.texts() == sorted(["atama place?", V1[1][2]])
    assert rig.found("atama") == 1 and rig.found("station") == 0
    assert rig.query("SELECT id, record FROM messages ORDER BY id") == ids
    rig.check_index()
    assert rig.table.index()["files"] == 0


def test_another_sessions_copy_of_a_record_does_not_override_it(tmp_path):
    folder = tmp_path / "archive" / "claude" / "-w"
    folder.mkdir(parents=True)
    table = Messages(tmp_path / "messages.sqlite", tmp_path / "archive")
    (folder / "s1.jsonl").write_text(claude_log((1, "user", "the first wording")))
    table.index()
    (folder / "s2.jsonl").write_text(claude_log((1, "user", "a copy worded otherwise")))
    (folder / "s2.jsonl.1800000000").write_text(claude_log((1, "user", "an older copy")))
    table.index()
    assert [m["text"] for m in table.conversation("claude", "s1")] == ["the first wording"]


def test_a_step_written_again_in_one_file_shows_its_last_text(tmp_path):
    rig = Rig(tmp_path, TOOLS[2])
    rig.write(antigravity_log((1, "assistant", "half an answ")))
    rig.run()
    rig.write(antigravity_log((1, "assistant", "half an answ"), (1, "assistant", "the whole answer")))
    rig.run()
    assert rig.texts() == ["the whole answer"]
    rig.check_index()


def test_a_replaced_compressed_rollout_is_read_again(tmp_path):
    tool = Tool("codex", CodexHarness, "sessions/2026/rollout-s1.jsonl.zst", codex_log)
    rig = Rig(tmp_path, tool)
    pack = zstandard.ZstdCompressor().compress
    rig.write(pack(codex_log((1, "user", "first wording")).encode()))
    rig.run()
    rig.write(pack(codex_log((1, "user", "second wording"), (2, "assistant", "Yamada")).encode()), replace=True)
    rig.run()
    assert rig.texts() == ["Yamada", "second wording"]
    assert rig.run()[1]["files"] == 0
    rig.check_index()
