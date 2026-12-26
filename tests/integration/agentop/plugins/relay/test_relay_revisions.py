import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agentop.core import OpsError, Projects
from agentop.core import records as registry
from agentop.harnesses.usage import FIELDS
from agentop.plugins.relay import (
    delivery,
    documents,
    engine,
    errors,
    plans,
    questions,
    records,
    schema,
    store,
)
from tests.support.relay import document, local, pilot, relay_command, snapshot

from .test_relay import EXPERT, execute, report_worker

__all__ = ['local']


def test_promotes_pinned_draft_with_attachments(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    local.here.session = p.paxton
    status = relay_command(local, 'status')
    path = p.folder / status['discussion']['next_direction']
    path.parent.mkdir(exist_ok=True)
    path.write_text('Keep this discussion.')
    draft = path.parent / 'PLAN.draft.json'
    draft.write_text(json.dumps(document(1)))
    (path.parent / 'references.md').write_text('Keep this draft attachment.')
    assert relay_command(local, 'status')['discussion']['next_direction'] == status['discussion']['next_direction']
    args = ('paxton', 'new-plan', str(draft), '--approval', 'Approved', '--expected-track', 'track/2')
    project = Projects.find('pilot')
    start = Barrier(2)

    def approve():
        start.wait()
        with store.locked('pilot'):
            data = store.load('pilot')
            try:
                plan = engine.new_plan(project, data, document(1), 'Approved', expected_track='track/2')
            except errors.Conflict:
                return None
            store.save('pilot', data)
            documents.render(project, data)
            return plan['plan']

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: approve(), range(2))).count('P2') == 1
    assert store.load('pilot')['queued_plan'] == 'P2'
    relay_command(local, *args, code=3)
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Checked')
    local.here.session = p.paxton
    relay_command(local, *args, code=3)
    assert path.read_text() == 'Keep this discussion.'
    assert draft.exists()
    data = store.load('pilot')
    assert next(e for e in data['events'] if e.get('plan') == 'P2')['track'] == 'track/2'

    project = Projects.create('legacy', owner='relay', settings=Projects.find('pilot').settings)
    occupied = project.dir / 'track/12'
    occupied.mkdir(parents=True)
    (occupied / 'EXECUTIONS.md').write_text('Historical execution')
    uncertain = project.dir / 'track/13'
    uncertain.mkdir()
    (uncertain / 'mystery.txt').write_text('A file with unknown provenance')
    data = store.load('legacy')
    with pytest.raises(errors.Conflict, match='track/13'):
        engine.new_plan(project, data, document(1), 'Approved')
    assert engine.new_plan(project, data, document(1), 'Approved', expected_track='track/13')['plan'] == 'P13'


def test_reported_round_preserves_sent_and_reconciles_interrupted_receipt(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    report_worker(local, p, wid)
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'More evidence')
    data = store.load('pilot')
    sid = data['workers'][wid]['session']
    original = next(m for m in data['messages'].values() if m['target'] == sid and m['round'] == 1)
    interrupted = next(m for m in data['messages'].values() if m['target'] == sid and m['round'] == 2)
    interrupted.update(state='sending', session=sid, conversation=local.conversations[sid],
                       sending_at=time.time() - 20)
    local.record(sid, f'[relay message {interrupted["id"]}]\n' + interrupted['text'])
    local.record(sid, f'[relay message {interrupted["id"]}]\n' + interrupted['text'])
    store.save('pilot', data)
    report_worker(local, p, wid)
    delivery.tick('pilot')
    delivery.tick('pilot')
    data = store.load('pilot')
    persisted = data['messages'][original['id']]
    assert persisted['state'] == 'sent'
    recovered = data['messages'][interrupted['id']]
    assert recovered['state'] == 'sent'
    assert persisted['receipt'] == original['receipt']
    assert persisted['sent_at'] == original['sent_at']
    assert recovered['submission'] == 'acknowledged'
    assert recovered['disposition'] == 'superseded'
    assert sum(e['kind'] == 'message.acknowledged' and e.get('effect') == interrupted['id']
               for e in data['events']) == 1


def test_uncertain_send_never_retyped_after_clear(local, monkeypatch):
    p = pilot(local)
    data = store.load('pilot')
    mid = records.queue(data, 'fox', 'An effect with an unknown outcome')
    data['messages'][mid].update(state='sending', sending_at=time.time()-20, session=p.fox,
                                 conversation=local.conversations[p.fox])
    store.save('pilot', data)
    local.confirm_clear(p.fox)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    delivery.tick('pilot')
    record = store.load('pilot')['messages'][mid]
    assert record['state'] == 'uncertain'
    assert record['submission'] == 'uncertain'
    assert not any(mid in message for message in local.messages[p.fox])
    project = Projects.find('pilot')
    data = store.load('pilot')
    prepared = records.queue(data, 'fox', 'Crash before entering the send boundary')
    data['messages'][prepared].update(state='sending', submission='prepared')
    store.save('pilot', data)
    delivery.tick('pilot')
    assert store.load('pilot')['messages'][prepared]['state'] == 'sent'

    local.signal(p.fox, 'Stop')
    data = store.load('pilot')
    pending = records.queue(data, 'fox', 'Crash after submitting with a transcript receipt')
    store.save('pilot', data)
    save = store.save

    class Crash(Exception):
        pass

    def crash_before_save(name, data):
        if data['messages'][pending].get('submission') == 'submitted':
            raise Crash
        save(name, data)

    with monkeypatch.context() as patch:
        patch.setattr(store, 'save', crash_before_save)
        with pytest.raises(Crash):
            delivery.tick('pilot')
    pending_on_disk = store.load('pilot')['messages'][pending]
    assert pending_on_disk['submission'] == 'attempted'
    archived = local.root / f'{pending_on_disk["conversation"]}.jsonl'
    archived.write_text(json.dumps({'id': 'archived-receipt', 'text': local.messages[p.fox][-1]}) + '\n')
    local.clears.append(p.fox)
    local.confirm_clear(p.fox)
    delivery.tick('pilot')
    assert store.load('pilot')['messages'][pending]['receipt']['id'] == 'archived-receipt'
    assert sum(pending in message for message in local.messages[p.fox]) == 1

    data = store.load('pilot')
    mismatch = records.queue(data, 'fox', 'A conflicting session cannot supply receipt evidence')
    data['messages'][mismatch].update(state='sending', sending_at=time.time()-20, session=p.fox,
                                      session_pid=9999, conversation=local.conversations[p.fox])
    local.record(p.fox, f'[relay message {mismatch}]\nWrong process')
    store.save('pilot', data)
    delivery.tick('pilot')
    assert store.load('pilot')['messages'][mismatch]['state'] == 'uncertain'

    data = store.load('pilot')
    plans.request_clear(data)
    request = data['clear_requested']
    store.save('pilot', data)
    local.record(p.fox, 'A newer valid wake')
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    delivery.tick('pilot')
    data = store.load('pilot')
    assert any(e['kind'] == 'continuation.satisfied' and e['clear_job'] == request['id'] for e in data['events'])
    assert not any(delivery.CONTINUE in message for message in local.messages[p.fox])

    def unsupported(*args, **kwargs):
        raise OpsError('Clear unsupported')

    monkeypatch.setattr(delivery.ops, 'clear_after_turn', unsupported)
    plans.request_clear(data)
    store.save('pilot', data)
    delivery.tick('pilot')
    data = store.load('pilot')
    fallback = next(m for m in data['messages'].values() if m.get('continuation'))
    assert fallback['continuation']['generation'] == data['roles']['fox']['generation']
    now = time.time()
    monkeypatch.setattr(delivery.time, 'time', lambda: now + 3)
    delivery.tick('pilot')
    delivery.tick('pilot')
    assert sum(delivery.CONTINUE in message for message in local.messages[p.fox]) == 1
    assert relay_command(local, 'status', fallback['id'], '--project', project.name)['record']['state'] == 'sent'


def test_foreign_and_unmanaged_read_only_cli(local, monkeypatch):
    p = pilot(local)
    w = execute(local, p)['worker']
    data = store.load('pilot')
    sid = data['workers'][w]['session']
    foreign = Projects.create('foreign', owner='relay', settings=Projects.find('pilot').settings)
    store.save(foreign.name, schema.fresh({'fox': {'session': p.fox}}))
    lock = foreign.dir / '.project/relay.lock'
    before = snapshot(foreign.dir)
    local.here.session = p.fox
    assert relay_command(local, 'status', '--project', 'foreign', '--history')['current_role'] is None
    assert relay_command(local, 'metrics', '--project', 'foreign')['current_role'] is None
    assert snapshot(foreign.dir) == before and not lock.exists()
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'No', '--project', 'foreign', code=3)
    relay_command(local, 'worker', 'report', '--summary', 'No', '--blocked', code=3)
    registry.move_session(sid, 'foreign')
    local.here.session = sid
    assert relay_command(local, 'status', w, '--project', 'pilot')['record']['id'] == w
    relay_command(local, 'worker', 'report', '--summary', 'No', '--blocked', '--project', 'pilot', code=3)
    local.here.session = None
    monkeypatch.chdir(p.folder)
    assert relay_command(local, 'status', '--project', 'pilot')['current_role'] is None
    relay_command(local, 'paxton', 'pause', code=2)
    relay_command(local, 'paxton', 'pause', '--project', 'pilot')
    relay_command(local, 'worker', 'report', '--summary', 'Operator fallback', '--blocked', '--project', 'pilot')


def test_withdraw_and_supersede_are_atomic_at_deadline(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = store.load('pilot')
    action = records.actions(records.plan(data))['M1A1']
    action['push_backs'] = 5
    q = questions.confirm(project, data, 'Continue?', 'Yes', 'M1A1')
    expert = engine.consult(project, data, q['id'], 'Yes', EXPERT)
    q.update(score=99, created_at=0)
    plans.control(project, data, 'pause')
    engine.new_plan(project, data, document(1), 'Approved')
    worker = data['workers'][w]
    mid = records.queue(data, worker['session'], 'Obsolete', worker=w, round=1, question=q['id'], plan=q['plan'])
    store.save('pilot', data)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'withdraw', q['id'], '--reason', 'Scope changed')
    delivery.tick('pilot')
    data = store.load('pilot')
    assert data['questions'][q['id']]['answer'] is None
    assert data['messages'][mid]['state'] == 'dropped'
    assert data['workers'][expert['worker']]['status'] == 'failed'
    with pytest.raises(errors.Conflict):
        engine.report(project, data, expert['session'], 'Late', True)
    q = questions.confirm(project, data, 'Continue now?', 'Yes', 'M1A1')
    q.update(score=99, created_at=0)
    qid = q['id']
    store.save('pilot', data)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    data = store.load('pilot')
    assert data['questions'][qid]['answered_by'] == 'timeout'
    outbound = next(m for m in data['messages'].values() if m.get('question') == qid and m.get('answer_revision'))
    assert outbound['state'] == 'sent'
    assert records.actions(records.plan(data))['M1A1']['allowance'] == 10
    questions.answer(project, data, qid, 'Owner override', 'owner')
    replacement = questions.confirm(project, data, 'Reconsider?', 'Check', 'M1A1', True, supersedes=qid)
    assert records.actions(records.plan(data))['M1A1']['allowance'] == 0
    assert data['questions'][qid]['replaced_by'] == replacement['id']
    assert outbound['state'] == 'sent' and outbound['disposition'] == 'superseded'
    correction = next(m for m in data['messages'].values() if m.get('correction_for') == outbound['id'])
    assert correction['cancelled_question'] == qid and correction['target'] == 'fox'
    with pytest.raises(errors.Conflict):
        questions.answer(project, data, qid, 'Late', 'owner')
    result = engine.consult(project, data, None, 'Review separately', EXPERT, supersedes=replacement['id'])
    new = data['questions'][result['question']]
    assert new['owner_only'] and new['supersedes'] == replacement['id']
    new.update(score=100, created_at=0)
    store.save('pilot', data)
    delivery.tick('pilot')
    assert store.load('pilot')['questions'][new['id']]['answer'] is None


def test_cancelled_revision_cannot_leak_into_the_next_plan(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = store.load('pilot')
    q = questions.confirm(project, data, 'Pick?', 'A', 'M1A1')
    first = engine.consult(project, data, q['id'], 'A', EXPERT)
    engine.consult(project, data, q['id'], 'B', EXPERT)
    with pytest.raises(errors.Conflict):
        engine.report(project, data, first['session'], 'Old score', blocked=True)
    q.update(score=100, score_revision=2, created_at=0)
    current_wait = records.queue(data, data['workers'][wid]['session'], 'Right worker, wrong plan',
                                worker=wid, round=1, plan='P200', question=q['id'])
    wrong_question = records.queue(data, data['workers'][wid]['session'], 'Right worker, old question revision',
                                  worker=wid, round=1, plan=q['plan'], question=q['id'], question_revision=q['revision'])
    q['revision'] += 1
    store.save('pilot', data)
    delivery.tick('pilot')
    data = store.load('pilot')
    assert data['questions'][q['id']]['answer'] is None
    assert data['messages'][current_wait]['state'] == 'dropped'
    assert data['messages'][wrong_question]['state'] == 'dropped'

    q = data['questions'][q['id']]
    questions.answer(project, data, q['id'], 'Owner', 'owner')
    answer = next(m for m in data['messages'].values() if m.get('answer_revision'))
    engine.new_plan(project, data, document(1), 'Approved')
    store.save('pilot', data)
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Switch plans')
    data = store.load('pilot')
    assert data['current_plan'] == 'P2'
    assert data['messages'][answer['id']]['state'] == 'dropped'
    assert data['questions'][q['id']]['answers'][-1]['text'] == 'Owner'
    assert records.actions(records.plan(data))['M1A1']['allowance'] == 0


def test_populated_schema_two_preserves_unknown_keys_and_optional_defaults(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    project = Projects.find('pilot')
    path = p.folder / '.project/relay.json'
    data = store.load('pilot')
    data.pop('next_direction_track', None)
    data['future_root'] = {'opaque': [42, None]}
    data['fox_usage']['legacy:sample'] = {'plan': 'P1', 'action': 'M1A1', 'session': p.fox,
                                        'sample': {**dict.fromkeys(FIELDS), 'kind': 'request'}}
    data['roles']['fox'].pop('generation', None)
    data['roles']['fox']['future_role'] = [1, 2]
    data['plans']['P1']['future_plan'] = {'keep': True}
    data['workers'][wid]['future_worker'] = ['unchanged']
    question = {'id': 'Q1', 'plan': 'P1', 'action': 'M1A1', 'question': 'Legacy question',
                'recommend': 'A', 'owner_only': False, 'created_at': 1, 'score': 90, 'answer': None,
                'answers': [], 'future_question': 'preserve'}
    data['questions']['Q1'] = question
    for message in data['messages'].values():
        for key in ('effect_id', 'submission', 'disposition', 'receipt'):
            message.pop(key, None)
        message['future_message'] = ['preserve']
    original = data['messages'].copy()
    payload = (json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode()
    path.write_bytes(payload)
    local.here.session = p.paxton
    assert relay_command(local, 'status', 'Q1', '--history')['record'] == question
    assert relay_command(local, 'metrics')['current_role'] == 'paxton'
    assert path.read_bytes() == payload

    relay_command(local, 'paxton', 'answer', 'Q1', 'B', '--by', 'owner')
    changed = store.load('pilot')
    assert changed['schema_version'] == 2
    assert changed['future_root'] == data['future_root']
    assert changed['fox_usage'] == data['fox_usage']
    assert changed['roles']['fox'] == data['roles']['fox']
    assert changed['plans']['P1'] == data['plans']['P1']
    assert changed['workers'][wid] == data['workers'][wid]
    assert changed['questions']['Q1']['future_question'] == question['future_question']
    assert changed['questions']['Q1']['answer_revision'] == 1
    assert {mid: changed['messages'][mid] for mid in original} == original

    changed['questions']['Q1']['answer_revision'] = 'invalid'
    with pytest.raises(errors.UnsupportedState, match='answer_revision'):
        store.save(project.name, changed)
    assert store.load(project.name)['questions']['Q1']['answer_revision'] == 1
