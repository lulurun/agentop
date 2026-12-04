def register(api) -> None:
    import asyncio

    from agentop import projects
    from agentop.tmux import Session

    from . import boundary, metrics, recovery, relay, role_instructions, workflow
    from .http import register_routes

    register_routes(api)

    for project in projects.list_projects(projects.RELAY):
        try:
            with relay.locked(project['name'], wait=False):
                relay.sync_input_policies(project['name'], relay.state(project['name']))
                role_instructions.write(project)
        except (BlockingIOError, OSError, ValueError) as exc:
            api.log.warning('Cannot initialize Project Relay %s: %s', project['name'], exc)

    def tick():
        for project in projects.list_projects(projects.RELAY):
            if not relay.enabled():
                return
            name = project['name']
            try:
                with relay.locked(name, wait=False):
                    data = relay.state(name)
                    relay.sync_input_policies(name, data)
                    if (data.get('pending_task') or data.get('pending_record') or data.get('queued_revision') or
                        not data.get('checkpoint', {}).get('projected', True) or data['run_state'] == 'closed' or
                        any(boundary.scheduled(d) or (d['kind'] not in ('boundary', 'clear', 'resume') and
                            d['delivery_state'] not in ('confirmed', 'superseded')) for d in data['deliveries'].values())):
                        workflow.recover_task(name, data)
                        recovery.reconcile(name, data)
                    elif metrics.needs_recovery(data) and (live := Session.list_all()) is not None:
                        boundary.reconcile_metrics(name, data, live)
            except BlockingIOError:
                continue
            except (OSError, ValueError) as exc:
                api.log.warning('Cannot reconcile Project Relay %s: %s', name, exc)

    async def recover():
        while True:
            await asyncio.to_thread(tick)
            await asyncio.sleep(2)

    api.task(recover)
