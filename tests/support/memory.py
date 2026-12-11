import pytest


@pytest.fixture
def home(tmp_path):
    # The tools' default places, under a home of the test's own.
    claude = tmp_path / ".claude" / "projects"
    (claude / "-proj" / "s1" / "subagents").mkdir(parents=True)
    (claude / "-proj" / "memory").mkdir()
    (claude / "-proj" / "s1.jsonl").write_text('{"n": 1}\n')
    (claude / "-proj" / "s1" / "subagents" / "a.jsonl").write_text("{}\n")
    (claude / "-proj" / "memory" / "note.md").write_text("Claude's own notes")
    codex = tmp_path / ".codex"
    (codex / "sessions" / "2026").mkdir(parents=True)
    (codex / "sessions" / "2026" / "rollout-1.jsonl").write_text("{}\n")
    (codex / "auth.json").write_text("secret")
    return tmp_path
