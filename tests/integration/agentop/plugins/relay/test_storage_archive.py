import hashlib
import json
import multiprocessing
import os
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path

import pytest

from agentop import jsonfile
from agentop.core import Projects
from agentop.plugins.relay import (
    archive,
    cli,
    engine,
    metrics,
    progress,
    relay,
    storage,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']


@pytest.fixture
def project(local):
    pilot(local, count=1)
    return Projects.find('pilot')


def populated(project, factor):
    data = relay.load(project.name)
    for i in range(1, 51 * factor + 1):
        wid = f'W{i}'
        artifact = f'results/P1_M1A1_{wid}.md'
        content = b'# Old result\r\n'
        data['workers'][wid] = {
            'id': wid, 'plan': 'P1', 'action': 'M1A1', 'coordinator': 'fox', 'session': f'test-{i}',
            'tool': 'codex', 'model': None, 'artifact': artifact,
            'status': 'open' if i == 1 else 'accepted', 'goal': 'Measure', 'acceptance': ['Evidence'],
            'brief': 'historical plan evidence · ' * 20, 'rounds': [{'round': 1, 'reported_at': i,
                'artifact': artifact, 'sha256': hashlib.sha256(content).hexdigest(), 'summary': 'First round'}],
        }
        engine.event(data, 'worker.report', worker=wid, round=1)
    for i in range(500 * factor):
        eid = f'effect-{i}'
        data['messages'][eid] = {'id': eid, 'state': 'sent', 'target': 'fox', 'body': 'transcript evidence ' * 25}
        engine.event(data, 'message.acknowledged', effect=eid, sequence=i, details={'unknown': True})
        data.setdefault('usage_v1', {}).setdefault('rows', {})[f'u{i}'] = {
            'id': f'u{i}', 'tool': 'codex', 'thread': f'worker-{i}', 'source': 'native',
            'request': str(i), 'covers_turn': False, 'account_scope': 'fixture', 'turn': None, 'aliases': [],
            'at': i, 'tokens': {'input': 6, 'cached': 2, 'output': 4, 'noncached': 8},
            'assignment': {'plan': 'P1', 'action': 'M1A1', 'role': 'worker', 'attempt': 'W1', 'round': 1},
            'unknown-row-key': [1, None, 'θ'],
        }
    data['usage_v1']['future'] = {'unrecognized': [True, False]}
    data['future-section'] = {'nested': {'z': 1, 'a': 'λ'}, 'not-a-default': None}
    relay.save(project.name, data)
    source = project.dir / data['workers']['W1']['artifact']
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(content)
    return data


def millis(run):
    times = []
    for _ in range(7):
        start = time.perf_counter()
        run()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


@pytest.mark.parametrize('factor', [1, 10])
def test_schema2_index_is_lossless_and_reports_write_floor(project, local, factor):
    before = populated(project, factor)
    name = project.name
    here = (before['roles']['fox']['session'], name)
    local.here.session = here[0]
    source = project.meta_dir / 'relay.json'
    old_bytes, old_mtime = source.read_bytes(), source.stat().st_mtime_ns
    history = engine.overview(project, before, here, history=True)
    report = metrics.new_report(project, before, current_role='fox')
    state = cli.status_of(project, here)
    cold = millis(lambda: cli.status_of(project, here))
    response = relay_command(local, 'rebuild-index')
    with closing(sqlite3.connect(project.meta_dir / storage.FILENAME)) as db:
        restored = storage.export(db)
        event = before['events'][-1]
        payload, = db.execute('SELECT payload FROM records WHERE event_id = ?', (event['id'],)).fetchone()
        assert json.loads(payload) == event
    assert before == restored
    assert storage.encode(before) == storage.encode(restored)
    assert 'budget_reservations' not in restored and restored['future-section'] == before['future-section']
    assert metrics.new_report(project, restored, current_role='fox') == report
    assert engine.overview(project, restored, here, history=True) == history
    assert relay_command(local, 'status', '--history') == history
    assert relay_command(local, 'metrics') == report
    assert cli.status_of(project, here) == state == storage.current(project, here)
    assert storage.current(project, ('external', name))['current_role'] is None
    assert storage.current(project, (here[0], 'other'))['current_role'] is None
    assert source.read_bytes() == old_bytes and source.stat().st_mtime_ns == old_mtime
    assert progress.read(name)['actions'][0]['results'][0]['problem'] is None
    warm = millis(lambda: cli.status_of(project, here))

    # Simulate the old CLI under the unchanged flock. New status must immediately ignore the old index.
    with relay.locked(name):
        engine.event(before, 'fixture.mutation')
        before['run_state'] = 'paused'
        jsonfile.write_json_atomic(source, before)
    assert storage.current(project, here) is None
    assert cli.status_of(project, here)['run_state'] == 'paused'
    print(f'{factor}x JSON per mutation={source.stat().st_size:,} B; index={response["index_bytes"]:,} B; '
          f'status JSON={cold:.2f} ms; indexed={warm:.2f} ms; events={len(before["events"])}; '
          f'effects={len(before["messages"])}; usage={len(before["usage_v1"]["rows"])}')


def crash_index(phase):
    project = Projects.find('pilot')
    fill = storage._fill
    replace = os.replace
    fsync = os.fsync

    def writing(db, *args):
        if phase == 'in-transaction':
            original = storage.records

            def truncated(data):
                yield next(iter(original(data)))
                os._exit(97)

            storage.records = truncated
        fill(db, *args)
        if phase == 'after-commit':
            os._exit(97)

    def replacing(source, destination, *args, **kwargs):
        replace(source, destination, *args, **kwargs)
        if phase == 'after-rename':
            os._exit(97)

    def syncing(fd):
        if phase == 'during-file-sync':
            os._exit(97)
        fsync(fd)

    storage._fill, os.replace, os.fsync = writing, replacing, syncing
    storage.rebuild(project)


@pytest.mark.parametrize('phase', ['in-transaction', 'after-commit', 'during-file-sync', 'after-rename'])
def test_index_crash_has_only_matching_or_fallback_status(project, phase):
    before = populated(project, 1)
    storage.rebuild(project)
    before['run_state'] = 'paused'
    with relay.locked(project.name):
        relay.save(project.name, before)
    source = project.meta_dir / 'relay.json'
    payload = source.read_bytes()
    child = multiprocessing.get_context('fork').Process(target=crash_index, args=(phase,))
    child.start()
    child.join(15)
    assert child.exitcode == 97
    found = storage.current(project, None)
    assert (found is not None) == (phase == 'after-rename')
    assert cli.status_of(project, None)['run_state'] == 'paused'
    assert source.read_bytes() == payload
    storage.rebuild(project)
    assert storage.current(project, None) == cli.status_of(project, None)


def write_events(worker):
    for i in range(12):
        with relay.locked('pilot'):
            data = relay.load('pilot')
            engine.event(data, 'test.concurrent', writer=worker, ordinal=i)
            relay.save('pilot', data)


def test_parallel_schema2_writers_and_index_rebuild(project):
    before = populated(project, 1)
    processes = [multiprocessing.get_context('fork').Process(target=write_events, args=(i,)) for i in range(3)]
    for process in processes:
        process.start()
    storage.rebuild(project)
    for process in processes:
        process.join(30)
        assert process.exitcode == 0
    after = relay.load('pilot')
    assert after['events'][:len(before['events'])] == before['events']
    stored = {(e['writer'], e['ordinal']) for e in after['events'][len(before['events']):]}
    assert stored == {(writer, i) for writer in range(3) for i in range(12)}
    storage.rebuild(project)
    with closing(sqlite3.connect(project.meta_dir / storage.FILENAME)) as db:
        assert storage.export(db) == after


def scratch_setup(project, monkeypatch):
    data = relay.load(project.name)
    for i in (1, 2):
        wid = f'W{i}'
        data['workers'][wid] = {'id': wid, 'plan': 'P1', 'artifact_layout': 1,
                                'status': 'open' if i == 2 else 'accepted'}
        (project.dir / f'results/P1/{wid}/scratch').mkdir(parents=True)
    monkeypatch.setattr(relay.Session, 'list_all', dict)
    return data, project.dir / 'results/P1/W1/scratch', project.dir / 'results/P1/W2/scratch'


def tree_state(base):
    return {p.relative_to(base): (p.lstat().st_mtime_ns, p.read_bytes() if not p.is_symlink() and p.is_file() else None)
            for p in base.rglob('*')}


def test_archive_dry_run_refs_unknown_and_active(project, local, monkeypatch):
    data, closed, active = scratch_setup(project, monkeypatch)
    (closed / 'free.bin').write_bytes(b'\0\xff\r\n')
    (closed / 'referenced.bin').write_bytes(b'referenced')
    (active / 'pending.bin').write_bytes(b'active')
    (closed / 'link.bin').symlink_to(closed / 'free.bin')
    (closed / 'nested').mkdir()
    (closed.parent / 'report.md').write_bytes(b'out of scope')
    data['future'] = {'ref': f'file://{closed / "referenced.bin"}'}
    relay.save(project.name, data)
    snapshot = tree_state(project.dir)
    dry = relay_command(local, 'gc')
    assert dry == relay_command(local, 'gc', '--dry-run')
    assert tree_state(project.dir) == snapshot
    assert [Path(e['path']).name for e in dry['manifest']['entries']] == ['free.bin']
    assert {Path(e['path']).name: e['reason'] for e in dry['kept']} == {
        'pending.bin': 'active Worker', 'referenced.bin': 'referenced', 'link.bin': 'unsafe or changed',
        'nested': 'unsafe or changed',
    }
    path = closed / 'free.bin'
    mtime = path.stat().st_mtime_ns
    manifest = local.root / 'gc.json'
    manifest.write_text(json.dumps(dry))
    assert relay_command(local, 'gc', '--apply', str(manifest))['archived'] == 1
    assert not path.exists() and (closed / 'referenced.bin').exists() and (active / 'pending.bin').exists()
    assert relay_command(local, 'gc', '--restore', dry['sha256'])['restored'] == 1
    assert path.read_bytes() == b'\0\xff\r\n' and path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize('reason', ['active', 'referenced', 'unknown', 'changed', 'symlink', 'hardlink'])
def test_gc_refuses_objects_that_changed_after_dry_run(project, monkeypatch, reason):
    data, closed, _ = scratch_setup(project, monkeypatch)
    target = closed / 'candidate'
    target.write_bytes(b'original')
    dry = archive.dry_run(project, data)
    assert len(dry['manifest']['entries']) == 1
    if reason == 'active':
        data['workers']['W1']['status'] = 'open'
    elif reason == 'referenced':
        data['future'] = {'path': str(target)}
    elif reason == 'unknown':
        del data['workers']['W1']['artifact_layout']
    elif reason == 'changed':
        target.write_bytes(b'modified')
    elif reason == 'hardlink':
        os.link(target, closed.parent / 'another')
    else:
        target.unlink()
        target.symlink_to(closed.parent / 'other')
    with pytest.raises(relay.Conflict):
        archive.collect(project, data, dry)
    assert os.path.lexists(target)


def crash_archive(document, restore_id):
    project = Projects.find('pilot')
    relay.Session.list_all = dict
    original = archive.move

    def interrupted(source, name, target, destination):
        original(source, name, target, destination)
        if name == 'a' or restore_id and name == '0.file':
            os._exit(95)

    archive.move = interrupted
    with relay.locked(project.name):
        archive.collect(project, relay.load(project.name), document, restore_id=restore_id)


@pytest.mark.parametrize('rollback', [False, True])
def test_interrupted_archive_and_restore_are_retryable(project, monkeypatch, rollback):
    data, closed, _ = scratch_setup(project, monkeypatch)
    (closed / 'a').write_bytes(b'a\0\r')
    (closed / 'b').write_bytes(b'b\xff')
    relay.save(project.name, data)
    dry = archive.dry_run(project, data)
    ctx = multiprocessing.get_context('fork')
    apply = ctx.Process(target=crash_archive, args=(dry, None))
    apply.start()
    apply.join(15)
    assert apply.exitcode == 95 and not (closed / 'a').exists() and (closed / 'b').exists()
    if not rollback:
        assert archive.collect(project, data, dry)['archived'] == 2
        assert not (closed / 'b').exists()
    restore = ctx.Process(target=crash_archive, args=(None, dry['sha256']))
    restore.start()
    restore.join(15)
    assert restore.exitcode == 95
    assert archive.collect(project, data, None, restore_id=dry['sha256'])['restored'] == 2
    assert (closed / 'a').read_bytes() == b'a\0\r' and (closed / 'b').read_bytes() == b'b\xff'


def crash_authority(phase):
    replace = os.replace
    fsync = os.fsync

    def replacing(source, destination, *args, **kwargs):
        if phase == 'before-rename':
            os._exit(96)
        replace(source, destination, *args, **kwargs)

    def syncing(fd):
        if phase == ('directory-sync' if Path(f'/proc/self/fd/{fd}').is_dir() else 'file-sync'):
            os._exit(96)
        fsync(fd)

    os.replace, os.fsync = replacing, syncing
    with relay.locked('pilot'):
        data = relay.load('pilot')
        data['run_state'] = 'paused'
        engine.event(data, 'test.atomic')
        relay.save('pilot', data)


@pytest.mark.parametrize('phase', ['file-sync', 'before-rename', 'directory-sync'])
def test_authoritative_snapshot_restart_uses_old_or_new_revision(project, phase):
    before = populated(project, 1)
    storage.rebuild(project)
    child = multiprocessing.get_context('fork').Process(target=crash_authority, args=(phase,))
    child.start()
    child.join(15)
    assert child.exitcode == 96
    with relay.locked(project.name):
        after = relay.load(project.name)
    if phase == 'directory-sync':
        assert after['run_state'] == 'paused'
        assert after['events'][:-1] == before['events']
        assert after['events'][-1]['kind'] == 'test.atomic'
        assert storage.current(project, None) is None
    else:
        assert after == before
        assert storage.current(project, None) is not None
    assert cli.status_of(project, None)['run_state'] == after['run_state']


def test_old_and_new_worker_reports_keep_their_paths(project, local):
    local.here.session = relay.load(project.name)['roles']['fox']['session']
    current = relay_command(local, 'fox', 'execute', 'M1A1', '--tool', 'codex', '--brief', 'Produce evidence')
    first = Path(current['artifact'])
    assert first.parent == Path('results/P1/W1')
    data = relay.load(project.name)
    worker = data['workers'][current['worker']]
    content = b'new artifact\0\xff\r\n'
    (project.dir / first).write_bytes(content)
    engine.report(project, data, worker['session'], 'Reviewed')
    saved = worker['rounds'][0]
    assert Path(saved['artifact']).parent == first.parent
    assert (project.dir / saved['artifact']).read_bytes() == content
    assert saved['sha256'] == hashlib.sha256(content).hexdigest()

    worker['artifact'] = 'results/P1_M1A1_W1.md'
    worker.pop('artifact_layout')
    worker['rounds'].append({'round': 2})
    (project.dir / worker['artifact']).write_bytes(b'legacy artifact\r\n')
    engine.report(project, data, worker['session'], 'Reviewed legacy')
    legacy = worker['rounds'][1]
    assert legacy['artifact'] == 'results/P1_M1A1_W1_round2.md'
    assert (project.dir / legacy['artifact']).read_bytes() == b'legacy artifact\r\n'
    assert legacy['sha256'] == hashlib.sha256(b'legacy artifact\r\n').hexdigest()


def test_corrupt_disposable_index_falls_back(project):
    before = cli.status_of(project, None)
    storage.rebuild(project)
    (project.meta_dir / storage.FILENAME).write_bytes(b'incomplete file')
    assert storage.current(project, None) is None
    assert cli.status_of(project, None) == before
    storage.rebuild(project)
    assert storage.current(project, None) == before


def test_manifest_checksum_and_restore_collision(project, monkeypatch):
    data, closed, _ = scratch_setup(project, monkeypatch)
    target = closed / 'a'
    target.write_bytes(b'original')
    dry = archive.dry_run(project, data)
    invalid = {**dry, 'sha256': '0' * 64}
    with pytest.raises(relay.Conflict, match='checksum'):
        archive.collect(project, data, invalid)
    assert target.read_bytes() == b'original'
    archive.collect(project, data, dry)
    target.write_bytes(b'new file at the original path')
    with pytest.raises(relay.Conflict, match='changed'):
        archive.collect(project, data, None, restore_id=dry['sha256'])
    assert target.read_bytes() == b'new file at the original path'
    target.rename(target.with_name('new'))
    archive.collect(project, data, None, restore_id=dry['sha256'])
    assert target.read_bytes() == b'original'
