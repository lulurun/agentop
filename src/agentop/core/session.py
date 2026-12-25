"""A running session: an agent CLI's chat process in a tmux session that agentop started, and how one starts and stops."""

from __future__ import annotations

import math
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import nullcontext

import psutil

from agentop.core import events, project_records, records, tmux, transcripts
from agentop.core import harness as harnesses
from agentop.core import launch as launcher
from agentop.core.conversation import Message
from agentop.core.events import Event
from agentop.core.harness import Harness
from agentop.core.models import (
    ClearResult,
    NotReady,
    ProjectNotFound,
    PromptNotSubmitted,
    SessionInfo,
    SessionNotFound,
    SessionState,
    StartFailed,
    StartFailure,
    StartResult,
    StateInfo,
    StopResult,
)
from agentop.core.status import feed, hooks
from agentop.core.tmux import CapturePane, PasteError, StopPane
from agentop.core.tmux import Session as TmuxSession
from agentop.procid import Claim, Standing, standing, started_of

# Ctrl-C clears what's typed in the agent's input (and interrupts a running
# turn), so /exit lands on an empty line instead of joining someone's draft.
_CLEAR_SETTLE = 0.5
# How long the agent gets to quit after /exit before its tmux session is killed.
_EXIT_TIMEOUT = 10.0
_POLL = 0.2
# After /clear the tool redraws, and a prompt typed into that can be lost: how long its screen must be still, and the wait for it.
_CLEARED_STILL = 1.0
_CLEARED_TIMEOUT = 30.0


class Session:
    """One running session. A handle: it holds no thread, and reads live state on each access."""

    def __init__(self, record: dict, row: dict):
        self.id: str = row["name"]
        self.tmux: str = (row.get("tmux") or {}).get("session") or self.id
        self.project: str = record.get("project") or records.DEFAULT_PROJECT
        self.tool: str = row["tool"]
        self.work_dir: str = record.get("work_dir") or row.get("cwd") or ""
        self.display_name: str = record.get("display_name") or self.id
        self.description: str = record.get("description") or ""
        self.readonly: bool = bool(record.get("readonly"))
        self.counted: bool = record.get("counted", True) is not False
        self.pid: int | None = row.get("pid")
        self.started_at: float | None = record.get("agent_started")
        self.record = record
        self.row = row

    def __repr__(self) -> str:
        return f"Session({self.id!r}, {self.tool}, {self.project})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Session) and (self.id, self.pid) == (other.id, other.pid)

    def __hash__(self) -> int:
        return hash((self.id, self.pid))

    @property
    def label(self) -> str:
        """How a message from this session names it: project/display name."""
        return f"{self.project}/{self.display_name}"

    @property
    def harness(self) -> Harness:
        return harnesses.require(self.tool)

    @property
    def info(self) -> SessionInfo:
        return SessionInfo(self.id, self.project, self.display_name, self.description, self.tool,
                           self.record.get("model"), self.work_dir, self.tmux, self.pid, self.record.get("created_at"),
                           self.started_at, self.readonly, self.counted, self.record.get("agent_session_id"))

    @property
    def state(self) -> SessionState:
        return self.state_info.state

    @property
    def state_info(self) -> StateInfo:
        return state_info(self.id)

    @property
    def conversation_id(self) -> str | None:
        return self.harness.conversation_id(self.pid) or self.record.get("agent_session_id")

    def _alive(self) -> bool:
        try:
            process = psutil.Process(self.pid)
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE and foreground(process)
        except (psutil.Error, TypeError):
            return False

    # ------------------------------------------------------------------ send

    def send(self, prompt: str, *, sender: str | None = None, when_idle: bool = False) -> None:
        """Type a prompt into this session and submit it, the way its tool takes a paste. Raises NotReady.

        With `sender`, the prompt says who it is from. A tool queues a prompt sent during a turn;
        `when_idle` refuses one unless its input line is empty and idle.
        """
        if not prompt.strip():
            raise PromptNotSubmitted("The prompt is empty")
        if sender:
            prompt = f"[agentop send from {sender}]\n{prompt.strip()}"
        if when_idle and (problem := self.input_problem()):
            raise PromptNotSubmitted(f"{self.display_name} can't take a prompt now: {problem}")
        try:
            self.harness.deliver(self.tmux, prompt)
        except PasteError as exc:
            raise NotReady(f"The prompt didn't reach {self.display_name}: {exc}") from exc
        events.emit("send_message", self.id, session=self, text=prompt, kind="message")

    def send_command(self, command: str) -> None:
        """A slash command, such as /model or /exit, typed and submitted."""
        TmuxSession.send_keys(self.tmux, command, "Enter")
        events.emit("send_message", self.id, session=self, text=command, kind="command")

    def send_keys(self, *keys: str) -> None:
        TmuxSession.send_keys(self.tmux, *keys)
        events.emit("send_message", self.id, session=self, text=" ".join(keys), kind="keys")

    def input_problem(self) -> str | None:
        """Why its input line can't take a prompt now, or None when it can."""
        return self.harness.input_problem(CapturePane.screen(self.tmux, True))

    # ------------------------------------------------------------------ read

    def read(self, *, scrollback: bool = False, escapes: bool = False) -> str:
        """What the agent shows: its screen, or with `scrollback` the history above it too."""
        return CapturePane.scrollback(self.tmux) if scrollback else CapturePane.screen(self.tmux, escapes)

    def messages(self, *, since: int = 0) -> list[Message] | None:
        """The conversation so far, from the tool's transcript; None when it keeps none agentop can read."""
        conversation = self.conversation_id
        if not conversation:
            return None
        found = transcripts.read_conversation(self.tool, conversation)
        return found[since:] if found else None

    def last_reply(self) -> str | None:
        """The last reply, from the transcript, else the screen."""
        for message in reversed(self.messages() or []):
            if message.role == "assistant" and message.text.strip():
                return message.text
        return self.read(scrollback=True) or None

    # ------------------------------------------------------------------ wait

    def wait(self, state: SessionState = SessionState.IDLE, *, after: float | None = None,
             timeout: float | None = None, poll: float = 0.5,
             stop: Callable[[], bool] | None = None) -> StateInfo | None:
        """The first state that is `state` and began at or after `after`; None once `stop()` is true.

        Raises TimeoutError, or SessionNotFound once the session ends.
        """
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        while True:
            if stop is not None and stop():
                return None
            info = self.state_info
            if info.state == state and (after is None or info.since >= after):
                return info
            if not TmuxSession.has(self.tmux):
                raise SessionNotFound(f"{self.display_name} has ended")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.display_name} was not {state.value} within {timeout:g}s")
            time.sleep(poll)

    # ------------------------------------------------------------------ lifecycle

    def clear(self) -> ClearResult:
        """A new conversation in the same process, by the tool's clear command. Raises NotReady."""
        if not self._alive():
            exited = self.pid is None or not psutil.pid_exists(self.pid)
            raise NotReady(f"{self.display_name}'s agent has exited" if exited
                           else f"{self.display_name}'s agent isn't running in the foreground, so it can't be cleared")
        old = self.conversation_id
        try:
            self.harness.clear_context(self.tmux, self.pid, self._alive)
        except PasteError as exc:
            raise NotReady(f"{self.display_name} wasn't cleared: {exc}") from exc
        new = self.harness.conversation_id(self.pid)
        events.emit("clear", self.id, session=self, old_conversation_id=old, new_conversation_id=new)
        return ClearResult(old, new)

    def clear_after_turn(self, then: str | None = None, *, since: float, timeout: float = 60.0,
                         wanted: Callable[[], bool] = lambda: True) -> bool:
        """Wait for the running turn to end, clear, then send `then`. Returns whether it cleared. Raises NotReady.

        Does nothing once the session got another prompt after `since`, or `wanted()` is false. If the turn hasn't
        ended in time, it only sends `then`, which the tool queues. Not for the turn's own process, which would wait for itself.
        """
        deadline = time.monotonic() + timeout
        while True:
            if not wanted() or hooks.prompted_since(self.id, since):
                return False
            status = hooks.read_status(self.id)
            problem = "its turn hasn't ended"
            if status is None or (status.state in ("idle", "done")
                                  and time.time() >= status.at + self.harness.turn_end_settle):
                try:
                    self.clear()
                    break
                except NotReady as exc:
                    problem = str(exc)
            if time.monotonic() >= deadline:
                if then and status is not None and status.state == "working":
                    self.send(then)
                    return False
                raise NotReady(f"{self.display_name} wasn't cleared within {timeout:g}s: {problem}")
            time.sleep(0.5)
        if then:
            self._settle_cleared()
            self.send(then, when_idle=True)
        return True

    def _settle_cleared(self) -> None:
        deadline = time.monotonic() + _CLEARED_TIMEOUT
        shown, since = None, 0.0
        while time.monotonic() < deadline:
            screen = self.read()
            if screen != shown:
                shown, since = screen, time.monotonic()
            if time.monotonic() - since >= _CLEARED_STILL and self.input_problem() is None:
                return
            time.sleep(_POLL)

    def stop(self, *, pane: StopPane | None = None, agent_alive: Callable[[], bool] | None = None,
             guard=nullcontext) -> StopResult:
        """Ask the agent to quit, then end its tmux session. `pane`, `agent_alive` and `guard` pin it to one pane and process."""
        return stop_agent(self.tmux, pane=pane, agent_alive=agent_alive, guard=guard)

    def quit(self) -> StopResult:
        """Ask the agent to quit and leave its tmux session at the shell. A running service then ends that too."""
        return quit_agent(self.tmux)

    # ------------------------------------------------------------------ hooks, for this session

    def on_stop(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("stop", fn, self.id)

    def on_clear(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("clear", fn, self.id)

    def on_send(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("send_message", fn, self.id)

    def on_change(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("change", fn, self.id)


# ---------------------------------------------------------------------- start, find, change


def start(tool: str, work_dir: str, *, project: str = records.DEFAULT_PROJECT, name: str = "",
          display_name: str = "", description: str = "", model: str | None = None, resume: str | None = None,
          extra_dirs: tuple[str, ...] = (), params: dict | None = None, readonly: bool = False,
          counted: bool = True, on_progress: Callable[[str], None] | None = None) -> Session:
    """Record the session, launch the tool in a new tmux session, and return once its process is up. Raises StartFailed.

    Without `name`, a free tmux name is made from `display_name`. `resume` is the tool's conversation id to resume.
    The core stores `readonly` and `counted` but doesn't act on them: ops does.
    """
    tool_harness = harnesses.require(tool)
    if project != records.DEFAULT_PROJECT and not project_records.exists(project):
        raise ProjectNotFound(f"No project called {project}")
    name = name or tool_harness.new_session_name(display_name)
    if TmuxSession.has(name):
        raise StartFailed(f"A tmux session called {name} already exists", reason=StartFailure.SESSION_EXISTS,
                          confirmed=False, why="Nothing new was started, but that session may run the tool.")
    record = {"managed": True, "tool": tool, "work_dir": work_dir, "created_at": time.time(), "step": None,
              "display_name": display_name or name, "description": description or None, "model": model,
              "readonly": True if readonly else None, "counted": False if not counted else None,
              "status": "starting", "error": None, "failure": None, "starter": starter_identity()}
    if resume:
        # In the first record, so a resumed locked conversation is never seen unlocked.
        record.update(records.input_policy(tool, resume, project, name=name))
    records.upsert_session(name, {"project": project, **record})
    params = dict(params or {})
    if model:
        params["model"] = model
    if extra_dirs:
        params["add_dir"] = extra_dirs[0]
    try:
        if resume:
            result: StartResult = tool_harness.resume_session(resume, work_dir, display_name, name=name,
                                                             on_progress=on_progress, params=params)
        else:
            result = tool_harness.start_session(work_dir, display_name, params, name=name, on_progress=on_progress)
    except StartFailed as exc:
        records.upsert_session(name, {"status": "failed", "error": str(exc), "failure": exc.record(), "starter": None})
        raise
    except BaseException:
        records.upsert_session(name, {"status": "failed", "error": "The start broke off", "starter": None,
                                      "failure": StartFailed("The start broke off", name, reason="interrupted",
                                                             confirmed=False, why="Inspect the session.").record()})
        raise
    records.upsert_session(result.name, {
        "status": "running", "error": None, "failure": None, "starter": None, "stop_asked": None,
        "agent_session_id": result.agent_session_id or resume,
        "agent_pid": result.pid, "agent_started": result.agent_started, "agent_identity": result.identity,
        "launch_seconds": result.stages,
    })
    saved = records.load(closed=True)["sessions"][result.name]
    session = Session(saved, {"name": result.name, "tool": tool, "pid": result.pid, "cwd": work_dir,
                              "tmux": {"session": result.name}, "managed": True})
    if events.first_start(session.id):
        events.emit("start", session.id, session=session)
    return session


def running(*, project: str | None = None, tool: str | None = None) -> list[Session]:
    """The sessions agentop started that run now."""
    saved = records.load()["sessions"]
    rows = _scan({name for name, record in saved.items() if record.get("managed")})
    found = [Session(saved.get(row["name"]) or {}, row) for row in rows if row.get("managed")]
    return [s for s in found if (project is None or s.project == project) and (tool is None or s.tool == tool)]


def update(id: str, **fields) -> None:  # noqa: A002
    """Change a session's display_name, description or project, running or ended."""
    unknown = set(fields) - {"display_name", "description", "project"}
    if unknown:
        raise ValueError(f"Not a field a caller changes: {', '.join(sorted(unknown))}")
    if records.load(closed=True)["sessions"].get(id) is None:
        raise SessionNotFound(f"No session called {id}")
    project = fields.pop("project", None)
    if fields:
        records.upsert_session(id, fields)
    if project:
        records.move_session(id, project)


def state_info(id: str) -> StateInfo:  # noqa: A002
    """A session's state without looking for its process: NON_IDLE `unknown` when none is known."""
    return StateInfo.of(feed.latest(id))


# ---------------------------------------------------------------------- the scan: agentop's tmux sessions with an agent in them

def _agent_in(pid: int) -> tuple[psutil.Process, str] | None:
    """The outermost agent process under a pane's process, the pane's own included, with its tool's name."""
    try:
        root = psutil.Process(pid)
        tree = [root, *root.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    for proc in tree:
        try:
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
            name, cmdline = proc.name(), " ".join(proc.cmdline())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        for harness in harnesses.registered():
            if harness.matches(name, cmdline):
                return proc, harness.name
    return None


def _row(proc: psutil.Process, tool: str) -> dict | None:
    try:
        with proc.oneshot():
            try:
                cwd = proc.cwd()
            except psutil.AccessDenied:
                cwd = None
            return {
                "pid": proc.pid,
                "ppid": proc.ppid(),
                "tool": tool,
                "cmdline": " ".join(proc.cmdline()),
                "cwd": cwd,
                "runtime_seconds": int(time.time() - proc.create_time()),
                "memory_mb": round(proc.memory_info().rss / (1024 * 1024), 1),
                "status": "running",
            }
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _scan(managed_names: set[str]) -> list[dict]:
    """A row for each of agentop's tmux sessions with an agent running in its first pane: the named ones, and any `agentop_` one."""
    rows: dict[str, dict] = {}
    for session, fields in (tmux.first_panes("#{pane_pid}\t#{pane_index}\t#{window_name}") or {}).items():
        if not (session in managed_names or session.startswith("agentop_")):
            continue
        pid, pane, window = fields.split("\t", 2)
        found = _agent_in(int(pid))
        row = found and _row(*found)
        if row:
            rows[session] = {**row, "name": session, "tmux": {"session": session, "window": window, "pane": pane},
                             "cwd": row["cwd"] or "", "managed": True}
    return list(rows.values())


# ---------------------------------------------------------------------- stop, and the agent's process


def quit_agent(tmux: str, *, pane: StopPane | None = None, agent_alive: Callable[[], bool] | None = None,
               guard=nullcontext) -> StopResult:
    """Ctrl-C, then /exit if the agent is still there. Its tmux session is left as it is."""
    alive = agent_alive or (lambda: agent_running(tmux))
    sent_exit = False
    exited = True
    if TmuxSession.has(tmux) and alive():
        if pane is None:
            TmuxSession.send_keys(tmux, "C-c")
        else:
            with guard():
                if alive():
                    pane.interrupt()
        exited = _wait_until_exit(alive, _CLEAR_SETTLE)
        if not exited:
            if pane is None:
                TmuxSession.send_keys(tmux, "/exit", "Enter")
                sent_exit = True
            else:
                with guard():
                    if alive():
                        pane.exit()
                        sent_exit = True
            exited = _wait_until_exit(alive, _EXIT_TIMEOUT)
    return StopResult(sent_exit=sent_exit, exited=exited, forced=False, tmux_killed=False)


def stop_agent(tmux: str, *, pane: StopPane | None = None, agent_alive: Callable[[], bool] | None = None,
               guard=nullcontext) -> StopResult:
    """quit_agent, then kill the tmux session."""
    alive = agent_alive or (lambda: agent_running(tmux))
    # Read first: once the agent has quit, the service's tracker may close the session before this does.
    present = TmuxSession.has(tmux)
    if present and tmux in records.load()["sessions"]:
        records.upsert_session(tmux, {"stop_asked": time.time()})
    quitted = quit_agent(tmux, pane=pane, agent_alive=alive, guard=guard)
    exited = quitted.exited

    if TmuxSession.has(tmux):
        if pane is None:
            TmuxSession.kill(tmux)
        else:
            with guard():
                exited = not alive()
                pane.kill()

    return StopResult(sent_exit=quitted.sent_exit, exited=exited, forced=not exited, tmux_killed=present)


def agent_gone(record: dict) -> bool:
    """Whether a session that started has lost the agent process its record names. One still starting, or failed, hasn't.

    An older record has only the wall-clock start time, which a clock change moves: unverifiable then, not gone.
    """
    pid = record.get("agent_pid")
    started = record.get("agent_identity") or record.get("agent_started")
    if not record.get("managed") or record.get("status") != "running" or not pid or not started:
        return False
    found = standing(Claim(pid, started))
    if found is Standing.UNVERIFIABLE and not isinstance(started, str):
        # A start time a clock change may have moved: whether the tool still runs at the pid decides.
        tool_harness = harnesses.get(record.get("tool") or "")
        try:
            process = psutil.Process(pid)
            return tool_harness is not None and not tool_harness.matches(process.name(), " ".join(process.cmdline()))
        except psutil.NoSuchProcess:
            return True
        except psutil.Error:
            return False
    return found in (Standing.GONE, Standing.REPLACED)


def adopt(name: str) -> Session | None:
    """The running session `name` once its agent is seen, with its record made to say so; None while it isn't."""
    found = next((s for s in running() if s.id == name), None)
    if found is None:
        return None
    record = records.load(closed=True)["sessions"].get(name) or {}
    if record.get("status") != "running" or record.get("agent_pid") != found.pid:
        try:
            started = psutil.Process(found.pid).create_time()
        except psutil.Error:
            return None
        records.upsert_session(name, {"status": "running", "error": None, "failure": None, "starter": None, "agent_pid": found.pid,
                                      "agent_started": started, "agent_identity": started_of(found.pid)})
        launcher.Offer(name).remove()
        found = next((s for s in running() if s.id == name), None)
    return found


def starter_identity() -> dict:
    """This process, as a record of who runs a start, so a later reader can tell a running start from an interrupted one."""
    return {"pid": os.getpid(), "started": started_of(os.getpid())}


def starter_alive(record: dict) -> bool:
    starter = record.get("starter")
    if not isinstance(starter, dict):
        return False
    return standing(Claim(starter.get("pid"), starter.get("started"))) is Standing.VERIFIED


def settle_interrupted(name: str, record: dict) -> dict | None:
    """The fields that settle a start whose starter is gone, or None while it still runs. Adopts an agent that started."""
    if record.get("status") != "starting" or starter_alive(record):
        return None
    tool_harness = harnesses.get(record.get("tool") or "")
    if tool_harness is None:
        failure = StartFailed("Interrupted by a restart", name, reason="interrupted", confirmed=False,
                              why=f"{record.get('tool')} is not a known tool, so its process was not looked for.")
        return {"status": "failed", "step": None, "error": str(failure), "failure": failure.record(), "starter": None}
    found = launcher.recover(tool_harness, name)
    if isinstance(found, StartResult):
        return {"status": "running", "step": None, "error": None, "failure": None, "starter": None,
                "agent_pid": found.pid, "agent_started": found.agent_started, "agent_identity": found.identity}
    return {"status": "failed", "step": None, "error": str(found), "failure": found.record(), "starter": None}


def agent_running(tmux: str) -> bool:
    """True while the shell in the session's first pane still has a live child: the agent."""
    try:
        children = psutil.Process(int(TmuxSession.first_pane(tmux) or "")).children()
    except (ValueError, psutil.Error):
        return False
    for child in children:
        try:
            if child.status() != psutil.STATUS_ZOMBIE:
                return True
        except psutil.Error:
            pass
    return False


def foreground(process: psutil.Process) -> bool:
    """Whether the process leads its terminal's foreground process group."""
    if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
        return False
    result = subprocess.run(['ps', '-o', 'pgid=', '-o', 'tpgid=', '-p', str(process.pid)],
                            capture_output=True, text=True, timeout=3, check=False)
    groups = result.stdout.split()
    return result.returncode == 0 and len(groups) == 2 and groups[0].isdigit() and groups[0] == groups[1]


def wait_for_exit(tmux: str, timeout: float) -> bool:
    """Whether the agent in `tmux` exited within `timeout` seconds."""
    return _wait_until_exit(lambda: agent_running(tmux), timeout)


def _wait_until_exit(alive: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if not alive():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL)
