from __future__ import annotations

import json
import time

import pytest

from agentop.plugins.memory.messages import Messages

NOW = time.time()


OLD = NOW - 2 * 3600


@pytest.fixture
def table(tmp_path):
    return Messages(tmp_path / "messages.sqlite", tmp_path / "archive")


def say(table, session, *texts, at=OLD, tool="claude", project="/work/proj"):
    """Add messages to a session, alternating user and assistant, a second apart."""
    db = table._connect()
    with db:
        start = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        for i, text in enumerate(texts):
            db.execute(
                "INSERT INTO messages (tool, record, session, project, turn, at, role, text, file)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'f')",
                (tool, f"r{start + i}", session, project, "t", at + i, "user" if i % 2 == 0 else "assistant", text),
            )
    db.close()


def answer(title="Lunch plans", summary="Talked about where to eat.", keywords=("Sushi Dai", "Tsukiji")):
    return json.dumps({"title": title, "summary": summary, "keywords": list(keywords)})
