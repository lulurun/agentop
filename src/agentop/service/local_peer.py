"""Verify a local Unix socket peer against the service's tmux server."""
from __future__ import annotations

import os
import socket
import struct
import subprocess

import psutil

from agentop import tmux


def credentials(connection: socket.socket) -> tuple[int, int]:
    if not hasattr(socket, "SO_PEERCRED"):
        raise OSError("Local process verification requires Linux SO_PEERCRED")
    size = struct.calcsize("3i")
    pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    if pid <= 0 or uid != os.getuid():
        raise PermissionError("Unverified local peer")
    return pid, uid


def source_terminal(connection: socket.socket) -> str | None:
    try:
        pid, uid = credentials(connection)
        peer = psutil.Process(pid)
        ancestors = {process.pid for process in [peer, *peer.parents()] if process.uids().real == uid}
        result = tmux.run("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_dead}", timeout=3, text=True)
        if result.returncode or not peer.is_running():
            return None
        matches = {
            name for name, pane, dead in (line.split("\t") for line in result.stdout.splitlines())
            if dead == "0" and pane.isdigit() and int(pane) in ancestors
        }
    except (OSError, ValueError, psutil.Error, subprocess.SubprocessError):
        return None
    return matches.pop() if len(matches) == 1 else None
