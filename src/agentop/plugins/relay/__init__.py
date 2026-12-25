"""Relay plugin service loop."""

import asyncio
import threading

from agentop.core import OpsError, Projects
from agentop.measure import MEASURES

from . import delivery, discovery, http, relay, role_instructions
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

    found = discovery.Discovery()
    sweeping = threading.Lock()

    def tick():
        # Turning the plugin off and on can leave an earlier sweep's thread finishing.
        if not relay.enabled() or not sweeping.acquire(blocking=False):
            return
        try:
            with MEASURES.timed('relay_sweep'):
                sweep_projects()
        finally:
            sweeping.release()

    def sweep_projects():
        projects = Projects.list(owner=OWNER)
        found.keep(project.name for project in projects)
        if not projects:
            return
        try:
            shared = relay.sweep(found, projects=len(projects))
        except (OpsError, OSError, ValueError) as exc:
            api.log.warning('Cannot start a Relay sweep: %s', exc)
            return
        for project in projects:
            try:
                with MEASURES.timed('relay_project', expected=(BlockingIOError,)):
                    delivery.tick(project.name, shared=shared)
            except BlockingIOError:
                pass
            except (OpsError, OSError, ValueError) as exc:
                api.log.warning('Cannot reconcile Relay %s: %s', project.name, exc)

    async def recover():
        while True:
            await asyncio.to_thread(tick)
            await asyncio.sleep(2)

    api.task(recover)
