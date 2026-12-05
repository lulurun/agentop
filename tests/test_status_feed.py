import asyncio
import json

from agentop.core.feed import SessionStatus, StatusFeed


def test_subscribers_receive_only_their_session_and_latest_value():
    feed = StatusFeed()
    first = feed.subscribe("one")
    second = feed.subscribe("one")
    other = feed.subscribe("two")
    feed.publish(SessionStatus.of("one", "working", 1, "hook"))
    feed.publish(SessionStatus.of("one", "done", 2, "hook", "Stop"))
    assert first.get_nowait().state == "idle"
    assert second.get_nowait().detail == "done"
    assert other.empty()
    late = feed.subscribe("one")
    assert late.get_nowait().detail == "done"
    feed.unsubscribe("one", late)
    feed.clear()
    cleared = first.get_nowait()
    assert (cleared.state, cleared.detail) == ("non_idle", "unknown")
    assert feed.subscribe("one").empty()


def test_local_bridge_streams_subscribed_session(tmp_path):
    from agentop.core.feed import serve

    async def run():
        feed = StatusFeed()
        path = tmp_path / "s.sock"
        task = asyncio.create_task(serve(feed, path))
        try:
            for _ in range(100):
                if path.exists():
                    break
                await asyncio.sleep(0.01)
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(b'{"session_id":"one"}\n')
            await writer.drain()
            feed.publish(SessionStatus.of("two", "done", 1, "hook"))
            feed.publish(SessionStatus.of("one", "input", 2, "hook", "PermissionRequest"))
            item = json.loads(await asyncio.wait_for(reader.readline(), 3))
            assert item["session_id"] == "one"
            assert (item["state"], item["detail"]) == ("non_idle", "input")
            assert path.stat().st_mode & 0o777 == 0o600
            writer.close()
            await writer.wait_closed()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not path.exists()

    asyncio.run(run())


def test_dialogue_actor_waits_for_its_feed_and_ignores_input(tmp_path, monkeypatch):
    import threading
    import time

    from agentop.plugins.dialogue.actor import Actor
    from agentop.core.feed import serve
    from agentop.core.tmux import CapturePane

    async def run():
        feed = StatusFeed()
        from agentop.core.feed import socket_path

        path = socket_path(tmp_path)
        monkeypatch.setattr("agentop.core.sessions.state_dir", lambda: tmp_path)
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

    from agentop.plugins.dialogue.actor import Actor
    from agentop.core.feed import serve
    from agentop.core.feed import socket_path
    from agentop.core.tmux import CapturePane

    async def run():
        feed = StatusFeed()
        path = socket_path(tmp_path)
        monkeypatch.setattr("agentop.core.sessions.state_dir", lambda: tmp_path)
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


def test_latest_and_fetch_give_one_sessions_snapshot(tmp_path):
    from agentop.core.feed import serve
    from agentop.core.feed import fetch, socket_path

    feed = StatusFeed()
    assert feed.latest("one") is None and fetch(tmp_path, "one", timeout=0.2) is None
    feed.publish(SessionStatus.of("one", "done", 2, "hook", "Stop"))
    assert feed.latest("one").state == "idle"

    async def run():
        path = socket_path(tmp_path)
        task = asyncio.create_task(serve(feed, path))
        try:
            for _ in range(100):
                if path.exists():
                    break
                await asyncio.sleep(0.01)
            found = await asyncio.to_thread(fetch, tmp_path, "one")
            missing = await asyncio.to_thread(fetch, tmp_path, "two", 0.3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return found, missing

    found, missing = asyncio.run(run())
    assert found == SessionStatus.of("one", "done", 2, "hook", "Stop") and missing is None
