import json
from threading import Thread

import pytest

from agentop.core import Projects
from agentop.plugins.relay import engine, plans, records, store
from tests.support.relay import document, local, pilot, relay_command, snapshot

from .test_action_closure import answer, close, confirm
from .test_relay import execute, report_worker

__all__ = ['local']


def append(local, p, title, *extra, code=0):
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'append', 'M1', '--title', title, '--goal', f'Goal of {title}',
                         '--accept', 'Evidence', *extra, code=code)


def edit(local, p, aid, *extra, code=0):
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'edit', aid, *extra, code=code)


def after(*actions):
    return [v for aid in actions for v in ('--after', aid)]


def queue_plan(local, p, count=3):
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(count)))
    return relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction')['plan']


def sign(local, p, aid, wid):
    report_worker(local, p, wid)
    return relay_command(local, 'fox', 'signoff', aid, '--checked', 'Verified every criterion')


def deps(plan='P1'):
    return {aid: a['depends_on'] for aid, a in records.actions(store.load('pilot')['plans'][plan]).items()}


def refused(local, p, command, message, code):
    before = snapshot(p.folder)
    assert message in command(code).err
    assert snapshot(p.folder) == before


def test_queued_plan_edits_validate_dag_before_adoption(local):
    p = pilot(local, count=6)
    attempt = execute(local, p)
    assert queue_plan(local, p) == 'P2'

    refused(local, p, lambda c: append(local, p, 'Ambiguous', code=c), 'Add --plan P2', 3)
    refused(local, p, lambda c: edit(local, p, 'M1A2', '--goal', 'Ambiguous', code=c), 'Add --plan P2', 3)
    refused(local, p, lambda c: edit(local, p, 'M1A2', '--goal', 'Gone', '--plan', 'P1', code=c), 'P1 is draining', 3)
    refused(local, p, lambda c: append(local, p, 'No plan', '--plan', 'P9', code=c), 'No plan P9', 3)

    edit(local, p, 'M1A2', '--after', 'M1A1', '--plan', 'P2')
    assert append(local, p, 'Fourth', *after('M1A2', 'M1A1', 'M1A2'), '--plan', 'P2')['action'] == 'M1A4'
    assert append(local, p, 'Fifth', *after('M1A4'), '--plan', 'P2')['action'] == 'M1A5'
    assert deps('P2') == {'M1A1': [], 'M1A2': ['M1A1'], 'M1A3': [], 'M1A4': ['M1A2', 'M1A1'], 'M1A5': ['M1A4']}

    for references, message, code in (
            (['M1A2'], 'cannot depend on itself', 2),
            (['M1A5'], 'Cyclic dependencies', 2),
            (['M9A9'], 'Unknown dependency M9A9', 2),
            (['P1/M1A1'], 'Unknown dependency P1/M1A1', 2),
            (['M1A6'], 'belongs to P1', 2),
            (['M1A3', 'M9A9'], 'Unknown dependency M9A9', 2)):
        refused(local, p, lambda c, references=references: edit(local, p, 'M1A2', *after(*references), '--plan', 'P2', code=c), message, code)
    for reference, message in (('M1A6', 'cannot depend on itself'), ('M9A9', 'Unknown dependency M9A9')):
        refused(local, p, lambda c, reference=reference: append(local, p, 'Sixth', *after(reference), '--plan', 'P2', code=c), message, 2)

    status = relay_command(local, 'status')
    assert status['queued']['revision'] == 4
    assert [a['id'] for a in status['queued']['milestones'][0]['actions']][-1] == 'M1A5'
    assert status['eligible'] == []
    data = store.load('pilot')
    assert not [m for m in data['messages'].values() if 'appended' in m['text'] or 'edited' in m['text']]

    adopted = sign(local, p, 'M1A1', attempt['worker'])['status']
    assert adopted['plan']['id'] == 'P2' and 'queued' not in adopted
    assert adopted['eligible'] == ['M1A1', 'M1A3']
    for blocked in ('M1A2', 'M1A4', 'M1A5'):
        assert 'cannot start' in relay_command(local, 'fox', 'execute', blocked, '--brief', 'No',
                                              '--tool', 'codex', code=3).err


def test_chain_gates_eligibility_until_each_prerequisite_is_done(local):
    p = pilot(local, count=1)
    append(local, p, 'Second', *after('M1A1'))
    append(local, p, 'Third', *after('M1A2'))
    assert plans.eligible(store.load('pilot')) == ['M1A1']
    for aid, following in (('M1A1', ['M1A2']), ('M1A2', ['M1A3'])):
        attempt = execute(local, p, aid)
        assert sign(local, p, aid, attempt['worker'])['status']['eligible'] == following
    messages = [m['text'] for m in store.load('pilot')['messages'].values()]
    assert any(m.startswith('Paxton appended M1A3') for m in messages)


def test_append_reopens_a_complete_plan_only_for_its_dependencies(local):
    p = pilot(local, count=1)
    attempt = execute(local, p)
    sign(local, p, 'M1A1', attempt['worker'])
    assert store.load('pilot')['run_state'] == 'complete'
    append(local, p, 'Follow up', *after('M1A1'), '--plan', 'P1')
    assert store.load('pilot')['run_state'] == 'running'
    assert plans.eligible(store.load('pilot')) == ['M1A2']


@pytest.mark.parametrize('arguments,message,code', [
    (('M1A1', '--after', 'M1A1'), 'cannot depend on itself', 2),
    (('M1A1', '--after', 'M1A2'), 'Cyclic dependencies', 2),
    (('M1A1', '--after', 'M1A3'), 'Cyclic dependencies', 2),
    (('M1A1', '--after', 'M2A1'), 'Unknown dependency M2A1', 2),
    (('M1A9', '--goal', 'New'), 'No action M1A9 in P1', 3),
    (('M1A1', '--goal', 'New', '--plan', 'P7'), 'No plan P7', 3),
    (('M1A1', '--title', 'Check 2'), 'title already exists', 3),
    (('M1A1', '--goal', ' '), 'goal needs nonempty text', 2),
    (('M1A1',), 'Give --title', 2),
    (('M1A2', '--after', 'M1A1', '--clear-after'), 'not allowed with argument', 2),
    (('M1A1', '--goal', 'New', '--after', 'M9A9'), 'Unknown dependency M9A9', 2),
])
def test_refused_edit_leaves_state_byte_identical(local, arguments, message, code):
    p = pilot(local)
    append(local, p, 'Third', *after('M1A2'))
    edit(local, p, 'M1A2', '--after', 'M1A1')
    refused(local, p, lambda c: edit(local, p, *arguments, code=c), message, code)


def test_only_pending_actions_in_the_current_or_queued_plan_can_be_edited(local):
    p = pilot(local, count=4)

    def reject(aid, message, *extra):
        for change in (('--goal', 'Changed'), ('--clear-after',)):
            refused(local, p, lambda c, change=change: edit(local, p, aid, *change, *extra, code=c), message, 3)

    attempt = execute(local, p)
    reject('M1A1', 'has an open Worker')
    report_worker(local, p, attempt['worker'])
    reject('M1A1', 'has an open Worker')
    local.here.session = p.fox
    relay_command(local, 'fox', 'accept-worker', attempt['worker'], '--checked', 'Useful part')
    assert edit(local, p, 'M1A1', '--goal', 'Finish the rest')['revision'] == 2
    attempt = execute(local, p)
    sign(local, p, 'M1A1', attempt['worker'])
    reject('M1A1', 'M1A1 is done')
    skip = confirm(local, p, 'M1A2', 'skipped')
    answer(local, p, skip, 'approve skipped')
    close(local, p, skip, 'M1A2', 'skipped')
    reject('M1A2', 'M1A2 is skipped')

    attempt = execute(local, p, 'M1A3')
    queue_plan(local, p)
    sign(local, p, 'M1A3', attempt['worker'])
    assert store.load('pilot')['current_plan'] == 'P2'
    reject('M1A4', 'P1 is history', '--plan', 'P1')
    refused(local, p, lambda c: append(local, p, 'Late', '--plan', 'P1', code=c), 'P1 is history', 3)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Done')
    reject('M1A1', 'closing or closed')


def test_edit_replaces_clears_and_records_previous_values(local):
    p = pilot(local, count=3)
    first = edit(local, p, 'M1A3', *after('M1A1'))
    assert first == {**first, 'plan': 'P1', 'action': 'M1A3', 'revision': 2}
    edit(local, p, 'M1A3', *after('M1A2'))
    assert deps()['M1A3'] == ['M1A2']
    edit(local, p, 'M1A3', '--title', 'Renamed', '--goal', 'Better', '--accept', 'One', '--accept', 'Two')
    action = records.actions(records.plan(store.load('pilot')))['M1A3']
    assert (action['title'], action['goal'], action['acceptance'], action['depends_on']) == (
        'Renamed', 'Better', ['One', 'Two'], ['M1A2'])
    assert edit(local, p, 'M1A3', '--clear-after')['revision'] == 5
    assert deps()['M1A3'] == []
    before = snapshot(p.folder)
    assert edit(local, p, 'M1A3', '--clear-after')['unchanged']
    assert snapshot(p.folder) == before

    append(local, p, 'Fourth', *after('M1A3'))
    events = [e for e in store.load('pilot')['events'] if e['kind'].startswith('action.')]
    assert [e['revision'] for e in events] == [2, 3, 4, 5, 6]
    assert all(e['plan'] == 'P1' and e['actor'] == 'paxton' and e['actor_session'] == p.paxton for e in events)
    assert events[1]['previous'] == {'depends_on': ['M1A1']} and events[1]['changes'] == {'depends_on': ['M1A2']}
    assert events[2]['previous'] == {'title': 'Check 3', 'goal': 'Verify 3', 'acceptance': ['Evidence 3']}
    assert events[3]['previous'] == {'depends_on': ['M1A2']}
    assert events[4]['kind'] == 'action.appended' and events[4]['previous'] is None
    assert events[4]['changes']['depends_on'] == ['M1A3']


def test_skipped_prerequisite_blocks_until_paxton_edits_the_dependency(local):
    p = pilot(local, dependent=True)
    skip = confirm(local, p, outcome='skipped')
    answer(local, p, skip, 'approve skipped')
    close(local, p, skip, outcome='skipped')
    assert append(local, p, 'Substitute')['action'] == 'M1A3'
    append(local, p, 'Also blocked', *after('M1A1'))
    assert relay_command(local, 'status')['blocked_by_skipped'] == {'M1A2': ['M1A1'], 'M1A4': ['M1A1']}
    assert edit(local, p, 'M1A2', *after('M1A3'))['status']['eligible'] == ['M1A3']
    assert edit(local, p, 'M1A4', '--clear-after')['status']['eligible'] == ['M1A3', 'M1A4']


def test_action_ids_are_never_reused(local):
    p = pilot(local)
    assert append(local, p, 'Third')['action'] == 'M1A3'
    edit(local, p, 'M1A3', '--title', 'Renamed')
    skip = confirm(local, p, 'M1A3', 'skipped')
    answer(local, p, skip, 'approve skipped')
    close(local, p, skip, 'M1A3', 'skipped')
    assert append(local, p, 'Third')['action'] == 'M1A4'
    data = store.load('pilot')
    del records.plan(data)['milestones'][0]['actions'][1]
    store.save('pilot', data)
    assert append(local, p, 'Fifth')['action'] == 'M1A5'


def test_changing_an_action_cancels_its_closure_approval(local):
    p = pilot(local)
    qid = confirm(local, p)
    answer(local, p, qid)
    edit(local, p, 'M1A1', '--after', 'M1A2')
    assert not records.cancelled(store.load('pilot')['questions'][qid])
    edit(local, p, 'M1A1', '--clear-after', '--goal', 'A larger goal')
    assert records.cancelled(store.load('pilot')['questions'][qid])
    close(local, p, qid, code=3)


@pytest.mark.parametrize('targeted', [True, False])
def test_append_waiting_on_the_lock_sees_the_adopted_plan(local, targeted):
    p = pilot(local, count=1)
    attempt = execute(local, p)
    queue_plan(local, p)
    edit(local, p, 'M1A2', *after('M1A1'), '--plan', 'P2')
    report_worker(local, p, attempt['worker'])
    local.here.session = None
    results = []
    extra = ('--plan', 'P2') if targeted else ()

    def late():
        results.append(relay_command(local, 'paxton', 'append', 'M1', '--title', 'Late', '--goal', 'Later',
                                     '--accept', 'Evidence', '--after', 'M1A3', *extra, '--project', 'pilot'))

    with store.locked('pilot'):
        waiting = Thread(target=late)
        waiting.start()
        waiting.join(0.3)
        assert waiting.is_alive()
        data = store.load('pilot')
        engine.finish(Projects.find('pilot'), data, 'M1A1', 'Verified', True)
        store.save('pilot', data)
    waiting.join(10)
    assert results[0]['plan'] == 'P2' and results[0]['action'] == 'M1A4'
    assert deps('P2') == {'M1A1': [], 'M1A2': ['M1A1'], 'M1A3': [], 'M1A4': ['M1A3']}
    assert plans.eligible(store.load('pilot')) == ['M1A1', 'M1A3']


def legacy_action(n, status, depends_on):
    return {'id': f'M1A{n}', 'title': f'Old {n}', 'goal': 'Old goal', 'acceptance': ['Old evidence'],
            'depends_on': depends_on, 'status': status, 'push_backs': 0, 'allowance': 0}


def test_schema_2_state_without_revisions_loads_and_behaves_unchanged(local):
    p = pilot(local)
    path = Projects.meta_dir('pilot') / 'relay.json'
    roles = json.loads(path.read_text())['roles']
    actions = [legacy_action(1, 'done', []), legacy_action(2, 'pending', ['M1A1']),
               legacy_action(3, 'pending', ['M1A2'])]
    legacy = {'schema_version': 2, 'roles': roles, 'current_plan': 'P1', 'queued_plan': None, 'run_state': 'running',
              'plans': {'P1': {'id': 'P1', 'direction': 'Old', 'approval': 'Yes', 'created_at': 1.0,
                               'milestones': [{'id': 'M1', 'title': 'Old', 'actions': actions}]}},
              'workers': {}, 'questions': {}, 'messages': {}, 'fox_usage': {},
              'events': [{'id': 'e1', 'at': 1.0, 'kind': 'paxton.append', 'plan': 'P1', 'action': 'M1A3'}]}
    path.write_text(json.dumps(legacy))
    raw = path.read_bytes()
    status = relay_command(local, 'status')
    assert status['eligible'] == ['M1A2'] and 'revision' not in status['plan'] and 'queued' not in status
    assert path.read_bytes() == raw

    assert append(local, p, 'Newer', *after('M1A3'))['revision'] == 2
    saved = store.load('pilot')
    assert saved['plans']['P1']['milestones'][0]['actions'][:3] == actions
    assert saved['events'][0] == legacy['events'][0]

    saved['plans']['P1']['revision'] = 0
    path.write_text(json.dumps(saved))
    assert 'Invalid revision' in relay_command(local, 'status', code=3).err
