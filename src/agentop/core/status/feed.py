"""Per-session, in-memory status subscriptions for service components."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import socket
import stat
import tempfile
import threading
from dataclasses import asdict
from pathlib import Path

from agentop.core.models import SessionStatus
from agentop.paths import state_dir


class StatusFeed:
    def __init__(self):
        self._lock = threading.Lock()
        self._latest: dict[str, SessionStatus] = {}
        self._subscribers: dict[str, set[queue.Queue]] = {}

    def subscribe(self, session_id: str) -> queue.Queue:
        subscription = queue.Queue(maxsize=1)
        with self._lock:
            self._subscribers.setdefault(session_id, set()).add(subscription)
            if session_id in self._latest:
                subscription.put_nowait(self._latest[session_id])
        return subscription

    def latest(self, session_id: str) -> SessionStatus | None:
        with self._lock:
            return self._latest.get(session_id)

    def unsubscribe(self, session_id: str, subscription: queue.Queue) -> None:
        with self._lock:
            listeners = self._subscribers.get(session_id)
            if listeners is not None:
                listeners.discard(subscription)
                if not listeners:
                    del self._subscribers[session_id]

    def publish(self, status: SessionStatus) -> None:
        with self._lock:
            if self._latest.get(status.session_id) == status:
                return
            self._latest[status.session_id] = status
            for subscription in self._subscribers.get(status.session_id, ()):
                try:
                    subscription.get_nowait()
                except queue.Empty:
                    pass
                subscription.put_nowait(status)

    def clear(self) -> None:
        with self._lock:
            self._latest.clear()
            for sid, listeners in self._subscribers.items():
                for subscription in listeners:
                    try:
                        subscription.get_nowait()
                    except queue.Empty:
                        pass
                    subscription.put_nowait(SessionStatus(sid, "non_idle", 0.0, "unavailable", detail="unknown"))


def socket_path(state: Path) -> Path:
    path = state / "attention" / "feed.sock"
    if len(os.fsencode(path)) < 100:
        return path
    key = hashlib.sha256(os.fsencode(state.resolve())).hexdigest()[:20]
    temporary = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return temporary / f"agentop-{os.getuid()}-{key}" / "feed.sock"


def fetch(state: Path, session_id: str, timeout: float = 1.0) -> SessionStatus | None:
    """The latest status the service's bridge has for a session; None when it has none or isn't running."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(socket_path(state)))
            connection.sendall(json.dumps({"session_id": session_id}).encode() + b"\n")
            pending = b""
            while b"\n" not in pending:
                data = connection.recv(4096)
                if not data:
                    return None
                pending += data
        return SessionStatus(**json.loads(pending.split(b"\n", 1)[0]))
    except (OSError, ValueError, TypeError):
        return None


async def serve(feed, path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"Unsafe status socket directory {path.parent}")
    path.parent.chmod(0o700)
    if path.exists():
        try:
            _, writer = await asyncio.open_unix_connection(str(path))
        except (OSError, ConnectionError):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
            else:
                raise RuntimeError(f"Refusing to replace {path}")
        else:
            writer.close()
            await writer.wait_closed()
            raise RuntimeError(f"Status feed already listening at {path}")

    clients = set()

    async def handle(reader, writer):
        clients.add(asyncio.current_task())
        sid = None
        subscription = None
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5)
            sid = json.loads(raw).get("session_id")
            if not isinstance(sid, str) or not sid or len(sid) > 256:
                return
            subscription = feed.subscribe(sid)
            while not reader.at_eof():
                try:
                    status = subscription.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.1)
                    continue
                writer.write(json.dumps(asdict(status)).encode() + b"\n")
                await writer.drain()
        except (TimeoutError, OSError, ConnectionError, ValueError, TypeError):
            pass
        finally:
            if subscription is not None:
                feed.unsubscribe(sid, subscription)
            clients.discard(asyncio.current_task())
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ConnectionError):
                pass

    server = await asyncio.start_unix_server(handle, str(path), limit=4096)
    os.chmod(path, 0o600)
    try:
        await asyncio.Future()
    finally:
        server.close()
        for task in tuple(clients):
            task.cancel()
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()
        path.unlink(missing_ok=True)


# The service's own feed, when this process is the service; other processes ask its socket.
_local: StatusFeed | None = None


def use_local(status_feed: StatusFeed | None) -> None:
    global _local
    _local = status_feed


def is_local(status_feed: StatusFeed) -> bool:
    return _local is status_feed


def latest(session_id: str) -> SessionStatus | None:
    """The session's last published status: from this process's feed, else the service's socket."""
    if _local is not None:
        return _local.latest(session_id)
    return fetch(state_dir(), session_id, timeout=0.5)
