import sys
import threading

import pytest

from agentop import measure
from agentop.measure import BOUNDS_MS, MAX_ROUTES, OTHER, SLOW_KEPT, SLOW_PER_NAME, Histogram, Measures


def test_a_percentile_is_its_buckets_bound_and_never_more_than_the_longest():
    h = Histogram()
    assert h.samples == 0 and h.percentile(50) is None
    for ms in [1.5] * 90 + [40.0] * 9 + [60000.0]:
        h.add(ms)
    assert (h.samples, h.percentile(50), h.percentile(95), h.percentile(99), h.percentile(100)) == (100, 2, 50, 50, 60000.0)
    one = Histogram()
    one.add(1.2)
    assert one.percentile(99) == 1.2


def test_a_value_on_a_bound_is_in_that_bounds_bucket():
    h = Histogram()
    for bound in BOUNDS_MS:
        h.add(bound)
    assert h.counts == [1] * len(BOUNDS_MS) + [0]


def test_routes_are_bounded_and_no_request_is_lost():
    m = Measures()
    for i in range(MAX_ROUTES * 3):
        m.request("GET", f"/route{i}", 1, 200)
    assert len(m.routes) == MAX_ROUTES
    assert m.routes[(None, OTHER)].samples == MAX_ROUTES * 3 - (MAX_ROUTES - 1)
    assert sum(r.samples for r in m.routes.values()) == MAX_ROUTES * 3


def test_answers_are_told_apart_by_status():
    m = Measures()
    for status in (200, 304, 401, 404, 500, 0):
        m.request("GET", "/a", 1, status)
    route = m.routes[("GET", "/a")]
    assert (route.samples, route.refused, route.failed, route.unanswered) == (6, 2, 1, 1)


def test_the_slow_list_is_bounded_and_one_kind_cannot_fill_it():
    m = Measures()
    m.request("GET", "/rare", 1500, 200)
    for _ in range(1000):
        m.request("GET", "/often", 2000, 200)
    slow = m.slow()
    assert [s["name"] for s in slow] == ["GET /often"] * SLOW_PER_NAME + ["GET /rare"]
    for i in range(200):
        m.request("GET", f"/{i}", 1000, 200)
    assert len(m.slow()) == SLOW_KEPT
    m.reset()
    m.request("GET", "/quick", 999, 200)
    assert m.slow() == []


def test_memory_stops_growing_once_every_place_is_taken():
    def size(m):
        seen = set()

        def of(x):
            if id(x) in seen:
                return 0
            seen.add(id(x))
            parts = [*x.keys(), *x.values()] if isinstance(x, dict) else x if isinstance(x, (list, tuple, set, measure.deque)) else ()
            if isinstance(x, (Histogram, measure.Terminals)):
                names = [n for c in type(x).__mro__ for n in getattr(c, "__slots__", ())]
                parts = [getattr(x, n) for n in names] or list(vars(x).values())
            return sys.getsizeof(x) + sum(of(p) for p in parts)

        return sum(of(v) for k, v in vars(m).items() if k != "_lock")

    def fill(m, rounds):
        for i in range(rounds):
            m.request("GET", f"/route{i}", 1000 + i % 50000, 200)
            m.loop_late(i % 7)

    m = Measures()
    fill(m, 5000)
    full = size(m)
    fill(m, 50000)
    assert size(m) < full * 1.1
    assert size(m) < 512 * 1024


def test_a_pass_counts_what_ran_what_failed_and_what_runs_now():
    m = Measures()

    @m.timed("relay_sweep")
    def sweep():
        assert m.passes["relay_sweep"].running == 1

    sweep()
    sweep()
    with pytest.raises(ValueError), m.timed("relay_sweep"):
        raise ValueError("secret")
    with pytest.raises(BlockingIOError), m.timed("relay_sweep", expected=(BlockingIOError,)):
        raise BlockingIOError
    found = m.passes["relay_sweep"]
    assert (found.samples, found.failed, found.running) == (4, 1, 0)
    with pytest.raises(KeyError), m.timed("a name made up on the way"):
        pass


def test_passes_from_many_threads_are_all_counted():
    m = Measures()

    def work():
        for _ in range(500):
            with m.timed("relay_state_load"):
                pass

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert m.passes["relay_state_load"].samples == 4000


def test_a_loop_woken_early_is_no_negative_delay():
    m = Measures()
    m.loop_late(-0.001)
    m.loop_late(0.3)
    assert m.loop_delay.counts[0] == 1 and m.loop_delay.max_ms == 300
    assert [(s["kind"], s["name"]) for s in m.slow()] == [("loop_delay", "event loop")]


def test_a_closed_terminals_bytes_stay_counted():
    class Flow:
        sent, received = 10, 3

    m, flow = Measures(), Flow()
    m.terminals.add(flow)
    assert (m.terminals.sent, m.terminals.received) == (10, 3)
    m.terminals.remove(flow)
    m.terminals.remove(flow)
    assert (m.terminals.sent, m.terminals.received, m.terminals.opened, len(m.terminals.open)) == (10, 3, 1, 0)
