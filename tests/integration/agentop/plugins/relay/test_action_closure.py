import json
import time

import pytest

from agentop.plugins.relay import delivery, engine
from tests.support.relay import document, local, pilot, relay_command, snapshot

from .test_relay import execute, report_worker

__all__ = ['local']


def confirm(local, p, action='M1A1', outcome='done', *, supersedes=None):
    local.here.session = p.fox
    return relay_command(local, 'fox', 'confirm', '--action', action, '--close-as', outcome,
                         '--question', 'May we close based on the evidence?', '--recommend', f'approve {outcome}',
                         *(('--supersedes', supersedes) if supersedes else ()))['id']


def answer(local, p, qid, value='approve done', *, by='owner'):
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'answer', qid, value, '--by', by)


def close(local, p, qid, action='M1A1', outcome='done', *, evidence='Reviewed independent evidence', code=0):
    local.here.session = p.fox
    return relay_command(local, 'fox', 'close', action, f'--{outcome}', '--evidence', evidence,
                         '--authorization', qid, code=code)


def approve_next_plan(local, p):
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    return relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction')['plan']


def test_accepted_partial_keeps_dependents_blocked(local):
    p = pilot(local, dependent=True)
    attempt = execute(local, p)
    wid = attempt['worker']
    accept = ('fox', 'accept-worker', wid, '--checked', 'Verified the useful portion')
    assert 'requires a report' in relay_command(local, *accept, code=3).err
    report_worker(local, p, wid)
    accepted = relay_command(local, *accept)
    assert accepted['open_workers'] == 0
    assert accepted['status']['eligible'] == ['M1A1']
    assert accepted['status']['waiting_reports'] == []
    data = engine.load('pilot')
    clear = data['clear_requested']
    assert clear['session'] == p.fox
    fact = accepted['acceptance']
    assert fact['kind'] == 'worker.accepted' and fact['reason'] == 'accepted-partial'
    assert (fact['plan'], fact['action'], fact['worker']) == ('P1', 'M1A1', wid)
    assert fact['actor'] == 'fox' and fact['actor_session'] == p.fox
    assert fact['authorization'] is None and fact['evidence'] == accept[-1]
    assert data['workers'][wid]['rounds'][0]['artifact']
    assert data['workers'][wid]['status'] == 'accepted'
    assert relay_command(local, *accept)['replayed']
    assert engine.load('pilot')['clear_requested'] == clear
    assert sum(e['kind'] == 'worker.accepted' for e in engine.load('pilot')['events']) == 1

    delivery.tick('pilot')
    assert attempt['session'] in local.stops and p.fox in local.clears
    assert relay_command(local, 'status', wid)['record']['acceptance_decision'] == fact
    assert relay_command(local, 'status', '--history')['tasks'][0]['acceptance_decision'] == fact

    retry = execute(local, p)
    assert retry['worker'] != wid and retry['artifact'] != attempt['artifact']
    assert relay_command(local, *accept)['replayed']
    assert 'open Worker' in relay_command(local, *accept[:-1], 'Different checks', code=3).err
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Wrong approach')
    final = execute(local, p)
    report_worker(local, p, final['worker'])
    signed = relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified every criterion')
    assert signed['status']['eligible'] == ['M1A2']
    assert signed['status']['plan']['milestones'][0]['actions'][0]['closure']['reason'] == 'signoff'
    assert relay_command(local, 'status', final['worker'])['record']['acceptance_decision']['reason'] == 'signoff'
    metrics = relay_command(local, 'metrics')
    assert metrics['accepted_partial'] == metrics['give_ups'] == metrics['signoffs'] == metrics['first_round_signoffs'] == 1
    assert metrics['workerless_closures'] == {'done': 0, 'skipped': 0}


def test_action_closure_with_no_worker_is_idempotent_even_on_completion(local):
    p = pilot(local, count=1)
    qid = confirm(local, p)
    answer(local, p, qid)
    closed = close(local, p, qid)
    fact = closed['closure']
    assert (fact['kind'], fact['outcome'], fact['reason']) == ('action.closed', 'done', 'authorized')
    assert fact['authorization'] == qid and fact['answer_revision'] == 1
    assert fact['actor'] == 'fox' and fact['actor_session'] == p.fox and fact['worker'] is None
    assert fact['evidence'] == 'Reviewed independent evidence'
    assert closed['status']['run_state'] == 'complete' and closed['status']['tasks'] == []
    before = engine.load('pilot')
    assert before['clear_requested']['session'] == p.fox
    assert close(local, p, qid)['replayed']
    assert engine.load('pilot') == before
    assert 'active plan' in close(local, p, qid, evidence='Changed evidence', code=3).err
    assert fact['evidence'] in (p.folder / 'track/1/EXECUTIONS.md').read_text()
    history = relay_command(local, 'status', '--history')
    assert history['action_closures'] == [fact]
    assert relay_command(local, 'metrics')['workerless_closures'] == {'done': 1, 'skipped': 0}


def test_skipped_prerequisite_stays_blocked_until_dependent_is_explicitly_skipped(local):
    p = pilot(local, dependent=True)
    skip = confirm(local, p, outcome='skipped')
    answer(local, p, skip, 'approve skipped')
    result = close(local, p, skip, outcome='skipped')
    assert result['status']['run_state'] == 'running'
    assert result['status']['eligible'] == []
    assert result['status']['blocked_by_skipped'] == {'M1A2': ['M1A1']}
    assert 'cannot start' in relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'Attempt',
                                          '--tool', 'codex', code=3).err
    done = confirm(local, p, 'M1A2')
    answer(local, p, done)
    assert 'prerequisites are unmet' in close(local, p, done, 'M1A2', code=3).err
    dependent_skip = confirm(local, p, 'M1A2', 'skipped', supersedes=done)
    answer(local, p, dependent_skip, 'approve skipped')
    result = close(local, p, dependent_skip, 'M1A2', 'skipped')
    assert result['status']['run_state'] == 'complete'
    assert result['status']['blocked_by_skipped'] == {}
    assert relay_command(local, 'metrics')['workerless_closures'] == {'done': 0, 'skipped': 2}


@pytest.mark.parametrize('case', [
    'unknown', 'unanswered', 'denied', 'wrong-outcome', 'wrong-action', 'wrong-plan',
    'unscoped', 'superseded', 'withdrawn', 'owner-replaced', 'no-action', 'blank-evidence',
])
def test_denied_closure_does_not_mutate_state(local, case):
    p = pilot(local)
    if case == 'unscoped':
        local.here.session = p.fox
        qid = relay_command(local, 'fox', 'confirm', '--action', 'M1A1', '--question', 'Continue?',
                            '--recommend', 'approve done')['id']
    else:
        qid = confirm(local, p, 'M1A2' if case == 'wrong-action' else 'M1A1',
                      'skipped' if case == 'wrong-outcome' else 'done')
    if case != 'unanswered':
        response = {'denied': 'do not approve done', 'wrong-outcome': 'approve skipped'}.get(case, 'approve done')
        answer(local, p, qid, response)
    if case == 'superseded':
        replacement = confirm(local, p, supersedes=qid)
        answer(local, p, replacement)
    if case == 'withdrawn':
        relay_command(local, 'paxton', 'withdraw', qid, '--reason', 'Authorization rescinded')
    if case == 'wrong-plan':
        approve_next_plan(local, p)
    if case == 'owner-replaced':
        answer(local, p, qid, 'denied after review')

    local.here.session = p.fox
    before = snapshot(p.folder)
    close(local, p, 'Q999' if case == 'unknown' else qid,
          'M1A99' if case == 'no-action' else 'M1A1', evidence=' ' if case == 'blank-evidence' else 'Checks',
          code=2 if case == 'blank-evidence' else 3)
    assert snapshot(p.folder) == before


def test_active_worker_and_invalid_transition_rejected(local):
    p = pilot(local)
    attempt = execute(local, p)
    qid = confirm(local, p)
    answer(local, p, qid)
    assert 'open Worker' in close(local, p, qid, code=3).err
    report_worker(local, p, attempt['worker'])
    assert 'open Worker' in close(local, p, qid, code=3).err
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified every criterion')
    assert 'only a pending action' in close(local, p, qid, code=3).err
    relay_command(local, 'fox', 'accept-worker', attempt['worker'], '--checked', 'As partial', code=3)
    assert relay_command(local, 'metrics')['signoffs'] == 1


def test_closing_and_closed_projects_reject_new_action_closure(local):
    p = pilot(local, count=1)
    attempt = execute(local, p)
    qid = confirm(local, p)
    answer(local, p, qid)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Owner concluded the project')
    assert 'active plan' in close(local, p, qid, code=3).err
    report_worker(local, p, attempt['worker'])
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Legacy close drain still works')
    assert engine.load('pilot')['run_state'] == 'closed'
    assert 'active plan' in close(local, p, qid, code=3).err
    assert not engine.load('pilot').get('clear_requested')


def test_last_acceptance_drains_to_queued_plan_and_worker_is_stopped(local):
    p = pilot(local, count=1)
    attempt = execute(local, p)
    qid = confirm(local, p)
    answer(local, p, qid)
    assert approve_next_plan(local, p) == 'P2'
    assert engine.load('pilot')['queued_plan'] == 'P2'
    report_worker(local, p, attempt['worker'])
    argv = ('fox', 'accept-worker', attempt['worker'], '--checked', 'Useful evidence for the original plan')
    result = relay_command(local, *argv)
    assert result['status']['plan']['id'] == 'P2' and result['status']['queued_plan'] is None
    data = engine.load('pilot')
    assert data['clear_requested']['session'] == p.fox
    assert data['plans']['P1']['milestones'][0]['actions'][0]['status'] == 'pending'
    assert 'No current question' in close(local, p, qid, code=3).err
    assert relay_command(local, *argv)['replayed']
    delivery.tick('pilot')
    assert attempt['session'] in local.stops and p.fox in local.clears
    assert relay_command(local, 'metrics')['accepted_partial'] == 1


def test_checked_paxton_approval_and_schema_two_history(local, monkeypatch):
    p = pilot(local)
    legacy = execute(local, p, 'M1A2')
    report_worker(local, p, legacy['worker'])
    relay_command(local, 'fox', 'signoff', 'M1A2', '--checked', 'Legacy accepted')
    data = engine.load('pilot')
    data['workers'][legacy['worker']].pop('acceptance_decision', None)
    data['workers'][legacy['worker']]['unknown_worker_key'] = ['keep']
    data['plans']['P1']['milestones'][0]['actions'][1].pop('closure', None)
    data['events'] = [e for e in data['events'] if e['kind'] not in ('worker.accepted', 'action.closed')]
    data['unknown_key'] = {'keep': True}
    assert data['schema_version'] == 2
    engine.save('pilot', data)
    before = snapshot(p.folder)
    assert relay_command(local, 'metrics')['signoffs'] == 1
    assert relay_command(local, 'metrics')['accepted_partial'] == 0
    assert snapshot(p.folder) == before

    qid = confirm(local, p)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', qid, 'approve done', '--by', 'paxton', code=3)
    expert = relay_command(local, 'paxton', 'consult', qid, '--recommend', 'approve done', '--tool', 'codex')
    delivery.tick('pilot')
    w = engine.load('pilot')['workers'][expert['worker']]
    (p.folder / w['artifact']).write_text('Independently verified the evidence')
    local.here.session = w['session']
    relay_command(local, 'worker', 'report', '--summary', 'Approval is supported', '--likely', '100')
    now = time.time()
    monkeypatch.setattr(engine.time, 'time', lambda: now + 3601)
    answer(local, p, qid, by='paxton')
    assert close(local, p, qid)['status']['run_state'] == 'complete'
    stored = engine.load('pilot')
    assert stored['unknown_key'] == {'keep': True}
    assert stored['workers'][legacy['worker']]['unknown_worker_key'] == ['keep']


def test_closure_question_does_not_grant_push_backs(local):
    p = pilot(local)
    qid = confirm(local, p)
    data = engine.load('pilot')
    action = engine.actions(engine.plan(data))['M1A1']
    action.update(push_backs=5, allowance=5)
    engine.save('pilot', data)
    answer(local, p, qid, 'denied')
    after = engine.actions(engine.plan(engine.load('pilot')))['M1A1']
    assert after['allowance'] == 5 and 'allowance_grants' not in after
    relay_command(local, 'paxton', 'withdraw', qid, '--reason', 'Remove the closure question')
    assert engine.actions(engine.plan(engine.load('pilot')))['M1A1']['allowance'] == 5


def test_workerless_close_requires_authorization_and_fox_role(local):
    p = pilot(local, count=1)
    qid = confirm(local, p)
    answer(local, p, qid)
    args = ('fox', 'close', 'M1A1', '--done', '--evidence', 'Checked')
    local.here.session = p.fox
    assert '--authorization' in relay_command(local, *args, code=2).err
    relay_command(local, *args, '--skipped', '--authorization', qid, code=2)
    local.here.session = p.paxton
    relay_command(local, *args, '--authorization', qid, code=3)
    assert close(local, p, qid)['status']['run_state'] == 'complete'


def test_workerless_close_with_other_worker_keeps_drain_and_history(local):
    p = pilot(local)
    attempt = execute(local, p, 'M1A2')
    qid = confirm(local, p, outcome='skipped')
    answer(local, p, qid, 'approve skipped')
    close_result = close(local, p, qid, outcome='skipped')
    assert close_result['open_workers'] == 1
    assert not engine.load('pilot').get('clear_requested')
    assert approve_next_plan(local, p) == 'P2'
    report_worker(local, p, attempt['worker'])
    relay_command(local, 'fox', 'signoff', 'M1A2', '--checked', 'Finished independent work')
    data = engine.load('pilot')
    assert data['current_plan'] == 'P2'
    assert data['clear_requested']['session'] == p.fox
    assert {e['plan'] for e in data['events'] if e['kind'] == 'plan.complete'} == {'P1'}
    history = relay_command(local, 'status', '--history')
    assert [f['outcome'] for f in history['action_closures']] == ['skipped', 'done']


def test_workerless_skip_can_complete_a_paused_plan(local):
    p = pilot(local, count=1)
    qid = confirm(local, p, outcome='skipped')
    answer(local, p, qid, 'approve skipped')
    relay_command(local, 'paxton', 'pause')
    assert close(local, p, qid, outcome='skipped')['status']['run_state'] == 'complete'
