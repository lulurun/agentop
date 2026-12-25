"""Starting an agent in a tmux session of its own: the shell takes a one-time launch, then the agent starts.

Stages, outcomes and the evidence kept are in docs/0_04_sessions.md section 6.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

from agentop.core.models import StartFailed, StartFailure, StartResult
from agentop.core.status.hooks import launch_flags
from agentop.core.tmux import Session, agent_pane
from agentop.core.tmux import run as tmux_run
from agentop.paths import state_dir
from agentop.procid import started_of

if TYPE_CHECKING:
    from agentop.core.harness import Harness

_CLAIM_POLL = 0.05
_AGENT_POLL = 0.1
_SAMPLE_EVERY = 0.5
_SCREEN_LINES = 15
_LINE_CHARS = 200
_INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "python", "python3", "perl", "ruby", "node"}
# A value is hidden when its name looks like a secret's, or it looks like a credential itself. When unsure, hide it.
# A secret printed with no name and no known form (`echo hunter2`) cannot be told from other output.
_SECRET_WORDS = ("token", "secret", "passw", "passphrase", "credential", "apikey", "auth", "cookie", "private",
                 "session_id", "sessionid")
_SECRET_PARTS = {"key", "pass", "pwd", "pat", "sig", "signature"}
_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s,;"'{}()\[\]]+)"""
_ASSIGNED = re.compile(r"""(?P<name>[A-Za-z_][\w.-]*)(?P<close>["']?)(?P<sep>\s*[=:]\s*)(?P<value>""" + _VALUE + ")")
_FLAG = re.compile(r"(?P<name>--?[A-Za-z][\w-]*)(?P<close>)(?P<sep>=|\s+)(?P<value>(?!-)" + _VALUE + ")")
_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie|x-[\w-]*(?:key|token|auth)[\w-]*)(\s*:\s*).*$")
_CREDENTIALS = [
    re.compile(r"(?i)\b(bearer\s+)\S+"),
    re.compile(r"(?i)\b(basic\s+)(?=\S*[0-9+/=])[A-Za-z0-9+/=]{6,}"),
    re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]*:)[^@\s/]+(?=@)"),
    re.compile(r"()\beyJ[\w-]*\.[\w-]+\.[\w-]*"),
    re.compile(r"()\b(?:sk-|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|xox[abprs]-|AKIA|ASIA|AIza)[\w-]{6,}"),
    re.compile(r"()\b[A-Za-z0-9+/_-]{40,}={0,2}"),
]


_WITHIN: ContextVar[float | None] = ContextVar("start_within", default=None)


@contextmanager
def start_within(seconds: float) -> Iterator[None]:
    """Starts in this block take at most `seconds` in all: their shell and agent stages share it."""
    token = _WITHIN.set(seconds)
    try:
        yield
    finally:
        _WITHIN.reset(token)


def launch_dir(name: str) -> Path:
    """Where one session's pending launch lives: its name decides it, so a recovery finds it from the record alone."""
    return state_dir() / "launches" / hashlib.sha256(name.encode()).hexdigest()[:32]


class Offer:
    """A launch the pane's shell may take once. Taking it is renaming `cmd` to `run`; withdrawing it is renaming it away.

    One rename wins, so a shell that reads the typed line after agentop gave up finds nothing to run, and a launch
    the shell took runs once. The script removes itself as it starts: an open file stays readable after unlinking.
    """

    def __init__(self, name: str):
        self.dir = launch_dir(name)

    @property
    def cmd(self) -> Path:
        return self.dir / "cmd"

    def write(self, command: str, binary: str, shell: str) -> str:
        """Write the script and return the line to type into the pane."""
        self.withdraw()
        self.remove()
        self.dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.dir.mkdir(mode=0o700)
        fish = shell == "fish"
        q = _fish_quote if fish else shlex.quote
        d = lambda leaf: q(str(self.dir / leaf))
        if fish:
            body = (f"command rm -f -- {d('run')}\n"
                    f"type -q {q(binary)}; or begin; true > {d('missing')}; end 2>/dev/null\n"
                    f"{command}\n"
                    f"begin; printf '%s\\n' $status > {d('exit')}; end 2>/dev/null\n")
            line = f" command mv -f -- {d('cmd')} {d('run')} 2>/dev/null && source {d('run')}"
        else:
            body = (f"\\command rm -f -- {d('run')}\n"
                    f"\\command -v {q(binary)} >/dev/null 2>&1 || {{ : > {d('missing')}; }} 2>/dev/null\n"
                    f"{command}\n"
                    f"{{ printf '%s\\n' \"$?\" > {d('exit')}; }} 2>/dev/null\n")
            # The leading space keeps the line out of history where the shell ignores such lines, and survives a
            # startup prompt that eats one key of what was typed ahead.
            line = f" \\command mv -f -- {d('cmd')} {d('run')} 2>/dev/null && . {d('run')}"
        fd = os.open(self.cmd, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        return line

    def taken(self) -> bool:
        """Whether the shell took the launch: the script is no longer offered, and agentop did not withdraw it."""
        return self.dir.is_dir() and not self.cmd.exists() and not (self.dir / "withdrawn").exists()

    def withdraw(self) -> bool:
        """Take the offer back. True when it was still offered, so it can never run; False when it was taken or absent."""
        try:
            os.rename(self.cmd, self.dir / "withdrawn")
        except FileNotFoundError:
            return False
        except NotADirectoryError:
            return False
        return True

    def missing(self) -> bool:
        return (self.dir / "missing").exists()

    def exit_status(self) -> int | None:
        try:
            text = (self.dir / "exit").read_text().strip()
        except OSError:
            return None
        try:
            return int(text)
        except ValueError:
            return -1

    def remove(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class _Stages:
    def __init__(self):
        self.stage = "creating"
        self.began = time.monotonic()
        self.seconds: dict[str, float] = {}

    def enter(self, stage: str) -> None:
        now = time.monotonic()
        self.seconds[self.stage] = round(self.seconds.get(self.stage, 0.0) + now - self.began, 2)
        self.stage, self.began = stage, now

    def spent(self) -> dict[str, float]:
        current = dict(self.seconds)
        current[self.stage] = round(current.get(self.stage, 0.0) + time.monotonic() - self.began, 2)
        return current


class _Watch:
    """What ran in the pane under its shell during the shell stage, and for how long it was seen."""

    def __init__(self, pane_pid: int):
        self.pane_pid = pane_pid
        self.first: dict[str, float] = {}
        self.last: dict[str, float] = {}
        self.at = 0.0

    def sample(self, force: bool = False) -> list[str]:
        now = time.monotonic()
        if not force and now - self.at < _SAMPLE_EVERY:
            return []
        self.at = now
        found = pane_processes(self.pane_pid)
        for item in found:
            self.first.setdefault(item, now)
            self.last[item] = now
        return found

    def slow(self) -> list[dict]:
        rows = [{"name": n, "seconds": round(self.last[n] - self.first[n], 1)} for n in self.first]
        return sorted(rows, key=lambda r: -r["seconds"])[:5]


def pane_processes(pane_pid: int) -> list[str]:
    """Names of what runs under the pane's shell, scripts by their own name rather than their interpreter's."""
    names = []
    try:
        children = psutil.Process(pane_pid).children(recursive=True)
    except psutil.Error:
        return names
    for child in children:
        try:
            name = child.name()
            argv = child.cmdline()
        except psutil.Error:
            continue
        if name in _INTERPRETERS and len(argv) > 1 and not argv[1].startswith("-"):
            name = Path(argv[1]).name
        if name and name not in names:
            names.append(name)
    return names


def _secret_name(name: str) -> bool:
    lowered = name.lstrip("-").lower()
    parts = {part.lower() for part in re.split(r"[_.\-]+|(?<=[a-z])(?=[A-Z])", name.lstrip("-")) if part}
    return any(word in lowered for word in _SECRET_WORDS) or bool(parts & _SECRET_PARTS)


def _hide_named(match: re.Match) -> str:
    if not _secret_name(match["name"]):
        return match[0]
    return f"{match['name']}{match['close']}{match['sep']}[redacted]"


def redact(line: str) -> str:
    """The line with secret values replaced by [redacted]; what stays readable is in docs/0_04_sessions.md 6.3."""
    line = _HEADER.sub(lambda m: f"{m[1]}{m[2]}[redacted]", line)
    for pattern in _CREDENTIALS:
        line = pattern.sub(lambda m: f"{m[1]}[redacted]", line)
    line = _FLAG.sub(_hide_named, line)
    return _ASSIGNED.sub(_hide_named, line)


def screen_tail(session: str) -> list[str]:
    """The pane's last lines, wrapped ones joined, the launch folder shortened, secrets redacted, both ends of long ones kept."""
    try:
        text = tmux_run("capture-pane", "-p", "-J", "-t", agent_pane(session), timeout=3, text=True).stdout
    except (OSError, subprocess.SubprocessError):
        text = ""
    folder = str(launch_dir(session))
    lines = [redact(line.rstrip().replace(folder, "<launch>")) for line in text.splitlines()]
    kept = [line for line in lines if line.strip()][-_SCREEN_LINES:]
    half = (_LINE_CHARS - 3) // 2
    return [line if len(line) <= _LINE_CHARS else f"{line[:half]} … {line[-half:]}" for line in kept]


def remedies(reason: str, binary: str, evidence: dict) -> list[str]:
    """Known fixes, only where the evidence shows their cause."""
    found = []
    seen = {row["name"] for row in evidence.get("slow", [])} | set(evidence.get("running", []))
    text = "\n".join(evidence.get("screen", []))
    if reason == StartFailure.SHELL_NOT_READY and ("pyenv-rehash" in seen or "pyenv: cannot rehash" in text):
        found.append("pyenv-rehash waits up to 60 s on a leftover lock. If no pyenv-rehash is running, "
                     "remove ~/.pyenv/shims/.pyenv-shim, or run `pyenv rehash` once in a terminal to see it clear.")
    if reason == StartFailure.TOOL_MISSING:
        found.append(f"Install {binary}, or put its folder on the PATH that your shell's startup files set "
                     "(for zsh ~/.zshrc or ~/.zprofile, for bash ~/.bashrc or ~/.bash_profile).")
    return found


def shell_of(pane_pid: int) -> str:
    """The pane's shell. Just after new-session the pane's process may not have run the shell yet: ask tmux then."""
    try:
        name = psutil.Process(pane_pid).name().lstrip("-")
    except psutil.Error:
        name = ""
    if name and not name.startswith("tmux"):
        return name
    try:
        found = tmux_run("show-options", "-gqv", "default-shell", timeout=3, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        found = ""
    return Path(found or os.environ.get("SHELL", "sh")).name


def launch(
    agent: Harness,
    cmd: str,
    cwd: str,
    short_name: str = "",
    params: dict | None = None,
    name: str | None = None,
    on_progress: Callable[[str], None] | None = None,
    agent_session_id: str | None = None,
) -> StartResult:
    """Run the agent in a new tmux shell. Raises StartFailed with a reason, its certainty and evidence; the pane is kept."""
    progress = on_progress or (lambda step: None)
    if params:
        cmd = agent._build_cmd(cmd, params)
    name = name or agent.new_session_name(short_name)

    if agent.name == "codex":
        # Unattended like Claude's --dangerously-skip-permissions: Codex's own sandbox has no network and no tmux.
        for flag in ("--dangerously-bypass-hook-trust", "--dangerously-bypass-approvals-and-sandbox"):
            if flag not in cmd:
                cmd += f" {flag}"
    binary = cmd.split()[0]
    stages = _Stages()
    began = time.monotonic()
    total = _WITHIN.get()

    def within(limit: float) -> float:
        """A stage's limit, cut to what is left of the total, counted from before the session was made."""
        return limit if total is None else round(max(0.0, min(limit, total - (time.monotonic() - began))), 1)

    limits = {"shell": within(agent.shell_timeout), "agent": agent.start_timeout, **({"total": total} if total else {})}
    progress("creating")
    if not Session.new(name, cwd):
        raise StartFailed("tmux new-session failed", reason=StartFailure.NOT_PREPARED,
                          confirmed=True, why="No tmux session was made, so nothing was typed.")
    if agent.mouse:
        Session.set_option(name, "mouse", "on")
    pane_pid = int(Session.first_pane(name) or 0)
    offer = Offer(name)

    def failed(message: str, reason: str, confirmed: bool, why: str, **extra) -> StartFailed:
        evidence = {"stage": stages.stage, "seconds": stages.spent(),
                    "limits": dict(limits),
                    "shell": shell_of(pane_pid) or None, **extra}
        evidence["screen"] = screen_tail(name)
        evidence["remedies"] = remedies(reason, binary, evidence)
        if confirmed:
            offer.remove()
        return StartFailed(message, name, reason=reason, confirmed=confirmed, why=why, evidence=evidence)

    try:
        line = offer.write(cmd + launch_flags(agent.name, name), binary, shell_of(pane_pid))
    except OSError as exc:
        raise failed(f"Could not prepare {agent.name} launch: {exc}", StartFailure.NOT_PREPARED, True,
                     "The launch script was not written, so nothing was typed.") from exc

    stages.enter("shell")
    progress("launching")
    Session.send_keys(name, line, "Enter")
    watch = _Watch(pane_pid)
    shell_limit = limits["shell"] = within(agent.shell_timeout)
    deadline = time.monotonic() + shell_limit
    while not offer.taken():
        if (offer.dir / "withdrawn").exists():
            raise failed("The start was ended before the shell was ready", StartFailure.WITHDRAWN, True,
                         "Its launch was withdrawn before any shell read it, so nothing can start from it.",
                         slow=watch.slow())
        if not _alive(pane_pid):
            if offer.withdraw():
                raise failed("The shell ended before it was ready", StartFailure.SHELL_EXITED, True,
                             "The launch was withdrawn before any shell read it.", slow=watch.slow())
            break
        if time.monotonic() >= deadline:
            running = watch.sample(force=True)
            if offer.withdraw():
                busy = f"; it was still running {', '.join(running[:3])}" if running else ""
                raise failed(f"The shell was not ready within {shell_limit:g}s{busy}",
                             StartFailure.SHELL_NOT_READY, True,
                             "The launch was withdrawn before the shell read it, so a shell that becomes ready "
                             "later finds nothing to start.", slow=watch.slow(), running=running)
            break
        watch.sample()
        time.sleep(_CLAIM_POLL)

    stages.enter("agent")
    progress("waiting")
    tool_pid = None
    agent_limit = limits["agent"] = within(agent.start_timeout)
    deadline = time.monotonic() + agent_limit
    while True:
        tool_pid = _find_agent_pid(agent, pane_pid) if pane_pid else None
        if tool_pid:
            break
        if offer.missing():
            # The shell runs the command anyway, so its own "not found" joins the evidence.
            ended = time.monotonic() + 1.0
            while offer.exit_status() is None and time.monotonic() < ended:
                time.sleep(_CLAIM_POLL)
            raise failed(f"{binary} is not installed, or not on the shell's PATH", StartFailure.TOOL_MISSING, True,
                         f"The shell took the launch and found no {binary}. A launch runs once, so nothing "
                         "else can start from it.")
        status = offer.exit_status()
        if status is not None:
            raise failed(f"{agent.name} exited at once, with status {status}", StartFailure.AGENT_EXITED, True,
                         "It ended before agentop saw it running. A launch runs once, so nothing else can start "
                         "from it.", exit_status=status)
        if not _alive(pane_pid):
            raise failed(f"The session ended while {agent.name} was starting", StartFailure.SESSION_ENDED, False,
                         "The shell took the launch; whether the tool outlived its session was not seen.")
        if time.monotonic() >= deadline:
            raise failed(f"{agent.name} did not start within {agent_limit:g}s of the shell taking the launch",
                         StartFailure.AGENT_NOT_SEEN, False,
                         "The shell took the launch, so the tool may still appear in this session. Inspect it "
                         "before starting another.", running=pane_processes(pane_pid))
        time.sleep(_AGENT_POLL)

    stages.enter("confirming")
    progress("confirming")
    agent.post_start_hook(name)
    offer.remove()
    try:
        # With the pid, it tells this process from a later one given the same pid.
        started = psutil.Process(tool_pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        started = None
    return StartResult(name, tool_pid, started, agent_session_id, started_of(tool_pid), stages.spent())


def recover(agent: Harness, name: str) -> StartResult | StartFailed:
    """Settle a launch whose starter is gone: adopt the agent if it runs, else withdraw the launch or say what is known."""
    offer = Offer(name)
    pane = Session.first_pane(name)
    pane_pid = int(pane) if pane and pane.isdigit() else 0
    tool_pid = _find_agent_pid(agent, pane_pid) if pane_pid else None
    if tool_pid:
        offer.remove()
        try:
            started = psutil.Process(tool_pid).create_time()
        except psutil.Error:
            started = None
        return StartResult(name, tool_pid, started, None, started_of(tool_pid))
    evidence = {"stage": "interrupted", "screen": screen_tail(name) if pane_pid else []}
    if offer.withdraw() or not offer.dir.exists():
        offer.remove()
        why = ("The launch was withdrawn before any shell read it." if pane_pid
               else "Its tmux session is gone, and with it the shell that could have started it.")
        return StartFailed("Interrupted by a restart before the agent ran", name, reason=StartFailure.INTERRUPTED,
                           confirmed=True, why=why, evidence=evidence)
    if offer.missing() or offer.exit_status() is not None:
        offer.remove()
        return StartFailed("Interrupted by a restart; the agent had already ended", name,
                           reason=StartFailure.INTERRUPTED, confirmed=True,
                           why="The shell took the launch and the tool has ended. A launch runs once.",
                           evidence=evidence)
    return StartFailed("Interrupted by a restart after the shell took the launch", name,
                       reason=StartFailure.INTERRUPTED, confirmed=False,
                       why="The tool may still appear in this session. Inspect it before starting another.",
                       evidence=evidence)


def _alive(pid: int) -> bool:
    try:
        return pid > 0 and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _fish_quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _find_agent_pid(agent: Harness, pane_pid: int) -> int | None:
    """The agent's process among the pane's descendants."""
    try:
        for child in psutil.Process(pane_pid).children(recursive=True):
            try:
                if agent.matches(child.name(), " ".join(child.cmdline() or [])):
                    return child.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return None
