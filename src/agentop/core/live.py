"""The agent processes running in agentop's own tmux sessions."""

from __future__ import annotations

import subprocess
import time

import psutil

from agentop.core import harness as harnesses, tmux

PANE_FORMAT = "#{session_name}|#{window_name}|#{pane_index}|#{pane_pid}"


def _panes() -> list[tuple[str, str, str, int]]:
    """(session, window, pane, pid) of each pane's first process, or nothing if tmux can't be asked."""
    try:
        result = tmux.run("list-panes", "-a", "-F", PANE_FORMAT, text=True)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    panes = []
    for line in result.stdout.splitlines():
        session, window, pane, pid = (line.rsplit("|", 3) + ["", "", "", ""])[:4]
        if pid.isdigit():
            panes.append((session, window, pane, int(pid)))
    return panes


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


def sessions(managed_names: set[str]) -> list[dict]:
    """A row for each of agentop's tmux sessions with an agent running in it: the named ones, and any `agentop_` one."""
    rows: dict[str, dict] = {}
    for session, window, pane, pid in _panes():
        if session in rows or not (session in managed_names or session.startswith("agentop_")):
            continue
        found = _agent_in(pid)
        row = found and _row(*found)
        if row:
            rows[session] = {**row, "name": session, "tmux": {"session": session, "window": window, "pane": pane},
                             "cwd": row["cwd"] or "", "managed": True}
    return list(rows.values())
