"""The tracker reads what sessions are doing apart from the publication of which sessions there are."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from agentop.core import events, tracker
from agentop.core import records as registry
from agentop.core.tmux import Session as TmuxSession

PIDS = {"a-1": 101, "b-2": 102, "c-3": 103}


class World:
    """The sessions that run, and a metadata read that a test can hold back."""

    def __init__(self, monkeypatch):
        self.running: dict[str, int] = {}
        self.titles: dict[str, str] = {}
        self.failed: set[str] = set()
        self.tmux: dict[str, int] = {}
        self.memory = 1.0
        self.release = threading.Event()
        self.release.set()
        self.reading = threading.Event()
        self.reads = 0
        self.seen: list[tuple] = []
        monkeypatch.setattr(TmuxSession, "list_all", lambda: dict(self.tmux))
        monkeypatch.setattr(TmuxSession, "kill", lambda name: self.tmux.pop(name, None))
        monkeypatch.setattr(tracker, "_process_started", lambda pid: 1.0)
        self.tracker = tracker.SessionTracker(self.scan, tick_seconds=0.02)
        monkeypatch.setattr(self.tracker.monitor, "tick", lambda rows: None)

    def start(self, name, pid=None, title=None, **record):
        self.running[name] = pid = pid or PIDS[name]
        self.tmux[name] = 0
        self.titles[name] = title or f"title of {name}"
        registry.upsert_session(name, {"managed": True, "tool": "claude", "status": "running",
                                       "created_at": time.time(), "agent_pid": pid, "agent_started": 1.0, **record})

    def end(self, name):
        del self.running[name], self.tmux[name]

    def scan(self, with_meta):
        rows = [{"name": name, "pid": pid, "tool": "claude", "cwd": "/w", "managed": True, "memory_mb": self.memory,
                 "runtime_seconds": 1, "tmux": {"session": name}} for name, pid in self.running.items()]
        if with_meta:
            self.reads += 1
            for row in rows:
                if row["name"] in self.failed:
                    row["meta_failed"] = True
                else:
                    row.update(session_id=f"id-{row['pid']}", ai_title=self.titles[row["name"]])
            self.reading.set()
            assert self.release.wait(5)
        return rows

    def block(self):
        self.release.clear()
        self.reading.clear()

    async def blocked_pass(self):
        self.block()
        task = asyncio.create_task(self.tracker.refresh(with_meta=True))
        assert await asyncio.to_thread(self.reading.wait, 5)
        return task

    def row(self, name):
        return self.tracker.get(name)


@pytest.fixture
def world(monkeypatch):
    found = World(monkeypatch)
    offs = [events.on(name, lambda e, name=name: found.seen.append((name, e.session_id))) for name in ("update", "remove", "stop")]
    yield found
    found.release.set()
    for off in offs:
        off()


def record(name):
    return registry.load(closed=True)["sessions"].get(name)


def test_sessions_are_published_while_a_metadata_read_is_held_back(world):
    async def run():
        world.start("a-1")
        world.start("b-2")
        await world.tracker.refresh()
        reading = await world.blocked_pass()
        world.start("c-3")
        world.end("b-2")
        world.memory = 9.0
        await asyncio.wait_for(world.tracker.refresh(), 2)
        assert world.row("c-3")["status"] == "running" and world.row("b-2") is None
        assert world.row("a-1").get("ai_title") is None
        events.drain()
        assert ("stop", "b-2") in world.seen and ("remove", "b-2") in world.seen
        world.release.set()
        await reading
        assert world.row("a-1")["ai_title"] == "title of a-1"
        # The late result neither brings the ended session back nor knows the new one.
        assert world.row("b-2") is None and world.row("c-3").get("ai_title") is None

    asyncio.run(run())
    assert record("a-1")["agent_session_id"] == "id-101"
    # History still gets the ID of the session that ended during the read.
    assert record("b-2")["agent_session_id"] == "id-102"


def test_a_late_result_is_not_applied_to_a_session_replaced_under_its_name(world):
    async def run():
        world.start("a-1")
        reading = await world.blocked_pass()
        world.end("a-1")
        world.start("a-1", pid=201, title="new")
        await world.tracker.refresh()
        world.release.set()
        await reading
        assert world.row("a-1").get("ai_title") is None and world.row("a-1").get("session_id") is None

    asyncio.run(run())
    assert "agent_session_id" not in record("a-1") and "ai_title" not in record("a-1")


def test_a_reused_pid_started_after_the_read_is_another_process(world, monkeypatch):
    async def run():
        world.start("a-1")
        reading = await world.blocked_pass()
        monkeypatch.setattr(tracker, "_process_started", lambda pid: time.time() + 1)
        world.release.set()
        await reading
        assert world.row("a-1").get("ai_title") is None

    asyncio.run(run())


def test_the_last_process_s_metadata_goes_with_it(world):
    async def run():
        world.start("a-1")
        await world.tracker.refresh(with_meta=True)
        world.running["a-1"] = 201
        await world.tracker.refresh()
        assert world.row("a-1").get("session_id") is None

    asyncio.run(run())


def test_what_was_written_during_a_read_is_not_overwritten(world):
    async def run():
        world.start("a-1")
        reading = await world.blocked_pass()
        registry.upsert_session("a-1", {"agent_session_id": "newer"})
        world.release.set()
        await reading

    asyncio.run(run())
    assert record("a-1")["agent_session_id"] == "newer"
    assert record("a-1")["ai_title"] == "title of a-1"


def test_a_dismissed_record_is_not_made_again(world):
    async def run():
        world.start("a-1")
        reading = await world.blocked_pass()
        world.end("a-1")
        registry.remove_session("a-1")
        world.release.set()
        await reading

    asyncio.run(run())
    assert record("a-1") is None


def test_an_exited_session_keeps_its_id_and_a_failed_read_keeps_the_last_one(world):
    async def run():
        world.start("a-1", agent_started=None)
        world.start("b-2")
        await world.tracker.refresh(with_meta=True)
        world.failed.add("b-2")
        del world.running["a-1"]
        await world.tracker.refresh(with_meta=True)
        assert world.row("a-1")["status"] == "exited" and world.row("a-1")["session_id"] == "id-101"
        assert world.row("b-2")["ai_title"] == "title of b-2"

    asyncio.run(run())


def test_only_one_read_runs_and_slow_ones_do_not_pile_up(world, monkeypatch):
    monkeypatch.setattr(tracker, "META_GRACE_SECONDS", 0.01)

    async def run():
        world.start("a-1")
        await world.tracker.start()
        world.block()
        assert await asyncio.to_thread(world.reading.wait, 5)
        reads, ticks = world.reads, world.tracker._ticks
        world.start("b-2")
        world.memory = 7.0
        while world.tracker._ticks < ticks + 3 * tracker.META_EVERY_TICKS:
            await asyncio.sleep(0.02)
        assert world.reads == reads
        # Volatile fields still go out on the slow cadence, and the new session on the next tick.
        assert world.row("b-2")["memory_mb"] == 7.0
        world.release.set()
        while world.row("b-2").get("ai_title") is None:
            await asyncio.sleep(0.02)
        await world.tracker.stop()

    asyncio.run(asyncio.wait_for(run(), 20))


def test_a_cancelled_read_is_waited_for_before_another(world):
    async def run():
        world.start("a-1")
        reading = await world.blocked_pass()
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        again = asyncio.create_task(world.tracker.refresh(with_meta=True))
        await asyncio.sleep(0.1)
        assert world.reads == 1 and not again.done()
        world.release.set()
        await again
        assert world.reads == 2

    asyncio.run(run())


def test_stop_does_not_wait_for_a_read(world, monkeypatch):
    monkeypatch.setattr(tracker, "META_GRACE_SECONDS", 0.01)

    async def run():
        world.start("a-1")
        await world.tracker.start()
        world.block()
        assert await asyncio.to_thread(world.reading.wait, 5)
        await asyncio.wait_for(world.tracker.stop(), 1)

    began = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - began < 3
