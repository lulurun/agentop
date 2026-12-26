"""Answering a question from the app: only the one that was seen, once, and by the rules that hold everywhere."""

from __future__ import annotations

import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop import paths
from agentop.core import Projects
from agentop.plugins.relay import (
    decisions,
    delivery,
    documents,
    engine,
    http,
    migration,
    overview,
    plans,
    questions,
    records,
    store,
)
from tests.support.relay import document, local, pilot, relay_command

__all__ = ['local']

EXPERT = {'tool': 'codex', 'model': 'gpt-6.2-sol', 'why': 'named'}


@pytest.fixture
def app(local, monkeypatch):
    p = pilot(local)
    monkeypatch.setattr(overview, 'REREAD_SECONDS', 0)
    kicks = []
    monkeypatch.setattr(delivery, 'kick', kicks.append)
    (paths.data_dir() / 'service.json').write_text(json.dumps({'token': 't', 'instance_id': 'this-one', 'name': 'n'}))
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    server = FastAPI()
    server.include_router(api.routes, prefix='/relay')
    with TestClient(server, raise_server_exceptions=False) as client:
        yield SimpleNamespace(client=client, local=local, pilot=p, kicks=kicks)


def ask(question='Which way?', recommend='Go left', *, name='pilot', score=None, age=0, consult=False, **fields):
    with store.locked(name):
        project, data = Projects.find(name), store.load(name)
        q = questions.confirm(project, data, question, recommend, **fields)
        if consult:
            wid = engine.consult(project, data, q['id'], recommend, EXPERT)['worker']
            data['workers'][wid].update(status='accepted', closed_at=time.time(), launch='started')
        q['created_at'] -= age
        if score is not None:
            q.update(score=score, score_revision=q['recommendation_revision'])
        store.save(name, data)
    return q['id']


def change(edit, name='pilot'):
    with store.locked(name):
        data = store.load(name)
        found = edit(Projects.find(name), data)
        store.save(name, data)
    return found


def stored(qid='Q1', name='pilot'):
    return store.load(name)['questions'][qid]


def waits(app, name='pilot'):
    found = {p['name']: p for p in app.client.get('/relay/overview').json()['changed']}[name]
    return {w['question']: w for w in found['attention'] if w['kind'] == 'question'}, found


def look(app, qid='Q1', name='pilot', **params):
    answer = app.client.get(f'/relay/projects/{name}/questions/{qid}', params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()


def body(view, request='request-1', **fields):
    given = {k: view[k] for k in ('service', 'created_at', 'asked_at', 'seen')}
    return {**given, 'request': request, **({} if 'accept' in fields else {'answer': 'Go right'}), **fields}


def send(app, given, qid='Q1', name='pilot'):
    return app.client.post(f'/relay/projects/{name}/questions/{qid}/answer', json=given)


def refused(answer, reason):
    assert answer.status_code == 409, answer.text
    assert answer.json()['detail']['reason'] == reason
    return answer.json()['detail']


def test_the_list_says_what_waits_what_is_recommended_and_what_happens_without_an_answer(app):
    ask(owner_only=True, action='M1A1')
    ask('Checked?', score=71, consult=True)
    ask('Unchecked?', score=70)
    stale = ask('Moved?', score=99, if_revision=[questions.revisions(store.load('pilot'))['plan']])
    change(lambda p, d: plans.append(p, d, 'M1', 'More', 'G', ['A']))
    found, _ = waits(app)
    due = {qid: stored(qid)['created_at'] + 3600 for qid in found}
    assert {qid: (w['ask']['rule'], w['ask']['at'], w['until']) for qid, w in found.items()} == {
        'Q1': ('owner', None, None), 'Q2': ('taken', due['Q2'], due['Q2']), 'Q3': ('check', due['Q3'], None), stale: ('stale', None, None)}
    assert found['Q1']['ask']['recommend'] == 'Go left' and found['Q1']['action'] == 'M1A1'
    assert found['Q2']['ask']['check'] == {'worker': 'W1', 'tool': 'codex', 'model': 'gpt-6.2-sol', 'score': 71}
    assert found['Q1']['ask']['check'] is None
    assert look(app, stale)['changed'] == ['the plan'] and look(app, stale)['seen']['stale'] is True
    assert look(app)['action'] == {'id': 'M1A1', 'title': 'Check 1', 'status': 'pending'}


def test_an_answer_is_recorded_as_the_owners_and_reaches_fox_and_paxton(app):
    ask(owner_only=True, action='M1A1')
    answer = send(app, body(look(app)))
    assert answer.status_code == 200
    found = answer.json()
    assert (found['repeated'], found['question']['state'], found['question']['yours']) == (False, 'answered', 'current')
    assert (found['question']['answer']['text'], found['question']['answer']['by']) == ('Go right', 'owner')
    q, data = stored(), store.load('pilot')
    assert (q['answer'], q['answered_by'], len(q['answers'])) == ('Go right', 'owner', 1)
    told = [(m['target'], m['text']) for m in data['messages'].values() if m.get('answer_revision') == 1]
    assert [t for t, _ in told] == ['fox', 'paxton'] and 'Do not ask for it again' in told[1][1]
    assert app.kicks == ['pilot']
    # The next summary already says so, with nothing of it left to wait for.
    found, project = waits(app)
    assert found == {} and project['settled'] == {'count': 1, 'at': q['answered_at']}


def test_accepting_records_the_recommendation_as_it_is_stored_in_full(app):
    long = 'Go left, ' + 'slowly ' * 200
    ask(recommend=long, owner_only=True)
    assert len(waits(app)[0]['Q1']['ask']['recommend']) == 400
    assert look(app)['recommend'] == long.strip()
    assert send(app, body(look(app), accept=True)).status_code == 200
    assert (stored()['answer'], stored()['answered_by']) == (long.strip(), 'owner')


def test_a_scoped_closure_accepted_here_authorizes_it(app):
    ask('Close it?', 'approve skipped', action='M1A2', close_as='skipped')
    assert look(app)['close_as'] == 'skipped'
    assert send(app, body(look(app), accept=True)).status_code == 200
    app.local.here.session = app.pilot.fox
    relay_command(app.local, 'fox', 'close', 'M1A2', '--skipped', '--evidence', 'Said so', '--authorization', 'Q1')


def test_another_service_project_or_question_is_refused_whatever_else_matches(app):
    ask(owner_only=True)
    view = look(app)
    refused(send(app, body(view, service='that-one')), 'service')
    refused(send(app, body(view, service=None)), 'service')
    refused(send(app, body(view, created_at=view['created_at'] + 1)), 'project')
    refused(send(app, body(view, asked_at=view['asked_at'] + 1)), 'question')
    refused(send(app, body(view), 'Q9'), 'question')
    assert send(app, body(view), name='nowhere').status_code == 404
    assert stored()['answer'] is None


def test_a_name_given_to_another_project_while_the_answer_waits_for_the_lock(app):
    ask(owner_only=True)
    view, old = look(app), Projects.find('pilot')
    with ThreadPoolExecutor(1) as pool:
        with store.locked('pilot'):
            waiting = pool.submit(send, app, body(view))
            time.sleep(.3)
            assert not waiting.done()
            record = json.loads((old.meta_dir / 'project.json').read_text())
            (old.meta_dir / 'project.json').write_text(json.dumps({**record, 'created_at': record['created_at'] + 5}))
        refused(waiting.result(10), 'project')
    assert stored()['answer'] is None


@pytest.mark.parametrize('field, edit', [
    ('recommendation', lambda p, d: engine.consult(p, d, 'Q1', 'Go back', EXPERT)),
    ('stale', lambda p, d: d['questions']['Q1'].update(stale={'at': 1, 'changed': []})),
])
def test_what_changed_after_it_was_seen_refuses_the_answer_and_shows_it_as_it_is_now(app, field, edit):
    ask()
    view = look(app)
    change(edit)
    for given in (body(view), body(view, accept=True)):
        now = refused(send(app, given), 'changed')
        assert now['question']['state'] == 'waiting' and now['question']['seen'][field] != view['seen'][field]
    assert stored()['answer'] is None
    # Seen as it is now, it can be answered; a stale one by the owner only.
    assert send(app, body(now['question'])).status_code == 200
    assert stored()['answer'] == 'Go right'


def test_a_superseded_question_says_what_replaced_it_and_keeps_its_answer_out(app):
    ask(owner_only=True)
    view = look(app)
    change(lambda p, d: questions.confirm(p, d, 'Which way now?', 'Go up', supersedes='Q1'))
    now = refused(send(app, body(view)), 'cancelled')['question']
    assert (now['state'], now['cancelled']['replaced_by']) == ('cancelled', 'Q2')
    assert stored('Q2')['answer'] is None and stored('Q2')['owner_only'] is True


@pytest.mark.parametrize('how', ['withdrawn', 'obsolete', 'new plan', 'closing'])
def test_a_question_that_no_longer_waits_takes_no_answer(app, how):
    ask(obsolete_if='actions_exist(plan=P1, ids=[M1A3])' if how == 'obsolete' else None)
    view = look(app)

    def edit(project, data):
        if how == 'withdrawn':
            questions.withdraw(data, 'Q1', 'Not needed')
        elif how == 'obsolete':
            # Written, but not yet reviewed by a command or the loop.
            records.plan(data)['milestones'][0]['actions'].append(
                {**records.actions(records.plan(data))['M1A2'], 'id': 'M1A3', 'title': 'Third'})
        elif how == 'new plan':
            engine.new_plan(project, data, document(1), 'Approved')
        else:
            engine.new_worker(project, data, 'fox', 'b', EXPERT, action='M1A1')
            plans.control(project, data, 'close', 'Done with it')
    change(edit)
    now = refused(send(app, body(view)), 'closing' if how == 'closing' else 'cancelled')
    assert stored()['answer'] is None
    if how == 'obsolete':
        # What the owner was told is what the records say from then on.
        assert 'Obsolete' in now['message'] and stored()['obsolete']


def test_a_retry_after_a_lost_reply_and_a_double_click_record_one_answer(app):
    ask(owner_only=True)
    given = body(look(app))
    with ThreadPoolExecutor(6) as pool:
        found = [a.json() for a in pool.map(lambda _: send(app, given), range(6))]
    assert sorted(f['repeated'] for f in found) == [False] + [True] * 5
    assert {f['question']['answer']['at'] for f in found} == {stored()['answered_at']}
    assert len(stored()['answers']) == 1
    assert look(app, request='request-1')['yours'] == 'current' and look(app, request='request-2')['yours'] is None


def test_two_windows_give_one_answer_and_the_other_is_told_which(app):
    ask(owner_only=True)
    view, start = look(app), threading.Barrier(2)

    def window(n):
        start.wait(5)
        return send(app, body(view, f'window-{n}', answer=f'Answer {n}'))

    with ThreadPoolExecutor(2) as pool:
        first, second = sorted(pool.map(window, (1, 2)), key=lambda a: a.status_code)
    won = first.json()['question']['answer']['text']
    told = refused(second, 'answered')['question']
    assert (told['answer']['text'], told['yours'], stored()['answer'], len(stored()['answers'])) == (won, None, won, 1)


def test_an_answer_racing_the_deadline_gives_one_recorded_answer(app):
    ask('Late?', score=80, age=3601)
    view = look(app)
    delivery.tick('pilot')
    told = refused(send(app, body(view)), 'answered')['question']['answer']
    assert (told['by'], told['text']) == ('timeout', 'Go left')
    # The owner first: the timer finds it answered, however late the answer came.
    ask('Again?', score=80, age=3601)
    assert send(app, body(look(app, 'Q2')), 'Q2').status_code == 200
    delivery.tick('pilot')
    assert [(a['by'], a['text']) for a in stored('Q2')['answers']] == [('owner', 'Go right')]


def test_a_repeated_answer_that_was_corrected_since_says_so(app):
    ask(owner_only=True)
    given = body(look(app))
    send(app, given)
    app.local.here.session = app.pilot.paxton
    relay_command(app.local, 'paxton', 'answer', 'Q1', 'Go up', '--by', 'owner')
    again = send(app, given).json()
    assert (again['repeated'], again['question']['yours'], again['question']['answer']['text']) == (True, 'replaced', 'Go up')
    assert [a['text'] for a in stored()['answers']] == ['Go right', 'Go up']


def test_owner_only_never_times_out_and_looking_moves_no_deadline(app):
    ask(owner_only=True, score=99, age=10**6)
    ask('Not yet?', score=99, age=3500)
    before = {qid: stored(qid)['created_at'] for qid in ('Q1', 'Q2')}
    path = Projects.find('pilot').meta_dir / 'relay.json'
    text = path.read_bytes()
    for _ in range(3):
        waits(app)
        look(app)
        app.client.get('/relay/projects/pilot/questions/settled')
        refused(send(app, body(look(app, 'Q2'), asked_at=1.0), 'Q2'), 'question')
    # An app that connects again starts a board of its own, and finds the same deadline.
    at = {w['question']: w['ask']['at'] for w in shown(overview.Board())}
    assert at == {'Q1': None, 'Q2': before['Q2'] + 3600}
    assert path.read_bytes() == text
    delivery.tick('pilot')
    assert {qid: stored(qid)['created_at'] for qid in before} == before
    assert stored('Q1')['answer'] is None and stored('Q2')['answer'] is None
    change(lambda p, d: d['questions']['Q2'].update(created_at=before['Q2'] - 200))
    delivery.tick('pilot')
    assert stored('Q1')['answer'] is None and stored('Q2')['answered_by'] == 'timeout'


def shown(board):
    return [w for p in board.answer()['changed'] for w in p['attention'] if w['kind'] == 'question']


def test_the_app_cannot_answer_as_anyone_but_the_owner_or_beyond_its_size(app):
    ask(score=99)
    view = look(app)
    assert send(app, body(view, by='paxton')).status_code == 422
    assert send(app, body(view, timeout=True)).status_code == 422
    for given in ({'answer': 'x' * (decisions.ANSWER + 1)}, {'answer': '  '}, {'answer': 'a\x1b[201~\rrm'}, {'answer': 'both', 'accept': True},
                  {'answer': None, 'accept': False}, {'request': 'x'}):
        assert send(app, {**body(view), **given}).status_code == 400, given
    assert stored()['answer'] is None
    assert send(app, body(view, answer='x' * decisions.ANSWER)).status_code == 200


def test_an_answer_is_told_as_recorded_when_only_what_follows_it_fails(app, monkeypatch):
    ask(owner_only=True)

    def fail(*args):
        raise OSError('disk full')

    monkeypatch.setattr(documents, 'render', fail)
    monkeypatch.setattr(delivery, 'kick', fail)
    assert send(app, body(look(app))).status_code == 200
    assert stored()['answer'] == 'Go right'


def test_a_failed_save_is_no_refusal_and_its_retry_records_it(app, monkeypatch):
    ask(owner_only=True)
    given = body(look(app))
    with monkeypatch.context() as patch:
        patch.setattr(questions, 'answer', lambda *a, **k: (_ for _ in ()).throw(OSError('disk full')))
        assert send(app, given).status_code == 502
    assert stored()['answer'] is None
    assert send(app, given).json()['repeated'] is False


@pytest.mark.parametrize('schema', [2, 3])
def test_the_settled_ones_are_listed_in_short_with_who_and_when(app, schema):
    for n in range(1, 25):
        ask(f'Question {n}?' + ' long' * 200)
        change(lambda p, d, n=n: questions.answer(p, d, f'Q{n}', f'Answer {n}' + ' long' * 200, 'owner'))
    ask('Withdrawn?')
    change(lambda p, d: questions.withdraw(d, 'Q25', 'Not needed'))
    ask('Late?', score=99, age=4000)
    delivery.tick('pilot')
    ask('Open?', owner_only=True)
    if schema == 3:
        change(lambda p, d: d.pop('clear_requested', None))
        migration.migrate(Projects.find('pilot'), apply=True)
    found = app.client.get('/relay/projects/pilot/questions/settled').json()
    assert (len(found['questions']), found['more']) == (decisions.SETTLED, 6)
    late, withdrawn, last = found['questions'][:3]
    assert (late['id'], late['state'], late['answer']['by']) == ('Q26', 'answered', 'timeout')
    assert (withdrawn['state'], withdrawn['cancelled']['reason']) == ('cancelled', 'Not needed')
    assert last['answer']['by'] == 'owner' and last['answer']['at'] and len(last['answer']['text']) == 400
    assert len(json.dumps(found)) < decisions.SETTLED * 1200
    view = look(app, 'Q27')
    assert send(app, body(view), 'Q27').status_code == 200
    assert stored('Q27')['answers'][0]['request'] == 'request-1'


def test_a_project_that_never_asked_costs_nothing_more(app, monkeypatch):
    monkeypatch.setattr(decisions, 'service_id', lambda: pytest.fail('read for no question'))
    _, project = waits(app)
    assert not {'settled', 'owner_more'} & set(project)


def test_more_questions_than_one_answer_holds_are_counted(app):
    def many(project, data):
        for n in range(60):
            questions.confirm(project, data, f'Question {n}? ' + 'x' * 1000, 'y' * 1000, owner_only=True)
    change(many)
    found, project = waits(app)
    assert (len(found), project['owner_more']) == (50, 10)
    assert len(json.dumps(project['attention'])) < 50 * 1800


def test_a_project_deleted_meanwhile_is_no_answer(app):
    ask(owner_only=True)
    view = look(app)
    shutil.rmtree(Projects.find('pilot').dir)
    assert send(app, body(view)).status_code == 404
