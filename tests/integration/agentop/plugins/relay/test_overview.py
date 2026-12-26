"""The app's overview: what holds work up, partial data beside whole data, and what one answer may read."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop.core import Projects, SessionNotFound, Sessions
from agentop.core.tmux import Session
from agentop.plugins.relay import (
    budget,
    health,
    http,
    journal,
    migration,
    overview,
    schema,
)
from agentop.plugins.relay import store as relay_store
from tests.support.relay import local

__all__ = ['local']

NOW = 1_800_000_000.0
SETTINGS = {'paxton': {'tool': 'codex', 'model': None}, 'fox': {'tool': 'claude', 'model': 'opus'}}
_WATCHERS: list = []


@pytest.fixture(scope='module', autouse=True)
def audit():
    # A hook can't be removed, so it stays and tells whoever is watching.
    sys.addaudithook(lambda event, args: [w(event, args) for w in _WATCHERS] if event in ('open', 'sqlite3.connect') else None)


@contextmanager
def opened():
    """Every file any thread of this process opens meanwhile, by path."""
    paths = []

    def watch(_event, args):
        if isinstance(args[0], (str, bytes, os.PathLike)):
            paths.append(os.fsdecode(args[0]).removeprefix('file://').partition('?')[0])

    _WATCHERS.append(watch)
    try:
        yield paths
    finally:
        _WATCHERS.remove(watch)


def worker(wid, action='M1A1', *, status='open', plan='P1', launch='started', rounds=None, **fields):
    return {'id': wid, 'plan': plan, 'action': action, 'question': None, 'coordinator': 'fox', 'session': f's-{wid}',
            'tool': 'claude', 'model': 'opus', 'artifact': f'results/{plan}/{wid}/report.md', 'status': status, 'goal': 'G',
            'acceptance': ['A'], 'brief': 'secret brief', 'opened_at': NOW, 'launch': launch,
            'launch_identity': {'pid': 1, 'started_at': 1.0} if launch == 'started' else None,
            'rounds': rounds or [{'round': 1, 'sent_at': NOW}],
            **({} if status == 'open' else {'closed_at': NOW + 1, 'stopped': True}), **fields}


def reading(wid, tokens, *, action='M1A1', plan='P1'):
    return {'id': f'{wid}-{tokens}', 'tool': 'claude', 'thread': f't-{wid}', 'source': 'transcript', 'at': NOW,
            'tokens': {'input': tokens, 'cache_read': 0, 'cache_creation': 0, 'output': 0, 'noncached': tokens},
            'assignment': {'plan': plan, 'action': action, 'role': 'worker', 'attempt': wid, 'round': 1, 'session': f's-{wid}'}}


def make(name, *, statuses=('pending',), after=None, workers=(), readings=(), save=True, **state):
    project = Projects.create(name, owner='relay', fresh=True, settings=json.loads(json.dumps(SETTINGS)))
    data = schema.fresh()
    actions = [{'id': f'M1A{n}', 'title': f'{name} action {n}', 'goal': 'G', 'acceptance': ['A'], 'status': status,
                'depends_on': (after or {}).get(f'M1A{n}', []), 'push_backs': 0, 'allowance': 0}
               for n, status in enumerate(statuses, 1)]
    data.update(current_plan='P1', run_state='running', plans={'P1': {
        'id': 'P1', 'direction': f'Direction of {name}', 'created_at': NOW, 'approval': 'yes',
        'milestones': [{'id': 'M1', 'title': 'One', 'actions': actions}]}})
    data['workers'] = {w['id']: w for w in workers}
    data['usage_v1'] = {
        'epochs': {w['session']: {'session': w['session'], 'tool': w['tool'], 'role': 'worker', 'action': w['action'], 'attempt': w['id'],
                                  'plans': [{'at': 0, 'plan': 'P1'}], 'threads': [f't-{w["id"]}'], 'started_at': 0} for w in workers},
        'threads': {}, 'streams': {}, 'rows': {r['id']: r for r in readings},
        'coverage': {f'c-{r["thread"]}': {'status': 'observed', 'tool': 'claude', 'thread': r['thread'], 'parent': None} for r in readings}}
    data.update(state)
    if save:
        write(name, data)
    return project, data


def write(name, data):
    with relay_store.locked(name):
        relay_store.save(name, data)


def question(qid='Q1', **fields):
    return {'id': qid, 'plan': 'P1', 'action': None, 'question': 'Which way?', 'recommend': 'left', 'owner_only': True,
            'created_at': NOW, 'answer': None, 'score': None, **fields}


@pytest.fixture
def board(local, monkeypatch):
    monkeypatch.setattr(overview, 'REREAD_SECONDS', 0)
    monkeypatch.setattr(overview, 'RETRY_SECONDS', 0)
    return overview.Board()


@pytest.fixture
def client(board, monkeypatch):
    monkeypatch.setattr(overview, 'Board', lambda: board)
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app = FastAPI()
    app.include_router(api.routes, prefix='/relay')
    with TestClient(app) as found:
        yield found


def shown(answer):
    return {p['name']: p for p in answer['changed']}


def waits(project):
    return [(w['kind'], w['needs'], w['text']) for w in project['attention']]


def test_what_holds_each_project_up_is_told_with_whom_it_needs(board):
    make('asks', statuses=('pending', 'pending'), questions={
        'Q1': question(action='M1A1'), 'Q2': question('Q2', owner_only=False, score=80, created_at=NOW - 5),
        'Q3': question('Q3', answer='yes'), 'Q4': question('Q4', cancelled_at=NOW)})
    make('reports', statuses=('working', 'pending'), after={'M1A2': ['M1A1']},
         workers=[worker('W1', rounds=[{'round': 1, 'sent_at': NOW, 'reported_at': NOW + 2, 'summary': 'Done it'}])])
    make('launches', statuses=('working', 'working', 'working'), workers=[
        worker('W1', launch='failed', launch_failure={'reason': 'tool_missing', 'confirmed': True, 'message': 'claude is not there', 'why': 'w', 'at': NOW}),
        worker('W2', 'M1A2', launch='uncertain'), worker('W3', 'M1A3', launch='queued')])
    make('skipped', statuses=('skipped', 'pending'), after={'M1A2': ['M1A1']})
    make('budgeted', statuses=('working',), workers=[worker('W1', launch='budget-stopped', stopped=True, budget_stop={'scope': 'P1', 'requested_at': NOW})],
         readings=[reading('W1', 60)], budget_revisions={'P1': [{'revision': 1, 'at': NOW, 'budget': {'limit': 50, 'mode': budget.CONTROL}}]})
    make('paused', run_state='paused')
    make('idle', plans={}, current_plan=None, run_state='idle')
    found = shown(board.answer())

    asks = found['asks']
    assert [(w['question'], w['needs'], w['owner_only'], w['until']) for w in asks['attention']] == [
        ('Q2', 'owner', False, NOW - 5 + 3600), ('Q1', 'owner', True, None)]
    assert [(a['state'], a['reason']) for a in asks['actions']] == [('held', 'Waits for the answer to Q1'), ('ready', None)]
    (report,) = found['reports']['attention']
    assert (report['kind'], report['needs'], report['worker'], report['action'], report['since'], report['detail']) == (
        'report', 'fox', 'W1', 'M1A1', NOW + 2, 'Done it')
    assert [(a['state'], a['reason']) for a in found['reports']['actions']] == [('review', None), ('waiting', 'Waits for M1A1')]
    assert waits(found['launches']) == [
        ('launch', 'fox', 'W1 did not start: claude is not there'),
        ('launch', 'fox', 'W2 may not have started: Recorded without evidence. A relaunch checks the session first.')]
    assert [w['state'] for w in found['launches']['workers']] == ['launch-failed', 'launch-uncertain', 'queued']
    assert waits(found['skipped']) == [('dependency', 'paxton', 'M1A2 cannot start: it depends on a skipped action')]
    assert [w[:2] for w in waits(found['budgeted'])] == [('budget', 'owner'), ('stopped', 'fox')]
    assert found['budgeted']['usage']['budgets'][0]['measured'] == 60
    assert waits(found['paused']) == [('paused', 'owner', 'The project is paused: nothing new starts until it is resumed')]
    assert found['paused']['actions'][0]['reason'] == 'The project is paused'
    assert (found['idle']['plan'], found['idle']['actions'], found['idle']['coverage']['actions']) == (None, [], None)


def test_health_is_shown_and_one_nobody_looked_at_is_unknown(board, monkeypatch):
    project, _ = make('sick', statuses=('working', 'working'), workers=[worker('W1'), worker('W2', 'M1A2')],
                      roles={'fox': {'session': 'fox-1', 'ready': True, 'tool': 'claude'}})
    now = time.time()
    seen = {'tool': 'claude', 'sure': 'likely', 'observed_at': now, 'since': now - 60, 'resets': None, 'resets_at': None}
    health._save(project, {
        'W1': {**seen, 'session': 's-W1', 'kind': 'worker', 'state': 'waiting_permission', 'detail': 'permission',
               'evidence': [{'signal': 'screen', 'text': 'Allow rm?', 'at': now}]},
        'fox': {**seen, 'session': 'fox-1', 'kind': 'role', 'state': 'quota_exhausted', 'detail': 'usage_limit', 'evidence': []}})
    first = board.answer()
    found = shown(first)['sick']
    assert [(w['needs'], w.get('worker'), w.get('role'), w['text'], w['since']) for w in found['attention']] == [
        ('owner', 'W1', None, 'W1 is waiting: it asks to approve a tool call', now - 60),
        ('paxton', None, 'fox', 'Fox is out of quota: its usage limit is reached', now - 60)]
    assert [w['health']['state'] for w in found['workers']] == ['waiting_permission', 'unknown']
    # Nothing was written, but the look grows old: it is no longer shown as current.
    monkeypatch.setattr(health, 'FRESH', -1)
    later = shown(board.answer(first['cursor']))['sick']
    assert later['attention'] == [] and later['workers'][0]['health']['last']['state'] == 'waiting_permission'
    assert later['workers'][0]['health']['observed_at'] == now


def test_unknown_usage_is_never_zero_or_complete(board):
    unknown = {**reading('W2', 5), 'id': 'none', 'tokens': dict.fromkeys(('input', 'cache_read', 'cache_creation', 'output', 'noncached'))}
    ended = [worker(f'W{n}', status='accepted') for n in range(1, 5)]
    lost = {**reading('W9', 1), 'assignment': None}
    _, data = make('mixed', statuses=('done', 'skipped', 'pending'), readings=[reading('W1', 7), reading('W2', 5), unknown, lost],
                   workers=[*ended, worker('W5', status='failed', launch='failed')],
                   budget_revisions={'P1': [{'revision': 1, 'at': NOW, 'budget': {'limit': 50, 'mode': budget.OBSERVE}}]})
    make('silent', statuses=('working',), workers=[worker('W1')])
    make('zero', statuses=('working',), workers=[worker('W1')], readings=[reading('W1', 0)])
    make('child', statuses=('working',), workers=[worker('W1')], readings=[reading('W1', 3)])
    with relay_store.locked('child'):
        child = relay_store.load('child')
        child['usage_v1']['coverage']['c-kid'] = {'status': 'unreadable_transcript', 'thread': 'kid', 'parent': 't-W1'}
        relay_store.save('child', child)
    found = shown(board.answer())
    # W5 never ran, so there was nothing to measure.
    assert found['mixed']['coverage'] == {'actions': {'accepted': 1, 'skipped': 1, 'total': 3},
                                          'workers': {'measured': 1, 'partial': 1, 'unmeasured': 2}}
    usage = found['mixed']['usage']
    assert (usage['noncached'], usage['unknown'], usage['unassigned']) == (12, 1, 1)
    assert usage['budgets'][0]['measured'] == budget.coverage(data, 'P1')[0] and not usage['budgets'][0]['reached']
    assert found['silent']['usage']['noncached'] is None
    assert (found['silent']['workers'][0]['tokens'], found['silent']['workers'][0]['coverage']) == (None, 'unmeasured')
    assert (found['zero']['workers'][0]['tokens'], found['zero']['workers'][0]['coverage']) == (0, 'measured')
    assert found['child']['workers'][0]['coverage'] == 'partial'


def test_one_bad_project_neither_empties_nor_hides_the_others(board):
    make('good')
    breaks, _ = make('breaks', statuses=('done',))
    older, _ = make('older')
    (older.meta_dir / 'relay.json').write_text('{"schema_version": 1, "plans": {}}')
    odd, data = make('odd', statuses=('working',), workers=[worker('W1'), worker('W2')])
    del data['workers']['W2']['rounds']
    (odd.meta_dir / 'relay.json').write_text(json.dumps(data))
    settings, _ = make('settings')
    record = json.loads((settings.meta_dir / 'project.json').read_text())
    (settings.meta_dir / 'project.json').write_text(json.dumps({**record, 'settings': {'paxton': 'codex'}}))
    Projects.create('empty', owner='relay', settings=SETTINGS)
    Projects.create('foreign', owner='dialogue')
    first = board.answer()
    found = shown(first)
    assert first['projects'] == ['good', 'breaks', 'older', 'odd', 'settings', 'empty']
    assert found['good']['loaded'] and found['good']['problem'] is None and found['good']['as_of'] is None
    assert found['older']['problem']['kind'] == 'older' and not found['older']['loaded']
    assert [w['id'] for w in found['odd']['workers']] == ['W1'] and found['odd']['issues'] == ['W2: unreadable record; not counted']
    assert found['settings']['problem']['kind'] == 'damaged'
    assert (found['empty']['run_state'], found['empty']['plan']) == ('idle', None)

    path = breaks.meta_dir / 'relay.json'
    saved = path.read_text()
    path.write_text(saved[:-40])
    before = time.time()
    after = board.answer(first['cursor'])
    broken = shown(after)['breaks']
    assert set(shown(after)) == {'breaks'}
    # What it said last stays, dated, beside the problem.
    assert broken['problem']['kind'] == 'damaged' and broken['actions'][0]['state'] == 'accepted' and broken['as_of'] <= before
    path.write_text(saved)
    assert shown(board.answer(after['cursor']))['breaks'] == {**found['breaks'], 'revision': board.seq}


def test_a_held_project_lock_holds_up_no_answer(board):
    make('held')
    make('free')
    entered, leave = threading.Event(), threading.Event()

    def hold():
        with relay_store.locked('held'):
            entered.set()
            leave.wait(10)

    with ThreadPoolExecutor(1) as pool:
        pool.submit(hold)
        assert entered.wait(5)
        started = time.monotonic()
        assert all(p['loaded'] for p in board.answer()['changed'])
        assert time.monotonic() - started < 2
        leave.set()


def test_only_changed_projects_are_read_and_sent(board, monkeypatch):
    projects = [make(f'p{n}')[0] for n in range(5)]
    first = board.answer()
    assert first['full'] and len(first['changed']) == 5
    with opened() as paths:
        same = board.answer(first['cursor'])
    assert (same['full'], same['changed'], same['cursor'], len(same['projects'])) == (False, [], first['cursor'], 5)
    assert not [p for p in paths if p.endswith(('relay.json', '.sqlite3'))]

    _, data = projects[3], relay_store.load('p3')
    data['run_state'] = 'paused'
    write('p3', data)
    with opened() as paths:
        changed = board.answer(first['cursor'])
    assert set(shown(changed)) == {'p3'}
    assert {p for p in paths if p.endswith('relay.json')} == {str(projects[3].meta_dir / 'relay.json')}
    # A cursor of another run of the service, or none it gave, gets everything.
    for cursor in ('', 'x', 'other.1', f'{board.epoch}.999', f'{board.epoch}.²', f'{board.epoch}.-1'):
        assert len(board.answer(cursor)['changed']) == 5
    # However many apps ask, a changing project is read once per interval.
    monkeypatch.setattr(overview, 'REREAD_SECONDS', 60)
    data['run_state'] = 'running'
    write('p3', data)
    with opened() as paths:
        board.answer(changed['cursor'])
    assert not [p for p in paths if p.endswith('relay.json')]


def test_an_answer_stops_reading_after_its_time_and_every_project_gets_its_turn(board, monkeypatch):
    names = [f'p{n}' for n in range(6)]
    for name in names:
        make(name)
    monkeypatch.setattr(overview, 'READ_SECONDS', 0)
    first = board.answer()
    assert first['projects'] == names and first['pending'] == names[1:]
    assert not shown(first)['p5']['loaded'] and shown(first)['p0']['loaded']
    read = [n for n, p in shown(first).items() if p['loaded']]
    cursor = first['cursor']
    for _ in range(5):
        # The first one changes all the time, and still waits its turn.
        data = relay_store.load('p0')
        data['next_direction_track'] = f'track/{int((data.get("next_direction_track") or "track/1").split("/")[1]) + 1}'
        write('p0', data)
        answer = board.answer(cursor)
        cursor = answer['cursor']
        read += [n for n, p in shown(answer).items() if p['loaded'] and n not in read]
    assert read == names


def test_concurrent_requests_share_one_read(board, monkeypatch):
    make('shared')
    calls, load = [], relay_store.load

    def slow(name, **kwargs):
        calls.append(name)
        time.sleep(.1)
        return load(name, **kwargs)

    monkeypatch.setattr(relay_store, 'load', slow)
    with ThreadPoolExecutor(4) as pool:
        answers = [f.result() for f in [pool.submit(board.answer) for _ in range(4)]]
    assert calls == ['shared'] and all(a['changed'] == answers[0]['changed'] for a in answers)


@pytest.mark.parametrize('schema', [2, 3])
def test_no_transcript_and_no_closed_projects_history_is_read(local, board, client, caplog, schema):
    """By the files opened, whatever they are opened with, and by the closed state being unreadable past its head."""
    stores = [local.root / '.claude', local.root / '.codex']
    for store in stores:
        store.mkdir(exist_ok=True)
        (store / 't-W1.jsonl').write_text('{}\n')
    (local.root / 't-W1.jsonl').write_text('{}\n')
    ended = [worker(f'W{n}', status='accepted') for n in range(1, 40)]
    active, _ = make('active', statuses=('working',), workers=[*ended, worker('W40')], readings=[reading('W1', 7)])
    closed, _ = make('closed', workers=ended, run_state='closed')
    if schema == 3:
        migration.migrate(active, apply=True)
        migration.migrate(closed, apply=True)
    else:
        path = closed.meta_dir / 'relay.json'
        text = path.read_text()
        # Damaged where the history starts: decoding any of it would fail.
        path.write_text(text[:text.index('\n  "workers"') + 20])
    allowed = {active.meta_dir / n for n in ('relay.json', 'project.json', 'relay-health.json')}
    allowed |= {closed.meta_dir / n for n in ('relay.json', 'project.json')}
    with opened() as paths:
        answer = client.get('/relay/overview').json()
        listed = client.get('/relay/projects').json()
        again = client.get('/relay/overview', params={'since': answer['cursor']}).json()
    assert answer['projects'] == ['active'] == [p['name'] for p in listed]
    assert answer['closed'] == 1 and again['changed'] == []
    # The list leaves out what it can't read, so only its log tells that it tried.
    assert 'Cannot list' not in caplog.text
    assert answer['changed'][0]['usage']['noncached'] == 7
    read = {p for p in paths if p.startswith(str(local.root))}
    assert {p for p in read if f'/{journal.ROOT}/' not in p} <= set(map(str, allowed))
    if schema == 3:
        # Listing checks the closed project's pointer against its scalar records; the overview opens nothing of it.
        with opened() as paths:
            overview.Board().answer()
        assert not [p for p in paths if str(closed.meta_dir / journal.ROOT) in p]
    assert not [p for p in paths if p.endswith('.jsonl') or any(str(s) in p for s in stores)]
    assert 'secret brief' not in json.dumps(answer)


def test_schema3_says_the_same_and_reads_no_ended_rounds(board, monkeypatch):
    ended = [worker(f'W{n}', status='accepted', rounds=[{'round': 1, 'sent_at': NOW, 'reported_at': NOW, 'summary': 'old'}]) for n in range(1, 30)]
    project, _ = make('same', statuses=('working', 'pending'), after={'M1A2': ['M1A1']}, questions={'Q1': question()},
                      workers=[*ended, worker('W30')], readings=[reading('W30', 9), reading('W2', 4)])
    before = shown(board.answer())['same']
    migration.migrate(project, apply=True)
    rows, expand = [], journal.expand
    monkeypatch.setattr(journal, 'expand', lambda found: rows.extend(found) or expand(found))
    assert {**shown(overview.Board().answer())['same'], 'revision': 1} == {**before, 'revision': 1}
    assert [section for section, _ in rows if section.startswith('rounds/')] == ['rounds/W30']
    assert not {section for section, _ in rows} & {'events', 'messages', 'usage/streams', 'usage/threads'}


def test_a_project_made_again_under_its_name_starts_clean(board):
    old, _ = make('twin', statuses=('done',))
    assert shown(board.answer())['twin']['actions'][0]['state'] == 'accepted'
    shutil.rmtree(old.dir)
    project, _ = make('twin', save=False)
    (project.meta_dir / 'relay.json').write_text('{')
    assert not shown(board.answer())['twin']['loaded']


def test_a_project_closed_meanwhile_leaves_and_a_reopened_one_returns(board):
    make('comes')
    first = board.answer()
    data = relay_store.load('comes')
    data['run_state'] = 'closed'
    write('comes', data)
    assert board.answer(first['cursor'])['projects'] == [] and board.answer()['closed'] == 1
    data['run_state'] = 'idle'
    write('comes', data)
    assert shown(board.answer(first['cursor']))['comes']['run_state'] == 'idle'


def test_the_way_from_an_action_to_a_session_or_report(local, client, monkeypatch):
    ended = [worker(f'W{n}', status='accepted', closed_at=NOW + n) for n in range(1, 61)]
    project, _ = make('deep', statuses=('working',), workers=[*ended, worker('W61')])
    make('other', workers=[worker('W61')])
    found = client.get('/relay/projects/deep/actions/M1A1/workers').json()
    assert [w['id'] for w in found['workers']] == [f'W{n}' for n in range(60, 10, -1)] and found['more'] == 10
    assert client.get('/relay/projects/deep/actions/M9A9/workers').json()['workers'] == []

    local.live['s-W61'] = 0

    def past(sid):
        if sid != 's-W1':
            raise SessionNotFound(sid)

    monkeypatch.setattr(Sessions, 'get_past', past)
    report = project.dir / 'results/P1/W2/report.md'
    report.parent.mkdir(parents=True)
    report.write_text('# Done')
    outside = project.dir / 'results/P1/W3'
    outside.mkdir()
    (outside / 'report.md').symlink_to('/etc/hostname')

    def where(name, wid):
        answer = client.get(f'/relay/projects/{name}/workers/{wid}/session').json()
        assert (answer['project'], answer['worker']) == (name, wid)
        return answer['state'], answer['session'], answer['report']

    assert where('deep', 'W61') == ('running', 's-W61', None)
    assert where('deep', 'W1') == ('past', 's-W1', None)
    assert where('deep', 'W2') == ('missing', 's-W2', 'results/P1/W2/report.md')
    assert where('deep', 'W3') == ('missing', 's-W3', None)
    assert client.get('/relay/projects/deep/workers/W99/session').status_code == 409
    assert client.get('/relay/projects/nowhere/workers/W1/session').status_code == 404
    monkeypatch.setattr(Session, 'list_all', lambda: None)
    assert client.get('/relay/projects/deep/workers/W61/session').status_code == 502


def test_a_long_plan_is_cut_and_says_so(board):
    make('long', statuses=('done',) * 230, workers=[worker(f'W{n}', f'M1A{n}') for n in range(1, 131)])
    found = shown(board.answer())['long']
    assert (len(found['actions']), found['actions_more'], len(found['workers']), found['workers_more']) == (200, 30, 100, 30)
    assert found['coverage']['actions'] == {'accepted': 230, 'skipped': 0, 'total': 230}


@pytest.mark.parametrize('finished', [0, 200, 1000])
def test_what_one_answer_costs(board, finished):
    """Bounds that hold whatever the history: files opened, and the size of the answer."""
    ended = [worker(f'W{n}', status='accepted') for n in range(1, finished + 1)]
    for n in range(3):
        make(f'p{n}', statuses=('working',), workers=[*ended, worker('W9999')], readings=[reading(w['id'], 3) for w in ended])
    with opened() as paths:
        first = board.answer()
        while first['pending']:
            first = board.answer()
    assert len([p for p in paths if p.endswith('/relay.json')]) <= 2 * 3
    assert len(json.dumps(shown(first)['p0'])) < 2500
    with opened() as paths:
        assert len(json.dumps(board.answer(first['cursor']))) < 250
    assert sorted(os.path.basename(p) for p in paths if '/.project/' in p) == ['project.json'] * 3 + ['relay-health.json'] * 3
