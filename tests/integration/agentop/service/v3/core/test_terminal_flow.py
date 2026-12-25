import asyncio
import json
import os
import pty
import re
import time
import tty

import pytest

from agentop.core.tmux import Session
from agentop.service.v3.core import terminal
from tests.support.tmux import _new

FLOOD = """import os, sys, time
i = 0
while i % 1000 or not os.path.exists(sys.argv[1]):
    i += 1
    sys.stdout.write("flood %d %.3f %s\\n" % (i, time.time(), "x" * 80))
"""


class Socket:
    """Records what the bridge sends, and when it was told to pause."""

    def __init__(self):
        self.input = asyncio.Queue()
        self.chunks: list[int] = []
        self.after_pause: list[int] = []
        self.paused = False
        self.text = b""
        self.controls: list[dict] = []
        self.closed = False

    def send(self, frame):
        self.input.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})

    async def receive(self):
        message = await self.input.get()
        if '"pause"' in (message.get("text") or ""):
            self.paused = True
        elif '"resume"' in (message.get("text") or ""):
            self.paused = False
        return message

    async def send_bytes(self, data):
        self.chunks.append(len(data))
        if self.paused:
            self.after_pause.append(len(data))
        self.text = (self.text + data)[-65536:]

    async def send_json(self, data):
        self.controls.append({**data, "after": sum(self.chunks)} if data.get("type") == "caught-up" else data)

    async def send_text(self, data):
        self.controls.append(json.loads(data))

    async def close(self):
        self.closed = True


async def eventually(check, timeout=10):
    async with asyncio.timeout(timeout):
        while not (result := check()):
            await asyncio.sleep(0.02)
        return result


def control(socket, kind):
    return next((c for c in socket.controls if c.get("type") == kind), None)


def flooding(tmp_path, name):
    script = tmp_path / "flood.py"
    script.write_text(FLOOD)
    _new(name)
    Session.send_keys(name, f"python3 {script} {tmp_path / 'stop'}", "Enter")


@pytest.mark.parametrize("read_only", [False, True])
def test_paused_output_is_a_bounded_trickle_and_resumes_live(tmux_server, tmp_path, monkeypatch, read_only):
    monkeypatch.setattr(terminal, "_PAUSED_INTERVAL", 0.2)
    flooding(tmp_path, "flood")

    async def scenario():
        socket = Socket()
        bridge = asyncio.create_task(terminal.bridge(socket, "flood", 80, 24, read_only=read_only))
        try:
            ready = await eventually(lambda: control(socket, "ready"))
            assert ready["output_protocol"] == 1
            await eventually(lambda: sum(socket.chunks) > 1 << 20)
            socket.send({"type": "pause"})
            await eventually(lambda: socket.paused)
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.sleep(2)
            elapsed = loop.time() - started
            # Once paused, at most one small read an interval, however much the pane writes.
            reads = elapsed / terminal._PAUSED_INTERVAL + 1
            assert len(socket.after_pause) <= reads
            assert sum(socket.after_pause) <= reads * terminal._PAUSED_READ

            resumed = time.time()
            socket.send({"type": "resume", "id": "r1"})
            # What the pane wrote after the resume is on its way, not only what was held back.
            await eventually(lambda: max(map(float, re.findall(rb"flood \d+ (\d+\.\d+)", socket.text)), default=0) > resumed)
            # Caught up once the output stops, however much tmux still held.
            (tmp_path / "stop").touch()
            await eventually(lambda: control(socket, "caught-up"))
            assert control(socket, "caught-up")["id"] == "r1"
        finally:
            socket.input.put_nowait({"type": "websocket.disconnect"})
            await bridge

    asyncio.run(scenario())


def test_paused_terminal_takes_input_and_notices_its_session_end_without_leaks(tmux_server, tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "_PAUSED_INTERVAL", 0.2)
    flooding(tmp_path, "ending")
    fds = len(os.listdir("/proc/self/fd"))

    async def scenario():
        socket = Socket()
        bridge = asyncio.create_task(terminal.bridge(socket, "ending", 80, 24))
        await eventually(lambda: control(socket, "ready"))
        await eventually(lambda: sum(socket.chunks) > 1 << 20)
        socket.send({"type": "pause"})
        await eventually(lambda: socket.paused)
        await asyncio.sleep(0.5)

        socket.send({"type": "input", "id": "i1", "data": "x"})
        ack = await eventually(lambda: control(socket, "input-ack"), timeout=5)
        assert ack == {"type": "input-ack", "id": "i1", "status": "accepted"}

        clients = Session.list_all()["ending"]
        assert clients == 1
        Session.kill("ending")
        await asyncio.wait_for(bridge, 15)
        assert control(socket, "closed") == {"type": "closed", "reason": "session_ended"}
        assert socket.closed

    asyncio.run(scenario())
    assert len(os.listdir("/proc/self/fd")) <= fds


def test_a_resume_before_any_output_is_caught_up_once_the_pty_is_quiet(tmux_server):
    _new("quiet")

    async def scenario():
        socket = Socket()
        bridge = asyncio.create_task(terminal.bridge(socket, "quiet", 80, 24))
        try:
            await eventually(lambda: control(socket, "ready"))
            socket.send({"type": "pause"})
            await eventually(lambda: socket.paused)
            socket.send({"type": "resume", "id": "x" * 65})
            socket.send({"type": "resume", "id": "q"})
            await eventually(lambda: control(socket, "caught-up"))
            assert [c["id"] for c in socket.controls if c["type"] == "caught-up"] == ["q"]
        finally:
            socket.input.put_nowait({"type": "websocket.disconnect"})
            await bridge

    asyncio.run(scenario())


def test_caught_up_comes_after_what_tmux_still_held_when_the_pty_went_quiet():
    async def scenario():
        master, slave = pty.openpty()
        tty.setraw(slave)
        os.set_blocking(master, False)
        held = [b"\x1b]52;;aGVsZA==\x07"]

        def settle():
            # As tmux does once it runs: it writes what it held before it answers the command.
            if held:
                os.write(slave, held.pop())

        socket = Socket()
        flow = terminal._Flow()
        flow.resume("r")
        os.write(slave, b"in the pty")
        output = asyncio.create_task(terminal._pty_to_socket(socket, master, flow, lambda: False, settle))
        try:
            await eventually(lambda: control(socket, "caught-up"))
            assert socket.text == b"in the pty\x1b]52;;aGVsZA==\x07"
            assert control(socket, "caught-up")["id"] == "r"
        finally:
            output.cancel()
            await asyncio.gather(output, return_exceptions=True)
            os.close(slave)
            os.close(master)

    asyncio.run(scenario())


def test_caught_up_waits_for_the_output_to_stop_however_much_has_passed():
    # Once tmux has queued a copy for a client it stops discarding, so what it holds is not bounded by the screen.
    async def scenario():
        master, slave = pty.openpty()
        tty.setraw(slave)
        os.set_blocking(master, False)
        copy = b"\x1b]52;;aGVsZA==\x07"

        def write():
            for _ in range(512):
                os.write(slave, b"y" * 1024)
            os.write(slave, copy)

        socket = Socket()
        flow = terminal._Flow()
        flow.resume("r")
        output = asyncio.create_task(terminal._pty_to_socket(socket, master, flow, lambda: False, lambda: None))
        try:
            await asyncio.to_thread(write)
            caught_up = await eventually(lambda: control(socket, "caught-up"))
            assert caught_up["after"] == 512 * 1024 + len(copy)
        finally:
            output.cancel()
            await asyncio.gather(output, return_exceptions=True)
            os.close(slave)
            os.close(master)

    asyncio.run(scenario())
