import asyncio
import json
import logging
import sys
import time
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop import harnesses, ops
from agentop.core import (
    OpsError,
    PastSession,
    Projects,
    PromptNotSubmitted,
    Sessions,
)
from agentop.core import records as registry
from agentop.harnesses.usage import FIELDS
from agentop.plugins.relay import (
    account,
    delivery,
    documents,
    engine,
    errors,
    metrics,
    plans,
    progress,
    questions,
    records,
    relay,
    schema,
    selecting,
    store,
)
from agentop.plugins.relay import role_instructions as instructions
from tests.support.relay import (
    PAIR_ARGS,
    document,
    local,
    pilot,
    relay_command,
    snapshot,
)

__all__ = ["local"]


def execute(local, p, action='M1A1'):
    local.here.session = p.fox
    result = relay_command(local, 'fox', 'execute', action, '--brief', 'Write and demonstrate the result', '--tool', 'codex')
    delivery.tick('pilot')
    return result


def report_worker(local, p, wid, *, blocked=False):
    w = store.load('pilot')['workers'][wid]
    path = p.folder / w['artifact']
    path.parent.mkdir(exist_ok=True)
    if not blocked:
        path.write_text(f'Result round {len(w["rounds"])}')
    local.here.session = w['session']
    result = relay_command(local, 'worker', 'report', '--summary', 'Evidence ready', *(('--blocked',) if blocked else ()))
    local.here.session = p.fox
    return result


def test_dependencies_round_snapshots_and_signoff(local):
    p = pilot(local, dependent=True)
    assert plans.eligible(store.load('pilot')) == ['M1A1']
    result = execute(local, p)
    execute_wrong = relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'No', '--tool', 'codex', code=3)
    assert 'cannot start' in execute_wrong.err
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Premature', code=3)
    report_worker(local, p, result['worker'])
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Show the test output')
    data = store.load('pilot')
    assert not data.get('clear_requested')
    assert data['workers'][result['worker']]['session'] == result['session']
    report_worker(local, p, result['worker'])
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Read both rounds and verified criterion')
    data = store.load('pilot')
    assert plans.eligible(data) == ['M1A2']
    assert data.get('clear_requested')
    w = data['workers'][result['worker']]
    assert [Path(p.folder / r['artifact']).read_text() for r in w['rounds']] == ['Result round 1', 'Result round 2']
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Twice', code=3)


def test_parallel_count_and_give_up_reexecution(local):
    p = pilot(local)
    a = execute(local, p)
    b = execute(local, p, 'M1A2')
    reported = report_worker(local, p, a['worker'])['status']
    assert reported['waiting_reports'] == [a['worker']]
    assert reported['current_role'] is None
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Criteria verified')
    data = store.load('pilot')
    assert len(records.open_workers(data)) == 1 and not data.get('clear_requested')
    status = relay_command(local, 'fox', 'give-up', 'M1A2', '--learned', 'Wrong approach')['status']
    assert status['current_role'] == 'fox' and status['eligible'] == ['M1A2']
    assert status['history_omitted']['tasks'] == 1
    brief, = status['tasks']
    assert brief['id'] == b['worker'] and brief['note'] == 'Wrong approach'
    assert brief['last_summary'] is None and brief['rounds_count'] == 1
    assert 'brief' not in brief and 'rounds' not in brief
    data = store.load('pilot')
    assert len(records.open_workers(data)) == 0 and data.get('clear_requested')
    retry = execute(local, p, 'M1A2')
    assert retry['artifact'] != b['artifact'] and retry['session'] != b['session']


def test_push_back_budget_spans_workers_and_confirmation_grants_five_more(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    for n in range(5):
        if n == 2:
            relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'A different approach is needed')
            w = execute(local, p)['worker']
        report_worker(local, p, w)
        relay_command(local, 'fox', 'push-back', 'M1A1', '--better', f'Concrete improvement {n}')
    report_worker(local, p, w)
    refusal = relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'One more', code=3)
    assert 'confirm' in refusal.err
    q = relay_command(local, 'fox', 'confirm', '--question', 'Continue?', '--recommend', 'Yes, bounded improvement', '--action', 'M1A1')
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', q['id'], 'Yes', '--by', 'owner')
    local.here.session = p.fox
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'One more')
    assert records.actions(records.plan(store.load('pilot')))['M1A1']['push_backs'] == 6


@pytest.mark.parametrize('score,owner_only,allowed', [(70,False,False),(71,False,True),(100,True,False)])
def test_decision_timeout_boundaries_and_late_owner(local, monkeypatch, score, owner_only, allowed):
    p = pilot(local)
    project = Projects.find('pilot')
    data = store.load('pilot')
    q = questions.confirm(project, data, 'Choose?', 'Use A', 'M1A1', owner_only)
    q['score'] = score
    now = q['created_at']
    monkeypatch.setattr(engine.time, 'time', lambda: now + 3599)
    store.save('pilot', data)
    delivery.tick('pilot')
    assert store.load('pilot')['questions'][q['id']]['answer'] is None
    monkeypatch.setattr(engine.time, 'time', lambda: now + 3600)
    delivery.tick('pilot')
    q = store.load('pilot')['questions'][q['id']]
    assert bool(q['answer']) == allowed
    data = store.load('pilot')
    questions.answer(project, data, q['id'], 'Use B', 'owner')
    assert data['questions'][q['id']]['answer'] == 'Use B'
    with pytest.raises(ValueError):
        questions.answer(project, data, q['id'], 'Use A', 'paxton')


def test_an_owner_only_question_never_goes_ahead_without_the_owner(local, monkeypatch):
    p = pilot(local)
    project = Projects.find('pilot')
    data = store.load('pilot')
    held = questions.confirm(project, data, 'Delete it?', 'Delete it', 'M1A1', True)
    free = questions.confirm(project, data, 'Rename it?', 'Rename it', 'M1A1')
    for q in (held, free):
        q.update(score=100, score_revision=q['recommendation_revision'], created_at=time.time() - 7200)
    store.save('pilot', data)
    local.here.session = p.paxton
    for by, timeout in (('paxton', False), ('paxton', True), ('fox', False)):
        with pytest.raises(errors.Conflict, match='must wait for the owner'):
            questions.answer(project, store.load('pilot'), held['id'], 'Delete it', by, timeout=timeout)
    relay_command(local, 'paxton', 'answer', held['id'], 'Delete it', '--by', 'paxton', code=3)
    delivery.tick('pilot')
    found = store.load('pilot')['questions']
    assert found[held['id']]['answer'] is None
    # The same score and age do go ahead where the owner asked for no hold.
    assert found[free['id']]['answered_by'] == 'timeout'


def test_expert_recommendation_replacement_invalidates_score(local):
    p = pilot(local)
    project = Projects.find('pilot')
    data = store.load('pilot')
    q = questions.confirm(project, data, 'Choice', 'A')
    q['score'] = 99
    hired = engine.consult(project, data, q['id'], 'B', {'tool':'codex','model':None,'why':'test'})
    assert q['recommend'] == 'B' and q['score'] is None
    w = data['workers'][hired['worker']]
    with pytest.raises(ValueError):
        engine.report(project, data, w['session'], 'No result')
    result = p.folder / w['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('Independent evidence')
    engine.report(project, data, w['session'], 'Likely correct', likely=71)
    assert q['score'] == 71 and w['status'] == 'accepted'


def test_pause_switch_close_and_append(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'pause')
    assert not plans.eligible(store.load('pilot'))
    relay_command(local, 'paxton', 'resume')
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'New direction approved')
    data = store.load('pilot')
    assert data['queued_plan'] == 'P2' and data['current_plan'] == 'P1'
    assert not plans.eligible(data)
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Evidence verified')
    assert store.load('pilot')['current_plan'] == 'P2'
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'Additional', '--goal', 'More', '--accept', 'Evidence')
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'Additional', '--goal', 'More', '--accept', 'Evidence', code=3)
    relay_command(local, 'paxton', 'close', '--reason', 'Owner asked')
    assert store.load('pilot')['run_state'] == 'closed'


@pytest.mark.parametrize('role,operation,args', [
    ('paxton', 'append', ('M1', '--title', 'x', '--goal', 'y', '--accept', 'z')),
    ('fox', 'execute', ('M1A1', '--brief', 'x', '--tool', 'codex')),
])
def test_role_commands_are_not_gated_by_the_callers_role(local, role, operation, args):
    """A command names the responsibility it serves; any session of the project may run it."""
    p = pilot(local)
    local.here.session = p.fox if role != 'fox' else p.paxton
    relay_command(local, role, operation, *args)


def test_a_report_needs_an_open_worker_to_report_for(local):
    """State consistency, not a role gate: a session which is no open Worker has no round to report."""
    p = pilot(local)
    local.here.session = p.fox
    assert 'Worker' in relay_command(local, 'worker', 'report', '--summary', 'x', code=3).err


@pytest.mark.parametrize('command', ['plan','run','task','yield','decision','inbox','recovery','note','milestone','execution','reconcile'])
def test_old_commands_are_removed(local, command):
    local.set_flags(relay=True)
    relay_command(local, command, code=2)


def unsupported_project(version: bytes, *, archive: bool = True):
    project = Projects.create('older', owner='relay', settings={
        'paxton': selecting.pair('codex', 'GPT-6.2-Sol'), 'fox': selecting.pair('claude', 'Sonnet 5.5'),
    })
    meta = project.dir / '.project'
    (meta / 'relay.json').write_bytes(
        b'{\r\n' + version + b'"run_state":"closed","approved_revision":"P7R3","executing_revision":null,'
        b'"plans":{},"roles":{"fox":{"session":"old-fox"}},'
        b'"deliveries":{"worker":{"kind":"brief","target":"old-worker"}}}\r\n'
    )
    if archive:
        (meta / 'relay-legacy.json').write_bytes(b'{"archived": true}\r\n')
    folder = project.dir / 'track/7'
    folder.mkdir(parents=True)
    (folder / 'DIRECTION.md').write_bytes(b'# P7\r\n\r\n## Direction\r\n\r\nOld direction\r\n')
    (folder / 'PLAN.md').write_bytes(b'# Old plan\r\n')
    write_old_execution(folder / 'EXECUTION_M1.md', 7)
    (project.dir / 'track/tasks.jsonl').write_bytes(b'{"event":"old event"}\r\n')
    (meta / 'tasks.json').write_bytes(b'{"tasks":{}}\r\n')
    (project.dir / 'results').mkdir()
    (project.dir / 'results/P7_M1A1_Old.md').write_bytes(b'# Old result\r\n')
    return project


def write_old_execution(path, generation):
    path.write_bytes(
        f'## P{generation}_M1A1-1  session `retired-worker`  codex\r\n'
        'Opened 2026-01-01 12:00 · rounds 1 · open\r\n\r\n'
        'Input: Old execution\r\nArtifact: results/old.md\r\n\r\n'
        'Output:\r\n- (no report yet)\r\n\r\nEvaluation:\r\n- (not decided yet)\r\n'.encode()
    )


@pytest.mark.parametrize(('version', 'found'), [(b'', 'missing'), (b'"schema_version":1,', '1'),
                                               (b'"schema_version":3,', '3')])
def test_unsupported_state_refuses_operations_without_writing(local, version, found):
    local.set_flags(relay=True)
    project = unsupported_project(version, archive=bool(version))
    if found == '3':
        (project.dir / '.project/relay.lock').touch()
    before = snapshot(project.dir)
    source = local.root / 'new.json'
    source.write_text(json.dumps(document(1)))
    message = (f'Unsupported Relay state schema in .project/relay.json (found {found}, expected 2). '
               'The file was left unchanged.')

    for args in [('status',), ('status', '--history'), ('metrics',),
                 ('paxton', 'new-plan', str(source), '--approval', 'Owner approved'),
                 ('paxton', 'pause')]:
        result = relay_command(local, *args, '--project', project.name, code=3)
        assert message in result.err
        assert snapshot(project.dir) == before
    result = relay_command(local, 'create', project.name, *PAIR_ARGS, code=3)
    assert message in result.err
    assert snapshot(project.dir) == before

    for operation in (delivery.tick, relay.reopen_project, progress.read):
        with pytest.raises(errors.UnsupportedState) as exc:
            operation(project.name)
        assert str(exc.value) == message
        assert snapshot(project.dir) == before
    with pytest.raises(errors.UnsupportedState):
        store.save(project.name, schema.fresh())
    assert snapshot(project.dir) == before
    assert not local.launches and not local.prompts


def test_progress_new_records_and_safe_results(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Read and tested')
    old_execution = p.folder / 'track/1/EXECUTION_M1.md'
    write_old_execution(old_execution, 1)
    old_bytes = old_execution.read_bytes()
    view = progress.read('pilot')
    assert view['generation'] == 1 and len(view['completed']) == 1
    assert view['completed'][0]['id'] == w and view['active'] == []
    assert view['notes'] == [] and view['legacy'] is False
    assert old_execution.read_bytes() == old_bytes
    assert view['completed'][0]['checked'] == 'Read and tested'
    assert len(view['actions'][0]['results']) == 2
    assert 'Verify Relay' in view['direction'] and 'Check 1' in view['plan']

    track = p.folder / 'track/2'
    track.mkdir()
    (track / 'DIRECTION.md').write_text('## Direction\n\nRetained direction\n')
    (track / 'PLAN.md').write_text('## M1 Retained milestone [done]\n- M1A1 Retained action [done]\n')
    write_old_execution(track / 'EXECUTION_M1.md', 2)
    result = p.folder / 'results/P2_M1A1_Retained.md'
    result.write_text('# Supporting evidence\n')
    before = snapshot(p.folder)
    view = progress.read('pilot', 2)
    assert view['generation'] == 2 and view['current'] == 1
    assert 'Retained direction' in view['direction'] and 'Retained action' in view['plan']
    assert view['active'] == view['completed'] == view['notes'] == []
    assert view['legacy'] is False and view['missing']['executions']
    assert [row['name'] for row in view['actions'][0]['results']] == [result.name]
    assert snapshot(p.folder) == before


def test_fox_messages_held_while_clear_job_exists(local):
    p = pilot(local, count=1)
    data = store.load('pilot')
    data['clear_requested'] = {'session':p.fox,'at':time.time(),'scheduled':time.time()}
    job = ops._after_turn_job(p.fox)
    job.parent.mkdir(parents=True, exist_ok=True)
    job.write_text('{}')
    records.queue(data, 'fox', 'Wait for the helper')
    store.save('pilot', data)
    before = list(local.messages[p.fox])
    delivery.tick('pilot')
    assert local.messages[p.fox] == before
    job.unlink()
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert 'Wait for the helper' in local.messages[p.fox][-1]


def test_report_refusals_blocked_reports_and_repeat_execution(local):
    p = pilot(local, count=1)
    result = execute(local, p)
    local.here.session = result['session']
    assert 'result file' in relay_command(local, 'worker', 'report', '--summary', 'Missing', code=3).err
    relay_command(local, 'worker', 'report', '--summary', 'Blocked by missing input', '--blocked')
    relay_command(local, 'worker', 'report', '--summary', 'Duplicate', '--blocked', code=3)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Duplicate', '--tool', 'codex', code=3)
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Missing input; try another approach')
    assert records.actions(records.plan(store.load('pilot')))['M1A1']['status'] == 'pending'


def test_plan_validation_refuses_cycles_unknown_dependencies_and_empty_fields(local):
    for invalid in ('cycle', 'unknown', 'empty', 'duplicate'):
        source = document()
        actions = source['milestones'][0]['actions']
        if invalid == 'cycle':
            actions[0]['depends_on'] = ['M1A2']
            actions[1]['depends_on'] = ['M1A1']
        elif invalid == 'unknown':
            actions[0]['depends_on'] = ['M9A9']
        elif invalid == 'empty':
            actions[0]['acceptance'] = []
        else:
            actions[1]['title'] = actions[0]['title']
        with pytest.raises(ValueError):
            plans.normalize(source)


def test_closing_drains_workers_without_feedback_or_new_dispatch(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Owner asked now')
    assert store.load('pilot')['run_state'] == 'closing'
    report_worker(local, p, w)
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Polish', code=3)
    relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'No', '--tool', 'codex', code=3)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Partial work meets its criteria')
    assert store.load('pilot')['run_state'] == 'closed'


def test_ambiguous_delivery_uses_conversation_receipt_and_stale_reports_drop(local):
    p = pilot(local)
    data = store.load('pilot')
    local.signal(p.fox, 'Stop')
    mid = records.queue(data, 'fox', 'A durable instruction')
    marker = f'[relay message {mid}]'
    data['messages'][mid].update(state='sending', sending_at=time.time()-20, session=p.fox,
                                 conversation=local.conversations[p.fox])
    store.save('pilot', data)
    local.messages[p.fox].append(marker + '\nA durable instruction')
    before = len(local.messages[p.fox])
    delivery.tick('pilot')
    assert len(local.messages[p.fox]) == before
    assert store.load('pilot')['messages'][mid]['state'] == 'sent'
    w = execute(local, p)['worker']
    report_worker(local, p, w)
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Evidence')
    delivery.tick('pilot')
    reports = [m for m in store.load('pilot')['messages'].values() if m.get('worker') == w and m['target'] == 'fox']
    assert all(m['state'] == 'dropped' for m in reports)


def test_new_progress_cannot_follow_records_or_result_links_outside_project(local):
    p = pilot(local, count=1)
    outside = local.root / 'secret.txt'
    outside.write_text('DO NOT DISPLAY')
    results = p.folder / 'results'
    results.mkdir(exist_ok=True)
    (results / 'P1_M1A1_link.md').symlink_to(outside)
    view = progress.read('pilot')
    assert view['actions'][0]['results'][0]['problem'] == 'outside'
    record = p.folder / '.project/relay.json'
    record.unlink()
    record.symlink_to(outside)
    view = progress.read('pilot')
    assert 'DO NOT DISPLAY' not in json.dumps(view)


def test_pause_survives_queued_plan_adoption(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = store.load('pilot')
    engine.new_plan(project, data, document(1), 'Owner approved replacement')
    plans.control(project, data, 'pause')
    store.save('pilot', data)
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified')
    data = store.load('pilot')
    assert data['current_plan'] == 'P2' and data['run_state'] == 'paused'
    assert not plans.eligible(data)


def test_detached_message_helper_does_not_take_over_service_timers(local, monkeypatch):
    p = pilot(local)
    project = Projects.find('pilot')
    data = store.load('pilot')
    q = questions.confirm(project, data, 'Choice', 'Green')
    q.update(score=71, created_at=time.time()-3601)
    store.save('pilot', data)
    delivery.tick('pilot', timed=False)
    assert store.load('pilot')['questions'][q['id']]['answer'] is None
    delivery.tick('pilot')
    assert store.load('pilot')['questions'][q['id']]['answered_by'] == 'timeout'


def test_blocked_expert_cannot_check_a_recommendation(local):
    p = pilot(local)
    project = Projects.find('pilot')
    data = store.load('pilot')
    q = questions.confirm(project, data, 'Choose?', 'Green')
    hire = engine.consult(project, data, q['id'], 'Green', {'tool':'codex','model':None,'why':'test'})
    w = data['workers'][hire['worker']]
    engine.report(project, data, w['session'], 'No access to evidence', blocked=True, likely=99)
    assert q['score'] is None and w['status'] == 'failed'


def test_metrics_deduplicate_primary_fox_usage_and_preserve_measured_zero(local, monkeypatch):
    p = pilot(local)
    data = store.load('pilot')
    row = {'id':'provider-request','at':time.time(),'kind':'request', **dict.fromkeys(FIELDS)}
    row[FIELDS[0]] = 0
    seen = []
    def usage(tool, conversation):
        seen.append((tool, conversation))
        return 'observed', [row]
    monkeypatch.setattr(metrics.session_files, 'request_usage', usage)
    metrics.capture_new(data, 'M1A1')
    metrics.capture_new(data, 'M1A2')
    report = metrics.new_report(Projects.find('pilot'), data)
    assert report['measured_usage']['coverage']['samples'] == 1
    assert report['measured_usage']['tokens'][FIELDS[0]] == 0
    assert report['measured_usage']['tokens'][FIELDS[1]] is None
    assert seen == [('claude',local.conversations[p.fox])] * 2
    assert 'unavailable' in metrics.format_text(report)


def test_http_history_reads_and_closed_project_rows_use_the_new_records(local):
    older = unsupported_project(b'')
    foreign = Projects.create('foreign', owner='project-relay')
    p = pilot(local, count=1)
    data = store.load('pilot')
    data['run_state'] = 'closed'
    store.save('pilot', data)
    http = import_module('agentop.plugins.relay.http')
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app = FastAPI()
    app.include_router(api.routes, prefix='/relay')
    before = snapshot(p.folder)
    older_before = snapshot(older.dir)
    with TestClient(app) as client:
        rows = client.get('/relay/projects/closed').json()
        assert [row['name'] for row in rows] == ['pilot'] and rows[0]['folder'] == str(p.folder)
        listing = client.get('/relay/projects')
        assert listing.status_code == 200 and listing.json() == []
        status = client.get('/relay/projects/pilot/status')
        assert status.status_code == 200 and status.json()['run_state'] == 'closed'
        assert status.json()['history_only'] is False
        view = client.get('/relay/projects/pilot/progress')
        assert view.status_code == 200 and view.json()['generation'] == 1
        assert snapshot(p.folder) == before
        assert client.post('/relay/projects/pilot/reopen').status_code == 200
        for method, endpoint in [(client.get, 'status'), (client.get, 'progress'), (client.post, 'reopen')]:
            response = method(f'/relay/projects/{older.name}/{endpoint}')
            assert response.status_code == 409
            assert 'found missing, expected 2' in response.json()['detail']
            for name in (foreign.name, 'absent'):
                assert method(f'/relay/projects/{name}/{endpoint}').status_code == 404
    assert store.load('pilot')['run_state'] == 'idle'
    assert snapshot(older.dir) == older_before


def test_startup_and_delivery_skip_unsupported_state(local, monkeypatch, caplog):
    older = unsupported_project(b'"schema_version":1,')
    old_sessions = ('old-fox', 'old-worker')
    for session in old_sessions:
        registry.upsert_session(session, {'project': older.name, 'managed': True})
    sessions_before = {name: row for name, row in registry.load()['sessions'].items() if name in old_sessions}
    p = pilot(local)
    worker = execute(local, p)['session']
    before = snapshot(older.dir)
    launches, prompts = list(local.launches), dict(local.prompts)
    registry.upsert_session(p.fox, {'human_input': 'guarded'})
    registry.upsert_session(worker, {'human_input': None})
    (p.folder / '.project' / instructions.MANIFEST).unlink()
    (p.folder / 'FOX_SKILL.md').unlink()

    plugin = import_module('agentop.plugins.relay')
    tasks = []
    api = SimpleNamespace(id='relay', routes=APIRouter(), task=tasks.append, log=logging.getLogger('relay-startup'))
    plugin.register(api)

    assert [row.name for row in relay.list_projects()] == ['pilot']
    assert 'Cannot initialize Relay older:' in caplog.text
    assert 'Cannot list Relay older:' in caplog.text
    assert (p.folder / 'FOX_SKILL.md').is_file()
    records = registry.load()['sessions']
    assert records[p.fox]['human_input'] == records[worker]['human_input'] == 'locked'
    assert records[p.paxton].get('human_input') is None

    class LoopTickDone(Exception):
        pass

    async def finish_tick(delay):
        raise LoopTickDone

    registry.upsert_session(p.fox, {'human_input': 'guarded'})
    registry.upsert_session(worker, {'human_input': None})
    with monkeypatch.context() as patch:
        patch.setattr(asyncio, 'sleep', finish_tick)
        with pytest.raises(LoopTickDone):
            asyncio.run(tasks[0]())
    assert 'Cannot reconcile Relay older:' in caplog.text
    records = registry.load()['sessions']
    assert records[p.fox]['human_input'] == records[worker]['human_input'] == 'locked'
    assert records[p.paxton].get('human_input') is None

    def fail_on_retry(delay):
        pytest.fail('Unsupported Relay state must terminate detached delivery before a retry')

    monkeypatch.setattr(sys, 'argv', ['delivery', older.name])
    monkeypatch.setattr(delivery.time, 'sleep', fail_on_retry)
    delivery.main()
    sessions = registry.load()['sessions']
    assert {name: sessions[name] for name in old_sessions} == sessions_before
    assert local.launches == launches and local.prompts == prompts
    assert snapshot(older.dir) == before


def test_fox_continues_after_helper_skips_clear_without_checking_clear_effectiveness(local, monkeypatch):
    p = pilot(local)
    data = store.load('pilot')
    now = time.time()
    data['clear_requested'] = {'session':p.fox,'at':now,'scheduled':now,'job_id':'finished'}
    store.save('pilot', data)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert not store.load('pilot').get('clear_requested')
    monkeypatch.setattr(delivery.time, 'time', lambda: now + 3)
    delivery.tick('pilot')
    assert delivery.CONTINUE in local.messages[p.fox][-1]


@pytest.mark.parametrize('record_retained', [True, False])
def test_relay_input_locks_before_agent_launch_and_replacement(local, monkeypatch, record_retained):
    harness = type(harnesses.get_agent('claude'))
    original = harness._launch
    at_launch = {}

    def launch(self, role, params, name, resumed, cwd=None):
        at_launch[name] = registry.load()['sessions'][name].get('human_input')
        return original(self, role, params, name, resumed, cwd)

    monkeypatch.setattr(harness, '_launch', launch)
    p = pilot(local)
    first = execute(local, p)
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Try a fresh Worker')
    second = execute(local, p)
    assert first['session'] != second['session']

    # The old Fox conversation contains a guarded record whose policy must not override the new lock.
    fox_thread = local.conversations[p.fox]
    registry.upsert_session('related-guard', {'project': 'pilot', 'managed': True, 'tool': 'claude',
                                              'agent_session_id': fox_thread, 'human_input': 'guarded'})
    local.live.pop(p.fox)
    with store.locked('pilot'):
        data = store.load('pilot')
        if not record_retained:
            data['roles']['fox']['resume_from'] = fox_thread
            registry.remove_session(p.fox)
        new_fox = relay.ensure_role(Projects.get('pilot'), data, 'fox')['session']
    assert p.fox != new_fox and local.launches[-1].resumed == fox_thread
    assert at_launch == {p.paxton: None, p.fox: 'locked', first['session']: 'locked',
                         second['session']: 'locked', new_fox: 'locked'}
    assert registry.load()['sessions']['related-guard']['human_input'] == 'guarded'
    assert new_fox in local.prompts and second['session'] in local.prompts


def test_relay_input_reconcile_locks_legacy_fox_and_preserves_other_records(local):
    p = pilot(local)
    worker = execute(local, p)['session']
    notice = 'For new requests, please talk to Paxton.'
    registry.upsert_session(p.fox, {'human_input': 'guarded', 'description': 'Keep this field'})
    registry.upsert_session(worker, {'human_input': None})
    for session in ('previous-fox', 'history-resume'):
        registry.upsert_session(session, {'project': 'pilot', 'managed': True, 'tool': 'claude',
                                          'human_input': 'guarded', 'human_input_notice': notice})
    for name, project, managed, policy, message in [
        ('unowned', 'pilot', False, 'guarded', notice),
        ('lookalike-fox', 'pilot', True, 'guarded', 'Local guard'),
        ('ordinary', 'pilot', True, 'normal', 'Local setting'),
        ('custom', 'pilot', True, 'custom', 'Custom setting'),
        ('non-relay', 'default', True, 'guarded', notice),
    ]:
        registry.upsert_session(name, {'project': project, 'managed': managed, 'display_name': 'Fox',
                                       'human_input': policy, 'human_input_notice': message})

    before = registry.load()['sessions']
    data = store.load('pilot')
    relay.sync_input_policies('pilot', data)
    expected = {**before}
    for target in (p.fox, worker, 'previous-fox', 'history-resume'):
        expected[target] = {**before[target], 'human_input': 'locked', 'human_input_notice': notice}
    assert registry.load()['sessions'] == expected
    original_inode = registry.path().stat().st_ino
    relay.sync_input_policies('pilot', data)
    assert registry.path().stat().st_ino == original_inode


@pytest.mark.parametrize('role', ['fox', 'worker', 'paxton'])
def test_cli_history_resume_inherits_relay_input_before_launch(local, monkeypatch, role):
    p = pilot(local)
    source = execute(local, p)['session'] if role == 'worker' else getattr(p, role)
    record = registry.load()['sessions'][source]
    if role == 'fox':
        # The CLI can resume History without a running service to reconcile the old Fox first.
        registry.upsert_session(source, {'human_input': 'guarded'})
    local.live.pop(source)
    prior = PastSession(source, 'pilot', record['tool'], local.conversations[source], str(p.folder),
                        record['display_name'], '', None, record['created_at'], 1.0, None)
    monkeypatch.setattr(Sessions, 'find_past', lambda wanted: [prior] if wanted(prior.id, prior.project, prior.display_name) else [])
    harness = type(harnesses.get_agent(prior.tool))
    original = harness._launch
    expected = None if role == 'paxton' else 'locked'

    def launch(self, role, params, name, resumed, cwd=None):
        assert registry.load()['sessions'][name].get('human_input') == expected
        assert resumed == prior.conversation_id
        return original(self, role, params, name, resumed, cwd)

    monkeypatch.setattr(harness, '_launch', launch)
    local.here.session = None
    with store.locked('pilot'):
        result = local.run('past-session', 'resume', source, '--name', 'from-history', '--json')
    assert registry.load()['sessions'][result['id']].get('human_input') == expected
    assert local.launches[-1].resumed == prior.conversation_id


def test_progress_documents_cannot_expose_project_metadata(local):
    p = pilot(local, count=1)
    secret = p.folder / '.project/private.txt'
    secret.write_text('PRIVATE METADATA')
    direction = p.folder / 'track/1/DIRECTION.md'
    direction.unlink()
    direction.symlink_to(secret)
    view = progress.read('pilot')
    assert view['direction'] is None and view['missing']['direction']
    assert 'PRIVATE METADATA' not in json.dumps(view)
    assert any('.project' in issue for issue in view['issues'])


def test_paxton_consultation_does_not_hold_fox_context_after_last_action(local):
    p = pilot(local, count=1)
    w = execute(local, p)['worker']
    data = store.load('pilot')
    engine.consult(Projects.find('pilot'), data, None, 'Check a planning idea', {'tool':'codex','model':None,'why':'test'})
    store.save('pilot', data)
    report_worker(local, p, w)
    result = relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Criteria verified')
    data = store.load('pilot')
    assert result['open_workers'] == 0 and data.get('clear_requested')
    assert len(records.open_workers(data, 'paxton')) == 1
    delivery.tick('pilot')
    assert p.fox in local.clears


def test_progress_follows_execution_until_a_queued_plan_is_adopted(local):
    p = pilot(local)
    w = execute(local, p)['worker']
    project = Projects.find('pilot')
    data = store.load('pilot')
    engine.new_plan(project, data, document(1), 'Owner approved replacement')
    store.save('pilot', data)
    documents.render(project, data)
    current = progress.read('pilot')
    assert current['current'] == current['generation'] == 1
    queued = progress.read('pilot', 2)
    assert queued['current'] == 1 and queued['generation'] == 2
    report_worker(local, p, w)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Verified old action')
    assert progress.read('pilot')['generation'] == 2


def test_metrics_refresh_streamed_fields_without_counting_a_request_twice(local, monkeypatch):
    pilot(local)
    data = store.load('pilot')
    first = {'id':'streamed-message','at':time.time(),'kind':'request', **dict.fromkeys(FIELDS)}
    first[FIELDS[0]] = 0
    last = {**first, FIELDS[3]: 12}
    responses = iter([first, last])
    monkeypatch.setattr(metrics.session_files, 'request_usage', lambda *args: ('observed', [next(responses)]))
    metrics.capture_new(data, 'M1A1')
    metrics.capture_new(data, 'M1A2')
    report = metrics.new_report(Projects.find('pilot'), data)
    assert report['measured_usage']['coverage']['samples'] == 1
    assert report['measured_usage']['tokens'][FIELDS[3]] == 12
    assert next(iter(data['fox_usage'].values()))['action'] == 'M1A1'


EXPERT = {'tool': 'codex', 'model': None, 'why': 'test'}


def test_a_clear_that_cannot_start_does_not_hold_fox_messages(local, monkeypatch):
    p = pilot(local)

    def gone(*args, **kwargs):
        raise OpsError('No such session')

    monkeypatch.setattr(ops, 'clear_after_turn', gone)
    data = store.load('pilot')
    data['clear_requested'] = {'session': p.fox, 'at': time.time()}
    records.queue(data, 'fox', 'Go on')
    store.save('pilot', data)
    local.signal(p.fox, 'Stop')
    delivery.tick('pilot')
    assert not store.load('pilot').get('clear_requested')
    assert 'Go on' in local.messages[p.fox][-1]


def test_a_job_left_by_a_dead_helper_stops_holding_messages(local):
    p = pilot(local)
    data = store.load('pilot')
    job = ops._after_turn_job(p.fox)
    job.parent.mkdir(parents=True, exist_ok=True)
    job.write_text('{}')
    data['clear_requested'] = {'session': p.fox, 'at': time.time(), 'scheduled': time.time()}
    assert delivery.clear_pending(data)
    data['clear_requested']['scheduled'] -= delivery.CLEAR_TIMEOUT
    assert not delivery.clear_pending(data)


def test_a_checked_question_does_not_go_out_or_block_the_loop_while_closing(local):
    p = pilot(local)
    execute(local, p)
    project, data = Projects.find('pilot'), store.load('pilot')
    q = questions.confirm(project, data, 'Choose?', 'A')
    q.update(score=99, created_at=0)
    plans.control(project, data, 'close', 'Owner asked')
    store.save('pilot', data)
    delivery.tick('pilot')
    data = store.load('pilot')
    assert data['run_state'] == 'closing' and data['questions'][q['id']]['answer'] is None


@pytest.mark.parametrize('change', ['switch', 'close', 'consult', 'answer'])
def test_a_hanging_expert_holds_nothing_up(local, change):
    pilot(local)
    project, data = Projects.find('pilot'), store.load('pilot')
    q = questions.confirm(project, data, 'Choose?', 'A')
    expert = data['workers'][engine.consult(project, data, q['id'], 'A', EXPERT)['worker']]
    if change == 'switch':
        engine.new_plan(project, data, document(1), 'Approved')
        assert data['current_plan'] == 'P2'
    elif change == 'close':
        plans.control(project, data, 'close', 'Owner asked')
        assert data['run_state'] == 'closed'
    elif change == 'consult':
        engine.consult(project, data, q['id'], 'B', EXPERT)
        assert len(records.open_workers(data, 'paxton')) == 1
    else:
        other = engine.consult(project, data, None, 'An unrelated idea', EXPERT)['worker']
        questions.answer(project, data, q['id'], 'B', 'owner')
        assert records.open_workers(data, 'paxton') == [data['workers'][other]]
    assert expert['status'] == 'failed'


def test_an_answer_before_the_limit_does_not_raise_it(local):
    pilot(local)
    project, data = Projects.find('pilot'), store.load('pilot')
    action = records.actions(records.plan(data))['M1A1']
    action['push_backs'] = 2
    q = questions.confirm(project, data, 'Choose?', 'A', 'M1A1')
    questions.answer(project, data, q['id'], 'A', 'owner')
    assert action['allowance'] == 0


def test_an_explicitly_rejected_message_can_send_after_the_conversation_changed(local, monkeypatch):
    p = pilot(local)
    data = store.load('pilot')
    mid = records.queue(data, 'paxton', 'A report')
    store.save('pilot', data)
    local.signal(p.paxton, 'Stop')
    get = delivery.Sessions.get

    def reject(sid):
        session = get(sid)
        if sid == p.paxton:
            def rejected(*args, **kwargs):
                raise PromptNotSubmitted('Input was rejected before submission')
            session.send = rejected
        return session

    with monkeypatch.context() as patch:
        patch.setattr(delivery.Sessions, 'get', reject)
        delivery.tick('pilot')
    assert store.load('pilot')['messages'][mid]['submission'] == 'not_submitted'
    local.confirm_clear(p.paxton)
    local.signal(p.paxton, 'Stop')
    delivery.tick('pilot')
    assert store.load('pilot')['messages'][mid]['state'] == 'sent'
    assert 'A report' in local.messages[p.paxton][-1]


def test_a_role_that_cannot_start_does_not_hold_up_worker_messages(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)['worker']
    data = store.load('pilot')
    w = data['workers'][wid]
    records.queue(data, 'paxton', 'Held')
    records.queue(data, w['session'], 'For the Worker')
    store.save('pilot', data)

    def uncertain(*args, **kwargs):
        raise errors.Conflict('startup is uncertain')

    monkeypatch.setattr(relay, 'ensure_role', uncertain)
    local.signal(w['session'], 'Stop')
    delivery.tick('pilot')
    assert 'For the Worker' in local.messages[w['session']][-1]


def test_worker_report_succeeds_when_the_project_folder_is_reached_through_a_symlink(local, monkeypatch):
    real = local.root / 'real'
    real.mkdir()
    link = local.root / 'link'
    link.symlink_to(real, target_is_directory=True)
    # The default ~/.agentop through a symlinked HOME; the CLI resolves only an explicit AGENTOP_HOME.
    monkeypatch.setenv('HOME', str(link))
    monkeypatch.delenv('AGENTOP_HOME')
    p = pilot(local)
    assert Projects.find('pilot').dir == link / '.agentop' / 'projects' / 'pilot'
    result = execute(local, p)
    report_worker(local, p, result['worker'])
    w = store.load('pilot')['workers'][result['worker']]
    artifact = w['rounds'][-1]['artifact']
    assert not Path(artifact).is_absolute()
    assert (p.folder / artifact).read_text() == 'Result round 1'


def test_discussion_starts_in_track_one_and_names_the_next_direction(local):
    local.set_flags(relay=True)
    created = relay_command(local, 'create', 'pilot', *PAIR_ARGS)
    folder = Path(created['folder'])
    first = folder / 'track' / '1' / 'DISCUSSION.md'
    assert first.read_text().startswith('# Track 1 discussion')
    local.here.session = created['paxton_session']
    status = relay_command(local, 'status')
    assert status['current_role'] == 'paxton' and status['plan'] is None
    assert status['discussion'] == {'current': None, 'next_direction': 'track/1/DISCUSSION.md'}
    assert status['tasks'] == status['decisions'] == []
    assert status['history_omitted']['tasks'] == status['history_omitted']['decisions'] == 0
    assert 'No current action' in relay_command(local, 'status', 'M1A1', code=3).err
    first.write_text(first.read_text() + '\n- Owner wants X; options A or B.\n')
    source = local.root / 'plan.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Owner approved')
    delivery.tick('pilot')
    assert 'options A or B' in first.read_text()
    status = relay_command(local, 'status')
    assert status['plan']['id'] == 'P1'
    assert status['discussion'] == {'current': 'track/1/DISCUSSION.md', 'next_direction': 'track/2/DISCUSSION.md'}


def test_track_holding_only_a_discussion_is_the_next_plan(local):
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    instructions.discussion(project.dir / 'track' / '1')
    data = store.load('pilot')
    assert engine.new_plan(project, data, document(1), 'Owner approved')['plan'] == 'P1'


def test_new_direction_discussion_follows_historical_tracks_and_survives_render(local):
    project = Projects.create('pilot', owner='relay', settings={r:{'tool':'codex','model':None} for r in ('paxton','fox')})
    historical = project.dir / 'track' / '12'
    historical.mkdir(parents=True)
    (historical / 'PLAN.md').write_text('Historical plan')
    discussion = instructions.discussion(project.dir / 'track' / '13')
    discussion.write_text('Owner chose option B after consultation.\n')
    data = store.load('pilot')
    assert account.overview(project, data)['discussion']['next_direction'] == 'track/13/DISCUSSION.md'
    assert engine.new_plan(project, data, document(1), 'Owner approved')['plan'] == 'P13'
    documents.render(project, data)
    assert discussion.read_text() == 'Owner chose option B after consultation.\n'
    assert account.overview(project, data)['discussion'] == {
        'current': 'track/13/DISCUSSION.md', 'next_direction': 'track/14/DISCUSSION.md'}


def test_status_shows_open_work_and_history_only_on_request(local):
    p = pilot(local)
    first = execute(local, p)['worker']
    report_worker(local, p, first)
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'Evidence verified')
    second = execute(local, p, 'M1A2')['worker']
    status = relay_command(local, 'status')
    assert [t['id'] for t in status['tasks']] == [second]
    assert status['tasks'][0]['brief'] and status['history_omitted']['tasks'] == 1
    whole = relay_command(local, 'status', '--history')
    assert {t['id'] for t in whole['tasks']} == {first, second} and all('brief' in t for t in whole['tasks'])
    assert 'history_omitted' not in whole
    one = relay_command(local, 'status', 'M1A1')
    assert [w['id'] for w in one['workers']] == [first] and one['workers'][0]['rounds']
    report_worker(local, p, second)
    relay_command(local, 'fox', 'signoff', 'M1A2', '--checked', 'Evidence verified')
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    archive = p.folder / '.project/relay-legacy.json'
    archived = b'{"old":true}\r\n'
    archive.write_bytes(archived)
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction approved')
    assert archive.read_bytes() == archived
    delivery.tick('pilot')
    third = execute(local, p)['worker']
    status = relay_command(local, 'status', 'M1A1')
    assert [w['id'] for w in status['workers']] == [third]
    assert [t['id'] for t in status['tasks']] == [third] and status['history_omitted']['tasks'] == 2


def test_status_keeps_open_decisions_and_expert_evidence_actionable(local):
    p = pilot(local)
    local.here.session = p.fox
    first = relay_command(local, 'fox', 'confirm', '--question', 'Which option?', '--recommend', 'A',
                          '--action', 'M1A1')
    qid = first['id']
    status = first['status']
    assert status['current_role'] == 'fox' and status['eligible'] == ['M1A2']
    assert status['decisions'][0]['question'] == 'Which option?'

    local.here.session = p.paxton
    first_expert = relay_command(local, 'paxton', 'consult', qid, '--recommend', 'A', '--tool', 'codex')['worker']
    replaced = relay_command(local, 'paxton', 'consult', qid, '--recommend', 'B', '--tool', 'codex')
    second_expert = replaced['worker']
    status = replaced['status']
    assert status['open_consultations'] == 1
    old, active = status['tasks']
    assert old['id'] == first_expert and 'brief' not in old and old['rounds_count'] == 1
    assert active['id'] == second_expert and 'brief' in active
    question = relay_command(local, 'status', qid)
    assert question['record']['recommend'] == 'B'
    assert [w['id'] for w in question['workers']] == [first_expert, second_expert]
    assert all('rounds' in w for w in question['workers'])

    answered = relay_command(local, 'paxton', 'answer', qid, 'Use B', '--by', 'owner')['status']
    answer, = answered['decisions']
    assert answer['answer'] == 'Use B' and answer['answered_by'] == 'owner'
    assert 'answers' not in answer and 'question' not in answer
    assert answered['tasks'] == [] and answered['history_omitted']['tasks'] == 2
    assert answered['eligible'] == ['M1A1', 'M1A2']
    worker = relay_command(local, 'status', first_expert)
    assert worker['record']['brief'] and worker['workers'] == [worker['record']]

    local.here.session = p.fox
    pending = relay_command(local, 'fox', 'confirm', '--question', 'Still needed?', '--recommend', 'Yes')['id']
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction approved')
    status = relay_command(local, 'status')
    assert status['decisions'] == [] and status['history_omitted']['decisions'] == 2
    assert status['discussion'] == {'current': 'track/2/DISCUSSION.md', 'next_direction': 'track/3/DISCUSSION.md'}
    whole = relay_command(local, 'status', '--history')
    recorded_answer, superseded = whole['decisions']
    assert recorded_answer['answers'][0]['text'] == 'Use B'
    assert superseded['id'] == pending and superseded['superseded']
    assert relay_command(local, 'status', pending)['record'] == superseded


def test_progress_lists_no_direction_until_one_is_written(local):
    p = pilot(local, count=1)
    (p.folder / 'track/2').mkdir()
    (p.folder / 'track/2/DISCUSSION.md').write_text('# Weighing the next direction\n')
    assert progress.read('pilot')['generations'] == [1]

    relay_command(local, 'create', 'fresh', *PAIR_ARGS)
    assert (Projects.folder('fresh') / 'track/1/DISCUSSION.md').is_file()
    view = progress.read('fresh')
    assert view['generations'] == [] and view['missing']['track'] and not view['legacy']

    (Projects.folder('fresh') / 'track/1/DIRECTION.md').write_text('## Direction\n\nDrafted\n')
    assert progress.read('fresh')['generations'] == [1]
