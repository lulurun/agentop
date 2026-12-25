import asyncio
import os
import pty
import sys

import pytest

from agentop import harnesses
from agentop.core import tmux
from agentop.core.harness import recent_owner_input, typing
from agentop.core.tmux import PromptDeferred, Session
from agentop.service.v3.core import terminal
from tests.support.tmux import READ_RAW, _new


@pytest.mark.parametrize("tool", ["codex", "claude"])
def test_relay_terminal_writes_with_viewers_and_serializes_browser_keys(tmux_server, tmp_path, monkeypatch, tool):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "agentop"))
    script, out = tmp_path / "raw.py", tmp_path / "raw.out"
    script.write_text(READ_RAW)
    _new("fox")
    # The program itself as the pane's process: a shell turns bracketed paste on and off around what is typed into it.
    assert not tmux.run("set-option", "-w", "-t", "=fox:", "remain-on-exit", "on").returncode
    assert not tmux.run("respawn-pane", "-k", "-t", "=fox:", sys.executable, str(script), str(out)).returncode

    async def eventually(check):
        async with asyncio.timeout(5):
            while not (result := check()):
                await asyncio.sleep(0.02)
            return result

    class Socket:
        def __init__(self):
            self.input = asyncio.Queue()
            self.received_keys = asyncio.Event()

        async def receive(self):
            frame = await self.input.get()
            if "bytes" in frame:
                self.received_keys.set()
            return frame

        async def send_bytes(self, data):
            pass

        async def send_text(self, data):
            pass

    async def scenario():
        browser, viewer = Socket(), Socket()
        await eventually(out.with_name("raw.out.ready").exists)
        pane = await eventually(lambda: tmux.PromptPane.active("fox", lambda: True))
        bridges = [asyncio.create_task(terminal.bridge(browser, "fox", 80, 24)),
                   asyncio.create_task(terminal.bridge(viewer, "fox", 80, 24, read_only=True))]
        try:
            await eventually(lambda: Session.list_all()["fox"] == 2)
            with typing("fox"):
                guarded = pane.for_relay("fox")
                assert guarded.browser_attached
                master, slave = pty.openpty()
                try:
                    native = await asyncio.create_subprocess_exec(
                        *tmux.argv("attach-session", "-t", "=fox"), stdin=slave, stdout=slave, stderr=slave,
                        env={**os.environ, "TERM": "xterm-256color"}, start_new_session=True,
                    )
                    try:
                        await eventually(lambda: Session.list_all()["fox"] == 3)
                        with pytest.raises(PromptDeferred, match="attachments changed"):
                            harnesses.get_agent(tool).clear_pane(guarded)
                        with pytest.raises(PromptDeferred, match="outside Agentop"):
                            pane.for_relay("fox")
                    finally:
                        native.terminate()
                        await native.wait()
                finally:
                    os.close(slave)
                    os.close(master)
                await eventually(lambda: Session.list_all()["fox"] == 2)

                browser.input.put_nowait({"type": "websocket.receive", "bytes": b"done"})
                await asyncio.wait_for(browser.received_keys.wait(), 5)
                assert not recent_owner_input("fox", 5)
                assert not out.exists()
                guarded = pane.for_relay("fox")
                harnesses.get_agent(tool).clear_pane(guarded)
                harnesses.get_agent(tool).send_text("fox", "recover\nnext")
            await eventually(out.exists)
            assert recent_owner_input("fox", 5)
            assert out.read_bytes() == b"\x1b[200~/clear\x1b[201~\r\x1b[200~recover\rnext\x1b[201~\rdone"
        finally:
            for socket in (browser, viewer):
                socket.input.put_nowait({"type": "websocket.disconnect"})
            await asyncio.gather(*bridges)

    asyncio.run(scenario())
