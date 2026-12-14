import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentop.core import Projects
from agentop.plugins.relay import archive, delivery, engine, relay, upgrade
from agentop.plugins.relay import role_instructions as instructions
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
    with relay.locked('pilot'):
        data = engine.load('pilot')
        engine.queue(data, 'fox', 'Queued instruction kept across the upgrade', plan=data['current_plan'])
        engine.save('pilot', data)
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


def stat_of(path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns


def upgrade_events(data):
    return [e for e in data['events'] if e['kind'].startswith(('role.upgrade', 'archive.'))]


def test_in_place_upgrade_preserves_roles_and_legacy_archive_is_reversible(local, monkeypatch):
    p = running(local)
    before = engine.load('pilot')
    status_before = relay_command(local, 'status', '--project', 'pilot')
    files_before = snapshot(p.folder)
    live, launches = dict(local.live), list(local.launches)

    ship_new_instructions(monkeypatch)
    plan = relay_command(local, 'upgrade', '--project', 'pilot')
    assert plan['apply'] is False and plan['instructions']['current'] is False
    assert plan['state_schema'] == 2 and 'migrate-storage' in plan['storage']
    assert sorted(plan['legacy']) == sorted(LEGACY_BYTES)
    assert snapshot(p.folder) == files_before

    result = relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert result['changed'] is True and result['instructions']['current'] is True
    after = engine.load('pilot')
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
    roles = engine.load('pilot')['upgrade']['roles']
    assert roles['fox']['state'] == 'completed' and roles['fox']['via'] == 'next command'
    assert roles['paxton']['state'] == 'requested'

    # Legacy archive: dry-run, apply twice, restore twice.
    stats = {path: stat_of(p.folder / path) for path in LEGACY_BYTES}
    unknown = (p.folder / UNKNOWN).read_bytes(), stat_of(p.folder / UNKNOWN)
    dry = relay_command(local, 'archive-legacy', '--project', 'pilot')
    entries = {e['path']: e for e in dry['manifest']['entries']}
    assert set(entries) == set(LEGACY_BYTES)
    for path, content in LEGACY_BYTES.items():
        assert entries[path]['sha256'] == hashlib.sha256(content).hexdigest()
        assert entries[path]['size'] == len(content) and entries[path]['mtime_ns'] == stats[path][1]
        assert entries[path]['purpose']
    kept = {k['path']: k['reason'] for k in dry['kept']}
    assert kept[UNKNOWN] == 'unknown' and kept['.project/relay.json'] == 'required'
    assert kept['.project/project.json'] == 'required'
    assert all((p.folder / path).read_bytes() == content for path, content in LEGACY_BYTES.items())

    applied = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    assert applied['archived'] == len(LEGACY_BYTES)
    folder = p.folder.joinpath(*upgrade.ROOT, applied['archive'])
    manifest = json.loads((folder / 'manifest.json').read_text())
    for index, entry in enumerate(manifest['manifest']['entries']):
        stored = (folder / f'{index}.file').read_bytes()
        assert stored == LEGACY_BYTES[entry['path']]
        assert hashlib.sha256(stored).hexdigest() == entry['sha256']
        assert not (p.folder / entry['path']).exists()
    events = upgrade_events(engine.load('pilot'))
    assert events[-1]['kind'] == 'archive.created' and events[-1]['archive'] == applied['archive']

    again = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    assert again['archived'] == 0 and again['resumed'] == []
    assert upgrade_events(engine.load('pilot')) == events

    restored = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', applied['archive'])
    assert restored['restored'] == len(LEGACY_BYTES)
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content
        assert stat_of(p.folder / path) == stats[path]
    events = upgrade_events(engine.load('pilot'))
    assert events[-1]['kind'] == 'archive.restored'
    twice = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', applied['archive'])
    assert twice['restored'] == 0 and twice['already_restored'] is True
    assert upgrade_events(engine.load('pilot')) == events
    assert ((p.folder / UNKNOWN).read_bytes(), stat_of(p.folder / UNKNOWN)) == unknown

    final = engine.load('pilot')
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
    for args in (('upgrade', '--apply'), ('upgrade',), ('archive-legacy', '--apply')):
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
    with pytest.raises(relay.UnsupportedState) as expected:
        relay.check_schema(legacy)
    for args in (('upgrade', '--apply'), ('archive-legacy', '--apply'), ('status',)):
        refused = relay_command(local, *args, '--project', 'pilot', code=3)
        assert refused.err.strip() == f'Error: {expected.value}'
    assert 'expected 2). The file was left unchanged.' in str(expected.value)
    assert snapshot(p.folder) == before


class Crash(Exception):
    pass


@pytest.mark.parametrize('phase', ['after-checkpoint', 'mid-instructions', 'between-roles', 'before-final-save'])
def test_mid_upgrade_interruption_retries_to_the_same_result(local, monkeypatch, phase):
    p = running(local)
    before = engine.load('pilot')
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
            real_event = engine.event

            def event(data, kind, **fields):
                if kind == 'role.upgrade-requested' and fields['role'] == 'fox':
                    raise Crash()
                return real_event(data, kind, **fields)
            patch.setattr(engine, 'event', event)
        else:
            real_save = engine.save

            def save(name, data):
                if data.get('upgrade', {}).get('state') == 'completed':
                    raise Crash()
                real_save(name, data)
            patch.setattr(engine, 'save', save)
        with pytest.raises(Crash):
            upgrade.upgrade(Projects.find('pilot'), apply=True)
    interrupted = engine.load('pilot')
    assert interrupted['upgrade']['state'] == 'running'
    assert without(interrupted, 'events', 'upgrade') == without(before, 'events')

    result = relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert result['recovered'] is True and result['instructions']['current'] is True
    after = engine.load('pilot')
    kinds = [(e['kind'], e.get('role')) for e in upgrade_events(after)]
    assert kinds == [('role.upgrade-recovered', None), ('role.upgrade-requested', 'paxton'),
                     ('role.upgrade-requested', 'fox')]
    assert after['upgrade']['state'] == 'completed'
    assert without(after, 'events', 'upgrade') == without(before, 'events')
    for filename, text in instructions.bundle().items():
        assert (p.folder / filename).read_text() == text
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply')['changed'] is False
    assert not local.stops


@pytest.mark.parametrize('crash_at', [0, 2, 4])
def test_interrupted_archive_and_restore_converge(local, monkeypatch, crash_at):
    p = running(local)
    project = Projects.find('pilot')
    real, moves = archive._transfer, []

    def flaky(*args, **kwargs):
        moves.append(args[1])
        if len(moves) == crash_at + 1:
            raise Crash()
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive, '_transfer', flaky)
        with pytest.raises(Crash):
            upgrade.archive_legacy(project, apply=True)
    assert not upgrade_events(engine.load('pilot'))
    retried = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    archive_id, = upgrade._archives(project)
    assert retried['resumed'] == [archive_id] and retried['archived'] == 0
    assert all(not (p.folder / path).exists() for path in LEGACY_BYTES)
    created = upgrade_events(engine.load('pilot'))
    assert [(e['kind'], e.get('recovered')) for e in created] == [('archive.created', True)]

    moves.clear()
    with monkeypatch.context() as patch:
        patch.setattr(archive, '_transfer', flaky)
        with pytest.raises(Crash):
            upgrade.restore_legacy(project, archive_id)
    blocked = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply', code=3)
    assert 'interrupted' in blocked.err
    relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', archive_id)
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content
    assert [e['kind'] for e in upgrade_events(engine.load('pilot'))] == ['archive.created', 'archive.restored']


def test_restore_refuses_collisions_and_changed_archived_bytes(local):
    p = running(local)
    archive_id = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')['archive']
    folder = p.folder.joinpath(*upgrade.ROOT, archive_id)
    (p.folder / '.project/tasks.json').write_bytes(b'new file in the way')
    before = snapshot(p.folder)
    refused = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', archive_id, code=3)
    assert 'collision' in refused.err
    assert snapshot(p.folder) == before
    (p.folder / '.project/tasks.json').unlink()
    index = next(i for i, e in enumerate(json.loads((folder / 'manifest.json').read_text())['manifest']['entries'])
                 if e['path'] == '.project/events.jsonl')
    (folder / f'{index}.file').write_bytes(b'tampered')
    before = snapshot(p.folder)
    refused = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', archive_id, code=3)
    assert 'changed since manifest' in refused.err
    assert snapshot(p.folder) == before
    missing = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', 'f' * 64, code=3)
    assert 'No legacy archive' in missing.err


def test_live_locks_references_symlinks_and_unknown_files_stay_in_place(local):
    p = running(local)
    lock = p.folder / '.project/pursuit.lock'
    holder = subprocess.Popen([sys.executable, '-c', (
        'import fcntl, sys, time\n'
        f'f = open({str(lock)!r}, "a")\n'
        'fcntl.flock(f, fcntl.LOCK_EX)\n'
        'print("held", flush=True)\n'
        'time.sleep(60)\n')], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == 'held'
        with relay.locked('pilot'):
            data = engine.load('pilot')
            engine.event(data, 'fixture.note', evidence='.project/events.jsonl')
            engine.save('pilot', data)
        target = p.folder / 'track/tasks.jsonl'
        target.rename(p.folder / 'track/real-tasks.jsonl')
        target.symlink_to('real-tasks.jsonl')
        result = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    finally:
        holder.kill()
        holder.wait()
    kept = {k['path']: k['reason'] for k in result['kept']}
    assert kept['.project/pursuit.lock'].startswith('held by live process') and str(holder.pid) in kept['.project/pursuit.lock']
    assert kept['.project/events.jsonl'] == 'referenced by Relay records'
    assert kept['track/tasks.jsonl'].startswith('symlink')
    assert kept[UNKNOWN] == 'unknown'
    assert result['archived'] == 2
    assert lock.read_bytes() == b'' and target.is_symlink()
    assert (p.folder / '.project/events.jsonl').read_bytes() == LEGACY_BYTES['.project/events.jsonl']
    assert not (p.folder / '.project/tasks.json').exists()


def typed(monkeypatch, text):
    stream = io.StringIO(text + '\n')
    stream.isatty = lambda: True
    monkeypatch.setattr(sys, 'stdin', stream)


def test_role_restart_needs_the_owner_and_resumes_conversations(local, monkeypatch):
    p = running(local)
    before = engine.load('pilot')
    ship_new_instructions(monkeypatch)
    local.here.session = p.fox
    refused = relay_command(local, 'upgrade', '--apply', '--restart-roles', code=3)
    assert 'Only the owner' in refused.err
    assert engine.load('pilot') == before and not local.stops
    local.here.session = None
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    conversations = {r: local.conversations[before['roles'][r]['session']] for r in relay.ROLE_NAMES}
    typed(monkeypatch, 'wrong')
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply', '--restart-roles', code=3)
    assert not local.stops
    typed(monkeypatch, 'pilot')
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply', '--restart-roles')
    after = engine.load('pilot')
    assert sorted(local.stops) == sorted(before['roles'][r]['session'] for r in relay.ROLE_NAMES)
    resumed = {launch.role.lower(): launch.resumed for launch in local.launches[-2:]}
    assert resumed == conversations
    assert {r: (e['state'], e['via']) for r, e in after['upgrade']['roles'].items()} == {
        'paxton': ('completed', 'new session'), 'fox': ('completed', 'new session')}
    assert after['workers'] == before['workers'] and after['questions'] == before['questions']
    assert all(after['messages'][m] == before['messages'][m] for m in before['messages'])
    assert after['run_state'] == 'running'
    typed(monkeypatch, 'pilot')
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply', '--restart-roles')['changed'] is False
    assert Path(p.folder / 'AGENTS.md').read_text() == instructions.bundle()['AGENTS.md']


def test_schema3_storage_upgrades_and_archives_in_place(local, monkeypatch):
    p = running(local)
    relay_command(local, 'migrate-storage', '--project', 'pilot', '--apply')
    before = engine.load('pilot')
    ship_new_instructions(monkeypatch)
    plan = relay_command(local, 'upgrade', '--project', 'pilot')
    assert plan['state_schema'] == 3 and plan['storage'] == 'schema-3 journal'
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    archive_id = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')['archive']
    relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', archive_id)
    after = engine.load('pilot')
    assert json.loads((p.folder / '.project/relay.json').read_text())['schema_version'] == 3
    assert without(after, 'events', 'upgrade') == without(before, 'events')
    assert [e['kind'] for e in upgrade_events(after)] == [
        'role.upgrade-requested', 'role.upgrade-requested', 'archive.created', 'archive.restored']
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content
