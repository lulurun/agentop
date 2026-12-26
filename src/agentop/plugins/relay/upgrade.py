"""In-place Relay role instruction upgrades."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from importlib import metadata

from agentop import ops

from . import engine, providers, relay, role_instructions
from .names import ROLE_NAMES

SUPPORTED = (relay.STATE_SCHEMA, 3)


def _version():
    try:
        return metadata.version('agentop')
    except metadata.PackageNotFoundError:
        return '0.0.0'


def shipped_instructions():
    return hashlib.sha256(json.dumps(role_instructions.bundle(), sort_keys=True).encode()).hexdigest()


def installed_instructions(project):
    try:
        return json.loads((project.meta_dir / role_instructions.MANIFEST).read_text()).get('template_sha256')
    except (FileNotFoundError, ValueError, AttributeError):
        return None


def check_compatible(project):
    """Refuse newer schemas, keep the pre-schema-2 retirement message, and return the supported schema."""
    path = project.meta_dir / 'relay.json'
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return relay.STATE_SCHEMA
    except ValueError as exc:
        raise relay.UnsupportedState(f'Cannot read .project/relay.json ({exc}); it was left unchanged') from None
    found = raw.get('schema_version') if isinstance(raw, dict) else None
    if type(found) is int and found > max(SUPPORTED):
        raise relay.UnsupportedState(
            f'Relay state schema {found} was written by a newer agentop (this one supports '
            f'{min(SUPPORTED)}–{max(SUPPORTED)}). Upgrade agentop; nothing was changed.')
    if found not in SUPPORTED:
        relay.check_schema(raw)
    return found


def _live(data, role):
    session = data['roles'].get(role, {}).get('session')
    live = relay.Session.list_all()
    return session, bool(session and live is not None and session in live)


def plan(project, data):
    target, installed = shipped_instructions(), installed_instructions(project)
    record = data.get('upgrade') or {}
    # The service refreshes files at startup without telling live roles; the record says what they were asked to read.
    current = installed == target and record.get('to') == target
    roles = {}
    for role in ROLE_NAMES:
        session, live = _live(data, role)
        pending = record.get('roles', {}).get(role, {}).get('state') in ('requested', 'restarting')
        if current and not pending:
            action = 'current'
        elif live:
            action = 'picks up at its next request or reset (restart only with --restart-roles)'
        else:
            action = 'reads the new instructions when it next starts'
        roles[role] = {'session': session, 'live': live, 'action': action}
    schema = check_compatible(project)
    return {
        'agentop_version': _version(),
        'state_schema': schema,
        'storage': ('schema-3 journal' if schema == 3 else
                    'schema-2 JSON (supported; the schema-3 cutover stays explicit: relay migrate-storage)'),
        'instructions': {'installed': installed, 'shipped': target, 'announced': record.get('to'), 'current': current},
        'interrupted': record.get('state') == 'running',
        'roles': roles,
    }


def mark_refreshed(data, role, via):
    """Record that a role started a new session or ran a command after an upgrade asked it to reread."""
    record = data.get('upgrade')
    entry = record and record.get('roles', {}).get(role)
    if not entry or entry.get('state') not in ('requested', 'restarting'):
        return
    session = data['roles'].get(role, {}).get('session')
    entry.update(state='completed', via=via, session=session, at=time.time())
    engine.event(data, 'role.upgrade-completed', role=role, session=session, via=via, upgrade=record['id'])


def _restart(project, data, role, entry):
    session, live = _live(data, role)
    # Before the stop: a role the policy no longer lets start keeps its running session.
    providers.require_role(project, data, role)
    entry.update(state='restarting', session=session)
    engine.save(project.name, data)
    if live:
        ops.stop_session(session, project=project.name)
    relay.ensure_role(project, data, role)


def upgrade(project, *, apply=False, restart=False):
    """Refresh shipped instructions and ask live roles to reread them, keeping every record and session."""
    check_compatible(project)
    if not apply:
        return {**plan(project, engine.load(project.name)), 'apply': False}
    with relay.locked(project.name):
        return apply_locked(project, engine.load(project.name), restart=restart)


def apply_locked(project, data, *, restart=False):
    """The upgrade itself, under the project lock; every step is safe to repeat after a crash."""
    before = plan(project, data)
    record = data.get('upgrade')
    recovered = bool(record and record.get('state') == 'running')
    pending = [r for r, e in (record or {}).get('roles', {}).items() if e.get('state') in ('requested', 'restarting')]
    if before['instructions']['current'] and not recovered and not (restart and pending):
        return {**before, 'apply': True, 'changed': False}
    if recovered:
        record['to'] = before['instructions']['shipped']
        engine.event(data, 'role.upgrade-recovered', upgrade=record['id'], roles=sorted(record['roles']))
    elif not before['instructions']['current']:
        record = data['upgrade'] = {
            'id': uuid.uuid4().hex, 'state': 'running', 'agentop_version': before['agentop_version'],
            'from': before['instructions']['installed'], 'to': before['instructions']['shipped'],
            'started': time.time(), 'roles': {}}
        engine.save(project.name, data)
    role_instructions.write(project)
    for role in ROLE_NAMES:
        entry = record['roles'].get(role)
        if entry is None:
            if record['state'] != 'running':
                continue
            session, live = _live(data, role)
            entry = record['roles'][role] = {'state': 'requested', 'session': session}
            if not live:
                mark_refreshed(data, role, 'not running')
                continue
            engine.event(data, 'role.upgrade-requested', role=role, session=session, upgrade=record['id'],
                         to=record['to'])
        if entry['state'] == 'restarting' or restart and entry['state'] == 'requested':
            _restart(project, data, role, entry)
    record.setdefault('completed', time.time())
    record['state'] = 'completed'
    engine.save(project.name, data)
    return {**plan(project, data), 'apply': True, 'changed': True, 'recovered': recovered, 'upgrade': record['id']}


def check_restart_caller(project, data, here):
    """A role cannot restart the session the command runs in: the command would end with it."""
    if here and here[1] == project.name and any(
            data['roles'].get(r, {}).get('session') == here[0] for r in ROLE_NAMES):
        raise relay.Conflict('--restart-roles would restart the session running this command. '
                             'Run it from a terminal or another session')
