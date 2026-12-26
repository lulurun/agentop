"""Reuse of loaded Relay state: what counts as the same state, who can reach what is kept, its limits and its doubts."""

import json
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agentop import jsonfile, paths
from agentop.core import Projects
from agentop.plugins.relay import (
    delivery,
    discovery,
    errors,
    journal,
    launching,
    migration,
    records,
    recovery,
    relay,
    reuse,
    snapshot,
    store,
)
from agentop.plugins.relay.names import ROLE_NAMES
from tests.integration.agentop.plugins.relay.test_unchanged_reconciliation import (
    containers,
    migrate,
    path,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

both = pytest.mark.parametrize('schema', (2, 3))


@pytest.fixture
def cache(private_reuse, monkeypatch):
    """The service's cache, with a settling time a test can wait for."""
    private_reuse.on = True
    monkeypatch.setattr(journal, 'SETTLE_NS', 15_000_000)
    return private_reuse


@pytest.fixture
def decoded(monkeypatch):
    """The reads of state which decoded it."""
    made, real = [], store.read_state

    def read(*args, **kwargs):
        made.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, 'read_state', read)
    return made


def load(name='pilot'):
    with store.locked(name):
        return store.load(name)


def text(data):
    return json.dumps(data)


def fresh():
    """What a process with no cache reads."""
    return text(store.read_state(path()))


def warm(name='pilot', times=3):
    time.sleep(0.03)
    for _ in range(times):
        found = load(name)
    return found


def edit(change, name='pilot'):
    with store.locked(name):
        data = store.load(name)
        change(data)
        store.save(name, data)


def database():
    return journal.database(path(), json.loads(path().read_text()))


def back(file, info):
    """The times a copy which keeps them would have."""
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))


# ---------------------------------------------------------------- reuse


@both
def test_unchanged_state_is_decoded_twice_and_then_reused(local, cache, decoded, schema):
    pilot(local)
    migrate(schema)
    wanted = fresh()
    decoded.clear()
    time.sleep(0.03)
    for n in range(1, 6):
        data = load()
        assert text(data) == wanted and text(data.stored[1]) == wanted
        assert type(data) is (journal.State if schema == 3 else snapshot.Loaded)
        assert len(decoded) == min(n, 2)
    assert cache.report()['hits'] == 3 and cache.report()['projects'] == 1
    assert text(store.load('pilot')) == wanted and len(decoded) == 2


@both
def test_a_file_replaced_while_it_is_read_gets_no_copy_of_what_is_stored(local, monkeypatch, schema):
    pilot(local)
    migrate(schema)
    assert load().stored
    real = store.read_state

    def replaced(*args, **kwargs):
        found = real(*args, **kwargs)
        other = path().with_name('relay.json.other')
        other.write_bytes(path().read_bytes())
        os.replace(other, path())
        return found

    monkeypatch.setattr(store, 'read_state', replaced)
    # A copy under the old file's stamp would say it is what is stored.
    assert getattr(load(), 'stored', None) is None


@both
def test_an_unchanged_pass_decodes_nothing_and_a_change_is_decoded(local, cache, decoded, schema):
    pilot(local)
    migrate(schema)
    found = discovery.Discovery()

    def tick():
        time.sleep(0.03)
        decoded.clear()
        delivery.tick('pilot', shared=relay.sweep(found))
        return len(decoded)

    for _ in range(4):
        tick()
    assert tick() == 0
    edit(lambda data: records.event(data, 'test'))
    assert [tick(), tick(), tick()] == [1, 1, 0]


@both
def test_a_command_reuses_nothing(local, private_reuse, decoded, schema):
    pilot(local)
    migrate(schema)
    private_reuse.on = False
    warm()
    assert private_reuse.report()['projects'] == 0
    decoded.clear()
    relay_command(local, 'metrics')
    assert decoded


# ---------------------------------------------------------------- what tells two states apart


def test_schema2_same_size_same_times_in_place_is_another_state(local, cache):
    pilot(local)
    warm()
    old = path().read_text()
    info = path().stat()
    new = old.replace('"run_state": "running"', '"run_state": "runninG"')
    with path().open('r+') as file:
        file.write(new)
    back(path(), info)
    after = path().stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (info.st_ino, info.st_size, info.st_mtime_ns)
    assert load()['run_state'] == 'runninG'


def test_schema2_does_not_look_at_times_at_all(local, cache, monkeypatch):
    """Two writes within one clock tick, on a filesystem which gives them one stamp and one inode."""
    pilot(local)
    warm()
    monkeypatch.setattr(store, 'stamp_of', lambda info: (1, 1, 1, 1, 1))
    changed = json.loads(path().read_text())
    changed['run_state'] = 'paused'
    path().write_text(json.dumps(changed, indent=2))
    assert load()['run_state'] == 'paused'


def test_schema3_records_changed_under_the_same_pointer_are_another_state(local, cache):
    """In place, with the same size and mtime: ctime is what no tool can put back."""
    pilot(local)
    edit(lambda data: records.event(data, 'first'))
    migrate(3)
    warm()
    assert cache.report()['projects'] == 1
    pointer, info = path().read_bytes(), database().stat()
    with closing(sqlite3.connect(database())) as db, db:
        db.execute("UPDATE records SET payload = replace(payload, '\"first\"', '\"other\"'), kind = 'other' "
                   "WHERE section = 'events' AND kind = 'first'")
    back(database(), info)
    after = database().stat()
    assert path().read_bytes() == pointer and (after.st_size, after.st_mtime_ns) == (info.st_size, info.st_mtime_ns)
    assert 'other' in [e['kind'] for e in load()['events']]
    assert cache.report()['fallbacks']['storage'] == 1


@both
def test_an_older_backup_and_new_work_on_it_are_other_states(local, cache, schema, tmp_path):
    """Restored with its old times, then written until it has the revision and the pointer of what was kept."""
    pilot(local)
    migrate(schema)
    meta, backup = path().parent, tmp_path / 'backup'
    shutil.copytree(meta, backup)
    edit(lambda data: data['events'].append({'id': 'a', 'at': 1.0, 'kind': 'first'}))
    kept = path().read_bytes()
    assert warm()['events'][-1]['kind'] == 'first'
    shutil.copytree(backup, meta, dirs_exist_ok=True)
    assert load()['events'][-1].get('id') != 'a'
    warm()
    edit(lambda data: data['events'].append({'id': 'a', 'at': 1.0, 'kind': 'other'}))
    # In schema 3 the pointer doesn't name events, so it is now the same to the byte.
    assert (path().read_bytes() == kept) == (schema == 3)
    assert load()['events'][-1]['kind'] == 'other'


@both
def test_a_moved_backup_with_its_old_inode_and_times_is_another_state(local, cache, schema, tmp_path):
    pilot(local)
    migrate(schema)
    edit(lambda data: data['events'].append({'id': 'a', 'at': 1.0, 'kind': 'first'}))
    shutil.copytree(path().parent, tmp_path / 'backup')
    edit(lambda data: data['events'].append({'id': 'b', 'at': 2.0, 'kind': 'second'}))
    warm()
    shutil.rmtree(path().parent)
    (tmp_path / 'backup').rename(path().parent)
    assert [e.get('id') for e in load()['events']][-1] == 'a'


@both
def test_a_project_made_again_under_the_name_starts_new(local, cache, schema):
    p = pilot(local)
    migrate(schema)
    warm()
    old = load()
    shutil.rmtree(p.folder)
    local.live.clear()
    relay_command(local, 'create', 'pilot', '--paxton-tool', 'codex', '--fox-tool', 'claude')
    assert not load()['plans'] and old['plans']


def test_migration_and_rollback_are_seen(local, cache):
    pilot(local)
    wanted = text(warm())
    for change in ('apply', 'rollback', 'apply'):
        migration.migrate(Projects.find('pilot'), **{change: True})
        assert type(load()) is (journal.State if change == 'apply' else snapshot.Loaded)
        assert text(warm()) == wanted


@both
def test_what_another_process_wrote_is_read(local, cache, schema):
    """An uncoordinated service or command: only the files tell."""
    pilot(local)
    migrate(schema)
    script = ('import sys\nfrom agentop.plugins.relay import records, store\n'
              'with store.locked("pilot"):\n    data = store.load("pilot")\n'
              '    records.event(data, sys.argv[1])\n    store.save("pilot", data)\n')
    env = {**os.environ, 'PYTHONPATH': str(Path(relay.__file__).parents[3])}
    for n in range(4):
        warm()
        assert cache.report()['projects'] == 1
        subprocess.run([sys.executable, '-c', script, f'other-{n}'], check=True, env=env)
        assert load()['events'][-1]['kind'] == f'other-{n}'
        edit(lambda data, n=n: records.event(data, f'own-{n}'))
    assert [e['kind'] for e in load()['events'][-8:]] == [f'{who}-{n}' for n in range(4) for who in ('other', 'own')]


# ---------------------------------------------------------------- nobody shares anything


def spoil(value):
    for _route, box in list(containers(value)):
        box.clear()


@both
def test_no_container_is_shared_between_readers_or_with_what_is_kept(local, cache, schema):
    pilot(local)
    migrate(schema)
    wanted = fresh()
    found = [warm(times=1) for _ in range(5)]
    assert cache.report()['hits'] == 3
    boxes = [id(box) for data in found for part in (dict(data), data.stored[1]) for _route, box in containers(part)]
    assert len(boxes) == len(set(boxes))
    entry, = cache._entries.values()
    # Bytes: nothing can change them, so nothing a reader does can reach the next one.
    assert type(entry.packed) is bytes
    for data in found:
        spoil(data.stored[1])
        spoil(data)
        assert text(load()) == wanted


@both
@pytest.mark.parametrize('failure', ['refused', 'invalid', 'write', 'after the write'])
def test_a_failed_command_leaves_nothing_behind(local, cache, monkeypatch, schema, failure):
    pilot(local)
    migrate(schema)
    warm()
    wanted, real = fresh(), jsonfile.write_json_atomic

    def write(*args, **kwargs):
        if failure == 'after the write':
            real(*args, **kwargs)
        raise OSError('No space left on device')

    with monkeypatch.context() as patch, pytest.raises((errors.Conflict, OSError)), store.locked('pilot'):
        data = store.load('pilot')
        data['run_state'] = 'paused'
        data['plans']['P1']['milestones'].clear()
        if failure == 'refused':
            raise errors.Conflict('No')
        if failure == 'invalid':
            data['next_direction_track'] = 'nowhere'
        else:
            patch.setattr(jsonfile, 'write_json_atomic', write)
        store.save('pilot', data)
    if failure == 'after the write':
        assert fresh() != wanted
        wanted = fresh()
    for _ in range(4):
        time.sleep(0.02)
        assert text(load()) == wanted == fresh()


@both
def test_a_reused_state_is_saved_like_a_decoded_one(local, cache, schema):
    pilot(local)
    migrate(schema)
    for n in range(3):
        warm(times=4)
        with store.locked('pilot'):
            data = store.load('pilot')
            assert schema == 2 or data.baseline is None
            records.event(data, f'one-{n}')
            store.save('pilot', data)
            assert text(data) == fresh()
            data['events'][-1]['note'] = n
            store.save('pilot', data)
        assert fresh() == text(data)
    assert cache.report()['hits'] >= 3


def test_schema3_storage_replaced_after_a_reused_load_is_not_written(local, cache, tmp_path):
    pilot(local)
    migrate(3)
    warm()
    with store.locked('pilot'):
        data = store.load('pilot')
        assert data.baseline is None
        records.event(data, 'mine')
        shutil.copy2(database(), tmp_path / 'copy')
        os.replace(tmp_path / 'copy', database())
        before = path().read_bytes(), database().read_bytes()
        with pytest.raises(errors.Conflict, match='changed during this operation'):
            store.save('pilot', data)
        assert (path().read_bytes(), database().read_bytes()) == before


# ---------------------------------------------------------------- doubts


def test_schema3_is_not_kept_while_its_database_could_still_get_the_same_time(local, cache, monkeypatch):
    pilot(local)
    migrate(3)
    monkeypatch.setattr(journal, 'SETTLE_NS', 60_000_000_000)
    for _ in range(4):
        load()
    assert cache.report()['projects'] == 0 and set(cache.report()['fallbacks']) == {'unsettled'}
    # Nor when the clock was set back, so that a later change could get an earlier time.
    monkeypatch.setattr(journal, 'SETTLE_NS', 0)
    now = time.time_ns() - 3_600_000_000_000
    monkeypatch.setattr(time, 'time_ns', lambda: now)
    for _ in range(4):
        load()
    assert cache.report()['projects'] == 0


def test_schema3_with_an_interrupted_write_is_read_afresh_and_recovered(local, cache):
    """A hot journal, as a killed writer leaves it: its pages are rolled back before anything is read."""
    pilot(local)
    migrate(3)
    wanted = text(warm())
    script = ('import os, sqlite3, sys\n'
              'db = sqlite3.connect(sys.argv[1], isolation_level=None)\ndb.execute("PRAGMA cache_size = 1")\n'
              'db.execute("BEGIN IMMEDIATE")\ndb.execute("UPDATE records SET payload = payload || printf(\'%5000s\', 1)")\n'
              'os._exit(9)\n')
    subprocess.run([sys.executable, '-c', script, str(database())], check=False)
    rollback = database().with_name(journal.DB + '-journal')
    assert rollback.exists()
    decoded = cache.report()['misses']
    assert text(load()) == wanted and cache.report()['misses'] == decoded + 1
    assert cache.report()['fallbacks']['storage'] and not rollback.exists()
    assert text(warm()) == wanted


def test_schema3_with_any_rollback_journal_is_read_afresh(local, cache):
    pilot(local)
    migrate(3)
    wanted = text(warm())
    database().with_name(journal.DB + '-journal').touch()
    before = cache.report()
    assert text(load()) == wanted
    assert (cache.report()['misses'], cache.report()['hits']) == (before['misses'] + 1, before['hits'])


def test_a_missing_or_corrupt_database_is_not_hidden(local, cache):
    pilot(local)
    migrate(3)
    warm()
    file = database()
    content = file.read_bytes()
    file.unlink()
    with pytest.raises(errors.UnsupportedState):
        load()
    file.write_bytes(b'x' * len(content))
    with pytest.raises(errors.UnsupportedState):
        load()


@both
@pytest.mark.parametrize('broken', ['kept bytes', 'keeping'])
def test_an_error_in_reuse_falls_back_to_reading(local, cache, monkeypatch, schema, broken, caplog):
    pilot(local)
    migrate(schema)
    wanted = fresh()
    if broken == 'kept bytes':
        warm()
        next(iter(cache._entries.values())).packed = b'damaged'
    else:
        monkeypatch.setattr(pickle, 'dump', lambda *a, **k: 1 / 0)
    assert text(warm()) == wanted
    assert cache.report()['fallbacks']['error'] and 'Relay state of' in caplog.text
    edit(lambda data: records.event(data, 'test'))
    assert load()['events'][-1]['kind'] == 'test'


@pytest.mark.skipif('AGENTOP_TEST_REUSE' in os.environ, reason='every hit is checked already')
@both
def test_what_is_kept_is_checked_now_and_then_and_a_difference_ends_reuse(local, cache, decoded, monkeypatch, schema, caplog):
    pilot(local)
    migrate(schema)
    monkeypatch.setattr(reuse, 'CHECK_EVERY', 3)
    wanted = fresh()
    warm(times=12)
    assert cache.report()['checks'] == 2 and cache.report()['active']
    entry = next(iter(cache._entries.values()))
    wrong = json.loads(wanted)
    wrong['run_state'] = 'paused'
    entry.packed = reuse.pack((wrong, json.loads(wanted)))
    entry.uses = reuse.CHECK_EVERY
    assert text(load()) == wanted
    assert cache.report()['differed'] == str(path()) and not cache.report()['active'] and 'differs' in caplog.text
    decoded.clear()
    assert text(warm()) == wanted and len(decoded) == 3 and not cache._entries


def test_a_narrow_view_is_never_kept_or_served(local, cache):
    pilot(local)
    edit(lambda data: records.event(data, 'test'))
    migrate(3)
    time.sleep(0.03)
    for _ in range(3):
        assert not store.load('pilot', view='current')['events']
    assert not cache._entries
    warm()
    assert not store.load('pilot', view='current')['events'] and store.load('pilot')['events']


# ---------------------------------------------------------------- limits and the switch


def many(count):
    """Projects of one small state each."""
    names = [f'q{n}' for n in range(count)]
    for name in names:
        Projects.create(name, owner='relay', fresh=True, settings={
            role: {'tool': 'codex', 'model': None} for role in ROLE_NAMES})
        edit(lambda data, name=name: data['roles'].update(fox={'session': name}), name)
    return names


def test_the_number_of_projects_is_bounded_and_those_in_use_stay(local, cache, monkeypatch):
    names = many(reuse.MAX_PROJECTS + 4)
    for _ in range(6):
        for name in names:
            assert load(name)['roles']['fox']['session'] == name
    report = cache.report()
    # Going round them, dropping the longest unused would drop each one just before its turn.
    assert report['projects'] == reuse.MAX_PROJECTS == len(cache._entries) and report['hits'] == 4 * reuse.MAX_PROJECTS
    later = time.monotonic() + reuse.BUSY_SECONDS + 1
    monkeypatch.setattr(time, 'monotonic', lambda: later)
    for _ in range(3):
        load(names[-1])
    assert cache.report()['hits'] == report['hits'] + 1 and len(cache._entries) == reuse.MAX_PROJECTS


def test_the_bytes_are_bounded_and_state_too_large_is_not_packed_every_time(local, cache, monkeypatch):
    names = many(3)
    for _ in range(3):
        load(names[0])
    size = cache.report()['bytes']
    monkeypatch.setattr(reuse, 'MAX_BYTES', int(size * 1.5))
    packed, real = [], reuse.pack
    monkeypatch.setattr(reuse, 'pack', lambda value: packed.append(1) or real(value))
    for _ in range(6):
        for name in names:
            load(name)
    assert cache.report()['bytes'] <= size * 1.5 and cache.report()['projects'] == 1
    assert len(packed) == 2 and cache.report()['fallbacks'] == {'full': 2}


def test_closed_deleted_and_unused_projects_are_dropped(local, cache, monkeypatch):
    names = many(3)
    for name in names:
        for _ in range(3):
            load(name)
    assert cache.report()['projects'] == 3
    edit(lambda data: data.update(run_state='closed'), names[0])
    for _ in range(4):
        load(names[0])
    assert cache.report()['projects'] == 2
    cache.keep_only([Projects.meta_dir(names[2]) / 'relay.json'])
    assert [Path(key).parts[-3] for key in cache._entries] == [names[2]]
    later = time.monotonic() + reuse.UNUSED_SECONDS + 1
    monkeypatch.setattr(time, 'monotonic', lambda: later)
    cache.keep_only([Projects.meta_dir(names[2]) / 'relay.json'])
    assert not cache._entries


def test_a_file_turns_reuse_off_and_on_while_it_runs(local, cache, decoded):
    pilot(local)
    warm()
    off = paths.state_dir() / reuse.OFF
    off.touch()
    decoded.clear()
    warm()
    assert len(decoded) == 3 and not cache._entries and not cache.report()['active']
    off.unlink()
    warm(times=4)
    assert cache.report()['active'] and cache.report()['projects'] == 1


# ---------------------------------------------------------------- checks which must see what others did


@both
def test_the_checks_before_a_launch_see_what_another_process_just_did(local, cache, schema):
    """The claim, the policy and the second-writer check are each made on what is on disk at that moment."""
    p = pilot(local)
    migrate(schema)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work', '--tool', 'codex')
    project = Projects.find('pilot')
    with store.locked('pilot'):
        data = store.load('pilot')
        launches = []
        launching.begin(project, data, data['workers']['W1'], launches)
    plan, = launches
    warm()
    assert launching.still_wanted(project, plan) and launching.second_writer(project, plan) is None
    assert cache.report()['hits']
    here, reuse.CACHE = reuse.CACHE, reuse.Cache()
    edit(lambda data: data['workers']['W1'].update(status='failed'))
    reuse.CACHE = here
    assert not launching.still_wanted(project, plan)
    seen = []
    blocked = recovery.blocked
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(recovery, 'blocked', lambda *args: seen.append(args[2]['status']) or blocked(*args))
        launching.second_writer(project, plan)
    assert seen == ['failed']
