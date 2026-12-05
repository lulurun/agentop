"""What every agent tool has in common, and the default for each thing that differs.

Each supported tool has one module beside this one, with a subclass of AgentCli
that overrides what that tool does differently. That is the one place for a
tool's differences: how to spot its process, launch and resume it, type into
it, find its title and token usage, where its transcripts are, and how to read
them as a conversation. The rest of agentop asks the tool's AgentCli and never
names a tool itself.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import string
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from agentop import oneshot
from agentop.core import launch as launcher
from agentop.core.conversation import Reader
from agentop.paths import state_dir
from agentop.results import SavedSession, StartFailed, StartResult
from agentop.core.tmux import PasteError, PromptPane, Session

ProgressCallback = Callable[[str], None]

TIERS = ("light", "standard", "complex")


@dataclass(frozen=True)
class Model:
    label: str
    id: str
    tier: str
    # Other names the tool takes for it, such as Claude's "opus".
    aliases: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class ModelList:
    """What a tool said it supports, and how it was asked."""

    models: tuple[Model, ...]
    source: str
    default: Optional[str] = None


# Run the tool's program with these arguments and stdin; returns stdout, raises RuntimeError.
CliRunner = Callable[[list[str], Optional[str]], str]

_EFFORT = re.compile(r"\((minimal|low|medium|high|xhigh|max|thinking)\)", re.IGNORECASE)
_LIGHT = re.compile(r"\b(fastest|quick|affordable|easier|cheap|cheapest|lightweight|lite|mini|nano)\b|\bfast\b.*\bsimpler\b", re.IGNORECASE)
_COMPLEX = re.compile(r"\b(complex|hardest|toughest|most capable|longest-running|deep reasoning|thinking)\b", re.IGNORECASE)


def infer_tier(label: str, description: str = "") -> str:
    """A tier from the tool's own words for a model: its effort suffix, else its description."""
    effort = _EFFORT.search(label)
    if effort:
        word = effort.group(1).lower()
        return "light" if word in ("minimal", "low") else "complex" if word in ("xhigh", "max", "thinking") else "standard"
    text = f"{label} {description}"
    if _COMPLEX.search(text):
        return "complex"
    if _LIGHT.search(text):
        return "light"
    return "standard"


def normalize(name: str) -> str:
    """A model name as compared: lower case, punctuation as spaces ("GPT-6.2-Sol" is "gpt 6 2 sol")."""
    return " ".join(re.findall(r"[a-z0-9]+", name.lower()))


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    used_percent: float
    resets_at: Optional[float] = None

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


def files_under(base: Path) -> Iterator[Path]:
    """Every file below base, not following links."""
    if base.is_dir():
        for path in base.rglob("*"):
            if path.is_file() and not path.is_symlink():
                yield path


class AgentCli:
    """Interface and shared implementation for every supported agent CLI tool."""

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

    def input_problem(self, screen: str) -> str | None:
        """Why a capture with escapes doesn't show an idle, empty input line, or None when it does."""
        lines = [line for line in _plain(screen).splitlines() if line.strip()]
        if AgentCli.busy(self, "\n".join(lines)):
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

    def context_tokens(self, path: Path) -> tuple[int, int] | None:
        """(tokens in the context now, the model's window) from the end of a transcript, or None."""
        return None

    # ------------------------------------------------------------------ startup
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

    def skills_dir(self) -> Optional[Path]:
        """Where the tool looks for the user's skills, or None when agentop installs none for it."""
        return None

    # Used only until the tool's own list is in the catalogue (cli_models), or when it can't be asked.
    builtin_models: tuple[Model, ...] = ()
    _models: Optional[tuple[Model, ...]] = None

    @property
    def models(self) -> tuple[Model, ...]:
        """The models a session can be started with: the discovered catalogue's, else the builtin ones."""
        return self.listed_models() or self.builtin_models

    def listed_models(self) -> tuple[Model, ...]:
        """Only the models the tool itself listed (cli_models): what Sessions and Project Relay offer."""
        if self._models is not None:
            return self._models
        from agentop import cli_models

        return cli_models.models_for(self.name)

    @models.setter
    def models(self, value) -> None:
        self._models = tuple(value)

    def find_model(self, name: str, models: Optional[tuple[Model, ...]] = None) -> Optional[Model]:
        """The model named by its label, ID or an alias, ignoring case and punctuation; among `models`, default self.models."""
        wanted = normalize(name)
        if not wanted:
            return None
        for model in self.models if models is None else models:
            if wanted in (normalize(model.label), normalize(model.id), *(normalize(a) for a in model.aliases)):
                return model
        return None

    def model_id(self, name: str, models: Optional[tuple[Model, ...]] = None) -> str:
        """The tool's ID for a model named by its label, ID or an alias. Raises ValueError."""
        models = self.models if models is None else models
        model = self.find_model(name, models)
        if model is not None:
            return model.id
        offered = ", ".join(f'"{m.label}"' for m in models) or "none, only its default"
        raise ValueError(f"{self.name} can't start with model {name!r}. Models: {offered}")

    def list_models(self, run: CliRunner) -> Optional[ModelList]:
        """Ask the installed program which models it supports, sending no prompt; None when it has no way to say."""
        return None

    def configured_model(self) -> Optional[str]:
        """The model the tool's own config starts with, when it records one agentop can read."""
        return None

    def quota(self) -> Optional[list[QuotaWindow]]:
        """The tool's usage limits as its own records last saw them, or None when it keeps none."""
        return None

    # Where the program was found (agentclis.installed), or None before that.
    executable: Optional[str] = None

    # ------------------------------------------------------------------ one-shot prompts
    # For agentop's own use of a model, such as the Memory plugin's session
    # summaries: one prompt in, one answer out, with no tools, no tmux, and
    # nothing saved as a session of the tool's.

    # The model ask_cmd uses, for the record of what wrote an answer.
    ask_model: Optional[str] = None

    def ask_cmd(self, system: str, model: Optional[str] = None) -> Optional[list[str]]:
        """The command that answers one prompt on stdin with `model` (default ask_model), or None if the tool can't."""
        return None

    def ask(
        self,
        prompt: str,
        system: str,
        cwd: Path,
        timeout: float = 180,
        stop: Callable[[], bool] = lambda: False,
        model: Optional[str] = None,
    ) -> str:
        """Answer one prompt. Raises RuntimeError with the reason when it can't, or when stop() turns true."""
        cmd = self.ask_cmd(system, model) if model else self.ask_cmd(system)
        if cmd is None:
            raise RuntimeError(f"{self.name} can't answer a one-shot prompt")
        cmd[0] = self.executable or shutil.which(cmd[0]) or cmd[0]
        return self.ask_answer(oneshot.run(self.name, cmd, prompt, cwd, timeout, stop))

    def ask_answer(self, stdout: str) -> str:
        """The answer, from what ask_cmd printed."""
        return stdout.strip()

    def get_resume_cmd(self, session_id: str) -> Optional[str]:
        """Return the shell command to resume a saved session, or None if unsupported."""
        return None

    def post_start_hook(self, tmux_session: str) -> None:
        """Called once after the agent process appears in tmux."""
        pass

    def _build_cmd(self, base_cmd: str, params: dict) -> str:
        """Append agent-specific CLI flags derived from params."""
        cmd = base_cmd
        if "model" in params:
            cmd += f" --model {shlex.quote(params['model'])}"
        if params.get("add_dir") and self.add_dir_flag:
            cmd += f" {self.add_dir_flag} {shlex.quote(params['add_dir'])}"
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

    # ------------------------------------------------------------------ saved sessions

    def get_saved_sessions(self, limit: int = 20) -> list[SavedSession]:
        """Return a list of saved/historical sessions that can be resumed."""
        return []

    def delete_session(self, session_id: str) -> None:
        """Permanently remove a saved session from its source storage."""
        raise NotImplementedError(f"{self.name} does not support session deletion")

    # ------------------------------------------------------------------ transcripts

    def transcripts_root(self) -> Path | None:
        """The folder the tool keeps its transcripts in, or None if it keeps none."""
        return None

    def archive_files(self, root: Path) -> Iterator[Path]:
        """The files under the transcripts root that the Memory archive keeps a copy of."""
        return files_under(root)

    def transcript_files(self, session_id: str, root: Optional[Path] = None) -> tuple[Optional[Path], list[Path]]:
        """Return (base folder, files) holding a session's transcript, or (None, []).

        The files are the conversation log and whatever the tool keeps beside it,
        such as subagent logs. Their names are shown relative to the base folder.
        `root` stands in for the transcripts root: the Memory archive keeps the
        same layout under a folder per tool.
        """
        return None, []

    def memory_folder(self, session_id: str | None, cwd: str | None) -> Optional[Path]:
        """The folder of notes the tool keeps for the session's project, for a person to read, or None if it keeps none."""
        return None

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

    def request_usage(self, path: Path) -> list[dict] | None:
        """Timestamped, deduplicable request observations with nullable token fields."""
        return None

    def searchable(self, relative: Path) -> bool:
        """Whether a transcript's messages go in the Memory search table. `relative` is to the transcripts root."""
        return True

    # ------------------------------------------------------------------ metadata

    def get_session_meta(self, pid: int, cwd: str) -> dict:
        """What the live process is doing: any of session_id, ai_title, token_usage, and the tool's own extras."""
        return {}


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


def tail_records(path: Path, size: int = 512 * 1024) -> list[dict]:
    """The JSON records in the last `size` bytes of a JSON-lines file, oldest first."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            data = f.read().decode(errors="replace")
    except OSError:
        return []
    lines = data.splitlines()[1:] if end > size else data.splitlines()
    found = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            found.append(record)
    return found

