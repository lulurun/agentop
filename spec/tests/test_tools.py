"""The specs' tools. No agent CLI runs here."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cli
from tools.isolation import CASE_ENV, Isolation, redact
from tools.processes import marked, reap
from tools.sandbox import Sandbox

INSTALLED = [SimpleNamespace(name=name) for name in ("claude", "codex", "antigravity")]


def test_cases_run_on_every_combination():
    names = [c[0] for c in cli.combinations(INSTALLED, [])]
    assert len(names) == len(set(names)) == 3 + 3 + 2 + 2 + 2 + 2 + 2 + 6 * 2
    assert [c[0] for c in cli.combinations(INSTALLED, ["handoff-reply:codex:claude", "lifecycle"])] == [
        "lifecycle:claude", "lifecycle:codex", "lifecycle:antigravity", "handoff-reply:codex:claude"]
    assert [c[0] for c in cli.combinations(INSTALLED[:1], [])] == [f"{case}:claude" for case, (_, count, names) in cli.CASES.items() if count == 1 and "claude" in names]


def test_only_the_last_runs_are_kept(tmp_path):
    for name in [*(f"run-2026010{day}-120000" for day in range(1, 8)), "run-mine", "other"]:
        (tmp_path / name / "sub").mkdir(parents=True)
    run = cli.new_run(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [*(f"run-2026010{day}-120000" for day in range(4, 8)), run.name, "run-mine", "other"])


def test_the_least_sign_in_is_copied_and_removed(tmp_path, monkeypatch):
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}, "mcpOAuth": {"x": 1}}))
    (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "a", "refresh_token": "r"}}))
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}

    made = Isolation(tmp_path / "cli", tmp_path / "cwd", source_home=home)
    made.prepare("claude")
    made.prepare("codex")
    assert json.loads((made.claude / ".credentials.json").read_text()) == {"claudeAiOauth": {"accessToken": "a"}}
    assert json.loads((made.claude / ".claude.json").read_text())["remoteControlAtStartup"] is False
    assert json.loads((made.codex / "auth.json").read_text())["tokens"]["refresh_token"] == ""
    assert (made.codex / "auth.json").stat().st_mode & 0o777 == 0o600

    made.remove_secrets()
    assert not list(made.root.rglob("auth.json")) and not list(made.root.rglob(".c*.json"))
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    (home / ".codex" / "auth.json").unlink()
    (home / ".claude" / ".credentials.json").unlink()
    signs_itself_in = Isolation(tmp_path / "other", tmp_path / "cwd", source_home=home)
    signs_itself_in.prepare("claude")
    signs_itself_in.prepare("codex")
    assert not (signs_itself_in.claude / ".credentials.json").exists()
    assert not (signs_itself_in.codex / "auth.json").exists()


def test_only_the_cases_own_processes_are_ended():
    sleeper = [sys.executable, "-c", "print(flush=True); import time; time.sleep(60)"]
    ours, other = (subprocess.Popen(sleeper, env={**os.environ, CASE_ENV: case}, stdout=subprocess.PIPE) for case in "ab")
    try:
        ours.stdout.readline(), other.stdout.readline()
        assert [p.pid for p in marked("a")] == [ours.pid]
        assert reap("a") == [] and ours.wait(5) is not None and other.poll() is None
    finally:
        for process in (ours, other):
            process.kill()
            process.communicate()


def test_secrets_are_redacted():
    text = redact("me@example.com sk-abcdefghijk https://claude.ai/code/session_x ya29.abc PONG-1a2b3c")
    assert text == "[redacted] [redacted] [redacted] [redacted] PONG-1a2b3c"


@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_the_sandbox_lets_only_the_workspace_be_written(tmp_path, monkeypatch):
    workspace, elsewhere = tmp_path / "workspace", tmp_path / "host"
    workspace.mkdir()
    elsewhere.mkdir()
    tool = elsewhere / "faketool"
    tool.write_text("#!/bin/sh\necho host\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{elsewhere}{os.pathsep}{os.environ['PATH']}")
    sandbox = Sandbox(workspace, workspace / "scratch", binary="faketool")
    sandbox.prepare()
    # An updater's two ways: write the binary in place, or rename a new one over it.
    script = f"echo 'echo updated' >> {tool}; echo new > {elsewhere}/new; mv {elsewhere}/new {tool}; touch {workspace}/x"
    subprocess.run(sandbox.command("sh", "-c", script), timeout=30, check=False, capture_output=True)
    assert tool.read_text() == "#!/bin/sh\necho host\n" and not (elsewhere / "new").exists()
    assert "updated" in sandbox.copy.read_text() and (workspace / "x").exists()
