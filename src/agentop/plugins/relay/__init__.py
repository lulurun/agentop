"""Relay plugin service loop."""

import asyncio

from agentop.core import OpsError, Projects

from . import delivery, http, relay, role_instructions
from .names import OWNER


def register(api):
    http.register_routes(api)
    for project in Projects.list(owner=OWNER):
        try:
            with relay.locked(project.name, wait=False):
                relay.sync_input_policies(project.name, relay.state(project.name))
                role_instructions.write(project)
        except (BlockingIOError, OSError, ValueError) as exc:
            api.log.warning('Cannot initialize Relay %s: %s', project.name, exc)

    def tick():
        if not relay.enabled():
            return
        for project in Projects.list(owner=OWNER):
            try:
                delivery.tick(project.name)
            except BlockingIOError:
                pass
            except (OpsError, OSError, ValueError) as exc:
                api.log.warning('Cannot reconcile Relay %s: %s', project.name, exc)

    async def recover():
        while True:
            await asyncio.to_thread(tick)
            await asyncio.sleep(2)

    api.task(recover)
