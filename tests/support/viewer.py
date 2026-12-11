from pathlib import Path

import pytest

from agentop import harnesses
from agentop.harnesses.base import Harness


class FakeAgent(Harness):
    name = "fake"

    def __init__(self, base: Path):
        self.base = base

    def transcript_files(self, session_id, root=None):
        base = root or self.base
        log = base / f"{session_id}.jsonl"
        if not log.exists():
            return None, []
        extra = (
            sorted((base / session_id).rglob("*"))
            if (base / session_id).is_dir()
            else []
        )
        # A file outside the base is never listed, whatever the tool says.
        return base, [
            log,
            *[p for p in extra if p.is_file()],
            base.parent / "secret.txt",
        ]


@pytest.fixture
def agent(tmp_path, monkeypatch):
    base = tmp_path / "logs"
    (base / "s1" / "subagents").mkdir(parents=True)
    (base / "s1.jsonl").write_text('{"type": "user"}\n')
    (base / "s1" / "subagents" / "a.jsonl").write_text("{}\n")
    (tmp_path / "secret.txt").write_text("no")
    fake = FakeAgent(base)
    monkeypatch.setattr(harnesses, "AGENTS", [*harnesses.AGENTS, fake])
    return fake


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
