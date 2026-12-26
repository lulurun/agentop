"""What a reconciliation pass saves and renders, in both schemas, and its checkpoints around external effects."""

import copy
import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from agentop import jsonfile, ops
from agentop.core import Projects, SessionNotFound, Sessions
from agentop.core import records as registry
from agentop.plugins.relay import (
    attempts,
    delivery,
    discovery,
    documents,
    errors,
    journal,
    migration,
    relay,
    snapshot,
    store,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

SCHEMAS = (2, 3)


def path():
    return Projects.meta_dir('pilot') / 'relay.json'


def stored():
    return json.loads(json.dumps(store.load('pilot')))


def identity():
    info = path().stat()
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def migrate(schema):
    if schema == 3:
        migration.migrate(Projects.find('pilot'), apply=True)


def edit(change):
    with store.locked('pilot'):
        data = store.load('pilot')
        change(data)
        store.save('pilot', data)


def service(found=None):
    """A tick as the running service does it: what it remembers lasts from one to the next."""
    found = found or discovery.Discovery()
    return lambda: delivery.tick('pilot', shared=relay.sweep(found)), found


def grow(data, workers, usage):
    for i in range(workers):
        wid = f'W{i + 100}'
        data['workers'][wid] = {
            'id': wid, 'plan': 'P1', 'action': 'M1A1', 'coordinator': 'fox', 'session': f'old-{wid}', 'tool': 'codex',
            'model': None, 'status': 'accepted', 'launch': 'started', 'stopped': True, 'opened_at': 1.0,
            'brief': 'brief ' * 200, 'rounds': [{'round': 1, 'sent_at': 1.0, 'reported_at': 2.0, 'summary': 'done'}]}
    rows = data.setdefault('usage_v1', {}).setdefault('rows', {})
    for i in range(usage):
        rows[f'u{i}'] = {
            'id': f'u{i}', 'tool': 'codex', 'account_scope': 'x', 'thread': 't', 'request': str(i), 'at': 1.0,
            'interval_start': None, 'turn': None, 'effect': None, 'source': 'rollout', 'tokens': {'noncached': 1},
            'assignment': {'plan': 'P1', 'action': 'M1A1', 'attempt': 'W100', 'role': 'worker', 'round': 1,
                           'session': 'old-W100'}}


def second_plan(data):
    other = copy.deepcopy(data['plans']['P1'])
    other['id'] = 'P2'
    data['plans']['P2'] = other


# ---------------------------------------------------------------- operation counts


@pytest.fixture
def operations(monkeypatch):
    """State decodes, records encoded, documents built and documents read."""
    counts = Counter()
    decode, encode, write, read = json.loads, journal.encode, documents.write_text, Path.read_text
    full = journal.read

    def loads(text, *args, **kwargs):
        if '"schema_version"' in (text if isinstance(text, str) else bytes(text).decode(errors='replace')):
            counts['state decodes'] += 1
        return decode(text, *args, **kwargs)

    def read_journal(*args, **kwargs):
        counts['journal reads'] += 1
        return full(*args, **kwargs)

    def encoded(value):
        counts['records encoded'] += 1
        return encode(value)

    def built(target, text):
        counts['documents built'] += 1
        return write(target, text)

    def read_text(self, *args, **kwargs):
        counts['documents read'] += self.suffix == '.md' and 'track' in self.parts
        return read(self, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', loads)
    monkeypatch.setattr(journal, 'read', read_journal)
    monkeypatch.setattr(journal, 'encode', encoded)
    monkeypatch.setattr(documents, 'write_text', built)
    monkeypatch.setattr(Path, 'read_text', read_text)
    return counts


@pytest.mark.unverified_saves
@pytest.mark.parametrize('schema', SCHEMAS)
@pytest.mark.parametrize('workers,usage', [(20, 200), (400, 20_000)])
def test_an_unchanged_pass_only_loads_however_long_the_history(local, operations, schema, workers, usage):
    pilot(local)
    edit(lambda data: (grow(data, workers, usage), second_plan(data)))
    migrate(schema)
    tick, _ = service()
    tick()
    tick()
    before = identity()
    operations.clear()
    tick()
    assert identity() == before
    assert dict(+operations) == ({'state decodes': 1} if schema == 2 else {'state decodes': 1, 'journal reads': 1})


@pytest.mark.unverified_saves
@pytest.mark.parametrize('workers,usage', [(20, 200), (400, 20_000)])
def test_a_changed_record_is_all_that_schema3_encodes(local, operations, workers, usage):
    pilot(local)
    edit(lambda data: grow(data, workers, usage))
    migrate(3)
    with store.locked('pilot'):
        data = store.load('pilot')
        data['workers']['W100']['note'] = 'seen'
        operations.clear()
        store.save('pilot', data)
        # The Worker's record, and nothing for its round or for any other history.
        assert operations['records encoded'] == 1 and not operations['state decodes']
        data['usage_v1']['rows']['u0']['tokens']['noncached'] = 2
        data['events'].append({'id': 'new', 'at': 1.0, 'kind': 'test'})
        operations.clear()
        store.save('pilot', data)
        assert operations['records encoded'] == 2 and not operations['state decodes']
    assert stored() == data


@pytest.mark.parametrize('schema', SCHEMAS)
def test_a_pass_renders_only_what_can_have_changed(local, monkeypatch, schema):
    p = pilot(local)
    edit(second_plan)
    migrate(schema)
    tick, _ = service()
    tick()
    written = []
    real = documents.write_text

    def write_text(target, text):
        written.append(f'{target.parent.name}/{target.name}')
        return real(target, text)

    monkeypatch.setattr(documents, 'write_text', write_text)

    def after(change=lambda data: None):
        edit(change)
        written.clear()
        tick()
        return written

    assert after() == []
    assert after(lambda d: d['plans']['P2'].update(direction='Elsewhere')) == ['2/DIRECTION.md']
    # In place, so that a remembered input sharing the list would compare equal.
    assert after(lambda d: d['plans']['P1']['milestones'][0]['actions'][0]['acceptance'].append('More')) == ['1/PLAN.md']
    assert '- More\n' in (p.folder / 'track/1/PLAN.md').read_text()
    assert after(lambda d: grow(d, 1, 0)) == ['1/EXECUTIONS.md']
    assert after(lambda d: d['workers']['W100']['rounds'][0].update(summary='changed')) == ['1/EXECUTIONS.md']
    assert after(lambda d: d['events'].append({'id': 'e', 'at': 1.0, 'kind': 'test'})) == []


@pytest.mark.parametrize('schema', SCHEMAS)
def test_lost_and_edited_documents_come_back(local, schema):
    p = pilot(local)
    migrate(schema)
    tick, _ = service()
    tick()
    track = p.folder / 'track/1'
    wanted = {name: (track / name).read_bytes() for name in ('DIRECTION.md', 'PLAN.md', 'EXECUTIONS.md', 'DISCUSSION.md')}
    before = identity()
    for name, content in wanted.items():
        (track / name).unlink()
        tick()
        assert (track / name).read_bytes() == content
    for name in ('DIRECTION.md', 'PLAN.md', 'EXECUTIONS.md'):
        (track / name).write_text('x' * len(wanted[name]))
        tick()
        assert (track / name).read_bytes() == wanted[name]
    for name in wanted:
        (track / name).unlink()
    track.rmdir()
    tick()
    assert {f.name: f.read_bytes() for f in track.iterdir()} == wanted
    assert identity() == before


@pytest.mark.parametrize('failure', [OSError, KeyboardInterrupt])
def test_a_document_is_remembered_only_once_written(local, monkeypatch, failure):
    p = pilot(local)
    tick, _ = service()
    tick()
    target = p.folder / 'track/1/PLAN.md'
    edit(lambda d: d['plans']['P1']['milestones'][0]['actions'][0].update(goal='A new goal'))
    real = documents.write_text

    def write_text(path, text):
        if path == target:
            raise failure('interrupted between the save and the document')
        return real(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(documents, 'write_text', write_text)
        with pytest.raises(failure):
            tick()
    assert 'A new goal' not in target.read_text()
    tick()
    assert 'A new goal' in target.read_text()


def test_what_was_rendered_is_remembered_apart_from_the_state(local):
    p = pilot(local)
    project, data, memory = Projects.find('pilot'), store.load('pilot'), {}
    documents.render(project, data, memory)
    data['plans']['P1']['milestones'][0]['actions'][0]['acceptance'].append('More')
    documents.render(project, data, memory)
    assert '- More\n' in (p.folder / 'track/1/PLAN.md').read_text()


def test_a_restarted_service_renders_again_and_forgets_removed_projects(local, monkeypatch):
    p = pilot(local)
    tick, found = service()
    tick()
    # New code, so a new process: nothing remembered, and other text for the same state.
    monkeypatch.setattr(documents, '_direction', lambda pid, direction: f'# {pid} as a newer version writes it\n')
    service()[0]()
    assert (p.folder / 'track/1/DIRECTION.md').read_text() == '# P1 as a newer version writes it\n'
    assert found.progress('pilot').rendered
    found.keep([])
    assert not found.progress('pilot').rendered


# ---------------------------------------------------------------- every change is saved


def containers(value, route=()):
    yield route, value
    for key, item in value.items() if isinstance(value, dict) else enumerate(value):
        if isinstance(item, (dict, list)):
            yield from containers(item, (*route, key))


def reach(data, route):
    for key in route:
        data = data[key]
    return data


def another(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    return f'{value}x' if isinstance(value, str) else 'x'


def mutations(data):
    """Every way of changing each container in place, at every depth."""
    for route, box in containers(data):
        keys = list(box) if isinstance(box, dict) else list(range(len(box)))
        if isinstance(box, dict):
            yield route, 'add', lambda box: box.__setitem__('zz_new', 1)
        else:
            yield route, 'append', lambda box: box.append(box[-1] if box else 'x')
        for key in keys:
            if not isinstance(box[key], (dict, list)):
                yield (*route, key), 'change', lambda box, key=key: box.__setitem__(key, another(box[key]))
        if keys:
            yield route, 'delete', lambda box, key=keys[-1]: box.pop(key)
        record_map = route in ((), ('usage_v1', 'rows')) or len(route) == 1 and isinstance(box, dict)
        if len(keys) > 1 and record_map:
            yield route, 'reorder', lambda box, key=keys[0]: box.__setitem__(key, box.pop(key))
        if isinstance(box, list) and len({json.dumps(v) for v in box}) > 1:
            yield route, 'reorder', lambda box: box.reverse()


def order(data):
    return json.dumps(data, sort_keys=True), [list(data), *(list(v) for v in data.values() if isinstance(v, dict)),
                                              list(data['usage_v1']['rows'])]


@pytest.mark.parametrize('schema', SCHEMAS)
def test_any_change_at_any_depth_is_in_the_next_save(local, schema):
    p = pilot(local)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work', '--tool', 'codex')
    delivery.tick('pilot')
    relay_command(local, 'fox', 'confirm', '--question', 'Continue?', '--recommend', 'Yes', '--action', 'M1A1')
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Use blue')

    def extend(data):
        grow(data, 2, 3)
        data['questions']['Q1']['snapshot'] = {'tokens': ['a', 'b']}
        data['worktrees'] = {'T1': {'id': 'T1', 'state': 'removed', 'worker': 'W1'}}
        data['scripts'] = {'S1': {'id': 'S1', 'state': 'finished', 'plan': 'P1', 'argv': ['a', 'b'], 'env': {}}}
        data['fox_usage'] = {'a': {'plan': 'P1'}, 'b': {'plan': 'P1'}}
        data['budget_revisions'] = {'P1': [{'revision': 1, 'value': None}]}

    edit(extend)
    migrate(schema)
    done, refused = Counter(), Counter()
    with store.locked('pilot'):
        data = store.load('pilot')
        for route, kind, mutate in mutations(copy.deepcopy(data)):
            target = route[:-1] if kind == 'change' else route
            original = copy.deepcopy(data)
            mutate(reach(data, target))
            before = identity()
            try:
                store.save('pilot', data)
            except (errors.Conflict, AttributeError, KeyError, TypeError):
                # Refused as malformed: what is stored stays.
                refused[kind] += 1
                assert identity() == before
                data = store.load('pilot')
                continue
            done[kind] += 1
            assert identity() != before, (route, kind)
            assert order(store.load('pilot')) == order(data), (route, kind)
            data.clear()
            data.update(original)
            store.save('pilot', data)
    assert min(done[kind] for kind in ('add', 'change', 'delete', 'reorder', 'append')) > 3, (done, refused)


@pytest.mark.parametrize('schema', SCHEMAS)
def test_the_copy_of_what_is_stored_shares_no_container_with_the_state(local, schema):
    pilot(local)
    edit(lambda data: grow(data, 2, 2))
    migrate(schema)
    with store.locked('pilot'):
        data = store.load('pilot')
        live = {id(box) for _, box in containers(data)}
        for _ in range(2):
            _, copied = data.stored
            assert not live & {id(box) for _, box in containers(copied)}
            data['workers']['W100']['rounds'].append({'round': 2, 'nested': {'list': []}})
            store.save('pilot', data)
            data['workers']['W100']['rounds'][-1]['nested']['list'].append(1)
            store.save('pilot', data)
            assert stored()['workers']['W100']['rounds'][-1]['nested'] == {'list': [1]}
            live = {id(box) for _, box in containers(data)}
    assert snapshot.copy({'a': ([1],)})['a'][0] == [1]


# ---------------------------------------------------------------- what a skipped save checks


@pytest.mark.parametrize('schema', SCHEMAS)
def test_an_unchanged_save_leaves_the_file(local, schema):
    pilot(local)
    migrate(schema)
    before, found = identity(), store.revision('pilot')
    with store.locked('pilot'):
        store.save('pilot', store.load('pilot'))
    assert identity() == before and store.revision('pilot') == found


@pytest.mark.unverified_saves
def test_a_file_replaced_or_removed_since_the_load_is_not_taken_for_unchanged(local):
    pilot(local)
    with store.locked('pilot'):
        data = store.load('pilot')
        wanted = stored()
        jsonfile.write_json_atomic(path(), {**wanted, 'run_state': 'paused'})
        store.save('pilot', data)
        assert stored() == wanted
        path().unlink()
        store.save('pilot', data)
        assert stored() == wanted
        path().write_text(json.dumps({**wanted, 'schema_version': 9}))
        with pytest.raises(errors.UnsupportedState):
            store.save('pilot', data)
        assert json.loads(path().read_text())['schema_version'] == 9


@pytest.mark.unverified_saves
@pytest.mark.parametrize('change', ['moved', 'rolled back', 'removed'])
def test_schema3_refuses_an_unchanged_save_over_other_storage(local, change):
    pilot(local)
    original = stored()
    migrate(3)
    with store.locked('pilot'):
        data = store.load('pilot')
        if change == 'moved':
            other = store.load('pilot')
            other['run_state'] = 'paused'
            store.save('pilot', other)
        elif change == 'rolled back':
            journal.publish(path(), original)
        else:
            path().unlink()
        before = path().read_bytes() if path().exists() else None
        with pytest.raises(errors.Conflict):
            store.save('pilot', data)
        assert (path().read_bytes() if path().exists() else None) == before


@pytest.mark.parametrize('schema', SCHEMAS)
def test_state_saved_after_the_lock_was_released_is_checked_again(local, schema):
    pilot(local)
    migrate(schema)
    with store.locked('pilot'):
        data = store.load('pilot')
    if schema == 3:
        with pytest.raises(errors.Conflict):
            store.save('pilot', data)
    else:
        before = identity()
        store.save('pilot', data)
        assert identity() == before


def broken(*_args, **_kwargs):
    raise sqlite3.OperationalError('disk full')


def refused(*_args, **_kwargs):
    raise OSError('No space left on device')


@pytest.mark.parametrize('schema,owner,name,failure', [
    (2, jsonfile, 'write_json_atomic', refused), (2, jsonfile.os, 'replace', refused), (2, jsonfile.os, 'fsync', refused),
    (3, journal, '_changes', broken), (3, journal, 'publish', refused), (3, jsonfile.os, 'replace', refused),
])
def test_a_failed_write_is_written_by_the_next_save(local, monkeypatch, schema, owner, name, failure):
    pilot(local)
    migrate(schema)
    with store.locked('pilot'):
        data = store.load('pilot')
        data['run_state'] = 'paused'
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, failure)
            with pytest.raises(OSError):
                store.save('pilot', data)
        assert stored()['run_state'] == 'running'
        store.save('pilot', data)
        assert stored()['run_state'] == 'paused'


def test_schema3_failing_after_the_pointer_was_replaced_still_conflicts(local, monkeypatch):
    pilot(local)
    migrate(3)
    with store.locked('pilot'):
        data = store.load('pilot')
        data['run_state'] = 'paused'
        with monkeypatch.context() as patch:
            patch.setattr(journal, '_sync_dir', refused)
            with pytest.raises(OSError):
                store.save('pilot', data)
        with pytest.raises(errors.Conflict):
            store.save('pilot', data)
    assert stored()['run_state'] == 'paused'


# ---------------------------------------------------------------- checkpoints around external effects


class Crash(BaseException):
    pass


@pytest.fixture
def sessions(local, monkeypatch):
    """A session which was never started or has stopped is not found, as for a real one."""
    get = Sessions.get

    def found(sid):
        if sid not in local.live or sid not in registry.load()['sessions']:
            raise SessionNotFound(sid)
        return get(sid)

    monkeypatch.setattr(Sessions, 'get', found)


def command(local, p, *args):
    local.here.session = p.fox
    return relay_command(local, 'fox', *args)


def report(local, p, wid):
    worker = store.load('pilot')['workers'][wid]
    result = p.folder / worker['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('done')
    local.here.session = worker['session']
    relay_command(local, 'worker', 'report', '--summary', 'done')


def running(local, p):
    wid = command(local, p, 'execute', 'M1A1', '--brief', 'Work', '--tool', 'codex')['worker']
    delivery.tick('pilot')
    session = store.load('pilot')['workers'][wid]['session']
    local.signal(session, 'Stop')
    delivery.tick('pilot')
    local.signal(session, 'Stop')
    return wid, session


def launches(local, session):
    return sum(launch.name == session for launch in local.launches)


def confirmed_interruption(worker):
    """A launch cut off before its session was made is a confirmed failure, which a relaunch can retry."""
    if worker['launch'] == 'failed':
        assert worker['launch_failure']['confirmed'] and worker['launch_failure']['reason'] == 'interrupted'
        assert attempts.retryable(store.load('pilot'), worker) is None


def launch(local, p):
    wid = command(local, p, 'execute', 'M1A1', '--brief', 'Work', '--tool', 'codex')['worker']
    session = store.load('pilot')['workers'][wid]['session']

    def judge():
        worker = store.load('pilot')['workers'][wid]
        done = launches(local, session)
        assert (worker['launch'], done) in (('started', 1), ('uncertain', 0), ('failed', 0))
        confirmed_interruption(worker)

    return judge


def send(local, p):
    _wid, session = running(local, p)
    mid = command(local, p, 'steer', 'M1A1', '--text', 'Use blue')['instruction']

    def judge():
        message = store.load('pilot')['messages'][mid]
        done = sum(text.startswith(f'[relay message {mid}]') for text in local.messages[session])
        assert (message['submission'], done) in (('submitted', 1), ('acknowledged', 1), ('uncertain', 0))

    return judge


def clear(local, p):
    wid, _ = running(local, p)
    report(local, p, wid)
    command(local, p, 'signoff', 'M1A1', '--checked', 'Read it')
    request = store.load('pilot')['clear_requested']['id']

    def judge():
        data = store.load('pilot')
        continued = [m for m in data['messages'].values() if m.get('continuation', {}).get('id') == request]
        # Never repeated, and done or not Fox is told once to continue.
        assert 'clear_requested' not in data and len(continued) == 1 and local.clears.count(p.fox) <= 1

    return judge


def stop(local, p):
    wid, session = running(local, p)
    command(local, p, 'give-up', 'M1A1', '--learned', 'No')

    def judge():
        assert store.load('pilot')['workers'][wid]['stopped'] and local.stops.count(session) == 1

    return judge


def budget_stop(local, p):
    wid, session = running(local, p)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--limit', '5', '--mode', 'stop-after-observation')

    def spend(data):
        data['usage_v1']['rows']['over'] = {
            'id': 'over', 'tool': 'codex', 'account_scope': 'x', 'thread': 't', 'request': 'r', 'at': 1.0,
            'interval_start': None, 'turn': None, 'effect': None, 'source': 'rollout', 'tokens': {'noncached': 9},
            'assignment': {'plan': 'P1', 'action': 'M1A1', 'attempt': wid, 'role': 'worker', 'round': 1,
                           'session': session}}

    edit(spend)

    def judge():
        data = store.load('pilot')
        worker = data['workers'][wid]
        assert worker['launch'] == 'budget-stopped' and local.stops.count(session) == 1
        assert sum(e['kind'] == 'worker.stopped' for e in data['events']) == 1
        assert sum('was stopped' in m['text'] for m in data['messages'].values()) == 1

    return judge


def replacement(local, p):
    wid, session = running(local, p)
    report(local, p, wid)
    new = command(local, p, 'push-back', 'M1A1', '--better', 'Again', '--fresh')['worker']
    fresh = store.load('pilot')['workers'][new]['session']

    def judge():
        workers = store.load('pilot')['workers']
        assert workers[wid]['stopped'] and local.stops.count(session) == 1
        assert (workers[new]['launch'], launches(local, fresh)) in (('started', 1), ('uncertain', 0), ('failed', 0))
        confirmed_interruption(workers[new])

    return judge


SCENARIOS = (launch, send, clear, stop, budget_stop, replacement)
MOST_COMMITS = 8


def commits(monkeypatch, at=None, when=None):
    """Count the commits of relay.json, crashing before or after number `at`."""
    real, made = jsonfile.write_json_atomic, []

    def write(target, data, *args, **kwargs):
        if target.name != 'relay.json':
            return real(target, data, *args, **kwargs)
        made.append(target)
        if len(made) == at and when == 'before':
            raise Crash
        real(target, data, *args, **kwargs)
        if len(made) == at and when == 'after':
            raise Crash

    monkeypatch.setattr(jsonfile, 'write_json_atomic', write)
    return made


def recover(monkeypatch):
    """Restarted ticks, later than a submission is waited for."""
    now = delivery.time.time
    with monkeypatch.context() as patch:
        patch.setattr(delivery.time, 'time', lambda: now() + 30)
        for _ in range(4):
            delivery.tick('pilot')


@pytest.mark.parametrize('schema', SCHEMAS)
@pytest.mark.parametrize('when', ['before', 'after'])
@pytest.mark.parametrize('at', range(1, MOST_COMMITS + 1))
@pytest.mark.parametrize('scenario', SCENARIOS)
def test_a_crash_at_any_commit_neither_loses_nor_repeats_an_effect(local, sessions, monkeypatch, scenario, at, when, schema):
    p = pilot(local)
    if schema == 3:
        migrate(3)
    judge = scenario(local, p)
    with monkeypatch.context() as patch:
        made = commits(patch, at, when)
        try:
            delivery.tick('pilot')
        except Crash:
            pass
    assert len(made) < MOST_COMMITS or at == MOST_COMMITS, 'Raise MOST_COMMITS to cover every commit'
    recover(monkeypatch)
    judge()


@pytest.mark.parametrize('schema', SCHEMAS)
def test_each_effect_happens_only_after_its_checkpoint_is_on_disk(local, monkeypatch, schema):
    p = pilot(local)
    migrate(schema)
    seen = []

    def on_disk(owner, name, record):
        real = getattr(owner, name)

        def effect(*args, **kwargs):
            seen.append((name, record(stored(), *args)))
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, effect)

    on_disk(ops, 'start', lambda data, *_: [w['launch'] for w in data['workers'].values() if w['status'] == 'open'])
    on_disk(ops, 'clear_after_turn', lambda data, *_: bool(data['clear_requested']['scheduled']))
    on_disk(ops, 'stop_session', lambda data, sid, *_: [w['status'] for w in data['workers'].values() if w['session'] == sid])
    session_type = type(Sessions.get(p.fox))
    on_disk(session_type, 'send', lambda data, session, text, *_: data['messages'][text[15:47]]['submission'])

    real, lifecycle = jsonfile.write_json_atomic, []
    wid = command(local, p, 'execute', 'M1A1', '--brief', 'Work', '--tool', 'codex')['worker']
    delivery.tick('pilot')
    session = store.load('pilot')['workers'][wid]['session']
    local.signal(session, 'Stop')
    mid = command(local, p, 'steer', 'M1A1', '--text', 'Use blue')['instruction']

    def write(target, data, *args, **kwargs):
        real(target, data, *args, **kwargs)
        if target.name == 'relay.json':
            lifecycle.append(stored()['messages'][mid]['submission'])

    with monkeypatch.context() as patch:
        patch.setattr(jsonfile, 'write_json_atomic', write)
        delivery.tick('pilot')
    assert [s for i, s in enumerate(lifecycle) if not i or lifecycle[i - 1] != s][-3:] == [
        'prepared', 'attempted', 'submitted']
    local.signal(session, 'Stop')
    report(local, p, wid)
    command(local, p, 'signoff', 'M1A1', '--checked', 'Read it')
    delivery.tick('pilot')
    assert ('start', ['starting']) in seen and ('clear_after_turn', True) in seen
    assert ('send', 'attempted') in seen and ('stop_session', ['accepted']) in seen


# ---------------------------------------------------------------- the sweep over real state


@pytest.mark.parametrize('schema', SCHEMAS)
def test_a_receipt_arriving_between_unchanged_passes_is_saved(local, schema):
    p = pilot(local)
    migrate(schema)
    tick, _ = service()
    _wid, _session = running(local, p)
    command(local, p, 'steer', 'M1A1', '--text', 'Use blue')
    for _ in range(4):
        tick()
    mid = next(m['id'] for m in stored()['messages'].values() if m['text'].endswith('Use blue'))
    assert stored()['messages'][mid]['submission'] == 'acknowledged'
    before = identity()
    tick()
    assert identity() == before
