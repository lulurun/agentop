import json
import shlex
import subprocess
import sys

from agentop.core.status import hooks as signals


def test_hook_records_no_user_content(tmp_path):
    path = tmp_path / "events"
    result = subprocess.run([sys.executable, str(signals.CLI_HOOK), str(path), "codex"],
                            input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "shell", "prompt": "secret"}),
                            text=True, capture_output=True, check=True)
    assert result.stdout == result.stderr == ""
    assert "secret" not in path.read_text()
    assert json.loads(path.read_text())["kind"] == "shell"


def test_hook_records_identity_but_never_the_prompt(tmp_path):
    path = tmp_path / "events"
    for event in (
        {"hook_event_name": "SessionStart", "source": "clear"},
        {"hook_event_name": "UserPromptSubmit", "prompt": "private"},
    ):
        subprocess.run([sys.executable, str(signals.CLI_HOOK), str(path), "codex"],
                       input=json.dumps({**event, "session_id": "thread-new"}), text=True, check=True)
    raw = path.read_text()
    start, receipt = [json.loads(line) for line in raw.splitlines()]
    assert start["source"] == "clear"
    assert receipt["conversation"] == "thread-new" and "relay_restore" not in receipt
    assert "private" not in raw


def test_a_missing_hook_script_never_blocks_the_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))

    def run():
        settings = json.loads(shlex.split(signals.launch_flags("claude", "agent"))[1])
        command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        return subprocess.run(command, shell=True, input='{"hook_event_name": "Stop"}', text=True).returncode

    assert run() == 0
    assert signals.read_status("agent").state == "done"
    monkeypatch.setattr(signals, "CLI_HOOK", tmp_path / "moved.py")
    assert run() == 0
