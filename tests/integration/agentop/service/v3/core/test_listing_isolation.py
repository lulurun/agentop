"""A stalled listing for project A lets project B's complete (written to run against the code before the gate too)."""

import asyncio
import threading

from agentop import ops
from agentop.service.v3.core import routes


class Request:
    def __init__(self, state):
        self.app = type("App", (), {"state": state})()

    async def is_disconnected(self):
        return False


def test_a_stalled_listing_in_a_lets_b_complete(monkeypatch):
    release = threading.Event()

    def listing(project, limit=None):
        if project == "a":
            assert release.wait(10)
        return [{"project": project}]

    monkeypatch.setattr(ops, "list_past_sessions", listing)
    state = type("State", (), {})()

    async def scenario():
        a = asyncio.create_task(routes.past_sessions("a", Request(state), 20))
        await asyncio.sleep(0.05)
        try:
            return await asyncio.wait_for(routes.past_sessions("b", Request(state), 20), 2)
        finally:
            release.set()
            await a

    assert asyncio.run(scenario()) == [{"project": "b"}]
