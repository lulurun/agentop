"""The provider policy in force: every path which starts an agent for a project asks here, and commands change it here.

provider_policy.py has its rules (docs/0_13_01_relay.md 7.8).
"""

from __future__ import annotations

import json
import time

from agentop.core import OpsError, Projects, Sessions

from . import errors, provider_policy, records, selecting, store
from .names import ROLE_NAMES


def current(project, data) -> provider_policy.Policy:
    """The policy as saved now: `project` may have been read before it changed."""
    found = Projects.find(project.name)
    if found is None:
        return provider_policy.Policy(problem='.project/project.json could not be read')
    return provider_policy.read(found.settings, data)


def require(project, data, tool, *, override=None, hint=''):
    if refused := provider_policy.refusal(current(project, data), tool, override):
        if refused.reason == 'provider_excluded' and hint:
            raise provider_policy.Refused(f'{refused}. {hint}', refused.reason)
        raise refused


def require_worker(project, data, w):
    require(project, data, w['tool'], override=w.get('provider_override'),
            hint=f'Give {w["id"]} up and execute {w["action"]} again: Relay then picks an allowed provider'
            if w.get('action') else 'Consult again')


def require_role(project, data, role):
    require(project, data, project.settings[role]['tool'],
            hint=f'{ROLE_NAMES[role]} is set to it: choose another with `agentop relay role {role} --tool TOOL`')


def launch_refusal(project, data, w) -> dict | None:
    """The confirmed launch failure of a Worker the policy no longer lets start, or None."""
    try:
        require_worker(project, data, w)
    except provider_policy.Refused as exc:
        return {'reason': exc.reason, 'confirmed': True, 'message': str(exc), 'evidence': {}, 'at': time.time(),
                'why': 'The policy was checked before a session was made.'}
    return None


def require_plain(project, tool):
    """The exclusions, for a session someone starts or resumes in the project by hand. Raises OpsError."""
    data = {}
    if provider_policy.KEY not in (project.settings if isinstance(project.settings, dict) else {}):
        try:
            data = store.state(project.name)
        except errors.UnsupportedState as exc:
            # A state from before schema 2 predates policies; a damaged newer one may hold the only trace of one.
            if _schema(project) not in (None, 1):
                raise OpsError(f'Cannot tell whether {project.name} excludes {tool}: {exc}') from exc
    if refused := provider_policy.refusal(current(project, data), tool):
        raise OpsError(f'{refused}. Start it in another project, or have the owner change the policy '
                       f'(`{provider_policy.COMMAND} --project {project.name}`)')


def _schema(project):
    try:
        found = json.loads((project.meta_dir / 'relay.json').read_text())
    except (OSError, ValueError):
        return 'unreadable'
    return found.get('schema_version') if isinstance(found, dict) else 'unreadable'


# ---------------------------------------------------------------------- reading and changing it


def _fresh(project):
    found = Projects.find(project.name)
    if found is None or not isinstance(found.settings, dict):
        raise errors.Conflict('.project/project.json could not be read. Inspect it; nothing was changed')
    return found


def change(project, lists: dict, *, token=None, actor=None) -> dict:
    """Replace the given lists of the policy and keep the others. Nothing running is stopped."""
    with store.locked(project.name):
        project, data = _fresh(project), store.load(project.name)
        policy = provider_policy.read(project.settings, data)
        _unchanged(policy, token)
        if policy.problem and set(lists) != set(provider_policy.LISTS):
            raise errors.Conflict(f'{provider_policy.unreadable(policy)}. All three lists are needed, as the saved ones are lost')
        wanted = provider_policy.parse({**policy.lists(), **lists})
        for role, name in ROLE_NAMES.items():
            if (tool := (project.settings.get(role) or {}).get('tool')) in wanted['exclude']:
                raise errors.Conflict(f'{name} is set to {tool}, so it cannot be excluded yet. Choose another first: '
                                     f'agentop relay role {role} --tool TOOL')
        if policy.configured and wanted == policy.lists():
            return {**provider_policy.report(project, data), 'changed': False}
        # project.json first: a crash between the two leaves the new policy in force.
        project.save(settings={**project.settings, provider_policy.KEY: wanted})
        _record(data, wanted, policy, actor)
        store.save(project.name, data)
        return {**provider_policy.report(project, data), 'changed': True}


def clear(project, *, token=None, actor=None) -> dict:
    with store.locked(project.name):
        project, data = _fresh(project), store.load(project.name)
        policy = provider_policy.read(project.settings, data)
        _unchanged(policy, token)
        if not policy.configured and not policy.problem:
            return {**provider_policy.report(project, data), 'changed': False}
        # Relay's record first: a crash between the two leaves the old policy in force.
        _record(data, None, policy, actor)
        store.save(project.name, data)
        project.save(settings={k: v for k, v in project.settings.items() if k != provider_policy.KEY})
        return {**provider_policy.report(project, data), 'changed': True}


def _unchanged(policy, token):
    if token is not None and token != policy.token:
        raise errors.Conflict('The provider policy was changed meanwhile. Read it again, then make your change')


def _record(data, wanted, previous, actor):
    old = data.get(provider_policy.RECORD)
    revision = old.get('revision') if isinstance(old, dict) else None
    data[provider_policy.RECORD] = {'revision': revision + 1 if type(revision) is int else 1, 'at': time.time(), 'policy': wanted}
    records.event(data, 'providers.policy-changed', revision=data[provider_policy.RECORD]['revision'], policy=wanted,
                 previous=previous.lists() if previous.configured else None, problem=previous.problem,
                 actor_session=actor)


def set_role(project, role, tool, model=None, *, actor=None) -> dict:
    """Choose the tool a role starts on from its next start; a running session is left alone."""
    selection = selecting.pair(tool, model)
    with store.locked(project.name):
        project, data = _fresh(project), store.load(project.name)
        if refused := provider_policy.refusal(provider_policy.read(project.settings, data), tool):
            raise refused
        previous = project.settings.get(role)
        project.save(settings={**project.settings, role: selection})
        records.event(data, 'role.selection-changed', role=role, previous=previous, selection=selection,
                     actor_session=actor)
        store.save(project.name, data)
        session = data['roles'].get(role, {}).get('session')
    try:
        running = Sessions.get(session).tool if session else None
    except OpsError:
        running = None
    return {'role': role, **selection, 'session': session, 'running_tool': running,
            'next': f'{ROLE_NAMES[role]} uses it when it next starts; a running session is left as it is.'}
