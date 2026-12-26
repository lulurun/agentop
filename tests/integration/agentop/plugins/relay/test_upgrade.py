import io
import json
import os
import sys
from pathlib import Path

import pytest

from agentop.core import Projects
from agentop.plugins.relay import (
    delivery,
    errors,
    records,
    schema,
    store,
    upgrade,
)
from agentop.plugins.relay import role_instructions as instructions
from agentop.plugins.relay.names import ROLE_NAMES
from tests.support.relay import local, pilot, relay_command, snapshot

__all__ = ['local']

LEGACY_BYTES = {
    '.project/tasks.json': b'{"tasks": [{"id": 1, "title": "unterminated\x00\xff',
    '.project/events.jsonl': b'{"kind": "started"}\nnot json at all\n{"kind": "stopped"\n',
    '.project/pursuit.lock': b'',
    '.project/sessions.json.migrated': b'{"sessions": {"old": {"cwd": "/tmp"}}}\n',
    'track/tasks.jsonl': b'{"id": "T1"}\r\n\r\ngarbage\xfe\n',
}
UNKNOWN = '.project/owner-notes.bin'


def running(local):
    """A live project: running roles, an open Worker, queued and sent messages and a pending question."""
    p = pilot(local, count=2)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Do the work', '--tool', 'codex')
    delivery.tick('pilot')
    question = relay_command(local, 'fox', 'confirm', '--question', 'Continue?', '--recommend', 'Yes')
    with store.locked('pilot'):
        data = store.load('pilot')
        records.queue(data, 'fox', 'Queued instruction kept across the upgrade', plan=data['current_plan'])
        store.save('pilot', data)
    for path, content in LEGACY_BYTES.items():
        (p.folder / path).parent.mkdir(exist_ok=True)
        (p.folder / path).write_bytes(content)
        os.utime(p.folder / path, ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_789))
    (p.folder / UNKNOWN).write_bytes(b'\x00owner data')
    local.here.session = None
    p.question = question['id']
    return p


def ship_new_instructions(monkeypatch):
    monkeypatch.setattr(instructions, 'RULES', instructions.RULES + '\nA newly shipped rule.\n')


def without(data, *keys):
    data = {k: v for k, v in data.items() if k not in keys}
    return data


def upgrade_events(data):
    return [e for e in data['events'] if e['kind'].startswith('role.upgrade')]


def test_in_place_upgrade_preserves_roles_and_records(local, monkeypatch):
    p = running(local)
    before = store.load('pilot')
    status_before = relay_command(local, 'status', '--project', 'pilot')
    files_before = snapshot(p.folder)
    live, launches = dict(local.live), list(local.launches)

    ship_new_instructions(monkeypatch)
    plan = relay_command(local, 'upgrade', '--project', 'pilot')
    assert plan['apply'] is False and plan['instructions']['current'] is False
    assert plan['state_schema'] == 2 and 'migrate-storage' in plan['storage']
    assert snapshot(p.folder) == files_before

    result = relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert result['changed'] is True and result['instructions']['current'] is True
    after = store.load('pilot')
    assert after['run_state'] == before['run_state'] == 'running'
    assert without(after, 'events', 'upgrade') == without(before, 'events')
    assert after['events'][:len(before['events'])] == before['events']
    added = after['events'][len(before['events']):]
    assert [(e['kind'], e['role']) for e in added] == [('role.upgrade-requested', 'paxton'),
                                                       ('role.upgrade-requested', 'fox')]
    assert after['upgrade']['state'] == 'completed'
    assert {r: e['state'] for r, e in after['upgrade']['roles'].items()} == {'paxton': 'requested', 'fox': 'requested'}
    assert local.live == live and local.launches == launches and not local.stops
    assert 'A newly shipped rule.' in (p.folder / 'AGENTS.md').read_text()
    status_after = relay_command(local, 'status', '--project', 'pilot')
    assert without(status_after, 'events', 'history') == without(status_before, 'events', 'history')
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content

    # Idempotent: a second apply changes nothing.
    head = (p.folder / '.project/relay.json').read_bytes()
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply')['changed'] is False
    assert (p.folder / '.project/relay.json').read_bytes() == head

    # Fox's next command shows it is working under the new instructions.
    local.here.session = p.fox
    relay_command(local, 'fox', 'confirm', '--question', 'Next?', '--recommend', 'Go on')
    local.here.session = None
    roles = store.load('pilot')['upgrade']['roles']
    assert roles['fox']['state'] == 'completed' and roles['fox']['via'] == 'next command'
    assert roles['paxton']['state'] == 'requested'

    final = store.load('pilot')
    assert final['questions'][p.question] == before['questions'][p.question]
    assert final['workers'] == before['workers'] and final['roles'] == before['roles']
    assert final['plans'] == before['plans'] and final['run_state'] == 'running'
    assert all(final['messages'][m] == before['messages'][m] for m in before['messages'])


def test_future_schema_is_refused_without_mutation(local):
    p = running(local)
    path = p.folder / '.project/relay.json'
    data = json.loads(path.read_text())
    data['schema_version'] = 4
    path.write_text(json.dumps(data))
    before = snapshot(p.folder)
    for args in (('upgrade', '--apply'), ('upgrade',)):
        refused = relay_command(local, *args, '--project', 'pilot', code=3)
        assert 'newer agentop' in refused.err and 'nothing was changed' in refused.err
    assert snapshot(p.folder) == before


@pytest.mark.parametrize('legacy', [{'roles': {}, 'approved_revision': None, 'executing_revision': None},
                                    {'schema_version': 1, 'roles': {}}])
def test_pre_schema2_retirement_contract_is_unchanged(local, legacy):
    p = running(local)
    path = p.folder / '.project/relay.json'
    path.write_text(json.dumps(legacy))
    before = snapshot(p.folder)
    with pytest.raises(errors.UnsupportedState) as expected:
        schema.check_schema(legacy)
    for args in (('upgrade', '--apply'), ('status',)):
        refused = relay_command(local, *args, '--project', 'pilot', code=3)
        assert refused.err.strip() == f'Error: {expected.value}'
    assert 'expected 2). The file was left unchanged.' in str(expected.value)
    assert snapshot(p.folder) == before


class Crash(Exception):
    pass


@pytest.mark.parametrize('phase', ['after-checkpoint', 'mid-instructions', 'between-roles', 'before-final-save'])
def test_mid_upgrade_interruption_retries_to_the_same_result(local, monkeypatch, phase):
    p = running(local)
    before = store.load('pilot')
    ship_new_instructions(monkeypatch)
    with monkeypatch.context() as patch:
        if phase == 'after-checkpoint':
            patch.setattr(instructions, 'write', lambda project: (_ for _ in ()).throw(Crash()))
        elif phase == 'mid-instructions':
            real, calls = instructions._write, []

            def flaky(path, text):
                calls.append(path)
                if len(calls) == 3:
                    raise Crash()
                real(path, text)
            patch.setattr(instructions, '_write', flaky)
        elif phase == 'between-roles':
            real_event = records.event

            def event(data, kind, **fields):
                if kind == 'role.upgrade-requested' and fields['role'] == 'fox':
                    raise Crash()
                return real_event(data, kind, **fields)
            patch.setattr(records, 'event', event)
        else:
            real_save = store.save

            def save(name, data):
                if data.get('upgrade', {}).get('state') == 'completed':
                    raise Crash()
                real_save(name, data)
            patch.setattr(store, 'save', save)
        with pytest.raises(Crash):
            upgrade.upgrade(Projects.find('pilot'), apply=True)
    interrupted = store.load('pilot')
    assert interrupted['upgrade']['state'] == 'running'
    assert without(interrupted, 'events', 'upgrade') == without(before, 'events')

    result = relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert result['recovered'] is True and result['instructions']['current'] is True
    after = store.load('pilot')
    kinds = [(e['kind'], e.get('role')) for e in upgrade_events(after)]
    assert kinds == [('role.upgrade-recovered', None), ('role.upgrade-requested', 'paxton'),
                     ('role.upgrade-requested', 'fox')]
    assert after['upgrade']['state'] == 'completed'
    assert without(after, 'events', 'upgrade') == without(before, 'events')
    for filename, text in instructions.bundle().items():
        assert (p.folder / filename).read_text() == text
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply')['changed'] is False
    assert not local.stops


def typed(monkeypatch, text):
    stream = io.StringIO(text + '\n')
    stream.isatty = lambda: True
    monkeypatch.setattr(sys, 'stdin', stream)


def test_role_restart_resumes_conversations_and_never_restarts_its_caller(local, monkeypatch):
    p = running(local)
    before = store.load('pilot')
    ship_new_instructions(monkeypatch)
    # Consistency, not a role gate: the command would end with the session it runs in.
    local.here.session = p.fox
    refused = relay_command(local, 'upgrade', '--apply', '--restart-roles', code=3)
    assert 'would restart the session running this command' in refused.err
    assert store.load('pilot') == before and not local.stops
    local.here.session = None
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    conversations = {r: local.conversations[before['roles'][r]['session']] for r in ROLE_NAMES}
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply', '--restart-roles')
    after = store.load('pilot')
    assert sorted(local.stops) == sorted(before['roles'][r]['session'] for r in ROLE_NAMES)
    resumed = {launch.role.lower(): launch.resumed for launch in local.launches[-2:]}
    assert resumed == conversations
    assert {r: (e['state'], e['via']) for r, e in after['upgrade']['roles'].items()} == {
        'paxton': ('completed', 'new session'), 'fox': ('completed', 'new session')}
    assert after['workers'] == before['workers'] and after['questions'] == before['questions']
    assert all(after['messages'][m] == before['messages'][m] for m in before['messages'])
    assert after['run_state'] == 'running'
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply', '--restart-roles')['changed'] is False
    assert Path(p.folder / 'AGENTS.md').read_text() == instructions.bundle()['AGENTS.md']


def test_schema3_storage_upgrades_in_place(local, monkeypatch):
    p = running(local)
    relay_command(local, 'migrate-storage', '--project', 'pilot', '--apply')
    before = store.load('pilot')
    ship_new_instructions(monkeypatch)
    plan = relay_command(local, 'upgrade', '--project', 'pilot')
    assert plan['state_schema'] == 3 and plan['storage'] == 'schema-3 journal'
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    after = store.load('pilot')
    assert json.loads((p.folder / '.project/relay.json').read_text())['schema_version'] == 3
    assert without(after, 'events', 'upgrade') == without(before, 'events')
    assert [e['kind'] for e in upgrade_events(after)] == [
        'role.upgrade-requested', 'role.upgrade-requested']
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content
