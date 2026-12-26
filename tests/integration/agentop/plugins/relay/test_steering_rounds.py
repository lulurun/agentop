"""Steering, checkpoints, fresh replacements and question revisions."""

import errno
import hashlib
import json
import os
import time

import pytest

from agentop import jsonfile, ops
from agentop.core import OpsError, Projects
from agentop.plugins.relay import delivery, store
from agentop.plugins.relay import records as relay_records
from tests.support.relay import document, local, pilot, relay_command

__all__ = ['local']


def instructions(wid):
    return [m for m in store.load('pilot')['messages'].values()
            if m.get('kind') == 'instruction' and m['worker'] == wid]


def kinds(data):
    return [e['kind'] for e in data['events']]


def records():
    return (Projects.meta_dir('pilot') / 'relay.json').read_bytes()


def test_steer_reaches_an_interactive_worker_once(local):
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    session = store.load('pilot')['workers'][wid]['session']
    local.signal(session, 'Stop')
    mid = relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Use blue')['instruction']
    for _ in range(3):
        delivery.tick('pilot')
        local.signal(session, 'Stop')
    delivery.tick('pilot')
    assert sum('Use blue' in text for text in local.messages[session]) == 1
    assert store.load('pilot')['messages'][mid]['submission'] == 'acknowledged'

    # Typed delivery waits for an idle session; the report cannot get ahead of the instruction.
    local.drafts[session] = True
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Use green')
    local.here.session = session
    result = p.folder / store.load('pilot')['workers'][wid]['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('done')
    assert 'Use green' in relay_command(local, 'worker', 'report', '--summary', 'done', code=3).err
    relay_command(local, 'worker', 'report', '--summary', 'done')
    local.drafts.clear()
    local.signal(session, 'Stop')
    delivery.tick('pilot')
    assert not any('Use green' in text for text in local.messages[session])


def interactive_report(local, folder, wid):
    worker = store.load('pilot')['workers'][wid]
    result = folder / worker['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text(f'round {len(worker["rounds"])} of {wid}')
    local.here.session = worker['session']
    relay_command(local, 'worker', 'report', '--summary', f'round {len(worker["rounds"])}')


def test_a_report_that_could_not_be_saved_can_be_made_again_with_more_in_its_result(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    worker = store.load('pilot')['workers'][wid]
    result = p.folder / worker['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('cut sh')
    local.here.session = worker['session']
    write = jsonfile.write_json_atomic

    def full(path, *args, **kwargs):
        if path.name == 'relay.json':
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return write(path, *args, **kwargs)

    monkeypatch.setattr(jsonfile, 'write_json_atomic', full)
    local.run('relay', 'worker', 'report', '--summary', 'first', code=1)
    assert not store.load('pilot')['workers'][wid]['rounds'][0].get('reported_at')
    monkeypatch.setattr(jsonfile, 'write_json_atomic', write)

    result.write_text('whole')
    relay_command(local, 'worker', 'report', '--summary', 'second')
    found = store.load('pilot')['workers'][wid]['rounds'][0]
    assert found['summary'] == 'second' and (p.folder / found['artifact']).read_text() == 'whole'
    assert found['sha256'] == hashlib.sha256(b'whole').hexdigest()
    local.run('relay', 'worker', 'report', '--summary', 'third', code=3)


def test_checkpoint_continues_without_a_push_back(local, monkeypatch):
    monkeypatch.setitem(relay_records.DEFAULTS, 'push_backs', 1)
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    early = relay_command(local, 'fox', 'continue', 'M1A1', '--checkpoint', '--note', 'phase one')
    assert not early['new_round'] and early['round'] == 1
    for number in (2, 3):
        interactive_report(local, p.folder, wid)
        local.here.session = p.fox
        found = relay_command(local, 'fox', 'continue', 'M1A1', '--checkpoint', '--note', f'phase {number}')
        assert found['new_round'] and found['round'] == number
    data = store.load('pilot')
    action = data['plans']['P1']['milestones'][0]['actions'][0]
    assert (action['push_backs'], action['allowance']) == (0, 0)
    worker = data['workers'][wid]
    assert [r['round'] for r in worker['rounds']] == [1, 2, 3]
    assert [c['note'] for c in worker['rounds'][0]['checkpoints']] == ['phase one', 'phase 2']
    assert (p.folder / worker['rounds'][0]['artifact']).read_text() == f'round 1 of {wid}'
    assert kinds(data).count('worker.checkpointed') == 3 and 'fox.push-back' not in kinds(data)
    interactive_report(local, p.folder, wid)
    local.here.session = p.fox
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'checked')
    metrics = relay_command(local, 'metrics')
    assert metrics['push_backs'] == {'gap': 0, 'better': 0} and metrics['first_round_signoffs'] == 1


@pytest.mark.parametrize('command', [('signoff', '--checked'), ('give-up', '--learned')])
def test_closing_an_attempt_names_the_owner_answers_it_was_not_handed(local, command):
    p = pilot(local)

    def ask(text):
        local.here.session = p.fox
        qid = relay_command(local, 'fox', 'confirm', '--question', text, '--recommend', 'Yes', '--action', 'M1A1')['id']
        return qid

    def answer(qid):
        local.here.session = p.paxton
        relay_command(local, 'paxton', 'answer', qid, 'Yes', '--by', 'owner')

    earlier = ask('Before the attempt?')
    answer(earlier)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    session = store.load('pilot')['workers'][wid]['session']
    local.signal(session, 'Stop')
    handed, missed = ask('While it works?'), ask('After its report?')
    answer(handed)
    for _ in range(3):
        delivery.tick('pilot')
        local.signal(session, 'Stop')
    interactive_report(local, p.folder, wid)
    answer(missed)
    local.here.session = p.fox
    verb, option = command
    found = relay_command(local, 'fox', verb, 'M1A1', option, 'checked')
    assert found['undelivered_decisions'] == [missed]
    closed = [e for e in store.load('pilot')['events'] if e['kind'] == f'fox.{verb}']
    assert closed[-1]['undelivered_decisions'] == [missed]


def test_interactive_replacement_waits_for_the_old_session_to_stop(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    interactive_report(local, p.folder, wid)
    old = store.load('pilot')['workers'][wid]
    stop = ops.stop_session

    def stuck(sid, project=None):
        raise OpsError('the session does not stop')

    monkeypatch.setattr(ops, 'stop_session', stuck)
    local.here.session = p.fox
    new = relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', '--better', 'Start over')['worker']
    launches = len(local.launches)
    for _ in range(3):
        delivery.tick('pilot')
    data = store.load('pilot')
    assert data['workers'][new]['launch'] == 'replacement-pending' and len(local.launches) == launches
    assert [w['id'] for w in relay_records.open_workers(data)] == [new]
    local.here.session = p.fox
    assert 'already pending' in relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', code=3).err
    local.here.session = old['session']
    relay_command(local, 'worker', 'report', '--summary', 'stale', code=3)

    monkeypatch.setattr(ops, 'stop_session', stop)
    local.here.session = p.fox
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Arrived while pending')
    delivery.tick('pilot')
    delivery.tick('pilot')
    data = store.load('pilot')
    worker = data['workers'][new]
    assert worker['launch'] == 'started' and len(local.launches) == launches + 1
    assert worker['session'] != old['session'] and old['session'] not in local.live
    first = local.messages[worker['session']][0]
    assert f'fresh replacement for {wid}' in first and 'Start over' in first
    assert 'Arrived while pending' not in first


def test_fresh_pushback_seals_the_reviewed_round_and_hands_it_to_an_interactive_replacement(local):
    p = pilot(local)
    local.here.session = p.fox
    old = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    interactive_report(local, p.folder, old)
    local.here.session = p.fox
    qid = relay_command(local, 'fox', 'confirm', '--action', 'M1A1', '--question', 'Which format?',
                        '--recommend', 'JSON')['id']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', qid, 'Use YAML', '--by', 'owner')
    reviewed = store.load('pilot')['workers'][old]['rounds'][0]
    assert reviewed['artifact'] and reviewed['sha256']

    # A reviewed result which changed after the report cannot be sealed, and the refusal changes nothing.
    snapshot = p.folder / reviewed['artifact']
    text = snapshot.read_text()
    snapshot.write_text('tampered')
    before = records()
    local.here.session = p.fox
    assert 'sealed' in relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', '--gap', 'Missing proof',
                                     code=3).err
    assert records() == before
    snapshot.write_text(text)

    new = relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', '--gap', 'Missing proof')['worker']
    data = store.load('pilot')
    assert data['workers'][old]['status'] == 'replaced' and new != old
    sealed = data['workers'][old]['rounds'][0]['sealed']
    assert sealed['sha256'] == reviewed['sha256'] and sealed['feedback'] == 'Missing proof'
    assert [(d['question'], d['answer']) for d in sealed['decisions']] == [(qid, 'Use YAML')]
    local.here.session = data['workers'][old]['session']
    relay_command(local, 'worker', 'report', '--summary', 'stale', code=3)

    for _ in range(2):
        delivery.tick('pilot')
    data = store.load('pilot')
    worker = data['workers'][new]
    assert worker['launch'] == 'started' and worker['session'] != data['workers'][old]['session']
    first = local.messages[worker['session']][0]
    for part in (f'fresh replacement for {old}', reviewed['artifact'], reviewed['sha256'], 'Missing proof', 'Use YAML'):
        assert part in first, part
    assert snapshot.read_text() == text
    assert data['plans']['P1']['milestones'][0]['actions'][0]['push_backs'] == 1


def checked(qid):
    """Make a question eligible for the timeout answer."""
    data = store.load('pilot')
    data['questions'][qid].update(score=95, score_revision=1, created_at=time.time() - 7200)
    store.save('pilot', data)


def append(local, p, title):
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'append', 'M1', '--title', title, '--goal', 'g', '--accept', 'a')['action']


def confirm(local, p, *args, code=0):
    local.here.session = p.fox
    return relay_command(local, 'fox', 'confirm', '--question', 'Should M1A3 be added? It looks resolved already.',
                         '--recommend', 'yes', *args, code=code)


def tokens(local):
    return relay_command(local, 'status')['revisions']


def question(qid):
    return store.load('pilot')['questions'][qid]


def test_confirm_detects_stale_revision_and_only_obsoletes_typed_conditions(local):
    p = pilot(local)
    seen = tokens(local)
    assert confirm(local, p)['snapshot'] == {'missing': True}
    missing = 'Q1'
    append(local, p, 'Third')
    before = records()
    # The plan moved between reading status and asking.
    assert 'Stale revision' in confirm(local, p, '--if-revision', seen['plan'], code=3).err
    confirm(local, p, '--action', 'M1A2', '--if-revision', seen['actions']['M1A1'], code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A3])', code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P2, ids=[M1A9])', code=3)
    confirm(local, p, '--obsolete-if', 'M1A9 exists', code=2)
    assert records() == before

    now = tokens(local)
    text_only = confirm(local, p, '--if-revision', now['actions']['M1A1'], '--action', 'M1A1')['id']
    whole = confirm(local, p, '--if-revision', now['plan'], '--owner-only')['id']
    typed = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A4])')['id']
    answered = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A4])')['id']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', answered, 'no', '--by', 'owner')
    for qid in (typed, whole):
        checked(qid)
    grants = store.load('pilot').get('grants')

    assert append(local, p, 'Fourth') == 'M1A4'
    delivery.tick('pilot')
    data = store.load('pilot')
    assert question(typed)['obsolete']['predicate']['ids'] == ['M1A4'] and relay_records.cancelled(question(typed))
    assert question(typed)['answer'] is None and question(typed)['score'] is None
    assert question(answered)['answer'] == 'no' and not relay_records.cancelled(question(answered))
    # Wording alone resolves nothing; a moved snapshot only holds the answer back.
    assert not relay_records.cancelled(question(missing)) and 'stale' not in question(missing)
    assert not relay_records.cancelled(question(text_only)) and 'stale' not in question(text_only)
    assert question(whole)['stale']['changed'] == [now['plan']] and question(whole)['answer'] is None
    assert question(whole)['owner_only'] and data.get('grants') == grants
    assert kinds(data).count('question.obsolete') == 1 and kinds(data).count('question.stale') == 1
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', typed, 'yes', '--by', 'owner', code=3)

    fresh = confirm(local, p, '--supersedes', whole, '--if-revision', tokens(local)['plan'])
    assert fresh['owner_only'] and 'stale' not in question(fresh['id'])
    assert question(whole)['replaced_by'] == fresh['id']

    # A stale question never goes ahead on the timer or through Paxton.
    held = confirm(local, p, '--if-revision', tokens(local)['eligibility'])['id']
    checked(held)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'pause')
    delivery.tick('pilot')
    assert question(held)['stale'] and question(held)['answer'] is None
    local.here.session = p.paxton
    assert 'stale' in relay_command(local, 'paxton', 'answer', held, 'yes', '--by', 'paxton', code=3).err
    relay_command(local, 'paxton', 'answer', held, 'owner says', '--by', 'owner')
    assert question(held)['answers'][-1]['stale']
    relay_command(local, 'paxton', 'resume')

    # A condition already true at the deadline wins over the timer.
    due = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A5])')['id']
    data = store.load('pilot')
    data['questions'][due].update(score=95, score_revision=1, created_at=time.time() - 7200)
    data['plans']['P1']['milestones'][0]['actions'].append(
        {**data['plans']['P1']['milestones'][0]['actions'][-1], 'id': 'M1A5', 'title': 'Fifth'})
    store.save('pilot', data)
    delivery.tick('pilot')
    assert question(due)['answer'] is None and question(due)['obsolete']


def test_action_ids_reused_by_a_new_plan_do_not_match_old_revisions(local):
    p = pilot(local)
    seen = tokens(local)
    old = confirm(local, p, '--action', 'M1A1', '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A3])')['id']
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(3)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'yes')
    assert relay_records.cancelled(question(old)) and 'obsolete' not in question(old)
    confirm(local, p, '--if-revision', seen['actions']['M1A1'], '--action', 'M1A1', code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A9])', code=3)
    assert tokens(local)['actions']['M1A1'].startswith('action:P2/M1A1:')


def test_questions_recorded_without_snapshots_are_preserved(local):
    p = pilot(local)
    confirm(local, p)
    path = Projects.meta_dir('pilot') / 'relay.json'
    data = json.loads(path.read_text())
    del data['questions']['Q1']['snapshot']
    data['questions']['Q1']['future'] = 'keep'
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    local.here.session = p.paxton
    status = relay_command(local, 'status')
    assert status['revisions']['plan'] and status['instructions'] == [] and status['lineage'] == []
    assert path.read_bytes() == before
    append(local, p, 'Third')
    assert question('Q1')['future'] == 'keep' and 'stale' not in question('Q1')
    assert json.loads(path.read_text())['schema_version'] == 2
    data = json.loads(path.read_text())
    data['questions']['Q1']['obsolete_if'] = 'soon'
    path.write_text(json.dumps(data))
    assert 'obsolete_if' in relay_command(local, 'status', code=3).err
