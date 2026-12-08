"""agentop clear: target checks, each adapter's idle-input test, and the split submission."""

import json
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from agentop import harnesses, ops
from agentop.core import NotReady, OpsError, Session, tmux
from agentop.core.status import hooks
from agentop.core.tmux import PasteError
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.base import Harness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness

RULE = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"


def row(name, managed=True, **fields):
    return {"name": name, "tool": "claude", "pid": 1, "managed": managed, "tmux": {"session": name}, **fields}


@pytest.mark.parametrize(("sessions", "message"), [
    ([], "don't see"),
    ([row("eiger-1"), row("eiger-2")], "Several"),
    ([row("eiger-1", managed=False)], "not started by agentop"),
    ([row("eiger-1", readonly=True)], "read-only"),
    ([row("eiger-1", tmux=None)], "no tmux session"),
    ([row("eiger-1", pid=2**22 + 1)], "has exited"),
])
def test_unsafe_targets_are_refused(sessions, message):
    with pytest.raises(OpsError, match=message):
        ops.clear("eiger", sessions)


def test_the_target_is_looked_up_in_the_given_project():
    sessions = [row("dev-a", project="alpha", display_name="dev", readonly=True),
                row("dev-b", project="beta", display_name="dev", tmux=None)]
    with pytest.raises(OpsError, match="dev-b has no tmux"):
        ops.clear("dev", sessions, "beta")
    with pytest.raises(OpsError, match="dev-a is read-only"):
        ops.clear("alpha/dev", sessions, "beta")


def screens(mark, placeholder, tail):
    return {
        "idle": f"{RULE}\n{mark} {placeholder}\n{RULE}\n{tail}\n",
        "draft": f"{RULE}\n{mark} half typed\x1b[7m \x1b[0m\n{RULE}\n{tail}\n",
        "second line": f"{RULE}\n{mark} \n  more\n{RULE}\n{tail}\n",
    }


@pytest.mark.parametrize(("agent", "shown", "busy"), [
    (ClaudeHarness(), screens("❯", '\x1b[7mT\x1b[0;2mry "fix lint errors"\x1b[0m', "bypass permissions on"),
     "· esc to interrupt"),
    (CodexHarness(), screens("\x1b[1m›\x1b[0m", "\x1b[2mAsk Codex to do anything\x1b[0m", "gpt-6 default · /tmp/w"),
     "esc to interrupt"),
    (AntigravityHarness(), screens("\x1b[94m>\x1b[39m", "\x1b[90mAuto mode: edits\x1b[39m", "? for shortcuts"),
     "esc to cancel"),
])
def test_each_adapter_tells_an_idle_input_from_an_unsafe_one(agent, shown, busy):
    assert agent.clear_command == "/clear"
    assert agent.input_problem(shown["idle"]) is None
    assert "unsent text" in agent.input_problem(shown["draft"])
    assert "unsent text" in agent.input_problem(shown["second line"])
    assert "busy" in agent.input_problem(shown["idle"] + busy)
    assert "isn't on screen" in agent.input_problem("$ \n")


@pytest.mark.parametrize("placeholder", [
    "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "Plan mode: research & plan only (shift+tab to cycle)",
    "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
])
@pytest.mark.parametrize("mark", [">", "\x1b[94m>\x1b[39m"], ids=["no-color", "color"])
def test_antigravity_mode_placeholders_are_not_a_draft_even_unstyled(mark, placeholder):
    def screen(typed):
        return (" \u2503 Auto is now the default agent mode\n \u2503 esc to dismiss\n" + "\u2500" * 80 + f"\n{mark} {typed}\n"
                + "\u2500" * 80 + "\n? for shortcuts      auto\x1b[2m \u00b7 Gemini 4 Hydrogen \u00b7 low\n")

    agent = AntigravityHarness()
    assert agent.input_problem(screen(placeholder)) is None
    assert "unsent text" in agent.input_problem(screen(f"{placeholder} and more"))
    assert "unsent text" in agent.input_problem(screen("Auto mode: please"))


def test_antigravity_stays_out_of_automatic_clearing():
    assert AntigravityHarness().prompt_mark is None


# Echoes its raw input, so the test sees exactly what tmux delivered.
TUI = r"""
import os, sys, termios, tty
tty.setraw(0)
os.write(1, b"\x1b[?2004h\x1b[2J\x1b[H> \r\n" + sys.argv[2].encode())
with open(sys.argv[1], "ab", buffering=0) as log:
    while data := os.read(0, 1024):
        log.write(data)
"""


class RawAgent(Harness):
    name = "raw"
    clear_command = "/clear"
    prompt_mark = ">"
    input_tail = None


@pytest.fixture
def raw_pane(tmp_path):
    started = []

    def start(extra=""):
        log = tmp_path / "input"
        script = tmp_path / "tui.py"
        script.write_text(TUI)
        name = f"raw-{uuid.uuid4().hex[:8]}"
        assert tmux.run("new-session", "-d", "-s", name, "--", sys.executable, str(script), str(log), extra).returncode == 0
        started.append(name)
        deadline = time.monotonic() + 5
        while tmux.PromptPane.active(name, lambda: True) is None or ">" not in tmux.CapturePane.screen(name):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        return name, int(tmux.Session.first_pane(name)), log

    yield start
    for name in started:
        tmux.Session.kill(name)


def test_the_command_and_enter_arrive_as_separate_pastes(raw_pane):
    name, pid, log = raw_pane()
    RawAgent().clear_context(name, pid, lambda: True)
    deadline = time.monotonic() + 5
    while not log.exists() or not log.read_bytes().endswith(b"\r"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert log.read_bytes() == b"\x1b[200~/clear\x1b[201~\r"


@pytest.mark.parametrize("command", ["split-window", "split-window -Z", "new-window"])
def test_clear_and_send_reach_the_agent_when_another_pane_is_active(raw_pane, command):
    name, pid, log = raw_pane()
    assert tmux.run(*command.split(), "-t", tmux.pane_target(name), "cat").returncode == 0
    RawAgent().clear_context(name, pid, lambda: True)
    RawAgent().deliver(name, "hello")
    expected = b"\x1b[200~/clear\x1b[201~\r\x1b[200~hello\x1b[201~\r"
    deadline = time.monotonic() + 5
    while not log.exists() or len(log.read_bytes()) < len(expected):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert log.read_bytes() == expected
    assert tmux.Session.first_pane(name) == str(pid)


@pytest.mark.parametrize("case", ["busy", "another process", "exited"])
def test_nothing_is_typed_when_unsafe(raw_pane, case):
    name, pid, log = raw_pane("esc to interrupt" if case == "busy" else "")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(PasteError):
            RawAgent().clear_context(name, other.pid if case == "another process" else pid, lambda: case != "exited")
    finally:
        other.kill()
        other.wait()
    time.sleep(0.3)
    assert not log.exists() or log.read_bytes() == b""


def test_a_tool_without_a_clear_command_is_refused():
    with pytest.raises(PasteError, match="no clear command"):
        Harness().clear_context("none", 1, lambda: True)


def test_cli_config_variables_move_each_tools_state(monkeypatch, tmp_path):
    for variable, folder in (("CLAUDE_CONFIG_DIR", "c"), ("CODEX_HOME", "x"), ("AGENTOP_GEMINI_DIR", "g g")):
        monkeypatch.setenv(variable, str(tmp_path / folder))
    assert ClaudeHarness().transcripts_root() == tmp_path / "c" / "projects"
    assert CodexHarness().dir == tmp_path / "x"
    assert AntigravityHarness().transcripts_root() == tmp_path / "g g" / "antigravity-cli" / "brain"
    assert f"--gemini_dir='{tmp_path / 'g g'}'" in AntigravityHarness().launch_cmd
    # A home given outright, as tests and the archive do, wins.
    assert ClaudeHarness(tmp_path / "h").transcripts_root() == tmp_path / "h" / ".claude" / "projects"
    assert "--gemini_dir" not in AntigravityHarness(tmp_path / "h").launch_cmd


def test_without_the_variable_agy_launches_as_before(monkeypatch):
    monkeypatch.delenv("AGENTOP_GEMINI_DIR", raising=False)
    assert harnesses.get_agent("antigravity").launch_cmd == "agy --dangerously-skip-permissions"


def test_opting_out_of_remote_control_holds_in_the_default_project():
    assert ops._launch_params({"remote_control": False}, "/tmp", "default")["remote_control"] is False
    assert ops._launch_params(None, "/tmp", "default")["remote_control"] is True


def run_cli(tmp_path, *args):
    return subprocess.run([sys.executable, "-m", "agentop.cli", "--data-dir", str(tmp_path / "d"), *args],
                          capture_output=True, text=True, timeout=30, check=False)


def test_clear_is_a_core_command_using_the_isolated_data_dir(tmp_path):
    assert "clear" in run_cli(tmp_path, "--help").stdout
    result = run_cli(tmp_path, "clear", "nobody", "--project", "default")
    assert result.returncode == 1
    assert "I don't see an active session called 'nobody' in default" in result.stderr


def test_antigravity_background_task_is_busy():
    agent = harnesses.get_agent("antigravity")
    assert agent.busy("● running\n? for shortcuts   low · 1 task(s) · /tasks\n\n")
    assert agent.busy("Generating...\nesc to cancel   low")
    assert not agent.busy("I started 1 task(s) · earlier\n>\n? for shortcuts   low")


def test_claude_uncoloured_placeholder_is_an_empty_input_line():
    agent = harnesses.get_agent("claude")
    below = "\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    assert agent.input_problem('❯\xa0\x1b[7mT\x1b[0mry "create a util logging.py that…"' + below) is None
    assert agent.input_problem('❯\xa0Try "refactor <filepath>"' + below) is None
    assert agent.input_problem('❯\xa0Try "this" please\x1b[7m \x1b[0m' + below) is not None
    # In colour the placeholder is dim, so the same words unstyled were typed.
    assert agent.input_problem('\x1b[38;5;244m────\x1b[39m\n❯\xa0Try "this"' + below) is not None


class TurnSession(Session):
    """A session whose typing is only noted. Its hook's events are written by the test."""

    def __init__(self, problem=None):
        super().__init__({}, {"name": f"turn-{uuid.uuid4().hex[:6]}", "tool": "claude", "pid": 1})
        self.did, self.problem = [], problem

    def event(self, name, at=None):
        path = hooks.event_path(self.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps({"at": at or time.time(), "event": name, "tool": "claude"}) + "\n")

    def clear(self):
        if self.problem:
            raise NotReady(self.problem)
        self.did.append("clear")

    def send(self, prompt, **kwargs):
        self.did.append(prompt)

    def read(self, **kwargs):
        return "still"

    def input_problem(self):
        return None


def test_a_clear_after_the_turn_waits_for_its_end_then_prompts():
    session = TurnSession()
    since = time.time()
    session.event("UserPromptSubmit", since - 5)
    ending = threading.Timer(0.7, session.event, ["Stop"])
    ending.start()
    assert session.clear_after_turn("go on", since=since, timeout=5) is True
    assert not ending.is_alive() and session.did == ["clear", "go on"]


def test_a_session_that_got_another_prompt_is_left_alone():
    session = TurnSession()
    since = time.time() - 5
    session.event("UserPromptSubmit")
    session.event("Stop")
    assert session.clear_after_turn("go on", since=since, timeout=1) is False
    assert session.did == []


def test_a_turn_that_runs_on_gets_the_prompt_without_the_clear():
    session = TurnSession()
    session.event("UserPromptSubmit", time.time() - 5)
    assert session.clear_after_turn("go on", since=time.time(), timeout=0) is False
    assert session.did == ["go on"]


def test_nothing_is_typed_over_a_draft_or_a_question():
    drafting = TurnSession(problem="unsent text")
    drafting.event("Stop", time.time() - 5)
    with pytest.raises(NotReady, match="unsent text"):
        drafting.clear_after_turn("go on", since=time.time(), timeout=0)
    asking = TurnSession()
    asking.event("PermissionRequest")
    with pytest.raises(NotReady, match="hasn't ended"):
        asking.clear_after_turn("go on", since=time.time(), timeout=0)
    assert drafting.did == asking.did == []


def test_the_helper_runs_under_tmux_and_only_the_last_call_counts(tmp_path, monkeypatch, raw_pane):
    raw_pane()  # a tmux server
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "a #{pid} 'b'"))
    monkeypatch.setattr(ops, "find_session", lambda target, project=None: row(target))
    ops.clear_after_turn("gone-1", then="first")
    ops.clear_after_turn("gone-1", then="second")
    log = tmp_path / "a #{pid} 'b'" / "logs" / "after-turn.log"
    deadline = time.monotonic() + 10
    while not log.exists() or not log.read_text():
        assert time.monotonic() < deadline
        time.sleep(0.1)
    time.sleep(1)
    assert log.read_text().count("No running session called gone-1") == 1
    assert not list((tmp_path / "a #{pid} 'b'" / "state" / "after_turn").iterdir())


def test_after_turn_helper_rechecks_open_workers_before_clearing(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOP_HOME', str(tmp_path))
    guard = tmp_path / 'relay.json'
    guard.write_text(json.dumps({'workers': {}}))
    job = ops._after_turn_job('fox')
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({'id':'one','since':time.time(),'then':'Continue','guard_file':str(guard)}))

    def wait_for_end(then, *, since, wanted):
        assert wanted()
        guard.write_text(json.dumps({'workers': {'W1': {'status':'open'}}}))
        assert not wanted()
        return False

    monkeypatch.setattr(ops.Sessions, 'get', lambda sid: SimpleNamespace(clear_after_turn=wait_for_end))
    ops._clear_after_turn_now('fox', 'one')
    assert not job.exists()
    assert json.loads(ops.after_turn_result_path('fox').read_text()) == {'id':'one','cleared':False}


def test_after_turn_guard_can_count_only_the_callers_workers(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOP_HOME', str(tmp_path))
    guard = tmp_path / 'relay.json'
    guard.write_text(json.dumps({'workers': {'expert': {'status':'open','coordinator':'paxton'}}}))
    job = ops._after_turn_job('fox')
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({'id':'one','since':time.time(),'then':'Continue','guard_file':str(guard),'guard_role':'fox'}))
    def clear(then, *, since, wanted):
        assert wanted()
        return True
    monkeypatch.setattr(ops.Sessions, 'get', lambda sid: SimpleNamespace(clear_after_turn=clear))
    ops._clear_after_turn_now('fox', 'one')
    assert json.loads(ops.after_turn_result_path('fox').read_text())['cleared']
