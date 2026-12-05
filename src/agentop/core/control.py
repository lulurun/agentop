"""AgentInstance: a running agent process bound to a tmux session with an Actor."""

from __future__ import annotations

import subprocess
import threading
import time
from contextlib import nullcontext

import psutil

from agentop.core.actor import Actor
from agentop.agentclis.base import AgentCli
from agentop.results import StopResult
from agentop.core.tmux import Session, StopPane

# Ctrl-C clears what's typed in the agent's input (and interrupts a running
# turn), so /exit lands on an empty line instead of joining someone's draft.
_CLEAR_SETTLE = 0.5
# How long the agent gets to quit after /exit before its tmux session is killed.
_EXIT_TIMEOUT = 10.0
_POLL = 0.2


class AgentInstance:
    def __init__(self, agent: AgentCli, session: str, name: str = ""):
        self.agent = agent
        self.session = session
        self.actor = Actor(
            session=session,
            name=name,
            idle_seconds=agent.idle_seconds,
            send_text=agent.deliver,
        )

    def send_command(self, text: str) -> None:
        """Send a raw operational command to the agent process (e.g. /exit)."""
        Session.send_keys(self.session, text, "Enter")

    def stop(self, *, pane: StopPane | None = None, agent_alive=None, guard=nullcontext) -> StopResult:
        """Ask the agent to quit, wait for it to exit, then kill the tmux session."""
        alive = agent_alive or self.agent_running
        sent_exit = False
        exited = True
        if Session.has(self.session) and alive():
            if pane is None:
                Session.send_keys(self.session, "C-c")
            else:
                with guard():
                    if alive():
                        pane.interrupt()
            exited = _wait_until_exit(alive, _CLEAR_SETTLE)
            if not exited:
                if pane is None:
                    self.send_command("/exit")
                    sent_exit = True
                else:
                    with guard():
                        if alive():
                            pane.exit()
                            sent_exit = True
                exited = _wait_until_exit(alive, _EXIT_TIMEOUT)

        tmux_killed = False
        if Session.has(self.session):
            if pane is None:
                Session.kill(self.session)
            else:
                with guard():
                    exited = not alive()
                    pane.kill()
            tmux_killed = True

        return StopResult(sent_exit=sent_exit, exited=exited, forced=not exited, tmux_killed=tmux_killed)

    def agent_running(self) -> bool:
        return agent_running(self.session)

    def attach(self, stop_event: threading.Event) -> AgentInstance:
        self.actor.attach(stop_event)
        return self


def agent_running(session: str) -> bool:
    """True while the shell in the session's pane still has a live child: the agent."""
    for pane_pid in Session.list_panes(session):
        try:
            children = psutil.Process(int(pane_pid)).children()
        except (ValueError, psutil.Error):
            continue
        for child in children:
            try:
                if child.status() != psutil.STATUS_ZOMBIE:
                    return True
            except psutil.Error:
                pass
    return False


def foreground(process: psutil.Process) -> bool:
    if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
        return False
    result = subprocess.run(['ps', '-o', 'pgid=', '-o', 'tpgid=', '-p', str(process.pid)],
                            capture_output=True, text=True, timeout=3, check=False)
    groups = result.stdout.split()
    return result.returncode == 0 and len(groups) == 2 and groups[0].isdigit() and groups[0] == groups[1]


def wait_for_exit(session: str, timeout: float) -> bool:
    """Whether the agent in `session` exited within `timeout` seconds."""
    return _wait_until_exit(lambda: agent_running(session), timeout)


def _wait_until_exit(alive, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if not alive():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL)
