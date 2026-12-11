from __future__ import annotations

import os
import sqlite3
import time

import pytest

from agentop.harnesses.codex import CodexHarness

THREAD_A = "01a18bcf-f7bc-7af3-91b5-74bcf3f51fca"


THREAD_B = "01a19215-cdb4-7361-9271-43cddf1afd12"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    codex = tmp_path / ".codex"
    codex.mkdir()
    with sqlite3.connect(codex / "state_5.sqlite") as db:
        db.execute(
            "CREATE TABLE threads (id TEXT, title TEXT, first_user_message TEXT, tokens_used INT,"
            " rollout_path TEXT, created_at_ms INT, cwd TEXT, archived INT)"
        )
        # Created long before this process started, so the start-time match finds neither.
        for thread_id, title in ((THREAD_A, "Resumed talk"), (THREAD_B, "After /new")):
            db.execute("INSERT INTO threads VALUES (?, ?, '', 0, NULL, 1000, '/w', 0)", (thread_id, title))
    with sqlite3.connect(codex / "logs_2.sqlite") as db:
        db.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INT, thread_id TEXT, process_uuid TEXT)")
    return codex


def log(home, pid: int, thread_id: str | None, ts: float | None = None):
    with sqlite3.connect(home / "logs_2.sqlite") as db:
        db.execute(
            "INSERT INTO logs (ts, thread_id, process_uuid) VALUES (?, ?, ?)",
            (int(ts or time.time()), thread_id, f"pid:{pid}:0e993edd"),
        )


def title(agent: CodexHarness) -> str | None:
    return agent.get_session_meta(os.getpid(), "/w").get("ai_title")
