"""Low-level tmux wrappers: pane capture and session control.

Every tmux call goes through `run`, so the socket and target rules live in one
place. tmux matches a bare target by prefix (`-t general` finds `general-41185`),
so one session can silently act on another. Targets here are always exact:
`=name` for commands that take a session, `=name:` for those that take a pane
(the active one). What agentop types into and reads is agent_pane instead.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace

import psutil

from agentop.paths import state_dir

LOG = logging.getLogger(__name__)

SOCKET_ENV = "AGENTOP_TMUX_SOCKET"


def argv(*args: str) -> list[str]:
    """Build a tmux command line. AGENTOP_TMUX_SOCKET selects a private server."""
    socket = os.environ.get(SOCKET_ENV)
    return ["tmux", *(["-L", socket] if socket else []), *args]


def run(*args: str, timeout: float = 5, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv(*args), capture_output=True, timeout=timeout, check=False, **kwargs)


def session_target(name: str) -> str:
    return f"={name}"


def pane_target(name: str) -> str:
    return f"={name}:"


def attach_argv(name: str, read_only: bool) -> list[str]:
    """The command that attaches a terminal to a session, as a person or, read-only, as a watcher."""
    return argv("-u", "attach-session", *(["-f", "read-only,ignore-size"] if read_only else []), "-t", session_target(name))


_ERRORS = (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError)


def first_panes(fmt: str, session: str | None = None) -> dict[str, str] | None:
    """{tmux session: `fmt` for its first pane}, of one session or all; None if tmux could not be asked.

    The agent runs in a session's first pane. Any pane or window after it is a person's own.
    """
    where = ["-a"] if session is None else ["-s", "-t", session_target(session)]
    try:
        r = run("list-panes", *where, "-F", f"#{{session_name}}\t{fmt}", timeout=3, text=True)
    except _ERRORS:
        return None
    if r.returncode != 0:
        return {} if "no server" in r.stderr or "No such file" in r.stderr else None
    first: dict[str, str] = {}
    for line in r.stdout.splitlines():  # in window, then pane, order
        name, _, value = line.partition("\t")
        first.setdefault(name, value)
    return first


def panes() -> dict[str, dict[str, int]] | None:
    """{tmux session: {pane ID: PID}} of every pane there is; None if tmux could not be asked."""
    try:
        r = run("list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}", timeout=3, text=True)
    except _ERRORS:
        return None
    if r.returncode != 0:
        return {} if "no server" in r.stderr or "No such file" in r.stderr else None
    found: dict[str, dict[str, int]] = {}
    for line in r.stdout.splitlines():
        name, pane, pid = line.rsplit("\t", 2)
        found.setdefault(name, {})[pane] = int(pid)
    return found


def agent_pane(session: str) -> str:
    """The ID of the session's first pane. Without one, a target no pane matches, so the command fails."""
    return (first_panes("#{pane_id}", session) or {}).get(session) or session_target(session)


class PasteError(RuntimeError):
    """Text could not be pasted into a session, so nothing should be submitted."""


class PromptDeferred(PasteError):
    """The terminal guard refused a write before sending any bytes."""


def browser_client_registration(pid: int):
    return state_dir() / "typing" / f"browser-{pid}"


def _browser_controls(pid: str, session: str) -> bool:
    if not pid.isdigit():
        return False
    try:
        return browser_client_registration(int(pid)).read_text() == f"{psutil.Process(int(pid)).create_time()}\n{session}"
    except (OSError, psutil.Error):
        return False


@dataclass(frozen=True)
class PromptPane:
    id: str
    server_pid: str
    pane_pid: int
    live: Callable[[], bool]
    detached: bool = False
    relay_clients: str | None = None
    browser_attached: bool = False

    @classmethod
    def active(cls, session: str, live: Callable[[], bool], *, detached: bool = False) -> PromptPane | None:
        fmt = "#{pane_id} #{pid} #{pane_pid} #{pane_dead} #{bracket_paste_flag}"
        try:
            result = run("display-message", "-p", "-t", agent_pane(session), fmt, text=True)
            pane, server, pid, dead, bracketed = result.stdout.split()
            if (not result.returncode and pane.startswith("%") and pane[1:].isdigit() and server.isdigit()
                    and dead == "0" and bracketed == "1"):
                return cls(pane, server, int(pid), live, detached)
        except (*_ERRORS, ValueError):
            pass
        return None

    def _condition(self) -> str:
        identity = "#{pid}:#{pane_pid}:#{pane_dead}:#{bracket_paste_flag}:#{pane_in_mode}"
        expected = f"{self.server_pid}:{self.pane_pid}:0:1:0"
        if self.detached:
            identity += ":#{session_attached}"
            expected += ":0"
        if self.relay_clients is not None:
            identity += ":#{pane_input_off}:#{session_grouped}:#{window_linked}:#{session_attached_list}"
            expected += f":0:0:0:{self.relay_clients.replace(',', '#,')}"
        return f"#{{==:{identity},{expected}}}"

    def for_relay(self, session: str) -> PromptPane:
        fields = "#{session_name}|#{session_attached}|#{session_attached_list}"
        result = run("display-message", "-p", "-t", self.id, fields, text=True)
        name, _, rest = result.stdout.strip().partition("|")
        count, _, names = rest.partition("|")
        clients = names.split(",") if names else []
        if (result.returncode or session != name or count != str(len(clients))
                or any(not re.fullmatch(r"[\w./-]+", client, re.ASCII) for client in clients)):
            raise PromptDeferred("Fox tmux clients cannot be verified")
        browser = False
        if clients:
            listed = run("list-clients", "-t", session_target(session), "-F",
                         "#{client_name}|#{client_readonly}|#{client_pid}", text=True)
            entries = [line.split("|") for line in listed.stdout.splitlines()]
            if (listed.returncode or any(len(row) != 3 for row in entries)
                    or sorted(row[0] for row in entries) != sorted(clients)):
                raise PromptDeferred("Fox tmux attachments changed during inspection")
            for client, readonly, pid in entries:
                if readonly == "1":
                    continue
                if readonly != "0" or not _browser_controls(pid, session):
                    raise PromptDeferred("Fox has a writable tmux client outside Agentop input coordination")
                browser = True
        pane = replace(self, relay_clients=names, browser_attached=browser)
        ready = run("display-message", "-p", "-t", self.id, pane._condition(), text=True)
        if ready.returncode or ready.stdout.strip() != "1":
            raise PromptDeferred("Fox pane changed, is in copy mode, or cannot safely receive input")
        return pane

    def _run(self, command: str) -> None:
        if not self.live():
            raise PromptDeferred("Agent process exited")
        # Guard the final write in tmux's queue against a client attaching after inspection.
        result = run("if-shell", "-F", "-t", self.id, self._condition(),
                     f"{command} ; display-message -p agentop-submitted",
                     "display-message -p agentop-deferred", timeout=30, text=True)
        if not result.returncode and result.stdout.strip() == "agentop-deferred":
            raise PromptDeferred("Prompt pane or its attachments changed before input")
        if result.returncode or result.stdout.strip() != "agentop-submitted":
            raise PasteError("Prompt pane changed or did not accept input")

    def leave_mode(self) -> None:
        try:
            run("send-keys", "-t", self.id, "-X", "cancel")
        except _ERRORS:
            pass

    def paste(self, text: str) -> None:
        Session._load_and_paste(self.id, text.encode(), bracketed=True, pane=self)

    def enter(self) -> None:
        # paste-buffer writes to the pane even when tmux selects a read-only client.
        Session._load_and_paste(self.id, b"\r", pane=self)

    def submit(self, text: str) -> None:
        with Session._buffer(self.id, text.encode()) as body, Session._buffer(self.id, b"\r") as enter:
            self._run(f"paste-buffer -dpr -b {body} -t {self.id} ; paste-buffer -dr -b {enter} -t {self.id}")

    def runs(self, pid: int) -> bool:
        """Whether `pid` is this pane's process or one of its descendants."""
        try:
            return self.pane_pid in (pid, *(parent.pid for parent in psutil.Process(pid).parents()))
        except psutil.Error:
            return False

    def screen(self, escapes: bool = False) -> str:
        return CapturePane.screen(self.id, escapes, pinned=True)


@dataclass(frozen=True)
class StopPane:
    session: str
    session_id: str
    id: str
    server_pid: int
    pane_pid: int
    created: int
    socket: str | None = None

    @classmethod
    def active(cls, session: str) -> StopPane | None:
        fmt = "#{session_id} #{pane_id} #{pid} #{pane_pid} #{session_created} #{window_linked}"
        try:
            sid, pane, server, pid, created, linked = (first_panes(fmt, session) or {}).get(session, "").split()
            if (sid.startswith("$") and sid[1:].isdigit()
                    and pane.startswith("%") and pane[1:].isdigit() and linked == "0"):
                return cls(session, sid, pane, int(server), int(pid), int(created), os.environ.get(SOCKET_ENV))
        except ValueError:
            pass
        return None

    def _run(self, command: str) -> None:
        if os.environ.get(SOCKET_ENV) != self.socket:
            raise PasteError("Worker tmux socket changed")
        # Resolve and guard the target in tmux's command queue, including after the agent exits.
        fields = "#{session_name}:#{session_id}:#{pid}:#{pane_pid}:#{session_created}"
        fields += ":#{window_linked}"
        expected = f"{self.session}:{self.session_id}:{self.server_pid}:{self.pane_pid}:{self.created}:0"
        result = run("if-shell", "-F", "-t", self.id, f"#{{==:{fields},{expected}}}",
                     f"{command} ; display-message -p agentop-stopped-pane", text=True)
        if result.returncode or result.stdout.strip() != "agentop-stopped-pane":
            raise PasteError("Worker tmux session changed or refused stop")

    def present(self) -> bool | None:
        if os.environ.get(SOCKET_ENV) != self.socket:
            return None
        fmt = "#{session_id} #{pid} #{session_created}"
        try:
            result = run("list-sessions", "-F", fmt, timeout=3, text=True)
        except _ERRORS:
            return None
        if result.returncode:
            return False if "no server" in result.stderr or "No such file" in result.stderr else None
        return f"{self.session_id} {self.server_pid} {self.created}" in result.stdout.splitlines()

    def interrupt(self) -> None:
        self._run(f"send-keys -t {self.id} C-c")

    def exit(self) -> None:
        self._run(f"send-keys -t {self.id} -l /exit ; send-keys -t {self.id} Enter")

    def kill(self) -> None:
        self._run(f"kill-session -t '{self.session_id}'")


class CapturePane:
    """Static helpers for capturing tmux pane content."""

    @staticmethod
    def screen(session: str, escapes: bool = False, *, pinned: bool = False) -> str:
        """Return the text currently visible on screen (no scrollback); with escapes, its colours and attributes too."""
        try:
            target = session if pinned else agent_pane(session)
            r = run("capture-pane", "-t", target, "-p", *(["-e"] if escapes else []), text=True)
            return r.stdout if r.returncode == 0 else ""
        except _ERRORS:
            return ""

    @staticmethod
    def scrollback(session: str) -> str:
        """Return the full scrollback history plus the current screen."""
        try:
            r = run("capture-pane", "-t", agent_pane(session), "-p", "-S", "-", text=True)
            return r.stdout if r.returncode == 0 else ""
        except _ERRORS:
            return ""


class Session:
    """Static helpers for tmux session operations."""

    @staticmethod
    def has(name: str) -> bool:
        """Return True if the named tmux session exists."""
        try:
            return run("has-session", "-t", session_target(name), timeout=3).returncode == 0
        except _ERRORS:
            return False

    @staticmethod
    def list_all() -> dict[str, int] | None:
        """Return {session name: attached client count}, or None if tmux could not be asked.

        No server running is an empty dict, not an error.
        """
        try:
            r = run("list-sessions", "-F", "#{session_attached}|#{session_name}", timeout=3, text=True)
        except _ERRORS:
            return None
        if r.returncode != 0:
            return {} if "no server" in r.stderr or "No such file" in r.stderr else None
        sessions = {}
        for line in r.stdout.splitlines():
            attached, _, name = line.partition("|")
            sessions[name] = int(attached) if attached.isdigit() else 0
        return sessions

    @staticmethod
    def version() -> str | None:
        try:
            r = run("-V", timeout=3, text=True)
            return r.stdout.strip() if r.returncode == 0 else None
        except _ERRORS:
            return None

    @staticmethod
    def server_pid() -> int | None:
        """The running server's pid; None without one. Asking starts none."""
        try:
            r = run("display-message", "-p", "#{pid}", timeout=3, text=True)
            return int(r.stdout) if r.returncode == 0 else None
        except (*_ERRORS, ValueError):
            return None

    @staticmethod
    def first_pane(name: str, fmt: str = "#{pane_pid}") -> str | None:
        """A field of the agent's pane, or None without the session."""
        return (first_panes(fmt, name) or {}).get(name)

    @staticmethod
    def current() -> str | None:
        """The session this process runs in, from $TMUX_PANE, or None outside tmux."""
        pane = os.environ.get("TMUX_PANE")
        if not pane:
            return None
        try:
            r = run("display-message", "-p", "-t", pane, "#S", timeout=3, text=True)
        except _ERRORS:
            return None
        if r.returncode != 0:
            return None
        return r.stdout.strip() or None

    @staticmethod
    def send_keys(name: str, *keys: str) -> None:
        """Send one or more key strings to the session (each as a separate send-keys call)."""
        pane = agent_pane(name)
        for key in keys:
            try:
                run("send-keys", "-t", pane, key)
            except _ERRORS:
                pass

    @staticmethod
    def leave_mode(name: str) -> None:
        """Take the agent's pane out of copy mode (where scrolling puts it), so what is sent next reaches the program."""
        try:
            run("send-keys", "-t", agent_pane(name), "-X", "cancel")
        except _ERRORS:
            pass

    @staticmethod
    def kill(name: str) -> None:
        try:
            run("kill-session", "-t", session_target(name))
        except _ERRORS:
            pass

    @staticmethod
    def new(name: str, cwd: str) -> bool:
        """Create a new detached session. Returns True on success."""
        try:
            return run("new-session", "-d", "-s", name, "-c", cwd).returncode == 0
        except _ERRORS:
            return False

    @staticmethod
    def set_option(name: str, option: str, value: str) -> bool:
        """Set an option on one session, leaving the global value and other sessions alone."""
        try:
            return run("set-option", "-t", pane_target(name), option, value).returncode == 0
        except _ERRORS:
            return False

    @staticmethod
    def fix_size(name: str, cols: int, rows: int) -> bool:
        """Give the session's window a size no attached client changes (`window-size manual`)."""
        try:
            if run("set-option", "-w", "-t", pane_target(name), "window-size", "manual").returncode != 0:
                return False
            return run("resize-window", "-t", pane_target(name), "-x", str(cols), "-y", str(rows)).returncode == 0
        except _ERRORS:
            return False

    @staticmethod
    def window_size(name: str) -> tuple[int, int] | None:
        """The (cols, rows) of the session's window, or None."""
        try:
            r = run("display-message", "-p", "-t", pane_target(name), "#{window_width} #{window_height}", timeout=3, text=True)
            cols, rows = (int(v) for v in r.stdout.split())
            return cols, rows
        except (*_ERRORS, ValueError):
            return None

    @staticmethod
    @contextmanager
    def _buffer(name: str, payload: bytes) -> Iterator[str]:
        buffer = f"agentop-{uuid.uuid4().hex}"
        try:
            result = run("load-buffer", "-b", buffer, "-", input=payload, timeout=15)
            if result.returncode != 0:
                raise PasteError(f"[{name}] tmux load-buffer failed: {result.stderr.decode(errors='replace').strip()}")
            yield buffer
        except _ERRORS as exc:
            raise PasteError(f"[{name}] paste of {len(payload)} bytes failed: {exc}") from exc
        finally:
            try:
                run("delete-buffer", "-b", buffer)
            except _ERRORS:
                pass

    @staticmethod
    def _load_and_paste(name: str, payload: bytes, bracketed: bool = False, *, pane: PromptPane | None = None) -> None:
        with Session._buffer(name, payload) as buffer:
            if pane is not None:
                flags = "-dpr" if bracketed else "-d"
                pane._run(f"paste-buffer {flags} -b {buffer} -t {pane.id}")
            else:
                result = run("paste-buffer", "-d", *(["-p"] if bracketed else []), "-b", buffer, "-t",
                             agent_pane(name), timeout=30)
                if result.returncode != 0:
                    raise PasteError(f"[{name}] tmux paste-buffer failed: {result.stderr.decode(errors='replace').strip()}")

    @staticmethod
    def enter(name: str) -> None:
        # Unlike send-keys, a paste targets the pane even with a read-only viewer.
        Session._load_and_paste(name, b"\r")

    @staticmethod
    def paste_text(name: str, text: str) -> None:
        """Paste text into the session. Raises PasteError."""
        Session._load_and_paste(name, text.encode())

    @staticmethod
    def paste_text_bracketed(name: str, text: str) -> None:
        """Paste text as one bracketed paste, so embedded newlines are not Enter presses. Raises PasteError.

        tmux adds the ESC[200~ ... ESC[201~ markers itself (paste-buffer -p),
        when the application has turned bracketed paste on. Markers written into
        the buffer would not work: tmux 3.5+ shows control characters in a paste
        as text, so the agent would get a literal "^[[200~".
        """
        Session._load_and_paste(name, text.encode(), bracketed=True)
