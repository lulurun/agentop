"""What a case works with: isolated CLIs on a private tmux server, sessions the core starts there, and bounded waits."""

import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Self

from tools.isolation import Isolation, redact
from tools.processes import reap
from tools.sandbox import Sandbox

from agentop.core import Session, Sessions
from agentop.harnesses import catalogue
from agentop.harnesses.base import Harness
from agentop.paths import HOME_ENV
from tools import tmux

BANNERS = {"claude": "Claude Code v", "codex": ">_ OpenAI Codex", "antigravity": "Antigravity CLI"}
TIMEOUTS = {"startup": 60.0, "response": 120.0, "role": 300.0, "control": 30.0}
# How long a screen must stay the same to count as settled.
STILL = 3.0


class Skip(Exception):
    """The case doesn't apply to this harness."""


def timeout(name: str) -> float:
    return float(os.environ.get(f"AGENTOP_SPEC_{name.upper()}_TIMEOUT", TIMEOUTS[name]))


def wait(what: str, check, limit: str = "control"):
    """The first truthy value of check() within the named timeout. Raises AssertionError."""
    seconds = timeout(limit)
    deadline = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < deadline, f"not seen within {seconds:g}s: {what}"
        time.sleep(0.5)
    return found


def model_for(harness: Harness) -> str | None:
    """AGENTOP_SPEC_MODEL_<TOOL>, else the first standard model the tool lists, else its own default."""
    listed = (m.id for m in catalogue.models_for(harness.name) if m.tier == "standard")
    return os.environ.get(f"AGENTOP_SPEC_MODEL_{harness.name.upper()}") or next(listed, None)


def riddle() -> tuple[str, str]:
    """A prompt, and the answer to it, which the prompt doesn't contain: on screen, only the agent can have written it."""
    word = uuid.uuid4().hex[:6]
    return f"Join these two with a hyphen and reply with only the result: PONG {word}", f"PONG-{word}"


class Bench:
    """One case's surroundings, as a context manager. Leaving it ends every process and removes the sign-in copies."""

    def __init__(self, folder: Path, sandbox: Sandbox):
        self.folder, self.sandbox = folder, sandbox
        self.id = uuid.uuid4().hex
        self.isolation = Isolation(folder / "cli", folder / "cwd")
        self.sessions: list[Session] = []

    def __enter__(self) -> Self:
        self.isolation.root.mkdir(parents=True)
        self._outer = dict(os.environ)
        return self

    def isolate(self, *harnesses: Harness) -> None:
        """Give these CLIs their state here, then move this process's environment, and so all it starts, onto it."""
        for harness in harnesses:
            self.isolation.prepare(harness.name)
        added, removed = self.isolation.environment(self.id)
        for name in removed:
            os.environ.pop(name, None)
        os.environ.update(added)

    def start_tmux(self) -> None:
        # Each pane is a child of the server, so the sandbox holds every agent.
        subprocess.run(self.sandbox.command(*tmux.command("start-server", ";", "set-option", "-g", "exit-empty", "off")),
                       check=True, timeout=30)

    def __exit__(self, kind, error, trace) -> None:
        if error is not None:
            names = {s.id for s in self.sessions}
            names.update(tmux.run("list-sessions", "-F", "#{session_name}").stdout.splitlines())
            for name in names:
                (self.folder / f"screen-{name}.txt").write_text(redact(tmux.screen(name, history=True)))
        try:
            tmux.kill_server()
            survivors = reap(self.id)
        finally:
            self.isolation.remove_secrets()
            os.environ.clear()
            os.environ.update(self._outer)
        if error is None:
            assert not survivors, f"processes survived cleanup: {survivors}"

    # ------------------------------------------------------------------ for the cases

    def cwd(self, harness: Harness) -> Path:
        """The folder this harness's session works in."""
        folder = self.isolation.cwd / harness.name
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def step(self, text: str) -> None:
        print(f"    {text}", flush=True)

    def start(self, harness: Harness, name: str = "session1") -> Session:
        """Start a session with the core, and return it once its screen shows the CLI waiting for a prompt."""
        session = Sessions.start(harness.name, str(self.cwd(harness)), display_name=name, model=model_for(harness))
        self.sessions.append(session)
        wait(f"{harness.name}'s start screen", lambda: BANNERS[harness.name] in tmux.screen(session.id), "startup")
        self.settle(session, "startup")
        self.step(f"core started {harness.name} as {session.id}")
        return session

    def settle(self, session: Session, limit: str = "response") -> None:
        """Wait until the screen has stopped changing; the core must then read it as ready for a prompt."""
        last = {"text": None, "at": 0.0}

        def still():
            text = tmux.screen(session.id)
            if "You’ve hit your usage limit" in text or "You've hit your usage limit" in text:
                raise AssertionError("the agent CLI reports its usage limit")
            if text != last["text"]:
                last.update(text=text, at=time.monotonic())
            return time.monotonic() - last["at"] >= STILL and session.input_problem() is None

        try:
            wait("a still screen", still, limit)
        except AssertionError as exc:
            raise AssertionError(f"{exc}; the core says: {session.input_problem() or 'ready'}") from None

    def text(self, session: Session, history: bool = True) -> str:
        """What the session shows, as one line, so text is found however it wraps."""
        return " ".join(tmux.screen(session.id, history).split())

    def shows(self, session: Session, *texts: str, history: bool = True) -> bool:
        seen = self.text(session, history)
        return all(text in seen for text in texts)

    def transcripts(self, harness: Harness) -> list[Path]:
        """The conversations this CLI saved in this case."""
        return list(self.isolation.folder(harness.name).rglob("*.jsonl"))

    def in_transcripts(self, harness: Harness, text: str) -> bool:
        return any(text in path.read_text(errors="replace") for path in self.transcripts(harness))

    def put_agentop_on_path(self) -> None:
        """Give the agents an `agentop` command, for the skill, pinned to this run's agentop folder and tmux server."""
        script = self.folder / "bin" / "agentop"
        script.parent.mkdir()
        kept = (HOME_ENV, "AGENTOP_TMUX_SOCKET", "TMUX_TMPDIR", "TMPDIR", "PYTHONPATH")
        exports = "".join(f"export {name}={shlex.quote(os.environ[name])}\n" for name in kept if name in os.environ)
        script.write_text(f'#!/bin/sh\n{exports}exec {shlex.quote(sys.executable)} -B -m agentop.cli "$@"\n')
        script.chmod(0o700)
        tmux.run("set-environment", "-g", "PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
