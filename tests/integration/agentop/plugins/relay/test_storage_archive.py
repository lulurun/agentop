import errno
import hashlib
import json
import multiprocessing
import os
import sqlite3
import stat
import statistics
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentop import jsonfile, ops
from agentop.core import Projects
from agentop.plugins.relay import (
    account,
    archive,
    cli,
    delivery,
    engine,
    errors,
    journal,
    metrics,
    migration,
    progress,
    records,
    relay,
    schema,
    status,
    storage,
    store,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']


@pytest.fixture
def project(local):
    pilot(local, count=1)
    return Projects.find('pilot')


def populated(project, factor):
    data = store.load(project.name)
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
        records.event(data, 'worker.report', worker=wid, round=1)
    for i in range(500 * factor):
        eid = f'effect-{i}'
        data['messages'][eid] = {'id': eid, 'state': 'sent', 'target': 'fox', 'body': 'transcript evidence ' * 25}
        records.event(data, 'message.acknowledged', effect=eid, sequence=i, details={'unknown': True})
        data.setdefault('usage_v1', {}).setdefault('rows', {})[f'u{i}'] = {
            'id': f'u{i}', 'tool': 'codex', 'thread': f'worker-{i}', 'source': 'rollout',
            'request': str(i), 'account_scope': 'fixture', 'turn': None,
            'at': i, 'tokens': {'input': 6, 'cached': 2, 'output': 4, 'noncached': 8},
            'assignment': {'plan': 'P1', 'action': 'M1A1', 'role': 'worker', 'attempt': 'W1', 'round': 1},
            'unknown-row-key': [1, None, 'θ'],
        }
    data['usage_v1']['future'] = {'unrecognized': [True, False]}
    data['future-section'] = {'nested': {'z': 1, 'a': 'λ'}, 'not-a-default': None}
    store.save(project.name, data)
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
    history = status.with_recovery(account.overview(project, before, here, history=True), before)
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
    assert journal.encode(before) == journal.encode(restored)
    assert 'budget_reservations' not in restored and restored['future-section'] == before['future-section']
    assert metrics.new_report(project, restored, current_role='fox') == report
    assert status.with_recovery(account.overview(project, restored, here, history=True), restored) == history
    assert relay_command(local, 'status', '--history') == history
    assert relay_command(local, 'metrics') == report
    assert cli.status_of(project, here) == state == storage.current(project, here)
    assert storage.current(project, ('external', name))['current_role'] is None
    assert storage.current(project, (here[0], 'other'))['current_role'] is None
    assert source.read_bytes() == old_bytes and source.stat().st_mtime_ns == old_mtime
    assert progress.read(name)['actions'][0]['results'][0]['problem'] is None
    warm = millis(lambda: cli.status_of(project, here))

    # Simulate the old CLI under the unchanged flock. New status must immediately ignore the old index.
    with store.locked(name):
        records.event(before, 'fixture.mutation')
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
    with store.locked(project.name):
        store.save(project.name, before)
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
        with store.locked('pilot'):
            data = store.load('pilot')
            records.event(data, 'test.concurrent', writer=worker, ordinal=i)
            store.save('pilot', data)


def test_parallel_schema2_writers_and_index_rebuild(project):
    before = populated(project, 1)
    processes = [multiprocessing.get_context('fork').Process(target=write_events, args=(i,)) for i in range(3)]
    for process in processes:
        process.start()
    storage.rebuild(project)
    for process in processes:
        process.join(30)
        assert process.exitcode == 0
    after = store.load('pilot')
    assert after['events'][:len(before['events'])] == before['events']
    stored = {(e['writer'], e['ordinal']) for e in after['events'][len(before['events']):]}
    assert stored == {(writer, i) for writer in range(3) for i in range(12)}
    storage.rebuild(project)
    with closing(sqlite3.connect(project.meta_dir / storage.FILENAME)) as db:
        assert storage.export(db) == after


def scratch_setup(project, monkeypatch):
    data = store.load(project.name)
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
    store.save(project.name, data)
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
    with pytest.raises(errors.Conflict):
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
    with store.locked(project.name):
        archive.collect(project, store.load(project.name), document, restore_id=restore_id)


@pytest.mark.parametrize('rollback', [False, True])
def test_interrupted_archive_and_restore_are_retryable(project, monkeypatch, rollback):
    data, closed, _ = scratch_setup(project, monkeypatch)
    (closed / 'a').write_bytes(b'a\0\r')
    (closed / 'b').write_bytes(b'b\xff')
    store.save(project.name, data)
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
        if phase == ('directory-sync' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file-sync'):
            os._exit(96)
        fsync(fd)

    os.replace, os.fsync = replacing, syncing
    with store.locked('pilot'):
        data = store.load('pilot')
        data['run_state'] = 'paused'
        records.event(data, 'test.atomic')
        store.save('pilot', data)


@pytest.mark.parametrize('phase', ['file-sync', 'before-rename', 'directory-sync'])
def test_authoritative_snapshot_restart_uses_old_or_new_revision(project, phase):
    before = populated(project, 1)
    storage.rebuild(project)
    child = multiprocessing.get_context('fork').Process(target=crash_authority, args=(phase,))
    child.start()
    child.join(15)
    assert child.exitcode == 96
    with store.locked(project.name):
        after = store.load(project.name)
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
    local.here.session = store.load(project.name)['roles']['fox']['session']
    current = relay_command(local, 'fox', 'execute', 'M1A1', '--tool', 'codex', '--brief', 'Produce evidence')
    first = Path(current['artifact'])
    assert first.parent == Path('results/P1/W1')
    data = store.load(project.name)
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
    with pytest.raises(errors.Conflict, match='checksum'):
        archive.collect(project, data, invalid)
    assert target.read_bytes() == b'original'
    archive.collect(project, data, dry)
    target.write_bytes(b'new file at the original path')
    with pytest.raises(errors.Conflict, match='changed'):
        archive.collect(project, data, None, restore_id=dry['sha256'])
    assert target.read_bytes() == b'new file at the original path'
    target.rename(target.with_name('new'))
    archive.collect(project, data, None, restore_id=dry['sha256'])
    assert target.read_bytes() == b'original'


@pytest.mark.parametrize('restore', [False, True])
def test_gc_preserves_both_files_when_destination_appears_during_move(project, monkeypatch, restore):
    data, closed, _ = scratch_setup(project, monkeypatch)
    original = closed / 'a'
    original.write_bytes(b'original')
    dry = archive.dry_run(project, data)
    stored = project.dir.joinpath(*archive.ROOT, dry['sha256'], '0.file')
    if restore:
        archive.collect(project, data, dry)
    source, destination = (stored, original) if restore else (original, stored)
    restore_id = dry['sha256'] if restore else None

    move = archive.move

    def race(source_fd, name, target_fd, target):
        if target == destination.name:
            destination.write_bytes(b'other writer')
        move(source_fd, name, target_fd, target)

    with monkeypatch.context() as patch:
        patch.setattr(archive, 'move', race)
        with pytest.raises(FileExistsError) as exc:
            archive.collect(project, data, dry, restore_id=restore_id)
    assert exc.value.errno == errno.EEXIST
    assert source.read_bytes() == b'original'
    assert destination.read_bytes() == b'other writer'
    destination.rename(destination.with_name('other'))
    archive.collect(project, data, dry, restore_id=restore_id)
    assert destination.read_bytes() == b'original' and not source.exists()
    assert destination.with_name('other').read_bytes() == b'other writer'


def projection_file(project):
    return project.meta_dir / 'relay.json'


def db_file(project, raw):
    return project.meta_dir / journal.ROOT / raw['storage_generation'] / journal.DB


@pytest.mark.parametrize('factor', [1, 10])
def test_gated_cutover_bounds_rewrites_and_restores_history(project, local, factor):
    before = populated(project, factor)
    source = projection_file(project)
    old_bytes = source.read_bytes()
    here = (before['roles']['fox']['session'], project.name)
    local.here.session = here[0]
    expected = [cli.status_of(project, here), cli.status_of(project, here, history=True),
                metrics.new_report(project, before, current_role='fox'), progress.read(project.name)]
    slow = millis(lambda: cli.status_of(project, here))
    tree = tree_state(project.dir)
    dry = relay_command(local, 'migrate-storage')
    assert dry['schema'] == 2 and dry['dry_run'] and not dry['blockers'] and tree == tree_state(project.dir)
    applied = relay_command(local, 'migrate-storage', '--apply')
    assert applied['schema'] == 3
    assert relay_command(local, 'migrate-storage', '--apply')['already']
    raw = json.loads(source.read_bytes())
    with pytest.raises(errors.UnsupportedState, match='expected 2'):
        schema.check_schema(raw)  # The old writer and old service use this exact schema gate.
    assert set(raw['workers']) == {'W1'}
    assert 'events' not in raw and 'usage_v1' not in raw and not any(k.startswith('effect-') for k in raw['messages'])
    file = db_file(project, raw)
    assert (file.parent / 'original.json').read_bytes() == old_bytes
    documented = json.loads((file.parent / 'manifest.json').read_bytes())
    assert documented['sha256'] == applied['original_manifest_sha256']
    assert documented['manifest']['sha256'] == hashlib.sha256(old_bytes).hexdigest()
    assert journal.encode(store.load(project.name)) == journal.encode(before)
    assert [cli.status_of(project, here), relay_command(local, 'status', '--history'),
            relay_command(local, 'metrics'), progress.read(project.name)] == expected
    fast = millis(lambda: cli.status_of(project, here))

    initial_db = file.read_bytes()
    with store.locked(project.name):
        new = store.load(project.name)
        records.event(new, 'fixture.after-cutover', evidence='kept')
        new['run_state'] = 'paused'
        store.save(project.name, new)
    with closing(sqlite3.connect(file)) as db:
        inserted, = db.execute('SELECT count(*) FROM records WHERE first = 2').fetchone()
        ended, = db.execute('SELECT count(*) FROM records WHERE last = 2').fetchone()
        page_size, = db.execute('PRAGMA page_size').fetchone()
    final_db = file.read_bytes()
    changed_pages = sum(initial_db[i:i + page_size] != final_db[i:i + page_size]
                        for i in range(0, len(final_db), page_size))
    assert inserted == 2 and ended == 1
    assert source.stat().st_size < 8_000
    projected = source.stat().st_size

    expected_after = [cli.status_of(project, here), cli.status_of(project, here, history=True),
                      metrics.new_report(project, new, current_role='fox'), progress.read(project.name)]
    assert relay_command(local, 'migrate-storage', '--rollback')['schema'] == 2
    assert relay_command(local, 'migrate-storage', '--rollback')['already']
    assert journal.encode(store.load(project.name)) == journal.encode(new)
    assert [cli.status_of(project, here), relay_command(local, 'status', '--history'),
            relay_command(local, 'metrics'), progress.read(project.name)] == expected_after
    assert (file.parent / 'original.json').read_bytes() == old_bytes
    print(f'{factor}x cutover JSON {projected:,} B vs full {len(old_bytes):,} B; '
          f'rows={inserted} new + {ended} superseded; changed SQLite pages={changed_pages} × {page_size:,} B; '
          f'status {slow:.2f} -> {fast:.2f} ms')



def cutover_crash(operation, phase):
    project = Projects.find('pilot')
    archive_source = migration._source_archive
    changes = journal._changes
    publish = journal.publish

    def archivist(*args):
        result = archive_source(*args)
        if phase == 'original-synced':
            os._exit(94)
        return result

    def mutate(db, *args):
        if phase == 'in-transaction':
            db.set_trace_callback(lambda statement: os._exit(94) if 'INSERT INTO commits' in statement else None)
        changes(db, *args)
        if phase == 'store-committed':
            os._exit(94)

    def publisher(path, data):
        if path.name != 'relay.json':
            return publish(path, data)
        if phase == 'before-publish':
            os._exit(94)
        if phase == 'after-rename':
            sync = journal.os.fsync

            def kill_at_directory(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    os._exit(94)
                sync(fd)

            journal.os.fsync = kill_at_directory
        publish(path, data)

    migration._source_archive, journal._changes, journal.publish = archivist, mutate, publisher
    if operation == 'apply':
        migration.migrate(project, apply=True)
    elif operation == 'rollback':
        migration.migrate(project, rollback=True)
    else:
        with store.locked(project.name):
            data = store.load(project.name)
            records.event(data, 'fixture.interrupted')
            store.save(project.name, data)


@pytest.mark.parametrize(('operation', 'phase'), [
    ('apply', 'original-synced'), ('apply', 'in-transaction'), ('apply', 'store-committed'), ('apply', 'after-rename'),
    ('write', 'in-transaction'), ('write', 'store-committed'), ('write', 'after-rename'),
    ('rollback', 'before-publish'), ('rollback', 'after-rename'),
])
def test_cutover_and_commit_crashes_restart_at_last_pointer(project, operation, phase):
    before = populated(project, 1)
    source = projection_file(project)
    raw_original = source.read_bytes()
    if operation != 'apply':
        migration.migrate(project, apply=True)
    if operation == 'rollback':
        with store.locked(project.name):
            before = store.load(project.name)
            records.event(before, 'fixture.post-cutover')
            store.save(project.name, before)
    child = multiprocessing.get_context('fork').Process(target=cutover_crash, args=(operation, phase))
    child.start()
    child.join(15)
    assert child.exitcode == 94
    observed = store.load(project.name)
    published = phase == 'after-rename'
    raw = json.loads(source.read_bytes())
    if operation == 'apply':
        assert observed == before and raw['schema_version'] == (3 if published else 2)
        assert migration.migrate(project, apply=True)['schema'] == 3
        assert store.load(project.name) == before
        assert all(p.read_bytes() == raw_original for p in (project.meta_dir / journal.ROOT).glob('*/original.json'))
    elif operation == 'write':
        assert raw['storage_revision'] == (2 if published else 1)
        assert ('fixture.interrupted' == observed['events'][-1]['kind']) == published
        with store.locked(project.name):
            records.event(observed, 'fixture.retry')
            store.save(project.name, observed)
        assert store.load(project.name) == observed
        assert ('fixture.interrupted' in {e['kind'] for e in observed['events']}) == published
    else:
        assert observed == before and raw['schema_version'] == (2 if published else 3)
        assert migration.migrate(project, rollback=True)['schema'] == 2
        assert store.load(project.name) == before


def test_migrated_concurrent_writes_and_pinned_readers(project):
    before = populated(project, 1)
    migration.migrate(project, apply=True)
    source = projection_file(project)
    first = json.loads(source.read_bytes())
    ctx = multiprocessing.get_context('fork')
    jobs = [ctx.Process(target=write_events, args=(i,)) for i in range(3)]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(30)
        assert job.exitcode == 0
    current = store.load(project.name)
    assert current['events'][:len(before['events'])] == before['events']
    stored = {(e['writer'], e['ordinal']) for e in current['events'][len(before['events']):]}
    assert stored == {(writer, i) for writer in range(3) for i in range(12)}
    assert journal.read(source, first) == before
    migration.migrate(project, rollback=True)
    assert journal.read(source, first) == before
    assert store.load(project.name) == current


def test_storage_cutover_drains_old_clear_jobs_and_guard_stays_fail_closed(project, monkeypatch):
    before = populated(project, 1)
    source = projection_file(project)
    fox = before['roles']['fox']['session']
    job = ops._after_turn_job(fox)
    job.parent.mkdir(exist_ok=True)

    def schedule():
        job.write_text(json.dumps({'id': 'one', 'then': 'Continue', 'since': time.time(),
                                   'guard': delivery.CLEAR_GUARD, 'guard_args': {'file': str(source), 'role': 'fox'}}))

    schedule()
    baseline = tree_state(project.dir)
    assert migration.migrate(project)['blockers']
    with pytest.raises(errors.Conflict, match='Deferred helper'):
        migration.migrate(project, apply=True)
    assert tree_state(project.dir) == baseline
    job.unlink()
    migration.migrate(project, apply=True)
    schedule()
    raw = source.read_bytes()

    def clear(then, *, since, wanted):
        assert not wanted()
        broken = json.loads(raw)
        broken.pop('workers')
        source.write_text(json.dumps(broken))
        assert not wanted()
        source.write_bytes(raw)
        return False

    monkeypatch.setattr(ops.Sessions, 'get', lambda sid: SimpleNamespace(clear_after_turn=clear))
    ops._clear_after_turn_now(fox, 'one')
    assert not job.exists()
    assert json.loads(ops.after_turn_result_path(fox).read_bytes()) == {'id': 'one', 'cleared': False}


def test_migrated_normal_cli_delivery_and_round_reports(project, local):
    local.here.session = store.load(project.name)['roles']['fox']['session']
    relay_command(local, 'migrate-storage', '--apply')
    result = relay_command(local, 'fox', 'execute', 'M1A1', '--tool', 'codex', '--brief', 'Collect evidence')
    delivery.tick(project.name)
    (project.dir / result['artifact']).write_text('round 1')
    local.here.session = result['session']
    relay_command(local, 'worker', 'report', '--summary', 'First evidence')
    fox = store.load(project.name)['roles']['fox']['session']
    local.here.session = fox
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Add other evidence')
    delivery.tick(project.name)
    (project.dir / result['artifact']).write_text('round 2')
    local.here.session = result['session']
    relay_command(local, 'worker', 'report', '--summary', 'Second evidence')
    local.here.session = fox
    closed = relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Read both rounds')
    assert not closed['status']['tasks']
    raw = json.loads(projection_file(project).read_bytes())
    assert raw['workers'] == {}
    w = relay_command(local, 'status', 'W1')['record']
    assert [r['summary'] for r in w['rounds']] == ['First evidence', 'Second evidence']
    assert [Path(project.dir / r['artifact']).read_text() for r in w['rounds']] == ['round 1', 'round 2']
    assert relay_command(local, 'metrics')['push_backs']['gap'] == 1


def test_cutover_refuses_missing_pointer_and_running_out_of_lock_operations(project):
    source = projection_file(project)
    data = store.load(project.name)
    data['scripts'] = {'S1': {'id': 'S1', 'state': 'running'}}
    store.save(project.name, data)
    caught = migration.migrate(project)
    assert any('Script S1' in reason for reason in caught['blockers'])
    with pytest.raises(errors.Conflict, match='Script S1 is still running'):
        migration.migrate(project, apply=True)
    data['scripts']['S1']['state'] = 'finished'
    store.save(project.name, data)
    migration.migrate(project, apply=True)
    snapshot = source.read_bytes()
    source.unlink()
    with pytest.raises(errors.UnsupportedState, match='commit pointer'):
        store.load(project.name)
    with pytest.raises(errors.UnsupportedState, match='commit pointer'):
        store.save(project.name, schema.fresh())
    source.write_bytes(snapshot)
    assert store.load(project.name) == data


def test_migrated_stale_and_unlocked_writes_are_refused(project):
    migration.migrate(project, apply=True)
    stale = store.load(project.name)
    records.event(stale, 'fixture.unsafe')
    with pytest.raises(errors.Conflict, match='project lock'):
        store.save(project.name, stale)
    with store.locked(project.name):
        current = store.load(project.name)
        records.event(current, 'fixture.accepted')
        store.save(project.name, current)
        with pytest.raises(errors.Conflict, match='changed during'):
            store.save(project.name, stale)
    assert store.load(project.name) == current


def crash_spilled_transaction():
    project = Projects.find('pilot')
    path = projection_file(project)
    raw = json.loads(path.read_bytes())
    with store.locked(project.name), closing(sqlite3.connect(db_file(project, raw))) as db:
        db.execute('PRAGMA cache_size = 8')
        db.execute('UPDATE records SET last = 2 WHERE section = "events"')
        db.execute('UPDATE records SET payload = payload || ? WHERE section = "events"', ('x' * 8000,))
        os._exit(93)


def test_restart_recovers_sqlite_hot_journal_under_relay_lock(project):
    before = populated(project, 1)
    migration.migrate(project, apply=True)
    raw = json.loads(projection_file(project).read_bytes())
    db = db_file(project, raw)
    child = multiprocessing.get_context('fork').Process(target=crash_spilled_transaction)
    child.start()
    child.join(15)
    assert child.exitcode == 93
    assert db.with_name(f'{db.name}-journal').stat().st_size > 10_000
    with store.locked(project.name):
        state = store.load(project.name)
        assert state == before
        records.event(state, 'fixture.recovered')
        store.save(project.name, state)
    assert store.load(project.name) == state


def test_each_narrow_view_agrees_with_the_whole_state(local):
    p = pilot(local)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')
    relay_command(local, 'fox', 'confirm', '--question', 'Go on?', '--recommend', 'Yes')
    migration.migrate(Projects.find('pilot'), apply=True)
    whole = store.load('pilot')
    assert whole['workers']['W1']['rounds'] and whole['questions'] and whole['messages'] and whole['events']
    left_out = {'current': {'events', 'fox_usage', 'messages'}, 'overview': {'events', 'fox_usage', 'messages', 'worktrees', 'scripts'}}
    for view, missing in left_out.items():
        found = store.load('pilot', view=view)
        if view == 'overview':
            for state in (found, whole):
                state['usage_v1'] = {part: state['usage_v1'][part] for part in ('epochs', 'rows', 'coverage')}
        assert {k: v for k, v in found.items() if k not in missing} == {k: v for k, v in whole.items() if k not in missing}
        assert not found['events'] and not found['fox_usage']


@pytest.mark.parametrize('damage', [{'workers': 'gone'}, {'usage_v1': []}, {'next_direction_track': 7}], ids=['records', 'usage', 'track'])
def test_a_damaged_state_is_not_saved_over(local, damage):
    p = pilot(local)
    good = store.load('pilot')
    path = p.folder / '.project/relay.json'
    path.write_text(json.dumps({**good, **damage}))
    before = path.read_bytes()
    with pytest.raises((errors.UnsupportedState, AttributeError, TypeError)):
        store.save('pilot', {**good, 'run_state': 'paused'})
    assert path.read_bytes() == before
