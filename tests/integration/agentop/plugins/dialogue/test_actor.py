import asyncio

from agentop.core.status.feed import SessionStatus, StatusFeed


def test_dialogue_actor_waits_for_its_feed_and_ignores_input(tmp_path, monkeypatch):
    import threading
    import time

    from agentop.core.status.feed import serve
    from agentop.core.tmux import CapturePane
    from agentop.plugins.dialogue.actor import Actor

    async def run():
        feed = StatusFeed()
        from agentop.core.status.feed import socket_path

        path = socket_path(tmp_path)
        monkeypatch.setattr("agentop.core.status.feed.state_dir", lambda: tmp_path)
        monkeypatch.setattr(CapturePane, "scrollback", lambda session: "answer")
        bridge = asyncio.create_task(serve(feed, path))
        try:
            for _ in range(100):
                if path.exists():
                    break
                await asyncio.sleep(0.01)
            actor = Actor("one", "A", send_text=lambda session, text: None).attach(threading.Event())
            actor.send("question")
            receiving = asyncio.create_task(asyncio.to_thread(actor.receive))
            await asyncio.sleep(0.1)
            feed.publish(SessionStatus.of("two", "done", time.time(), "hook"))
            feed.publish(SessionStatus.of("one", "input", time.time(), "hook"))
            await asyncio.sleep(0.1)
            assert not receiving.done()
            feed.publish(SessionStatus.of("one", "done", time.time(), "hook", "Stop"))
            assert await asyncio.wait_for(receiving, 3) == "answer"
        finally:
            bridge.cancel()
            await asyncio.gather(bridge, return_exceptions=True)

    asyncio.run(run())


def test_actor_reconnects_after_bridge_restart(tmp_path, monkeypatch):
    import threading
    import time

    from agentop.core.status.feed import serve, socket_path
    from agentop.core.tmux import CapturePane
    from agentop.plugins.dialogue.actor import Actor

    async def run():
        feed = StatusFeed()
        path = socket_path(tmp_path)
        monkeypatch.setattr("agentop.core.status.feed.state_dir", lambda: tmp_path)
        monkeypatch.setattr(CapturePane, "scrollback", lambda session: "answer")
        bridge = asyncio.create_task(serve(feed, path))
        for _ in range(100):
            if path.exists():
                break
            await asyncio.sleep(0.01)
        stop = threading.Event()
        actor = Actor("one", "A", send_text=lambda session, text: None).attach(stop)
        actor.send("question")
        receiving = asyncio.create_task(asyncio.to_thread(actor.receive))
        await asyncio.sleep(0.2)
        bridge.cancel()
        await asyncio.gather(bridge, return_exceptions=True)
        bridge = asyncio.create_task(serve(feed, path))
        try:
            for _ in range(100):
                if path.exists():
                    break
                await asyncio.sleep(0.01)
            feed.publish(SessionStatus.of("one", "done", time.time(), "hook", "Stop"))
            assert await asyncio.wait_for(receiving, 4) == "answer"
        finally:
            stop.set()
            bridge.cancel()
            await asyncio.gather(bridge, return_exceptions=True)

    asyncio.run(run())
