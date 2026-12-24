"""Live transcripts read incrementally give what reading them whole gives, however the file changes."""

from __future__ import annotations

import builtins
import json
import os
import random
import sqlite3
import threading

import pytest
import zstandard

from agentop import harnesses, ops
from agentop.harnesses import live_log
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness

PID, CWD = 42, "/w/proj"


def whole(data: bytes):
    """Every JSON object in the data, as a reading of the whole file finds them."""
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def claude_truth(data: bytes) -> dict:
    title, seen, totals = None, set(), dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"), 0)
    for r in whole(data):
        if r.get("type") == "ai-title":
            title = r.get("aiTitle")
        msg = r.get("message") if r.get("type") == "assistant" else None
        if isinstance(msg, dict) and msg.get("id") and msg["id"] not in seen:
            seen.add(msg["id"])
            for key in totals:
                value = (msg.get("usage") or {}).get(key)
                totals[key] += value if isinstance(value, int) else 0
    return ({"ai_title": title} if title else {}) | ({"token_usage": totals} if seen else {})


def codex_truth(data: bytes) -> dict:
    last = None
    for r in whole(data):
        payload = r.get("payload") or {}
        if r.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
            last = (payload.get("info") or {}).get("total_token_usage") or last
    if not last:
        return {}
    cached, written = last.get("cached_input_tokens", 0), last.get("cache_write_input_tokens", 0)
    return {"token_usage": {"input_tokens": max(last.get("input_tokens", 0) - cached - written, 0),
                            "output_tokens": last.get("output_tokens", 0),
                            "cache_read_input_tokens": cached, "cache_creation_input_tokens": written}}


def line(record) -> bytes:
    return json.dumps(record).encode() + b"\n"


def message(number, tokens=1):
    return {"type": "assistant", "message": {"id": f"m{number}", "usage": {"input_tokens": tokens, "output_tokens": 1}}}


def title(text):
    return {"type": "ai-title", "aiTitle": text}


def count(total):
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": total, "output_tokens": total, "cached_input_tokens": 0}}}}


class Claude:
    def __init__(self, home, monkeypatch):
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        self.config = home / ".claude"
        (self.config / "sessions").mkdir(parents=True)
        self.folder = self.config / "projects" / CWD.replace("/", "-")
        self.folder.mkdir(parents=True)
        self.agent = ClaudeHarness()
        self.use("s1")

    def use(self, session_id):
        self.session_id = session_id
        self.path = self.folder / f"{session_id}.jsonl"
        (self.config / "sessions" / f"{PID}.json").write_text(json.dumps({"sessionId": session_id}))

    def meta(self):
        return self.agent.get_session_meta(PID, CWD)

    def expected(self):
        try:
            data = self.path.read_bytes()
        except OSError:
            data = b""
        return {"session_id": self.session_id} | claude_truth(data)


@pytest.fixture
def claude(tmp_path, monkeypatch):
    return Claude(tmp_path, monkeypatch)


class Codex:
    def __init__(self, home, monkeypatch):
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("CODEX_HOME", raising=False)
        self.home = home / ".codex"
        self.home.mkdir(parents=True)
        self.agent = CodexHarness()
        self.db = self.home / "state_5.sqlite"
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE threads (id TEXT, title TEXT, first_user_message TEXT, tokens_used INT,"
                         " rollout_path TEXT, created_at_ms INT)")
            conn.execute("INSERT INTO threads VALUES ('t1', 'Named', '', 0, '', 0)")
        monkeypatch.setattr(self.agent, "_thread_id", lambda pid: "t1")
        self.point(self.home / "rollout-1.jsonl")

    def point(self, path):
        self.path = path
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE threads SET rollout_path = ?", (str(path),))

    def meta(self):
        return self.agent.get_session_meta(PID, CWD)


@pytest.fixture
def codex(tmp_path, monkeypatch):
    return Codex(tmp_path, monkeypatch)


@pytest.fixture
def counted(monkeypatch):
    """What the incremental reader read from files, and how many lines it parsed."""
    seen = {"bytes": 0, "lines": 0}
    real_open, real_loads = builtins.open, json.loads

    class Counting:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.file.close()

        def read(self, size=-1):
            data = self.file.read(size)
            seen["bytes"] += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self.file, name)

    def loads(data, *args, **kwargs):
        seen["lines"] += isinstance(data, bytes)
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(live_log, "open", lambda *a, **k: Counting(real_open(*a, **k)), raising=False)
    monkeypatch.setattr(live_log.json, "loads", loads)

    def take():
        found = dict(seen)
        seen.update(bytes=0, lines=0)
        return found

    return take


@pytest.mark.parametrize("messages", [100, 5000])
def test_an_unchanged_log_is_not_read_and_an_append_costs_what_was_added(claude, counted, messages):
    claude.path.write_bytes(b"".join(line(message(n)) for n in range(messages)))
    first = claude.meta()
    assert counted() == {"bytes": claude.path.stat().st_size, "lines": messages}
    assert first == claude.expected()
    counted()
    for _ in range(3):
        claude.meta()
    assert counted() == {"bytes": 0, "lines": 0}
    added = line(message(messages)) + line(title("Later"))
    with open(claude.path, "ab") as file:
        file.write(added)
    later = claude.meta()
    assert counted() == {"bytes": len(added) + 2 * live_log.WINDOW, "lines": 2}
    assert later == claude.expected()


def test_a_line_being_written_counts_now_and_once(claude, counted):
    first, second = line(message(1, 10)), line(message(2, 5))
    claude.path.write_bytes(first + second[:20])
    assert claude.meta()["token_usage"]["input_tokens"] == 10
    for chunk, total in ((second[20:-1], 15), (b"\n", 15), (line(message(2, 100)), 15), (line(message(3, 1)), 16)):
        with open(claude.path, "ab") as file:
            file.write(chunk)
        assert claude.meta() == claude.expected()
        assert claude.meta()["token_usage"]["input_tokens"] == total


def replace(path, data):
    other = path.with_suffix(".new")
    other.write_bytes(data)
    os.replace(other, path)


def rewrite(path, data):
    with open(path, "r+b") as file:
        file.write(data)
        file.truncate()


OLD = b"".join(line(message(n, 10)) for n in range(200)) + line(title("Old"))
NEW = b"".join(line(message(n, 20)) for n in range(200, 400)) + line(title("New"))


@pytest.mark.parametrize("change", [
    lambda p: replace(p, NEW),
    lambda p: replace(p, OLD + line(message(999))),
    lambda p: rewrite(p, NEW[:500]),
    lambda p: rewrite(p, NEW + NEW),
    lambda p: rewrite(p, OLD.replace(b"Old", b"Odd")),
    lambda p: rewrite(p, OLD.replace(b'"m0"', b'"mX"') + line(message(999))),
    lambda p: rewrite(p, OLD[:-len(line(title("Old")))] + line(title("Odd")) + line(message(999))),
    lambda p: rewrite(p, b""),
    lambda p: p.unlink(),
], ids=["replaced", "replaced-longer", "truncated", "truncated-and-grown", "same-size", "start-rewritten",
        "end-rewritten", "emptied", "gone"])
def test_a_log_that_did_not_just_grow_is_read_from_its_start(claude, change):
    claude.path.write_bytes(OLD)
    assert claude.meta() == claude.expected()
    change(claude.path)
    assert claude.meta() == claude.expected()


def test_a_new_conversation_and_back_and_a_reused_pid(claude):
    claude.path.write_bytes(OLD)
    assert claude.meta() == claude.expected()
    claude.use("s2")
    assert claude.meta() == {"session_id": "s2"}
    claude.path.write_bytes(line(message(1, 3)))
    assert claude.meta() == claude.expected()
    claude.use("s1")
    assert claude.meta() == claude.expected()


def test_a_log_that_cannot_be_read_for_a_while(claude, monkeypatch):
    claude.path.write_bytes(OLD)
    claude.meta()

    def refuse(*args, **kwargs):
        raise PermissionError("no")

    with monkeypatch.context() as patch:
        patch.setattr(live_log, "open", refuse, raising=False)
        assert claude.meta() == {"session_id": "s1"}
    assert claude.meta() == claude.expected()


@pytest.mark.parametrize("when", ["before", "after"])
def test_content_that_changes_around_a_read_is_read_next_time(claude, monkeypatch, when):
    claude.path.write_bytes(OLD)
    real = os.fstat

    def append():
        with open(claude.path, "ab") as file:
            file.write(line(message(999, 7)))

    def fstat(fd):
        monkeypatch.setattr(live_log.os, "fstat", real)
        if when == "before":
            append()
        found = real(fd)
        if when == "after":
            append()
        return found

    monkeypatch.setattr(live_log.os, "fstat", fstat)
    claude.meta()
    assert claude.meta() == claude.expected()


def test_a_log_cut_short_while_being_read(claude, monkeypatch):
    claude.path.write_bytes(OLD)
    claude.meta()
    with open(claude.path, "ab") as file:
        file.write(line(message(999)))
    real = os.fstat

    def fstat(fd):
        found = real(fd)
        monkeypatch.setattr(live_log.os, "fstat", real)
        rewrite(claude.path, OLD[:len(OLD) - 100])
        return found

    monkeypatch.setattr(live_log.os, "fstat", fstat)
    claude.meta()
    assert claude.meta() == claude.expected()


def test_codex_follows_its_rollout_path_and_compression(codex):
    codex.path.write_bytes(line(count(5)) + line(count(9)))
    assert codex.meta()["token_usage"]["input_tokens"] == 9
    moved = codex.home / "rollout-2.jsonl"
    codex.path.rename(moved)
    assert "token_usage" not in codex.meta()
    codex.point(moved)
    assert codex.meta()["token_usage"]["input_tokens"] == 9
    packed = codex.home / "rollout-2.jsonl.zst"
    packed.write_bytes(zstandard.ZstdCompressor().compress(line(count(12))))
    codex.point(packed)
    assert codex.meta()["token_usage"]["input_tokens"] == 12
    packed.write_bytes(zstandard.ZstdCompressor().compress(line(count(30))))
    assert codex.meta()["token_usage"]["input_tokens"] == 30
    assert codex.meta()["session_id"] == "t1" and codex.meta()["ai_title"] == "Named"


RECORDS = {
    "claude": lambda rng: rng.choice([
        message(rng.randrange(12), rng.randrange(50)), message(rng.randrange(1000, 9999), 3),
        title(f"t{rng.randrange(9)}"), title(""), {"type": "ai-title"}, {"type": "user"},
        {"type": "assistant", "message": {"usage": {"input_tokens": 1}}}, {"type": "assistant", "message": "x"}]),
    "codex": lambda rng: rng.choice([
        count(rng.randrange(1000)), {"type": "event_msg", "payload": {"type": "token_count"}},
        {"type": "event_msg", "payload": "x"}, {"type": "other"}]),
}


def change(path, rng, record):
    """One step of a file's life: mostly appends, in pieces of any size."""
    data = path.read_bytes() if path.exists() else b""
    pieces = [line(record(rng)) for _ in range(rng.randrange(1, 6))]
    pieces += rng.choice([[], [b"not json\n"], [b"[1]\n"], [b"\r\n"], [json.dumps(record(rng)).encode() + b"\r"]])
    more = b"".join(pieces)
    action = rng.choice(["append"] * 8 + ["partial"] * 4 + ["none", "truncate", "grow-over", "same-size",
                                                          "replace", "delete"])
    if action in ("append", "partial"):
        if action == "partial":
            more = more[:rng.randrange(1, len(more) + 1)]
        with open(path, "ab") as file:
            file.write(more)
    elif action == "truncate" and data:
        os.truncate(path, rng.randrange(len(data)))
    elif action == "grow-over":
        path.write_bytes(data[:rng.randrange(len(data) + 1)] + more * 2 + data[:len(data) // 2])
    elif action == "same-size" and data:
        at = rng.randrange(len(data))
        path.write_bytes(data[:at] + b"7" + data[at + 1:])
    elif action == "replace":
        replace(path, rng.choice([more, data + more, data]))
    elif action == "delete":
        path.unlink(missing_ok=True)


@pytest.mark.parametrize("tool", ["claude", "codex"])
@pytest.mark.parametrize("seed", range(4))
def test_any_sequence_of_changes_gives_what_a_whole_reading_gives(tool, seed, tmp_path, monkeypatch):
    monkeypatch.setattr(live_log, "WINDOW", 64 if seed % 2 else 4096)
    session = {"claude": Claude, "codex": Codex}[tool](tmp_path, monkeypatch)
    rng = random.Random(f"{tool}-{seed}")
    for step in range(250):
        change(session.path, rng, RECORDS[tool])
        data = session.path.read_bytes() if session.path.exists() else b""
        truth = claude_truth(data) if tool == "claude" else codex_truth(data)
        found = {k: v for k, v in session.meta().items() if k in truth or k == "token_usage"
                 or (tool == "claude" and k == "ai_title")}
        assert found == truth, step


def test_answers_are_copies_and_ended_processes_are_forgotten(claude, monkeypatch):
    claude.path.write_bytes(OLD)
    claude.meta()["token_usage"]["input_tokens"] = -1
    assert claude.meta() == claude.expected()
    logs = claude.agent._live
    assert list(logs._logs) == [PID]
    claude.agent.forget_session_meta(set())
    assert not logs._logs
    monkeypatch.setattr(live_log, "MAX_LOGS", 3)
    for pid in range(10):
        logs.read(pid, claude.path, _Nothing)
    assert list(logs._logs) == [7, 8, 9]


class _Nothing:
    def add(self, record):
        pass

    def result(self, pending):
        return None


def test_two_threads_reading_while_the_log_grows(claude):
    claude.path.write_bytes(OLD)
    failures = []

    def read():
        for _ in range(200):
            try:
                claude.meta()
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for n in range(1000, 1100):
        with open(claude.path, "ab") as file:
            file.write(line(message(n)))
    for thread in threads:
        thread.join()
    assert not failures
    assert claude.meta() == claude.expected()


def test_one_session_that_cannot_be_read_leaves_the_others(monkeypatch):
    class Session:
        def __init__(self, pid):
            self.id = self.project = f"s-{pid}"
            self.tool, self.description, self.readonly, self.record = "claude", "", False, {}
            self.row = {"name": self.id, "pid": pid, "cwd": "/w", "tool": "claude"}

    agent = harnesses.get_agent("claude")

    def meta(pid, cwd):
        if pid == 1:
            raise RuntimeError("broken")
        return {"ai_title": "Fine"}

    monkeypatch.setattr(agent, "get_session_meta", meta)
    monkeypatch.setattr(ops.Sessions, "list", lambda: [Session(1), Session(2)])
    first, second = ops.get_sessions()
    assert first["meta_failed"] and "ai_title" not in first
    assert second["ai_title"] == "Fine"
