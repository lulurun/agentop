"""Past-session listings are bounded and isolated: a project whose listing is stuck costs the others nothing."""

import asyncio
import threading
import time

import pytest
from fastapi import HTTPException

from agentop import ops
from agentop.service.v3.core import listing, routes


class Request:
    def __init__(self, state, gone=False):
        self.app = type("App", (), {"state": state})()
        self.gone = gone

    async def is_disconnected(self):
        return self.gone


class Stub:
    """ops.list_past_sessions / past_session_page, blocking per project until released."""

    def __init__(self):
        self.gates: dict[str, threading.Event] = {}
        self.calls: list[tuple] = []
        self.live = 0
        self.most = 0
        self.lock = threading.Lock()

    def stall(self, project):
        self.gates[project] = threading.Event()

    def release(self, project=None):
        for name, event in self.gates.items():
            if project in (None, name):
                event.set()

    def __call__(self, project, limit=None, *rest):
        with self.lock:
            self.calls.append((project, limit, *rest))
            self.live += 1
            self.most = max(self.most, self.live)
        try:
            if project in self.gates:
                assert self.gates[project].wait(10)
            return [{"project": project}] if not rest else {"items": [], "next_cursor": None}
        finally:
            with self.lock:
                self.live -= 1


@pytest.fixture
def stub(monkeypatch):
    made = Stub()
    monkeypatch.setattr(ops, "list_past_sessions", made)
    monkeypatch.setattr(ops, "past_session_page", made)
    return made


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(listing, "POLL_SECONDS", 0.01)
    return type("State", (), {})()


def refused(coro):
    async def go():
        try:
            await coro
        except HTTPException as exc:
            return exc
        raise AssertionError("not refused")

    return go()


def test_a_stalled_listing_of_a_project_leaves_another_to_complete(stub, state):
    stub.stall("a")

    async def scenario():
        a = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        assert not a.done()
        assert await asyncio.wait_for(routes.past_sessions("b", Request(state), 20), 2) == [{"project": "b"}]
        stub.release("a")
        return await asyncio.wait_for(a, 2)

    assert asyncio.run(scenario()) == [{"project": "a"}]


def test_rapid_switching_keeps_threads_and_requests_within_the_bound(stub, state):
    for name in ("a", "b", "c"):
        stub.stall(name)

    async def scenario():
        held = [asyncio.create_task(routes.past_sessions(n, Request(state), 20)) for n in ("a", "b", "c")]
        await asyncio.sleep(0.05)
        started = time.monotonic()
        errors = []
        for n in range(60):
            exc = await refused(routes.past_sessions(f"p{n}", Request(state), 20))
            errors.append(exc)
        elapsed = time.monotonic() - started
        assert {e.status_code for e in errors} == {503} and {e.detail["code"] for e in errors} == {"busy"}
        assert errors[0].headers["Retry-After"]
        assert elapsed < 1, "refused at once, not queued"
        assert len(stub.calls) == 3 and stub.most == 3
        stub.release()
        await asyncio.gather(*held)
        assert await routes.past_sessions("p1", Request(state), 20) == [{"project": "p1"}], "recovered"

    asyncio.run(scenario())
    assert stub.most <= listing.RUNNING


def test_other_routes_still_get_threads_while_every_listing_thread_is_stuck(stub, state):
    for name in ("a", "b", "c"):
        stub.stall(name)

    async def scenario():
        held = [asyncio.create_task(routes.past_sessions(n, Request(state), 20)) for n in ("a", "b", "c")]
        await asyncio.sleep(0.05)
        answered = await asyncio.wait_for(asyncio.gather(*[asyncio.to_thread(lambda: 1) for _ in range(40)]), 2)
        assert answered == [1] * 40
        stub.release()
        await asyncio.gather(*held)

    asyncio.run(scenario())


def test_identical_requests_share_one_listing(stub, state):
    stub.stall("a")

    async def scenario():
        asks = [asyncio.create_task(routes.past_sessions("a", Request(state), 20)) for _ in range(10)]
        await asyncio.sleep(0.05)
        stub.release()
        return await asyncio.gather(*asks)

    assert asyncio.run(scenario()) == [[{"project": "a"}]] * 10
    assert stub.calls == [("a", 20)]


def test_a_different_request_for_a_busy_project_waits_and_the_newest_replaces_it(stub, state):
    stub.stall("a")

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(refused(routes.past_sessions("a", Request(state), 5)))
        await asyncio.sleep(0.05)
        third = asyncio.create_task(routes.past_sessions("a", Request(state), 7))
        await asyncio.sleep(0.05)
        replaced = await asyncio.wait_for(second, 1)
        assert replaced.detail["code"] == "superseded"
        stub.release()
        await asyncio.gather(first, third)

    try:
        asyncio.run(scenario())
    finally:
        stub.release()
    assert stub.calls == [("a", 20), ("a", 7)], "the replaced one never started"


def test_a_waiting_request_that_is_given_up_on_leaves_the_queue_at_once(stub, state):
    stub.stall("a")
    request = Request(state)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(refused(routes.past_sessions("a", request, 5)))
        await asyncio.sleep(0.05)
        assert state.listing_gate.stats() == {"running": 1, "pending": 1}
        request.gone = True
        assert (await asyncio.wait_for(waiting, 1)).status_code == 408
        assert state.listing_gate.stats() == {"running": 1, "pending": 0}
        stub.release()
        await first

    asyncio.run(scenario())
    assert stub.calls == [("a", 20)]


def test_a_waiting_request_is_refused_when_the_stall_outlasts_its_wait(stub, state, monkeypatch):
    monkeypatch.setattr(listing.ListingGate.__init__, "__defaults__", (listing.RUNNING, 0.1, listing.ANSWER_SECONDS))
    stub.stall("a")

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        late = await refused(routes.past_sessions("a", Request(state), 5))
        assert late.detail["code"] == "busy" and state.listing_gate.stats()["pending"] == 0
        stub.release()
        await first

    asyncio.run(scenario())


def test_a_listing_that_is_slow_to_answer_is_answered_503_while_it_goes_on(stub, state, monkeypatch):
    monkeypatch.setattr(listing.ListingGate.__init__, "__defaults__", (listing.RUNNING, 5.0, 0.1))
    stub.stall("a")

    async def scenario():
        slow = await refused(routes.past_sessions("a", Request(state), 20))
        assert slow.detail["code"] == "slow" and state.listing_gate.stats()["running"] == 1
        again = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.02)
        stub.release()
        assert await asyncio.wait_for(again, 2) == [{"project": "a"}], "the same listing, finished"

    asyncio.run(scenario())
    assert stub.calls == [("a", 20)]


def test_a_request_given_up_on_while_its_listing_runs_frees_its_slot_when_the_thread_ends(stub, state):
    stub.stall("a")

    async def scenario():
        quit_ = Request(state)
        task = asyncio.create_task(refused(routes.past_sessions("a", quit_, 20)))
        await asyncio.sleep(0.05)
        quit_.gone = True
        assert (await task).status_code == 408
        assert state.listing_gate.stats()["running"] == 1, "a thread can't be killed"
        stub.release()
        await asyncio.sleep(0.1)
        assert state.listing_gate.stats() == {"running": 0, "pending": 0}

    asyncio.run(scenario())


def test_errors_of_the_op_are_answered_as_before(state, monkeypatch):
    from agentop.core import ProjectNotFound

    def missing(*_):
        raise ProjectNotFound("No project 'x'")

    monkeypatch.setattr(ops, "past_session_page", missing)
    exc = asyncio.run(refused(routes.past_sessions_page("x", Request(state), 20, None, "")))
    assert exc.status_code == 404 and exc.detail == {"message": "No project 'x'"}
