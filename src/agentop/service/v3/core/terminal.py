"""WebSocket-to-PTY transport for /core/sessions/{id}/terminal, a tmux client per socket.
Binary frames carry terminal bytes; JSON frames carry control and acknowledgements.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import pty
import select
import signal
import struct
import termios
from collections.abc import Callable

import psutil
from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect

from agentop.core import Sessions, TypingBusy

LOG = logging.getLogger(__name__)

_READ_SIZE = 65536
_TERMINATE_WAIT = 2.0
# Paused, one small read a second keeps tmux's client writing, so its exit is still seen.
_PAUSED_READ = 1024
_PAUSED_INTERVAL = 1.0
# After a resume, output may predate it until the PTY is quiet and stays so past a command to
# tmux, or until this much more than tmux buffers for a client that can't keep up (8 bytes a
# cell) has passed.
_CATCH_UP_IDLE = 0.05
_CATCH_UP_SLACK = 1 << 17


def clamp_size(cols: int, rows: int) -> tuple[int, int]:
    return max(1, min(cols, 1000)), max(1, min(rows, 1000))


def _set_size(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _get_size(fd: int) -> tuple[int, int]:
    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    return cols, rows


class _Flow:
    """Whether the client shows the output, and after a resume, what may still predate it."""

    def __init__(self) -> None:
        self.paused = False
        self.catch_up: tuple[str, int] | None = None
        self.wake = asyncio.Event()

    def pause(self) -> None:
        self.paused, self.catch_up = True, None
        self.wake.set()

    def resume(self, request_id: str, cols: int, rows: int) -> None:
        self.paused, self.catch_up = False, (request_id, _CATCH_UP_SLACK + 8 * cols * rows)
        self.wake.set()


async def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            await asyncio.sleep(0.01)


async def _pty_to_socket(ws: WebSocket, fd: int, flow: _Flow, exited: Callable[[], bool],
                         settle: Callable[[], object]) -> None:
    """Forward output, reading the next chunk only once the last has been sent."""
    # That is the whole of the backpressure: a slow or paused client stops the reads, the PTY
    # fills, and tmux handles a client that can't keep up by discarding its output and redrawing,
    # so what it holds stays bounded. The reader is removed while sending because it is
    # level-triggered and would otherwise spin the event loop.
    loop = asyncio.get_running_loop()

    def throttled():
        # Once the tmux client has exited, what it left is read at once, to reach EIO.
        return flow.paused and not exited()

    def on_readable():
        loop.remove_reader(fd)
        flow.wake.set()

    try:
        while True:
            flow.wake.clear()
            if throttled():
                loop.remove_reader(fd)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(flow.wake.wait(), _PAUSED_INTERVAL)
                if not throttled():
                    continue
                size = _PAUSED_READ
            else:
                loop.add_reader(fd, on_readable)
                try:
                    await asyncio.wait_for(flow.wake.wait(), _CATCH_UP_IDLE if flow.catch_up else None)
                except TimeoutError:
                    # tmux writes what it holds for a client as the PTY drains, but may not have run
                    # yet: once it has answered a command, it has, so a PTY still empty is caught up.
                    await asyncio.to_thread(settle)
                    if not select.select([fd], [], [], 0)[0]:
                        await _caught_up(ws, flow)
                    continue
                if throttled():
                    continue
                size = _READ_SIZE
            try:
                data = os.read(fd, size)
            except BlockingIOError:
                continue
            except OSError:  # EIO: the tmux client has gone
                return
            if not data:
                return
            await ws.send_bytes(data)
            if flow.catch_up:
                request_id, left = flow.catch_up
                flow.catch_up = (request_id, left - len(data))
                if left <= len(data):
                    await _caught_up(ws, flow)
    finally:
        loop.remove_reader(fd)


async def _caught_up(ws: WebSocket, flow: _Flow) -> None:
    if flow.catch_up:
        request_id, flow.catch_up = flow.catch_up[0], None
        await ws.send_json({"type": "caught-up", "id": request_id})


async def _socket_to_pty(ws: WebSocket, fd: int, proc: asyncio.subprocess.Process,
                         read_only: bool, session: str, client_tty: str | None, flow: _Flow) -> None:
    seen: set[str] = set()
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        if read_only and message.get("bytes") is not None:
            continue
        if message.get("bytes") is not None:
            while True:
                try:
                    with Sessions.typing(session, wait=False, owner_input=True):
                        await _write_all(fd, message["bytes"])
                    break
                except TypingBusy:
                    await asyncio.sleep(0.02)
        elif message.get("text") is not None:
            try:
                payload = json.loads(message["text"])
                if payload.get("type") == "input":
                    request_id, data = payload.get("id"), payload.get("data")
                    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
                        continue
                    reason = None
                    if read_only:
                        reason = "read_only"
                    elif request_id in seen:
                        reason = "duplicate_input"
                    elif len(seen) >= 4096 or not isinstance(data, str) or len(data.encode("utf-8")) > 512 * 1024:
                        reason = "invalid_input"
                    if reason:
                        await ws.send_json({"type": "input-ack", "id": request_id, "status": "rejected", "reason": reason})
                        continue
                    seen.add(request_id)
                    while True:
                        try:
                            with Sessions.typing(session, wait=False, owner_input=True):
                                await _write_all(fd, data.encode("utf-8"))
                            break
                        except TypingBusy:
                            await asyncio.sleep(0.02)
                    await ws.send_json({"type": "input-ack", "id": request_id, "status": "accepted"})
                elif payload.get("type") == "pause":
                    flow.pause()
                elif payload.get("type") == "resume":
                    request_id = payload.get("id")
                    if isinstance(request_id, str) and 1 <= len(request_id) <= 64:
                        flow.resume(request_id, *_get_size(fd))
                elif payload.get("type") == "refresh" and client_tty:
                    await asyncio.to_thread(Sessions.refresh_client, client_tty)
                elif payload.get("type") == "resize" and not read_only:
                    _set_size(fd, *clamp_size(int(payload["cols"]), int(payload["rows"])))
                    # The kernel only signals a tty's controlling process group,
                    # and the attach client is not that, so tell it directly.
                    proc.send_signal(signal.SIGWINCH)
            except ProcessLookupError:
                return
            except (ValueError, KeyError, TypeError, AttributeError):
                LOG.debug("Ignored bad control frame: %r", message["text"][:200])


async def _end_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), _TERMINATE_WAIT)
    except TimeoutError:
        proc.kill()
        await proc.wait()


async def bridge(ws: WebSocket, tmux_session: str, cols: int, rows: int, read_only: bool = False) -> None:
    """Attach an accepted WebSocket to tmux, preserving read-only input and sizing."""
    window = await asyncio.to_thread(Sessions.window_size, tmux_session) if read_only else None
    if window:
        cols, rows = window
    master, slave = pty.openpty()
    try:
        client_tty = os.ttyname(slave)
        _set_size(master, *clamp_size(cols, rows))
        os.set_blocking(master, False)
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        proc = await asyncio.create_subprocess_exec(
            *Sessions.attach_argv(tmux_session, read_only=read_only),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
        )
    except Exception:
        os.close(master)
        raise
    finally:
        os.close(slave)

    registration = None
    readiness = None
    tasks = []
    try:
        if not read_only:
            registration = Sessions.browser_client_file(proc.pid)
            registration.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            registration.write_text(f"{psutil.Process(proc.pid).create_time()}\n{tmux_session}")
        if window:
            await ws.send_text(json.dumps({"type": "size", "cols": cols, "rows": rows}))
        async def ready():
            # tmux must put its attach PTY in raw mode before keyboard bytes are safe.
            for _ in range(500):
                if proc.returncode is not None:
                    return
                if not termios.tcgetattr(master)[3] & (termios.ICANON | termios.ECHO):
                    await ws.send_json({"type": "ready", "input_protocol": 1, "output_protocol": 1})
                    return
                await asyncio.sleep(0.01)

        readiness = asyncio.create_task(ready())
        flow = _Flow()
        tasks = [
            asyncio.ensure_future(_pty_to_socket(ws, master, flow, lambda: proc.returncode is not None,
                                                 lambda: Sessions.in_tmux(tmux_session))),
            asyncio.ensure_future(_socket_to_pty(ws, master, proc, read_only, tmux_session, client_tty, flow)),
        ]
        output_task = tasks[0]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        client_left = output_task not in done
    finally:
        with CancelScope(shield=True):
            if readiness is not None:
                readiness.cancel()
                await asyncio.gather(readiness, return_exceptions=True)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if registration is not None:
                registration.unlink(missing_ok=True)
            await _end_process(proc)
            os.close(master)

    if client_left:
        return
    try:
        ended = not await asyncio.to_thread(Sessions.in_tmux, tmux_session)
        await ws.send_text(json.dumps({"type": "closed", "reason": "session_ended" if ended else "detached"}))
        await ws.close()
    except (WebSocketDisconnect, RuntimeError):
        pass
