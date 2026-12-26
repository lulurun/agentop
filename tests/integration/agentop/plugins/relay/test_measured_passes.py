"""Relay's part of the service's diagnostics: its passes are counted, and a project another pass holds is no failure."""

import asyncio
import logging

import pytest

from agentop.core import Projects
from agentop.measure import MEASURES
from agentop.plugins import relay as plugin
from agentop.plugins.relay import delivery, relay, store
from agentop.plugins.relay.names import OWNER


@pytest.fixture
def one_pass(monkeypatch):
    class Api:
        log = logging.getLogger("test")

        def task(self, factory):
            self.factory = factory

    api = Api()
    monkeypatch.setattr(plugin.http, "register_routes", lambda api: None)
    monkeypatch.setattr(relay, "enabled", lambda: True)
    plugin.register(api)

    async def run():
        task = asyncio.ensure_future(api.factory())
        while not MEASURES.passes["relay_sweep"].samples:
            await asyncio.sleep(0.01)
        task.cancel()

    MEASURES.reset()
    return lambda: asyncio.run(asyncio.wait_for(run(), 20))


def test_a_sweep_and_each_of_its_projects_are_counted(one_pass, monkeypatch):
    for name in ("held", "broken", "fine"):
        Projects.create(name, owner=OWNER)

    def tick(name, *, shared):
        if name == "held":
            raise BlockingIOError
        if name == "broken":
            raise ValueError("/private/path")
        store.load(name)

    monkeypatch.setattr(delivery, "tick", tick)
    one_pass()
    passes = MEASURES.passes
    assert (passes["relay_sweep"].samples, passes["relay_sweep"].failed) == (1, 0)
    assert (passes["relay_project"].samples, passes["relay_project"].failed) == (3, 1)
    assert passes["relay_state_load"].samples >= 1
