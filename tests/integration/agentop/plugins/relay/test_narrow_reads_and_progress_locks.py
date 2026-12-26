"""What the project list, the app's status and the Progress Viewer read, and what they may see while Relay writes."""

from __future__ import annotations

import itertools
import json
import logging
import multiprocessing
import os
import shutil
import sqlite3
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop import jsonfile, paths
from agentop.api import create_app
from agentop.core import Projects, project_records
from agentop.plugin import DEFAULT_ROOT
from agentop.plugins.relay import (
    cli,
    documents,
    errors,
    http,
    journal,
    migration,
    plans,
    progress,
    relay,
    results,
    schema,
    storage,
)
from agentop.plugins.relay import store as relay_store
from agentop.plugins.relay.names import ROLE_NAMES
from agentop.service.v3.common import plugins as plugin_mod
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.stream import SessionStream
from tests.support.fixtures import signed_in
from tests.support.relay import PAIR_ARGS, local, relay_command

__all__ = ['local']


def _make_project(local, name='pilot', count=1):
    local.set_flags(relay=True)
    relay_command(local, 'create', name, *PAIR_ARGS)
    project = Projects.find(name)
    data = relay_store.load(name)
    plan = plans.normalize({
        'schema_version': 1,
        'direction': 'Verify Relay',
        'milestones': [{'title': 'Pilot', 'actions': [
            {'title': f'Check {n}', 'goal': f'Verify {n}', 'acceptance': [f'Evidence {n}']}
            for n in range(1, count + 1)
        ]}],
    })
    plan.update(id='P1', approval='Owner approved', created_at=1.0)
    data.update(plans={'P1': plan}, current_plan='P1', run_state='running')
    fox = f'{name}-fox'
    data['roles']['fox'] = {'session': fox, 'generation': fox, 'ready': True, 'oriented': True}
    with relay_store.locked(name):
        relay_store.save(name, data)
    documents.render(project, data)
    return project


def _make_app():
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app = FastAPI()
    app.include_router(api.routes, prefix='/relay')
    return app


def _populate_history(name: str, ended_workers: int, usage_rows: int, *, second_plan: bool = False):
    project = Projects.find(name)
    data = relay_store.load(name)
    data['plans']['P1']['milestones'][0]['actions'][0]['status'] = 'in_progress'
    for i in range(1, ended_workers + 1):
        wid = f'W{i}'
        artifact = f'results/P1/{wid}/report.md'
        data['workers'][wid] = {
            'id': wid, 'plan': 'P1', 'action': 'M1A1', 'coordinator': 'fox', 'session': f'{name}-{wid}',
            'tool': 'codex', 'model': None, 'artifact': artifact, 'artifact_layout': 1,
            'status': 'accepted', 'goal': 'Verify', 'acceptance': ['Done'], 'brief': 'brief ' * 10,
            'opened_at': float(i), 'closed_at': float(i + 1), 'stopped': True,
            'rounds': [{'round': 1, 'sent_at': float(i), 'reported_at': float(i + 1),
                        'artifact': artifact, 'summary': f'summary {i}'}],
        }
    open_wid = f'W{ended_workers + 1}'
    data['workers'][open_wid] = {
        'id': open_wid, 'plan': 'P1', 'action': 'M1A1', 'coordinator': 'fox', 'session': f'{name}-{open_wid}',
        'tool': 'codex', 'model': None, 'artifact': f'results/P1/{open_wid}/report.md', 'artifact_layout': 1,
        'status': 'open', 'goal': 'Current', 'acceptance': ['Done'], 'brief': 'open brief',
        'opened_at': 10_000.0, 'stopped': False,
        'rounds': [{'round': r, 'sent_at': 10_000.0 + r, 'summary': f'round {r}'} for r in range(1, 5)],
    }
    ledger = data.setdefault('usage_v1', {'epochs': {}, 'threads': {}, 'streams': {}, 'rows': {}, 'coverage': {}})
    for i in range(usage_rows):
        ledger['rows'][f'u{i}'] = {
            'id': f'u{i}', 'tool': 'codex', 'thread': f't{i % 10}', 'source': 'rollout',
            'request': str(i), 'account_scope': 'fixture', 'turn': None, 'at': i,
            'tokens': {'input': 3, 'cached': 1, 'output': 2, 'noncached': 4},
            'assignment': {'plan': 'P1', 'action': 'M1A1', 'role': 'worker', 'attempt': 'W1', 'round': 1},
        }
    data['questions'] = {
        'Q1': {'id': 'Q1', 'plan': 'P1', 'question': 'open 1', 'recommend': 'yes', 'owner_only': True,
               'created_at': 1.0, 'answer': None},
        'Q2': {'id': 'Q2', 'plan': 'P1', 'question': 'answered', 'recommend': 'yes', 'owner_only': True,
               'created_at': 2.0, 'answer': 'yes', 'answered_by': 'owner', 'answered_at': 3.0},
        'Q3': {'id': 'Q3', 'plan': 'P1', 'question': 'cancelled', 'recommend': 'yes', 'owner_only': True,
               'created_at': 4.0, 'answer': None, 'cancelled_at': 5.0},
        'Q4': {'id': 'Q4', 'plan': 'P1', 'question': 'superseded', 'recommend': 'yes', 'owner_only': True,
               'created_at': 6.0, 'answer': None, 'superseded': True},
    }
    if second_plan:
        data['plans']['P2'] = {
            'id': 'P2', 'direction': 'Second direction', 'created_at': 20_000.0, 'approval': 'yes',
            'milestones': [{'id': 'M1', 'title': 'M1', 'actions': [
                {'id': 'M1A1', 'title': 'Second action', 'goal': 'Do', 'acceptance': ['Done'],
                 'depends_on': [], 'status': 'in_progress', 'push_backs': 0, 'allowance': 0},
            ]}],
        }
        data['current_plan'] = 'P2'
        data['questions']['Q5'] = {
            'id': 'Q5', 'plan': 'P1', 'question': 'old plan still open', 'recommend': 'yes',
            'owner_only': True, 'created_at': 7.0, 'answer': None,
        }
        p2_wid = f'W{ended_workers + 2}'
        data['workers'][p2_wid] = {
            'id': p2_wid, 'plan': 'P2', 'action': 'M1A1', 'coordinator': 'fox', 'session': f'{name}-{p2_wid}',
            'tool': 'codex', 'model': None, 'artifact': f'results/P2/{p2_wid}/report.md', 'artifact_layout': 1,
            'status': 'accepted', 'goal': 'Second', 'acceptance': ['Done'], 'brief': 'second',
            'opened_at': 20_001.0, 'closed_at': 20_002.0, 'stopped': True,
            'rounds': [{'round': 1, 'sent_at': 20_001.0, 'reported_at': 20_002.0, 'summary': 'p2 done'}],
        }
    with relay_store.locked(name):
        relay_store.save(name, data)
    documents.render(project, data)
    return project, data


def _db_file(project):
    raw = json.loads((project.meta_dir / 'relay.json').read_text())
    return project.meta_dir / journal.ROOT / raw['storage_generation'] / journal.DB


@pytest.fixture
def reads(monkeypatch):
    """Rows fetched from and steps run in Relay's record databases, and the relay.json bytes decoded."""
    counts = Counter()
    connect, loads = journal._connect, json.loads

    class Database:
        def __init__(self, db):
            self.db = db
            db.set_progress_handler(lambda: counts.update(steps=1), 1)

        def execute(self, *args):
            counts['queries'] += 1
            return Rows(self.db.execute(*args))

    class Rows:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            return self

        def __next__(self):
            row = next(self.cursor)
            counts['rows'] += 1
            return row

        def fetchone(self):
            return next(self, None)

        def fetchmany(self, size):
            return list(itertools.islice(self, size))

    @contextmanager
    def counted(path, *, readonly=False):
        with connect(path, readonly=readonly) as db:
            yield Database(db) if readonly else db

    def decode(payload, *args, **kwargs):
        if 'schema_version' in (payload if isinstance(payload, str) else payload.decode(errors='replace')):
            counts['decodes'] += 1
        return loads(payload, *args, **kwargs)

    monkeypatch.setattr(journal, '_connect', counted)
    monkeypatch.setattr(json, 'loads', decode)
    return counts


def _counted(reads, operation):
    reads.clear()
    result = operation()
    return result, dict(reads)


@pytest.mark.parametrize('staged', [False, True])
def test_schema3_narrow_reads_independent_of_history_size(local, reads, staged):
    for name, workers, rows in (('small', 20, 200), ('large', 400, 20_000)):
        project = _make_project(local, name)
        _populate_history(name, workers, rows, second_plan=True)
        migration.migrate(project, apply=True)
        if staged:
            # A writer that died before publishing leaves a later revision, so "last IS NULL" no longer finds the rows.
            with closing(sqlite3.connect(_db_file(project))) as db, db:
                db.execute("INSERT INTO commits SELECT 2, generation FROM commits")
    _, full = _counted(reads, lambda: relay_store.state('large'))
    assert full['rows'] > 20_000

    with TestClient(_make_app()) as client:
        cost = {}
        for name in ('small', 'large'):
            response, cost[name] = _counted(reads, lambda: client.get(f'/relay/projects/{name}/status/summary'))
            assert response.json()['open_questions'] == 2
            assert len(response.content) < 250
        assert cost['small'] == cost['large']
        assert cost['large']['rows'] <= 9 and cost['large']['steps'] < 500 and cost['large']['decodes'] == 1
        response, listed = _counted(reads, lambda: client.get('/relay/projects'))
        assert [row['name'] for row in response.json()] == ['small', 'large']
        assert listed == {key: 2 * value for key, value in cost['large'].items()}


def test_progress_expands_only_the_requested_direction(local, reads):
    project = _make_project(local, 'hist')
    _populate_history(project.name, 200, 500, second_plan=True)
    before = {n: progress.read(project.name, n) for n in (None, 1, 2, 9)}
    migration.migrate(project, apply=True)

    views, rows = {}, {}
    for n in before:
        views[n], cost = _counted(reads, lambda: progress.read(project.name, n))
        rows[n] = cost['rows']
    assert views == before
    assert [w['id'] for w in views[2]['completed']] == ['W202'] and len(views[1]['completed']) == 200
    assert [len(w['rounds']) for w in views[1]['active']] == [4]
    assert rows[2] < 40 < 400 < rows[1]


@pytest.mark.parametrize('change', [
    "UPDATE records SET payload = json_set(payload, '$.goal', 'tampered') WHERE section = 'workers' AND key = 'W4'",
    "UPDATE records SET payload = json_set(payload, '$.direction', 'tampered') WHERE section = 'plans' AND key = 'P2'",
    "UPDATE records SET payload = '{' WHERE section = 'workers' AND key = 'W1'",
    "DELETE FROM records WHERE section = 'rounds/W4'",
])
def test_progress_still_checks_the_pointer_against_open_records(local, change):
    project = _make_project(local, 'tampered')
    _populate_history(project.name, 3, 5, second_plan=True)
    migration.migrate(project, apply=True)
    with closing(sqlite3.connect(_db_file(project))) as db, db:
        db.execute(change)
    with pytest.raises(errors.UnsupportedState):
        progress.read(project.name, 2)


def test_schema2_decodes_once_per_change_across_routes_and_clients(local, reads):
    _make_project(local, 's2-small')
    _make_project(local, 's2-large')
    _populate_history('s2-small', 20, 200)
    project, data = _populate_history('s2-large', 400, 20_000)
    summary = '/relay/projects/s2-large/status/summary'
    with TestClient(_make_app()) as a, TestClient(_make_app()) as b:
        first, cost = _counted(reads, lambda: a.get('/relay/projects'))
        assert len(first.json()) == 2 and cost == {'decodes': 2}
        sizes = {len(client.get(f'/relay/projects/{name}/status/summary').content)
                 for client in (a, b) for name in ('s2-small', 's2-large')}
        assert len(sizes) == 1
        assert b.get('/relay/projects').json() == first.json() and a.get('/relay/projects/closed').json() == []
        assert reads['decodes'] == 2

        # Settings are not in relay.json.
        project_records.save(project.name, settings={**project.settings, 'fox': {'tool': 'claude', 'model': 'opus'}})
        assert a.get(summary).json()['roles']['fox'] == {'tool': 'claude', 'effective_model': 'opus'}
        assert reads['decodes'] == 2

        data['run_state'] = 'paused'
        relay_store.save(project.name, data)
        after, cost = _counted(reads, lambda: a.get(summary).json())
        assert after['run_state'] == 'paused' and cost == {'decodes': 1}
        assert _counted(reads, lambda: (b.get(summary).json(), len(b.get('/relay/projects').json()))) == ((after, 2), {})


@pytest.mark.parametrize('index', ['stale', 'corrupt', 'wrong'])
def test_the_summary_does_not_depend_on_the_schema2_index(local, index):
    project = _make_project(local, 'idx')
    _, data = _populate_history(project.name, 3, 5)
    storage.rebuild(project)
    if index == 'stale':
        data['run_state'] = 'paused'
        relay_store.save(project.name, data)
    elif index == 'corrupt':
        (project.meta_dir / storage.FILENAME).write_bytes(b'corrupt')
    else:
        with closing(sqlite3.connect(project.meta_dir / storage.FILENAME)) as db, db:
            db.execute("UPDATE projection SET current_status = '{}'")
    assert relay.status_summary(project)['run_state'] == data['run_state']


def _paused_decode(monkeypatch, *, fail=False):
    """Stop the first relay.json decode until told to go on."""
    entered, resume, calls = threading.Event(), threading.Event(), []
    loads = json.loads

    def decode(payload, *args, **kwargs):
        if isinstance(payload, bytes):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert resume.wait(10)
                if fail:
                    raise OSError('read failed')
        return loads(payload, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', decode)
    return entered, resume, calls


@pytest.mark.parametrize('fail', [False, True])
def test_concurrent_readers_share_one_decode_and_survive_a_failing_one(local, monkeypatch, fail):
    project = _make_project(local)
    waiting = threading.Semaphore(0)

    class Lock:
        real = threading.Lock()

        def __enter__(self):
            waiting.release()
            self.real.acquire()

        def __exit__(self, *_):
            self.real.release()

    monkeypatch.setattr(relay, '_SUMMARY_LOCK', Lock())
    entered, resume, calls = _paused_decode(monkeypatch, fail=fail)
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(relay.status_summary, project)
        assert entered.wait(10)
        others = [pool.submit(relay.status_summary, project) for _ in range(3)]
        for _ in range(4):
            assert waiting.acquire(timeout=10)
        resume.set()
        assert {other.result(10)['run_state'] for other in others} == {'running'}
        if fail:
            with pytest.raises(OSError, match='read failed'):
                first.result(10)
        else:
            assert first.result(10) == others[0].result()
    assert len(calls) == (2 if fail else 1)


def test_a_file_replaced_during_the_read_is_not_kept_as_current(local, monkeypatch):
    project = _make_project(local)
    entered, resume, calls = _paused_decode(monkeypatch)
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(relay.status_summary, project)
        assert entered.wait(10)
        data = relay_store.load(project.name)
        data['run_state'] = 'paused'
        relay_store.save(project.name, data)
        resume.set()
        assert old.result(10)['run_state'] == 'running'
    assert relay.status_summary(project)['run_state'] == 'paused'
    assert len(calls) == 2


def test_the_summary_cache_is_bounded_and_forgets_deleted_projects(local, monkeypatch):
    monkeypatch.setattr(relay, '_SUMMARY_CACHE', {})
    monkeypatch.setattr(relay, '_SUMMARY_CACHE_MAX', 2)
    projects = [_make_project(local, name) for name in ('one', 'two', 'three')]
    assert [p.name for p in relay.list_projects()] == ['one', 'two', 'three']
    assert len(relay._SUMMARY_CACHE) == 2

    settings = projects[2].settings
    shutil.rmtree(projects[2].dir)
    relay.list_projects()
    assert not [key for key in relay._SUMMARY_CACHE if '/three/' in key]
    recreated = Projects.create('three', owner='relay', fresh=True, settings=settings)
    assert relay.status_summary(recreated)['run_state'] == 'idle'


@pytest.mark.parametrize('schema', [2, 3])
def test_narrow_summary_matches_full_overview_across_varied_states(local, schema):
    p = _make_project(local, name=f'cmp-{schema}', count=1)
    project, data = _populate_history(p.name, ended_workers=5, usage_rows=20, second_plan=True)
    if schema == 3:
        migration.migrate(project, apply=True)
    here = (data['roles']['fox']['session'], p.name)
    local.here.session = here[0]

    def check(expected_state):
        proj = Projects.find(p.name)
        full = cli.status_of(proj, here)
        narrow = relay.status_summary(proj)
        assert narrow == {
            'run_state': full['run_state'],
            'open_questions': sum(1 for q in full['decisions'] if not q.get('answer')),
            'roles': {r: {'tool': full['roles'][r]['tool'], 'effective_model': full['roles'][r]['effective_model']}
                      for r in ROLE_NAMES},
        }
        assert narrow['run_state'] == expected_state
        # Detailed CLI views remain compatible.
        assert cli.status_of(proj, here, identity='W1')['record']['id'] == 'W1'
        assert cli.status_of(proj, here, history=True)['action_closures'] == []

    check('running')
    for state_name in ('paused', 'closing', 'closed'):
        with relay_store.locked(p.name):
            current = relay_store.load(p.name)
            current['run_state'] = state_name
            relay_store.save(p.name, current)
        check(state_name)
    with relay_store.locked(p.name):
        current = relay_store.load(p.name)
        current['questions']['Q1'].update(answer='yes', answered_by='owner', answered_at=9.0)
        relay_store.save(p.name, current)
    check('closed')
    project_records.save(p.name, settings={**project.settings, 'paxton': {'tool': 'claude', 'model': 'claude-opus-5-5'}})
    check('closed')
    relay.reopen_project(p.name)
    check('idle')


def test_listing_and_summary_error_handling_auth_and_isolation(local, caplog):
    good_open = _make_project(local, name='good-open', count=1)
    good_closed = _make_project(local, name='good-closed', count=1)
    closed_data = relay_store.load(good_closed.name)
    closed_data['run_state'] = 'closed'
    relay_store.save(good_closed.name, closed_data)
    migration.migrate(Projects.find(good_closed.name), apply=True)

    settings = {'paxton': {'tool': 'codex', 'model': None}, 'fox': {'tool': 'codex', 'model': None}}
    def make_bad(name, raw):
        proj = Projects.create(name, owner='relay', fresh=True, settings=settings)
        (proj.meta_dir / 'relay.json').write_bytes(raw)
        return proj

    make_bad('bad-schema1', json.dumps({'schema_version': 1}).encode())
    make_bad('bad-schema99', json.dumps({'schema_version': 99}).encode())
    make_bad('bad-missing-schema', b'{}')
    make_bad('bad-malformed', b'{not json')
    make_bad('bad-array', b'[]')
    make_bad('bad-questions', json.dumps({**schema.fresh(), 'questions': []}).encode())
    make_bad('bad-run-state', json.dumps({**schema.fresh(), 'run_state': None}).encode())
    make_bad('bad-roles', json.dumps({**schema.fresh(), 'roles': {'paxton': 1}}).encode())
    make_bad('bad-track-pin', json.dumps({**schema.fresh(), 'next_direction_track': 'oops'}).encode())

    missing_db = _make_project(local, name='bad-s3-missing-db', count=1)
    migration.migrate(Projects.find(missing_db.name), apply=True)
    _db_file(Projects.find(missing_db.name)).unlink()

    corrupt_db = _make_project(local, name='bad-s3-corrupt-db', count=1)
    migration.migrate(Projects.find(corrupt_db.name), apply=True)
    _db_file(Projects.find(corrupt_db.name)).write_bytes(b'not sqlite')

    missing_commit = _make_project(local, name='bad-s3-missing-commit', count=1)
    migration.migrate(Projects.find(missing_commit.name), apply=True)
    with closing(sqlite3.connect(_db_file(Projects.find(missing_commit.name)))) as db, db:
        db.execute('DELETE FROM commits')

    bad_root = _make_project(local, name='bad-s3-root-mismatch', count=1)
    migration.migrate(Projects.find(bad_root.name), apply=True)
    with closing(sqlite3.connect(_db_file(Projects.find(bad_root.name)))) as db, db:
        db.execute("UPDATE records SET payload = '\"closed\"' WHERE section = '' AND key = 'run_state'")

    bad_question = _make_project(local, name='bad-s3-cancelled-q', count=1)
    migration.migrate(Projects.find(bad_question.name), apply=True)
    ptr_path = Projects.meta_dir(bad_question.name) / 'relay.json'
    ptr = json.loads(ptr_path.read_text())
    ptr['questions']['Q9'] = {'id': 'Q9', 'answer': None, 'cancelled_at': 1.0}
    jsonfile.write_json_atomic(ptr_path, ptr)

    missing_ptr = _make_project(local, name='bad-s3-missing-ptr', count=1)
    migration.migrate(Projects.find(missing_ptr.name), apply=True)
    (Projects.meta_dir(missing_ptr.name) / 'relay.json').unlink()

    Projects.create('foreign', owner='project-relay', fresh=True, settings=settings)

    with caplog.at_level(logging.WARNING):
        with TestClient(_make_app()) as client:
            assert [r['name'] for r in client.get('/relay/projects').json()] == [good_open.name]
            assert [r['name'] for r in client.get('/relay/projects/closed').json()] == [good_closed.name]
            for name in ('bad-schema1', 'bad-schema99', 'bad-missing-schema', 'bad-array', 'bad-track-pin',
                         'bad-questions', 'bad-run-state', 'bad-roles',
                         'bad-s3-missing-db', 'bad-s3-corrupt-db', 'bad-s3-missing-commit',
                         'bad-s3-root-mismatch', 'bad-s3-cancelled-q', 'bad-s3-missing-ptr'):
                assert client.get(f'/relay/projects/{name}/status/summary').status_code == 409
            assert client.get('/relay/projects/bad-malformed/status/summary').status_code == 502
            for name in ('foreign', 'does-not-exist'):
                r = client.get(f'/relay/projects/{name}/status/summary')
                assert r.status_code == 404 and r.json()['detail'] == 'No such project'
    assert 'Cannot list Relay bad-malformed:' in caplog.text

    # Auth gate on /status/summary matches /status through the real service app.
    import sys

    from agentop.core import SessionTracker
    from agentop.core import records as registry
    modules = {name: mod for name, mod in sys.modules.items() if name.startswith('agentop.plugins.relay')}
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(SessionTracker, '_collect', staticmethod(lambda with_meta: ({}, registry.load()['sessions'], [])))
            patch.setattr(plugin_mod.PluginAPI, 'task', lambda self, factory: None)
            store = SessionStream(tick_seconds=3600)
            host = plugin_mod.PluginHost(store, roots=[DEFAULT_ROOT], data_dir=paths.data_dir())
            patch.setattr(host, '_folders', lambda: [DEFAULT_ROOT / 'relay'])
            app = create_app(Config(), Identity('svc', 'tok', 'box'), store, host, clients=signed_in('test-token'))
            with TestClient(app) as live:
                assert live.get(f'/api/v3/plugin/relay/projects/{good_open.name}/status/summary').status_code == 401
                headers = {'Authorization': 'Bearer test-token'}
                assert live.get(f'/api/v3/plugin/relay/projects/{good_open.name}/status/summary', headers=headers).status_code == 200
                assert live.get('/api/v3/plugin/relay/projects/foreign/status/summary', headers=headers).status_code == 404
    finally:
        for name in [name for name in sys.modules if name.startswith('agentop.plugins.relay')]:
            del sys.modules[name]
        sys.modules.update(modules)


def _hold_exclusive_lock(name: str, ready, release, gave_up):
    with relay_store.locked(name):
        ready.set()
        if not release.wait(10):
            gave_up.set()


@pytest.mark.parametrize('schema', [2, 3])
def test_progress_returns_while_other_process_holds_exclusive_relay_lock(local, schema):
    p = _make_project(local, name=f'lockfree-{schema}', count=1)
    project, _ = _populate_history(p.name, ended_workers=5, usage_rows=20)
    if schema == 3:
        migration.migrate(project, apply=True)

    ctx = multiprocessing.get_context('fork')
    ready, release, gave_up = ctx.Event(), ctx.Event(), ctx.Event()
    holder = ctx.Process(target=_hold_exclusive_lock, args=(p.name, ready, release, gave_up))
    holder.start()
    try:
        assert ready.wait(10)
        view = progress.read(p.name)
        assert not gave_up.is_set()
        assert view['generation'] == 1 and len(view['completed']) == 5
        assert 'Verify Relay' in view['direction'] and 'Check 1' in view['plan']
    finally:
        release.set()
        holder.join(10)
    assert holder.exitcode == 0


@pytest.mark.parametrize('schema', [2, 3])
def test_slow_artifact_scan_does_not_block_writer(local, monkeypatch, schema):
    p = _make_project(local, name=f'scan-{schema}', count=1)
    project, _ = _populate_history(p.name, ended_workers=3, usage_rows=10)
    if schema == 3:
        migration.migrate(project, apply=True)

    in_scan, allow_finish = threading.Event(), threading.Event()
    real_by_action = results.by_action

    def slow_scan(*args, **kwargs):
        in_scan.set()
        allow_finish.wait(10)
        return real_by_action(*args, **kwargs)

    monkeypatch.setattr(results, 'by_action', slow_scan)
    reader_out = []
    reader = threading.Thread(target=lambda: reader_out.append(progress.read(p.name)))
    reader.start()
    assert in_scan.wait(10)

    # Writer must acquire LOCK_EX immediately without waiting for the artifact scan.
    with relay_store.locked(p.name, wait=False):
        data = relay_store.load(p.name)
        data['plans']['P1']['direction'] = 'Updated during scan'
        data['plans']['P1']['milestones'][0]['actions'][0]['status'] = 'done'
        relay_store.save(p.name, data)
        documents.render(project, data)

    allow_finish.set()
    reader.join(10)
    assert len(reader_out) == 1
    # All of the state is from before the write, and the documents, read before the scan, with it.
    assert reader_out[0]['actions'][0]['status'] == 'in_progress'
    assert 'Updated during scan' not in reader_out[0]['direction']
    assert progress.read(p.name)['actions'][0]['status'] == 'done'


def _commit_steps(name, steps, read_done, finished):
    for step in range(1, steps + 1):
        with relay_store.locked(name):
            data = relay_store.load(name)
            action = data['plans']['P1']['milestones'][0]['actions'][0]
            action['title'] = f'rev-{step}'
            data['workers'][f'WC{step}'] = {**data['workers']['W1'], 'id': f'WC{step}', 'goal': f'rev-{step}'}
            data['run_state'] = 'paused' if step % 2 else 'running'
            data['questions'] = {f'Q{n}': {'id': f'Q{n}', 'plan': 'P1', 'answer': None} for n in range(step % 2)}
            relay_store.save(name, data)
            documents.render(Projects.find(name), data)
        # Every commit is followed by a whole read, so the reads are spread over the commits.
        for _ in range(2):
            assert read_done.acquire(timeout=20)
    finished.set()


@pytest.mark.parametrize('schema', [2, 3])
def test_reads_during_another_process_commits_are_never_torn(local, schema):
    project = _make_project(local, f'race-{schema}')
    _populate_history(project.name, 2, 10)
    with relay_store.locked(project.name):
        data = relay_store.load(project.name)
        data['questions'] = {}
        relay_store.save(project.name, data)
    if schema == 3:
        migration.migrate(project, apply=True)
    ctx = multiprocessing.get_context('fork')
    read_done, finished = ctx.Semaphore(0), ctx.Event()
    writer = ctx.Process(target=_commit_steps, args=(project.name, 20, read_done, finished))
    writer.start()
    seen = set()
    while not finished.is_set() and writer.is_alive():
        view = progress.read(project.name)
        title = view['actions'][0]['title']
        step = int(title.removeprefix('rev-')) if title.startswith('rev-') else 0
        assert {w['id'] for w in view['completed'] if w['id'].startswith('WC')} == {f'WC{n}' for n in range(1, step + 1)}
        # Each document is whole, though it may be of a neighbouring revision.
        assert view['plan'].startswith('# P1 plan') and view['plan'].endswith('- Evidence 1\n')
        summary = relay.status_summary(project)
        assert (summary['run_state'], summary['open_questions']) in {('paused', 1), ('running', 0)}
        seen.add(step)
        read_done.release()
    writer.join(20)
    assert writer.exitcode == 0
    assert len(seen) > 5
    assert progress.read(project.name)['actions'][0]['title'] == 'rev-20'


def test_progress_sees_old_revision_while_schema3_writer_staged_next_and_handles_migration_rollback(local, monkeypatch):
    p = _make_project(local, name='staged', count=1)
    project, _ = _populate_history(p.name, ended_workers=2, usage_rows=10)
    migration.migrate(project, apply=True)

    staged, resume = threading.Event(), threading.Event()
    real_publish = journal.publish

    def pause_publish(path, data):
        if path.name == 'relay.json' and data.get('schema_version') == journal.SCHEMA:
            staged.set()
            resume.wait(10)
        return real_publish(path, data)

    monkeypatch.setattr(journal, 'publish', pause_publish)

    def writer():
        with relay_store.locked(p.name):
            data = relay_store.load(p.name)
            data['plans']['P1']['milestones'][0]['actions'][0]['title'] = 'next-rev'
            relay_store.save(p.name, data)

    t = threading.Thread(target=writer)
    t.start()
    assert staged.wait(10)
    assert progress.read(p.name)['actions'][0]['title'] == 'Check 1'
    resume.set()
    t.join(10)
    assert progress.read(p.name)['actions'][0]['title'] == 'next-rev'

    # Rollback to schema 2 and back to schema 3 while reader runs across the boundary.
    monkeypatch.setattr(journal, 'publish', real_publish)
    assert migration.migrate(project, rollback=True)['schema'] == 2
    assert progress.read(p.name)['actions'][0]['title'] == 'next-rev'
    assert migration.migrate(project, apply=True)['schema'] == 3
    assert progress.read(p.name)['actions'][0]['title'] == 'next-rev'


@pytest.mark.parametrize('umask, mode', [(0o022, 0o644), (0o077, 0o600)])
def test_generated_documents_follow_the_umask_and_keep_their_mode_and_links(tmp_path, umask, mode):
    document, linked = tmp_path / 'PLAN.md', tmp_path / 'linked.md'
    previous = os.umask(umask)
    try:
        documents.write_text(document, 'one')
    finally:
        os.umask(previous)
    assert document.stat().st_mode & 0o777 == mode
    document.chmod(0o640)
    linked.symlink_to(document)
    documents.write_text(linked, 'two')
    assert linked.is_symlink() and document.read_text() == 'two'
    assert document.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in tmp_path.iterdir()) == ['PLAN.md', 'linked.md']


def test_atomic_render_and_disappearing_result_file(local, monkeypatch):
    p = _make_project(local, name='atomic-doc', count=1)
    project, data = _populate_history(p.name, ended_workers=1, usage_rows=5)
    plan_path = project.dir / 'track/1/PLAN.md'
    old_ino = plan_path.stat().st_ino
    data['plans']['P1']['milestones'][0]['actions'][0]['title'] = 'Replaced atomically'
    documents.render(project, data)
    assert plan_path.stat().st_ino != old_ino
    assert 'Replaced atomically' in plan_path.read_text()

    folder = project.dir / 'results'
    folder.mkdir(exist_ok=True)
    vanishing = folder / 'P1_M1A1_vanishing.md'
    vanishing.write_text('bye')
    real_entry = results._entry

    def race_entry(base, path, task, kind):
        if path == vanishing:
            vanishing.unlink()
        return real_entry(base, path, task, kind)

    monkeypatch.setattr(results, '_entry', race_entry)
    view = progress.read(p.name)
    problems = {r['name']: r['problem'] for r in view['actions'][0]['results']}
    assert problems['P1_M1A1_vanishing.md'] == 'missing'
