import asyncio
import json

from agentop.core.status.feed import SessionStatus, StatusFeed


def test_local_bridge_streams_subscribed_session(tmp_path):
    from agentop.core.status.feed import serve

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


def test_latest_and_fetch_give_one_sessions_snapshot(tmp_path):
    from agentop.core.status.feed import fetch, serve, socket_path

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
