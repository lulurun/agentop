"""Verify a local Unix socket peer against the service's tmux server."""
from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys

import psutil

from agentop import tmux

_LINUX_UCRED = struct.Struct("=iII")
_DARWIN_PID = struct.Struct("=i")
_DARWIN_XUCRED = struct.Struct("=IIh2x16I")


class PeerCredentialsUnavailable(OSError):
    pass


def require_peer_credentials() -> None:
    if hasattr(socket, "AF_UNIX") and (
        sys.platform == "darwin" or (sys.platform == "linux" and hasattr(socket, "SO_PEERCRED"))
    ):
        return
    raise PeerCredentialsUnavailable(
        f"Remote bridge needs Linux SO_PEERCRED or macOS LOCAL_PEERPID and LOCAL_PEERCRED ({sys.platform})"
    )


def _read_option(connection, level: int, option: int, layout: struct.Struct) -> tuple:
    # An extra byte lets us reject oversized results as well as truncated ones.
    try:
        raw = connection.getsockopt(level, option, layout.size + 1)
    except OSError as exc:
        raise PeerCredentialsUnavailable(f"Cannot read Unix socket peer credentials on {sys.platform}: {exc}") from exc
    if not isinstance(raw, bytes) or len(raw) != layout.size:
        raise PermissionError("Malformed Unix socket peer credentials")
    return layout.unpack(raw)


def credentials(connection: socket.socket) -> tuple[int, int]:
    require_peer_credentials()
    if sys.platform == "linux":
        pid, uid, _ = _read_option(connection, socket.SOL_SOCKET, socket.SO_PEERCRED, _LINUX_UCRED)
    else:
        # CPython may omit these constants. The values are from XNU's sys/un.h.
        level = getattr(socket, "SOL_LOCAL", 0)
        pid, = _read_option(connection, level, getattr(socket, "LOCAL_PEERPID", 2), _DARWIN_PID)
        version, uid, groups, *_ = _read_option(
            connection, level, getattr(socket, "LOCAL_PEERCRED", 1), _DARWIN_XUCRED
        )
        if version != 0 or not 1 <= groups <= 16:
            raise PermissionError("Malformed macOS Unix socket peer credentials")
    if pid <= 0 or uid != os.getuid():
        raise PermissionError("Unverified local peer")
    return pid, uid


def check_peer_credentials() -> None:
    require_peer_credentials()
    identity = (os.getpid(), os.getuid())
    first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with first, second:
        if credentials(first) != identity or credentials(second) != identity:
            raise PermissionError("Unix socket peer credentials failed the local PID and UID check")


def source_terminal(connection: socket.socket) -> str | None:
    try:
        pid, uid = credentials(connection)
        peer = psutil.Process(pid)
        if peer.uids().real != uid:
            return None
        result = tmux.run("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_dead}", timeout=3, text=True)
        if result.returncode:
            return None
        panes = [
            (name, int(pane)) for name, pane, dead in (line.split("\t") for line in result.stdout.splitlines())
            if dead == "0" and pane.isdigit()
        ]
        pane_pids = {pane for _, pane in panes}
        # Credentials for ancestors outside the tmux panes are irrelevant and may be inaccessible.
        ancestors = {pid}
        ancestors.update(
            process.pid for process in peer.parents()
            if process.pid in pane_pids and process.uids().real == uid
        )
        matches = {name for name, pane in panes if pane in ancestors}
        if not peer.is_running():
            return None
    except (OSError, ValueError, psutil.Error, subprocess.SubprocessError):
        return None
    return matches.pop() if len(matches) == 1 else None
