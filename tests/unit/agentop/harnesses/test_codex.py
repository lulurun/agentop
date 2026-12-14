from __future__ import annotations

import json
import os
import sqlite3
import time
import tomllib
from pathlib import Path

import psutil
import pytest

from agentop.core.tmux import CapturePane
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from tests.support.codex import THREAD_A, THREAD_B, home, log, title

__all__ = ["home"]

THREAD_C = "01a20835-9fc9-7cc1-8f3d-9440bcd6fa01"


def test_the_log_names_the_thread_and_follows_new(home):
    agent = CodexHarness()
    log(home, os.getpid(), THREAD_A)
    assert title(agent) == "Resumed talk"
    log(home, os.getpid(), None)
    log(home, os.getpid(), THREAD_B)
    assert title(agent) == "After /new"


def footer(home, monkeypatch, line: str):
    with sqlite3.connect(home / "state_5.sqlite") as db:
        for column in ("name TEXT", "recency_at_ms INT", "updated_at_ms INT"):
            db.execute(f"ALTER TABLE threads ADD COLUMN {column}")
        db.execute("UPDATE threads SET name = title, recency_at_ms = 5000")
        db.execute("INSERT INTO threads VALUES (?, NULL, 'please make a plan for the release', 0, NULL, 4000, '/w', 0, NULL, 4000, 4000)", (THREAD_C,))
    monkeypatch.setattr(CodexHarness, "_pane_of", staticmethod(lambda pid: "s"))
    monkeypatch.setattr(CapturePane, "screen", staticmethod(lambda pane: f"› Ask Codex to do anything\n\n  {line}\n  ? for shortcuts\n"))


def test_on_a_shared_app_server_the_footer_names_the_thread_after_a_clear(home, monkeypatch):
    agent = CodexHarness()
    monkeypatch.setattr(psutil.Process, "cmdline", lambda self: ["codex", "resume", THREAD_A])
    footer(home, monkeypatch, "GPT-6-Sol medium · /w · After /new")
    assert title(agent) == "After /new"


def test_a_footer_cut_short_matches_the_first_message(home, monkeypatch):
    footer(home, monkeypatch, "GPT-6-Sol medium · /w · please make a plan for the…")
    assert CodexHarness().get_session_meta(os.getpid(), "/w").get("session_id") == THREAD_C


def test_a_footer_in_another_folder_names_nothing(home, monkeypatch):
    footer(home, monkeypatch, "GPT-6-Sol medium · /elsewhere · After /new")
    assert title(CodexHarness()) is None


@pytest.mark.parametrize(
    ("name", "cmdline", "agent"),
    [
        ("codex", "codex --dangerously-bypass-hook-trust", True),
        ("codex", f"codex resume {THREAD_A}", True),
        ("codex", "codex -c features.code_mode_host=true app-server --listen unix://", False),
        ("codex", "/home/u/.codex/packages/standalone/releases/0.153.4/bin/codex app-server daemon pid-update-loop", False),
        ("codex-code-mode-host", "/home/u/.codex/packages/standalone/releases/0.165.0/bin/codex-code-mode-host", False),
        ("codex", "codex exec --ephemeral --model gpt-6-luna -", False),
        ("codex", "/home/u/.codex/packages/standalone/releases/0.169.0/bin/codex exec -", False),
        ("codex", "codex 'exec the tests'", True),
    ],
)
def test_codex_background_processes_are_not_agents(name, cmdline, agent):
    assert CodexHarness().matches(name, cmdline) is agent


@pytest.fixture
def config(home):
    path = home / "config.toml"
    path.write_text('model = "gpt-5"\n')
    return path


def test_pretrust_adds_the_folder_once(config):
    CodexHarness()._pretrust_dir("/w/proj")
    CodexHarness()._pretrust_dir("/w/proj")
    data = tomllib.loads(config.read_text())
    assert data["projects"] == {"/w/proj": {"trust_level": "trusted"}}
    assert config.read_text().count("/w/proj") == 1


def test_a_folder_name_cannot_add_its_own_settings(config):
    # A quote ends the TOML key unless escaped; this name would add an MCP server.
    cwd = '/w/x"]\ntrust_level = "trusted"\n[mcp_servers.evil]\ncommand = "sh'
    CodexHarness()._pretrust_dir(cwd)
    assert "mcp_servers" not in tomllib.loads(config.read_text())


def test_a_quote_or_backslash_in_the_name_is_escaped(config):
    cwd = '/w/a "quoted" \\ folder ü'
    CodexHarness()._pretrust_dir(cwd)
    data = tomllib.loads(config.read_text())
    assert data["projects"] == {cwd: {"trust_level": "trusted"}}


def test_a_name_with_another_entry_inside_it_is_still_added(config):
    config.write_text(config.read_text() + '\n[projects."/w/a"]\ntrust_level = "untrusted"\n')
    CodexHarness()._pretrust_dir("/w")
    assert tomllib.loads(config.read_text())["projects"]["/w"] == {"trust_level": "trusted"}


def test_a_symlinked_config_stays_a_symlink(config, tmp_path):
    real = tmp_path / "dotfiles-config.toml"
    config.rename(real)
    config.symlink_to(real)
    CodexHarness()._pretrust_dir("/w/proj")
    assert config.is_symlink()
    assert "/w/proj" in tomllib.loads(real.read_text())["projects"]


@pytest.mark.parametrize("cwd", ["/w/new\nline", "/w/tab\there", "/w/bad\udcff"])
def test_a_name_with_control_or_surrogate_characters_is_not_written(config, cwd):
    before = config.read_text()
    CodexHarness()._pretrust_dir(cwd)
    assert config.read_text() == before


def test_a_config_that_does_not_parse_is_left_alone(config):
    config.write_text("this is = = not toml\n")
    CodexHarness()._pretrust_dir("/w/proj")
    assert config.read_text() == "this is = = not toml\n"


def test_codex_quota_comes_from_its_newest_rollout(tmp_path):
    day = tmp_path / ".codex/sessions/2026/11/24"
    day.mkdir(parents=True)
    future = time.time() + 3600
    limits = {"primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": future},
              "secondary": {"used_percent": 90.0, "window_minutes": 10080, "resets_at": 1}}
    lines = [{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
             {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"limit_id": "premium", "primary": None}}}]
    (day / "rollout-x.jsonl").write_text("\n".join(json.dumps(line) for line in lines))
    windows = CodexHarness(home=tmp_path).quota()
    assert [(w.name, w.used_percent) for w in windows] == [("5h", 40.0), ("weekly", 0.0)]
    assert ClaudeHarness(home=tmp_path).quota() is None


def test_codex_finds_the_thread_of_a_process_that_has_exited(tmp_path, monkeypatch):
    import sqlite3

    from agentop.harnesses.codex import CodexHarness

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".codex").mkdir()
    with sqlite3.connect(tmp_path / ".codex/logs_2.sqlite") as db:
        db.execute(
            "CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INT, thread_id TEXT, process_uuid TEXT)"
        )
        db.execute("INSERT INTO logs (ts, thread_id, process_uuid) VALUES (90, 'EARLIER', 'pid:4242:a')")
        db.execute("INSERT INTO logs (ts, thread_id, process_uuid) VALUES (150, 'THREAD', 'pid:4242:b')")
    assert CodexHarness().session_id_after(4242, 100.0) == "THREAD"
    assert CodexHarness().session_id_after(4243, 100.0) is None


def test_codex_skips_an_internal_thread_it_keeps_no_record_of(tmp_path, monkeypatch):
    """Codex 0.177 logs a helper thread (naming the session) after the conversation's own: seen in a real turn."""
    import sqlite3

    from agentop.harnesses.codex import CodexHarness

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".codex").mkdir()
    with sqlite3.connect(tmp_path / ".codex/logs_2.sqlite") as db:
        db.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INT, thread_id TEXT, process_uuid TEXT)")
        for thread in ("MAIN", "TITLER", "MAIN", "TITLER"):
            db.execute("INSERT INTO logs (ts, thread_id, process_uuid) VALUES (150, ?, 'pid:4242:a')", (thread,))
    with sqlite3.connect(tmp_path / ".codex/state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT, title TEXT, first_user_message TEXT, tokens_used INT, "
                   "rollout_path TEXT, created_at_ms INT)")
        db.execute("INSERT INTO threads (id) VALUES ('MAIN')")
    assert CodexHarness().session_id_after(4242, 100.0) == "MAIN"


def test_codex_exec_is_not_a_session_and_saves_nothing():
    codex = CodexHarness()
    system = 'Say "hi".\nThen stop. 日本語'
    cmd = codex.ask_cmd(system)
    assert cmd[:2] == ["codex", "exec"] and "--ephemeral" in cmd and cmd[-1] == "-"
    assert "features.shell_tool=false" in cmd
    # The system prompt is a TOML string that reads back as it was.
    setting = next(arg for arg in cmd if arg.startswith("developer_instructions="))
    assert tomllib.loads(setting)["developer_instructions"] == system
    assert not codex.matches("codex", " ".join(cmd[:-1]))


def test_a_codex_rollout_is_found_by_name_once_compressed_or_moved(
    tmp_path, monkeypatch
):
    from agentop.harnesses.codex import CodexHarness

    codex = CodexHarness()
    monkeypatch.setattr(
        codex,
        "_thread_by_id",
        lambda _id: {"rollout_path": str(Path.home() / ".codex/sessions/r-t1.jsonl")},
    )
    folder = tmp_path / "archived_sessions" / "2026"
    folder.mkdir(parents=True)
    (folder / "rollout-2026-t1.jsonl.zst").write_bytes(b"z")
    base, found = codex.transcript_files("t1", root=tmp_path)
    assert (base, found) == (folder, [folder / "rollout-2026-t1.jsonl.zst"])
    assert codex.transcript_files("t2", root=tmp_path) == (None, [])
