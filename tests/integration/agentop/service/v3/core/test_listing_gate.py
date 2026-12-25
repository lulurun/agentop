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
        self.delay = 0.0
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
            time.sleep(self.delay)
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


def use(state, **options):
    state.listing_gate = listing.ListingGate(**options)
    return state.listing_gate


def test_rapid_switching_during_a_full_stall_stays_within_the_bounds_and_recovers(stub, state):
    for name in ("a", "b", "c"):
        stub.stall(name)
    gate = use(state, wait=0.3)

    async def scenario():
        held = [asyncio.create_task(routes.past_sessions(n, Request(state), 20)) for n in ("a", "b", "c")]
        await asyncio.sleep(0.05)
        started = time.monotonic()
        asks = [asyncio.create_task(refused(routes.past_sessions(f"p{n}", Request(state), 20))) for n in range(60)]
        await asyncio.sleep(0.1)
        assert gate.stats()["queued"] <= listing.QUEUED_IN_ALL, "the queue is bounded"
        errors = await asyncio.gather(*asks)
        assert {e.status_code for e in errors} == {503} and {e.detail["code"] for e in errors} == {"busy"}
        assert errors[0].headers["Retry-After"]
        assert time.monotonic() - started < 2, "refused at once or after the short wait, never an endless queue"
        assert gate.stats() == {"running": 3, "queued": 0}
        assert len(stub.calls) == 3 and stub.most == 3
        stub.release()
        await asyncio.gather(*held)
        assert await routes.past_sessions("p1", Request(state), 20) == [{"project": "p1"}], "recovered"

    asyncio.run(scenario())
    assert stub.most <= listing.RUNNING


def test_a_burst_of_projects_is_all_answered_not_refused(stub, state):
    stub.delay = 0.06
    use(state)

    async def scenario():
        return await asyncio.gather(*[routes.past_sessions(f"p{n}", Request(state), 20) for n in range(5)])

    answers = asyncio.run(scenario())
    assert answers == [[{"project": f"p{n}"}] for n in range(5)]
    assert stub.most <= 3


def test_a_burst_of_one_projects_different_requests_is_answered_in_turn(stub, state):
    stub.delay = 0.03
    use(state)

    async def scenario():
        asks = [routes.past_sessions("a", Request(state), n + 1) for n in range(4)]
        return await asyncio.gather(*asks)

    assert asyncio.run(scenario()) == [[{"project": "a"}]] * 4
    assert [c[1] for c in stub.calls] == [1, 2, 3, 4] and stub.most == 1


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


def test_another_clients_request_never_cancels_this_ones(stub, state):
    stub.stall("a")
    use(state)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        older_page = asyncio.create_task(routes.past_sessions_page("a", Request(state), 20, "cursor-x", ""))
        await asyncio.sleep(0.02)
        search = asyncio.create_task(routes.past_sessions_page("a", Request(state), 20, None, "bill"))
        await asyncio.sleep(0.05)
        assert not older_page.done() and not search.done()
        stub.release()
        return await asyncio.gather(first, older_page, search)

    answers = asyncio.run(scenario())
    assert all(answers) and [c[2:] for c in stub.calls[1:]] == [("cursor-x", ""), (None, "bill")]


def test_identical_requests_waiting_share_one_listing_but_never_one_already_running(stub, state):
    stub.stall("a")
    use(state)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        later = [asyncio.create_task(routes.past_sessions("a", Request(state), 20)) for _ in range(9)]
        await asyncio.sleep(0.05)
        assert state.listing_gate.stats() == {"running": 1, "queued": 1}
        stub.release()
        return await asyncio.gather(first, *later)

    assert asyncio.run(scenario()) == [[{"project": "a"}]] * 10
    assert stub.calls == [("a", 20), ("a", 20)], "the later nine read after they asked, in one run"


def test_a_request_made_after_a_change_is_not_answered_from_a_reading_begun_before_it(stub, state, monkeypatch):
    rows = [{"id": "x"}, {"id": "y"}]
    started, release = threading.Event(), threading.Event()

    def read(project, limit=None):
        snapshot = list(rows)
        started.set()
        release.wait(5)
        return snapshot

    monkeypatch.setattr(ops, "list_past_sessions", read)
    use(state)

    async def scenario():
        before = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.to_thread(started.wait, 5)
        rows.pop(0)  # a session is deleted, then the app asks again
        after = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        release.set()
        return await asyncio.gather(before, after)

    first, second = asyncio.run(scenario())
    assert [r["id"] for r in first] == ["x", "y"] and [r["id"] for r in second] == ["y"]


def test_projects_take_their_turn_in_the_order_they_began_waiting(stub, state):
    use(state, running=1)
    stub.stall("a")

    async def scenario():
        head = asyncio.create_task(routes.past_sessions("a", Request(state), 1))
        await asyncio.sleep(0.05)
        asks = []
        for project, limit in (("a", 2), ("b", 1), ("a", 3), ("c", 1)):
            asks.append(asyncio.create_task(routes.past_sessions(project, Request(state), limit)))
            await asyncio.sleep(0.01)
        stub.release()
        await asyncio.gather(head, *asks)

    asyncio.run(scenario())
    assert [(c[0], c[1]) for c in stub.calls] == [("a", 1), ("a", 2), ("b", 1), ("c", 1), ("a", 3)]


def test_a_waiting_request_that_is_given_up_on_leaves_the_queue_at_once(stub, state):
    stub.stall("a")
    use(state)
    request = Request(state)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(refused(routes.past_sessions("a", request, 5)))
        await asyncio.sleep(0.05)
        assert state.listing_gate.stats() == {"running": 1, "queued": 1}
        request.gone = True
        assert (await asyncio.wait_for(waiting, 1)).status_code == 408
        assert state.listing_gate.stats() == {"running": 1, "queued": 0}
        stub.release()
        await first

    asyncio.run(scenario())
    assert stub.calls == [("a", 20)]


def test_a_waiting_request_is_refused_when_the_stall_outlasts_its_wait(stub, state):
    stub.stall("a")
    use(state, wait=0.1)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        late = await refused(routes.past_sessions("a", Request(state), 5))
        assert late.detail["code"] == "busy" and state.listing_gate.stats()["queued"] == 0
        stub.release()
        await first

    asyncio.run(scenario())


def test_a_project_with_a_full_queue_refuses_more_at_once(stub, state):
    stub.stall("a")
    gate = use(state)

    async def scenario():
        first = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        waiting = [asyncio.create_task(routes.past_sessions("a", Request(state), n)) for n in range(1, gate.per_project + 1)]
        await asyncio.sleep(0.05)
        extra = await asyncio.wait_for(refused(routes.past_sessions("a", Request(state), 99)), 1)
        assert extra.detail["code"] == "busy"
        stub.release()
        await asyncio.gather(first, *waiting)

    asyncio.run(scenario())


def test_a_listing_that_is_slow_to_answer_is_answered_503_while_it_goes_on(stub, state):
    use(state, answer=0.1)
    stub.stall("a")

    async def scenario():
        slow = await refused(routes.past_sessions("a", Request(state), 20))
        assert slow.detail["code"] == "slow" and state.listing_gate.stats()["running"] == 1
        stub.release()
        await asyncio.sleep(0.1)
        assert state.listing_gate.stats() == {"running": 0, "queued": 0}

    asyncio.run(scenario())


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
        assert state.listing_gate.stats() == {"running": 0, "queued": 0}

    asyncio.run(scenario())


def test_errors_of_the_op_are_answered_as_before(state, monkeypatch):
    from agentop.core import ProjectNotFound

    def missing(*_):
        raise ProjectNotFound("No project 'x'")

    monkeypatch.setattr(ops, "past_session_page", missing)
    exc = asyncio.run(refused(routes.past_sessions_page("x", Request(state), 20, None, "")))
    assert exc.status_code == 404 and exc.detail == {"message": "No project 'x'"}
