"""The Harness interface: what every agent CLI does while it runs in tmux, and how it keeps its conversations.

Its defaults are here; each CLI's own is in agentop.harnesses, which registers them.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import random
import re
import shlex
import string
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from agentop.core import launch as launcher
from agentop.core.conversation import Reader
from agentop.core.tmux import PasteError, PromptPane, Session
from agentop.paths import state_dir
from agentop.core.models import OpsError, ScreenReading, StartFailed, StartResult

ProgressCallback = Callable[[str], None]

_typing: dict[str, threading.Lock] = {}
_typing_guard = threading.Lock()


class TypingBusy(BlockingIOError):
    pass


@contextmanager
def typing(session: str, *, wait: bool = True, owner_input: bool = False) -> Iterator[None]:
    """Serialize terminal submissions from the service and CLI."""
    with _typing_guard:
        lock = _typing.setdefault(session, threading.Lock())
    folder = state_dir() / "typing"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / hashlib.sha256(session.encode()).hexdigest()
    if not lock.acquire(blocking=wait):
        raise TypingBusy
    try:
        with path.open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                raise TypingBusy from None
            try:
                yield
            finally:
                if owner_input:
                    path.with_suffix(".input").touch()
    finally:
        lock.release()


def recent_owner_input(session: str, seconds: float) -> bool:
    key = hashlib.sha256(session.encode()).hexdigest()
    try:
        return time.time() - os.stat(state_dir() / "typing" / (key + ".input")).st_mtime < seconds
    except FileNotFoundError:
        return False


_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(line: str) -> str:
    return _ESCAPE.sub("", line)


def _undimmed(line: str) -> str:
    """The text of a captured line that isn't drawn dim, as placeholders and suggestions are."""
    out, dim, at = [], False, 0
    for found in _SGR.finditer(line):
        if not dim:
            out.append(_plain(line[at:found.start()]))
        codes = found.group(1).split(";") if found.group(1) else ["0"]
        for code in codes:
            if code in ("0", "22"):
                dim = False
            elif code == "2":
                dim = True
        at = found.end()
    if not dim:
        out.append(_plain(line[at:]))
    return "".join(out)


def _draft(screen: str, mark: str | None, tail: re.Pattern[str] | None) -> bool | None:
    if not mark:
        return None
    lines = screen.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        raw = lines[index]
        if not _plain(raw).lstrip().startswith(mark):
            continue
        if _undimmed(raw[raw.index(mark) + len(mark):]).strip():
            return True
        if tail is not None:
            for line in lines[index + 1:]:
                plain = _plain(line).strip()
                if tail.fullmatch(plain):
                    break
                if plain:
                    return True
        return False
    return None


class Harness:
    """What one tool does while it runs in tmux, and where it keeps its conversations."""

    name: str = ""  # "claude", "codex", "antigravity"
    _home: Optional[Path] = None

    def __init__(self, home: Optional[Path] = None) -> None:
        self._home = home

    @property
    def home(self) -> Path:
        """The home folder the tool keeps its files under: the one given, else the user's, looked up each time."""
        return self._home or Path.home()

    # ------------------------------------------------------------------ typing into it
    # How long the screen must stay still before a reply counts as finished.
    idle_seconds: float = 5.0
    # How long a dialogue waits after launch before the first prompt.
    boot_seconds: float = 8.0
    # The flag that gives the agent another directory to work in (a project's folder), if it has one.
    add_dir_flag: str | None = None

    def deliver(self, session: str, text: str) -> None:
        """Queue a bracketed paste and Enter."""
        with typing(session):
            Session.leave_mode(session)
            self.send_text(session, text)

    def send_text(self, session: str, text: str) -> None:
        """Paste and submit, sending no Enter if the paste failed."""
        Session.paste_text_bracketed(session, text)
        self.settle_paste(text)
        Session.enter(session)

    def settle_paste(self, text: str) -> None:
        pass

    # ------------------------------------------------------------------ clearing its context
    # The tool's own command for a fresh conversation that keeps the saved one; None when it has none.
    clear_command: str | None = None
    turn_end_settle: float = 0
    # Shown near the bottom of the screen while a turn runs.
    busy_marker = "esc to interrupt"
    input_tail: re.Pattern[str] | None = None

    @property
    def input_mark(self) -> str | None:
        return self.prompt_mark

    def busy(self, screen: str) -> bool:
        """Whether a plain capture shows work still under way, even if the screen has stopped changing."""
        lines = [line for line in screen.splitlines() if line.strip()]
        return any(self.busy_marker in line.lower() for line in lines[-6:])

    # Whether a turn's clock is known to redraw every second, so a still one means the tool stopped drawing.
    ticks: bool = False

    def read_screen(self, screen: str) -> ScreenReading:
        """What a capture shows of dialogs, limits and work. It only reads: nothing here answers a dialog."""
        return ScreenReading()

    def input_problem(self, screen: str) -> str | None:
        """Why a capture with escapes doesn't show an idle, empty input line, or None when it does."""
        lines = [line for line in _plain(screen).splitlines() if line.strip()]
        if Harness.busy(self, "\n".join(lines)):
            return "it is busy with a turn"
        draft = _draft(screen, self.input_mark, self.input_tail or self.prompt_tail)
        if draft is None:
            return "its input line isn't on screen"
        return "its input line holds unsent text, or a dialog is open" if draft else None

    def clear_context(self, session: str, pid: int, live: Callable[[], bool]) -> None:
        """Submit clear_command to the idle agent `pid` in `session`. Raises PasteError, typing nothing if unsafe."""
        if self.clear_command is None:
            raise PasteError(f"{self.name} has no clear command")
        with typing(session):
            Session.leave_mode(session)
            pane = PromptPane.active(session, live)
            if pane is None or not pane.runs(pid):
                raise PasteError("the agent's pane can't take input")
            if problem := self.input_problem(pane.screen(escapes=True)):
                raise PasteError(problem)
            pane.submit(self.clear_command)
            self.settle_command()

    def clear_pane(self, pane: PromptPane) -> None:
        """Submit clear_command to a pane the caller has already pinned and checked."""
        if self.clear_command is not None:
            pane.submit(self.clear_command)
            self.settle_command()

    def settle_command(self) -> None:
        pass

    # What starts the input line, and each earlier prompt the screen shows above it; None for a tool
    # whose screen isn't read, so agentop never clears it on its own.
    prompt_mark: str | None = None
    prompt_tail: re.Pattern[str] | None = None
    # Drawn at the top of a new conversation, so it is on screen right after /clear.
    banner: str | None = None

    def draft(self, screen: str) -> bool | None:
        """Whether text sits in the input line, from a capture with escapes (placeholders are dim); None if unknown."""
        return _draft(screen, self.prompt_mark, self.prompt_tail)

    def cleared(self, screen: str) -> bool:
        """Whether a plain capture shows a new conversation: the banner, and no earlier prompt but /clear."""
        if not self.prompt_mark or not self.banner or self.banner not in screen:
            return False
        prompts = [line.strip()[len(self.prompt_mark):].strip() for line in screen.splitlines()
                   if line.strip().startswith(self.prompt_mark)]
        return bool(prompts) and all(p == "/clear" for p in prompts[:-1])

    def conversation_id(self, pid: int | None) -> str | None:
        """The conversation a live process holds, if the tool records it at once; /clear changes it."""
        return None

    # ------------------------------------------------------------------ startup
    # Each launch stage has its own limit: the shell taking the launch, then the tool's process appearing.
    shell_timeout: float = 90.0
    start_timeout: float = 30.0
    # Wheel scrolling can only reach tmux scrollback with this on. It applies to
    # the one session; the user's global setting is left alone.
    mouse: bool = True

    # ------------------------------------------------------------------ detection

    def matches(self, proc_name: str, cmdline: str) -> bool:
        """Return True if this process belongs to this agent type."""
        pattern = self.name
        name_lower = proc_name.lower()
        cmd_lower = cmdline.lower()
        if name_lower == pattern or name_lower.startswith(pattern + "-"):
            return True
        tokens = cmd_lower.split()
        if tokens:
            first = tokens[0].split("/")[-1]
            if first == pattern or first.startswith(pattern):
                return True
        return False

    # ------------------------------------------------------------------ session lifecycle

    @property
    def launch_cmd(self) -> str:
        """Shell command to launch the agent inside a tmux pane."""
        return self.name

    @property
    def binary(self) -> str:
        """The program launch_cmd runs, which must be on the user's shell PATH."""
        return self.launch_cmd.split()[0]

    # Where the program was found (harnesses.installed), or None before that.
    executable: Optional[str] = None

    def get_resume_cmd(self, session_id: str) -> Optional[str]:
        """Return the shell command to resume a saved session, or None if unsupported."""
        return None

    def post_start_hook(self, tmux_session: str) -> None:
        """Called once after the agent process appears in tmux."""
        pass

    # Flags which start the tool with its subagents turned off; empty when it has no such option.
    no_subagents_flags: str = ""

    @property
    def can_disable_subagents(self) -> bool:
        return bool(self.no_subagents_flags)

    def _build_cmd(self, base_cmd: str, params: dict) -> str:
        """Append agent-specific CLI flags derived from params."""
        cmd = base_cmd
        if "model" in params:
            cmd += f" --model {shlex.quote(params['model'])}"
        if params.get("add_dir") and self.add_dir_flag:
            cmd += f" {self.add_dir_flag} {shlex.quote(params['add_dir'])}"
        if params.get("no_subagents") and self.no_subagents_flags:
            cmd += f" {self.no_subagents_flags}"
        return cmd

    def new_session_name(self, short_name: str = "") -> str:
        """Pick a tmux session name. It is fixed from here on, so a session has one identity."""
        base = short_name if short_name else f"agentop_{self.name}"
        rand_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        return f"{base}-{rand_id}"

    def start_session(
        self,
        cwd: str,
        short_name: str = "",
        params: dict | None = None,
        name: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> StartResult:
        """Create a tmux session and launch the agent. Raises StartFailed.

        A tool that takes a session ID at launch is given one, and the result
        has it as `agent_session_id`, so the session is known as agentop's from the start.
        """
        session_id = self.new_session_id()
        cmd = self.start_cmd(session_id) if session_id else self.launch_cmd
        return launcher.launch(self, cmd, cwd, short_name, params, name, on_progress, session_id)

    def resume_session(
        self,
        session_id: str,
        cwd: str,
        short_name: str = "",
        name: str | None = None,
        on_progress: ProgressCallback | None = None,
        params: dict | None = None,
    ) -> StartResult:
        """Raises StartFailed."""
        cmd = self.get_resume_cmd(session_id)
        if not cmd:
            raise StartFailed(f"{self.name} does not support session resume")
        return launcher.launch(self, cmd, cwd, short_name, params, name, on_progress, session_id)

    # ------------------------------------------------------------------ the tool's own session ID

    def new_session_id(self) -> Optional[str]:
        """An ID to start a new session with, for a tool that takes one at launch; else None."""
        return None

    def start_cmd(self, session_id: str) -> str:
        """The launch command for a session with the ID from new_session_id."""
        return self.launch_cmd

    def session_id_after(self, pid: int, started: float) -> Optional[str]:
        """The session a process started at `started` worked on, found from the tool's own
        records, which outlive the process. None if the tool keeps none.
        """
        return None

    def find_transcripts(self, session_ids: list[str]) -> Optional[dict[str, list[Path]]]:
        """Many sessions' `transcript_files` from one look at the tool's folders, those without any left out.
        None where the tool has no such lookup, and each is asked for on its own.
        """
        return None

    def delete_session(self, session_id: str) -> None:
        """Permanently remove a saved session from its source storage."""
        raise NotImplementedError(f"{self.name} does not support session deletion")

    # ------------------------------------------------------------------ transcripts

    def transcripts_root(self) -> Path | None:
        """The folder the tool keeps its transcripts in, or None if it keeps none."""
        return None

    def transcript_files(self, session_id: str, root: Optional[Path] = None) -> tuple[Optional[Path], list[Path]]:
        """Return (base folder, files) holding a session's transcript, or (None, []).

        The files are the conversation log and whatever the tool keeps beside it,
        such as subagent logs. Their names are shown relative to the base folder.
        `root` stands in for the transcripts root: the Memory archive keeps the
        same layout under a folder per tool.
        """
        return None, []

    def conversation_reader(self, path: Path) -> tuple[Reader, dict] | None:
        """How to read a transcript file as a conversation, and the context to start from, or None.

        `path` is anywhere that keeps the tool's layout: the tool's own folder or the archive.
        """
        return None

    def side_conversation(self, path: Path) -> bool:
        """Whether a transcript file is a conversation the agent held on its own, such as a
        subagent's, rather than the one with the user. History's message counts leave these out.
        """
        return False

    def token_usage(self, path: Path) -> Optional[dict]:
        """The tokens one transcript file records, as `TokenUsage` fields, or None if it records none.

        Input tokens leave out what was read from the cache, which is counted on its own.
        """
        return None



_registered: dict[str, Harness] = {}


def register(*harnesses: Harness) -> None:
    """Make these the harnesses the core uses for their tools, replacing any registered before."""
    _registered.update({d.name: d for d in harnesses})


def get(name: str) -> Harness | None:
    return _registered.get(name)


def require(name: str) -> Harness:
    """The tool's harness. Raises OpsError for a tool with none."""
    found = get(name)
    if found is None:
        raise OpsError(f"Unknown tool: {name}")
    return found


def registered() -> list[Harness]:
    return list(_registered.values())
