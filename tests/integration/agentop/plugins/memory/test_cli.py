from __future__ import annotations

import json
import os
import subprocess
import sys

from agentop.plugins.memory import summaries as sm
from agentop.plugins.memory.messages import Messages
from tests.support.memory_messages import archive, table
from tests.support.memory_summaries import NOW, answer, say
from tests.support.memory_summaries import table as message_store

__all__ = ["archive", "message_store", "table"]


def test_agentop_recall_searches_and_reads(table, tmp_path, monkeypatch, capsys):
    import sys

    from agentop import cli

    folder = tmp_path / "home" / "plugins" / "memory"
    folder.mkdir(parents=True)
    table.index()
    table.path.rename(folder / "messages.sqlite")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "home"))

    monkeypatch.setattr(sys, "argv", ["agentop", "recall", "yamada", "--tool", "claude"])
    cli.main()
    out = capsys.readouterr().out
    assert "Yamada sent https://example.com/atama" in out
    assert "You asked: Who sent me the atama link?" in out
    hit = out.split()[0].lstrip("#")

    monkeypatch.setattr(sys, "argv", ["agentop", "recall", "--session", "s1", "--around", hit, "--radius", "1"])
    cli.main()
    out = capsys.readouterr().out
    assert out.count("--- #") == 3 and "<<" in out


def test_the_cli_shows_sessions_found_by_their_summary(message_store, tmp_path):
    folder = tmp_path / "state" / "plugins" / "memory"
    folder.mkdir(parents=True)
    message_store = Messages(folder / "messages.sqlite", folder / "archive")
    say(message_store, "lunch", "where should we go", "Sushi Dai, before 6am")
    summaries = sm.Summaries(message_store)
    summaries.summarize(summaries.due(NOW)[0], lambda p, s: answer(summary="A restaurant recommendation."), "t")
    env = {"AGENTOP_HOME": str(tmp_path / "state"), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    import os
    import sys

    def recall(*args):
        return subprocess.run(
            [sys.executable, "-m", "agentop.cli", "recall", *args],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    out = recall("restaurant")
    assert "Sessions about this" in out and "Lunch plans" in out
    assert "No messages with all of: restaurant" in out
    out = recall("--session", "lunch")
    assert out.startswith("=== Lunch plans")
    assert json.loads(recall("restaurant", "--json"))["sessions"][0]["session"] == "lunch"


def test_the_cli_notes_its_searches_and_a_miss(tmp_path):
    import os
    import sys

    env = {**os.environ, "AGENTOP_HOME": str(tmp_path / "state"), "HOME": str(tmp_path)}

    def recall(*args):
        return subprocess.run([sys.executable, "-m", "agentop.cli", "recall", *args], env=env, capture_output=True, text=True)

    folder = tmp_path / "state" / "plugins" / "memory"
    folder.mkdir(parents=True)
    say(Messages(folder / "messages.sqlite", folder / "archive"), "lunch", "where should we go", "Sushi Dai")
    recall("ramen")
    out = recall("--missed", "the ramen shop").stdout
    assert out.startswith("Noted that recall found nothing for: the ramen shop, after searching for: ramen")
    assert "wrong thing" in recall("--missed", "the sushi link", "--wrong").stdout
    assert recall("ramen", "--wrong").returncode != 0
    lines = [json.loads(line) for line in (folder / "recall.jsonl").read_text().splitlines()]
    assert [(e["type"], e.get("kind")) for e in lines] == [("search", None), ("miss", "nothing"), ("miss", "wrong")]


def test_the_memory_plugin_provides_recall(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "agentop.cli", "--help"],
        env={"AGENTOP_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": os.environ["PYTHONPATH"]},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "recall" in out
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "plugins.json").write_text(json.dumps({"memory": {"enabled": False}}))
    result = subprocess.run(
        [sys.executable, "-m", "agentop.cli", "recall", "atama"],
        env={"AGENTOP_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": os.environ["PYTHONPATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Memory plugin is disabled" in result.stderr
