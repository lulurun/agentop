"""Durable Relay requests, task round outcomes and Fox checkpoints."""

from __future__ import annotations

import hashlib
import json
import time
from uuid import uuid4

from agentop.plugins.projects import pursuit, track

from . import boundary, plans, recovery, relay


def revisions(project, data):
    return {'project': project, **{key: data.get(key) for key in
                                   ('approved_revision', 'executing_revision', 'queued_revision')}}


def event(data, eid, kind, **fields):
    data['events'].append({'event_id': eid, 'kind': kind, 'at': time.time(), **fields})


def request(project, data, here, request_id, operation, payload, commit):
    role = next((role for role, row in data['roles'].items() if here and row['session'] == here[0]), None)
    caller = role or (here[0] if here else 'owner')
    eid = hashlib.sha256(json.dumps([caller, relay.text(request_id, 'request ID') if request_id is not None else uuid4().hex],
                                   ensure_ascii=False).encode()).hexdigest()[:24]
    signature = hashlib.sha256(json.dumps([operation, payload], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    recover_task(project, data)
    recovery.records(project, data)
    old = data['requests'].get(eid)
    if old is not None:
        if old['signature'] != signature:
            raise relay.Conflict('This request ID was committed with a different command or payload')
        return old['result']
    result = commit(eid, signature)
    data['requests'][eid] = {'signature': signature, 'result': result}
    relay.save(project, data)
    return result


def task_commit(project, data, eid, signature, mutate, *, origin=None):
    data['pending_task'] = {'event_id': eid, 'signature': signature, 'origin': origin}
    relay.save(project, data)
    mutate()
    return recover_task(project, data)


def recover_task(project, data):
    pending = data.get('pending_task')
    if not pending:
        return
    eid = pending['event_id']
    task = next((t for t in pursuit.load_tasks(project, strict=True) if t.get('relay_event', {}).get('id') == eid), None)
    if task is None:
        data.pop('pending_task')
        relay.save(project, data)
        return
    if data['projected_tasks'].get(task['id']) != eid:
        recovery.project_task(project, data, task)
    tid, round_n = task['id'], len(task['rounds'])
    kind = task['relay_event']['kind']
    result = {'task_id': tid, 'task_round': round_n, 'task_event': kind}
    session = task['dispatch']['session']
    if kind in ('open', 'reject'):
        delivery = f'{tid}:brief:{round_n}'
        recovery.queue(data, delivery, 'brief', session, brief(project, task), task_id=tid, round=round_n)
        result['delivery_id'] = delivery
    elif kind == 'report':
        rid = report_id(task)
        recovery.queue(data, rid, 'report', 'fox',
                       f'Worker report {rid} is available. Inspect it with `agentop project-relay task show {tid}`.',
                       task_id=tid, round=round_n)
        result.update(report_id=rid, delivery_id=rid)
    elif kind in ('accept', 'fail'):
        stop_id = f'{tid}:stop'
        launch = data['deliveries'].get(f'{tid}:brief:1', {})
        recovery.queue(data, stop_id, 'stop', session, task_id=tid, round=round_n,
                       decision_event=eid, identity=launch.get('worker_identity'), cleanup_outcome='pending')
        result['delivery_id'] = stop_id
    event(data, eid, f'task.{kind}', revision=task['dispatch']['revision'], action=task['action'],
          task_id=tid, round=round_n, artifact=task['artifact'], report_id=report_id(task),
          checked=task.get('checked'), note=task.get('note'),
          artifact_sha256=task['rounds'][-1].get('artifact_sha256'),
          cleanup_id=result.get('delivery_id') if kind in ('accept', 'fail') else None)
    if kind == 'accept' and pending.get('origin'):
        result['reset_id'] = boundary.record(project, data, data['events'][-1], pending['origin'], task=task)
    data['requests'][eid] = {'signature': pending['signature'], 'result': result}
    data.pop('pending_task')
    relay.save(project, data)
    return result


def report_id(task):
    return f"{task['id']}:{len(task['rounds'])}" if task['rounds'][-1].get('reported_at') is not None else None


def brief(project, task):
    dispatch = task['dispatch']
    round_n = len(task['rounds'])
    criteria = '\n'.join(f'- {criterion}' for criterion in task['accept'])
    artifact = pursuit.resolve_artifact(project, task['artifact'])
    feedback = f"\nFox's feedback: {task['rounds'][-2]['feedback']}\n" if round_n > 1 else ''
    return (
        f"You are the Worker for {task['id']} on {dispatch['revision']} in Project Relay project {project}.\n\n"
        f"Goal: {task['goal']}\n\nAcceptance criteria:\n{criteria}\n{feedback}\n"
        f"Fox selected {task['tool']} / {task['model'] or 'configured default'} because {dispatch['selection_reason']}.\n"
        f'Write evidence to {artifact}. Run `agentop project-relay task report --task {task["id"]} '
        f'--round {round_n} --summary "what you did and verified" --request-id {task["id"]}-round-{round_n}`. '
        f'Use --blocked if you cannot complete the task.\n\n{dispatch["prompt"]}'
    ).strip()


def validate_revision(data, revision):
    current = data['executing_revision'] or data['approved_revision'] or 'none'
    if revision != current:
        raise relay.Conflict(f'Executing or latest approved revision is {current}')


def validate_active(data, revision):
    validate_revision(data, revision)
    state = data['run_state']
    if state in ('idle', 'complete', 'closed'):
        raise relay.Conflict(f'The run is {state}')


def checkpoint(project, data, eid, kind, revision, fields):
    state = data['run_state']
    reset = boundary.pending(data)
    final_retry = state == 'complete' and reset and reset['clear_state'] == 'pending' and kind == 'done'
    if final_retry:
        finished = data.get('checkpoint', {}).get('revision', reset['revision'])
        if revision != finished:
            raise relay.Conflict(f'The final checkpoint belongs to {finished}')
    else:
        validate_active(data, revision)
    tasks = pursuit.open_tasks(project)
    pending = [report_id(t) for t in tasks if report_id(t)]
    decisions = data['decisions']
    if pending and (kind == 'done' or (kind == 'waiting' and not reset)):
        raise relay.Conflict(f"Resolve the pending reports first: {', '.join(pending)}")
    close = kind == 'done' and state == 'closing'
    if kind == 'waiting' and not (boundary.pending(data) or tasks or data.get('queued_revision') or
                                   state in ('paused', 'closing') or
                                   any(not (row.get('answer') or row.get('superseded')) for row in decisions.values())):
        raise relay.Conflict('Waiting requires pending work, a transition, or a pause')
    if kind == 'done':
        if tasks:
            raise relay.Conflict('Drain open tasks before yielding done')
        if not close and not final_retry:
            if data.get('queued_revision') or any(not q.get('answer') and not q.get('superseded') for q in decisions.values()):
                raise relay.Conflict('Resolve pending transitions and owner decisions before yielding done')
            plan = track.load_plan(project)
            active = {m['id'] for m in data['plans'][revision]['milestones']}
            for m in plan['milestones']:
                if f"M{m['m']}" in active and m['status'] != 'done':
                    raise relay.Conflict(f"Close milestone M{m['m']} before yielding done")
            reviewed = data['reviews'].get(revision, {}).get('at', 0)
            last_action = max((row['at'] for row in data['events'] if row.get('revision') == revision and
                               row['kind'] in ('milestone.close', 'task.accept', 'note')), default=0)
            if not reviewed or reviewed < last_action:
                raise relay.Conflict('Record a review after the latest milestone or execution result')
    ref = fields.get('action')
    if ref and ref not in plans.actions(data['plans'].get(revision)):
        raise relay.Conflict(f'{ref} is outside revision {revision}')
    cp = {'checkpoint_id': f'C-{eid}', 'kind': kind, 'revision': revision, 'at': time.time(),
          'actions': sorted({t['action'] for t in tasks} | ({ref} if ref else set())),
          'tasks': [t['id'] for t in tasks], 'pending_reports': pending,
          'events': [row['event_id'] for row in data['events'][data.get('checkpoint_cursor', 0):]], **fields}
    if final_retry:
        cp['ping'] = False
    if kind == 'owner':
        current = next((q for q in decisions.values() if not (q.get('answer') or q.get('superseded')) and
                        (q['revision'], q['action'], q['question']) == (revision, ref, fields['question'])), None)
        qid = current['question_id'] if current else f'Q-{eid}'
        question = {'question_id': qid, 'revision': revision, 'action': ref,
                    **{key: fields[key] for key in ('question', 'recommend', 'default', 'meanwhile')},
                    'checkpoint_id': cp['checkpoint_id']}
        cp.update(question_id=qid, ping=current is None or any(current[k] != question[k] for k in ('recommend', 'default', 'meanwhile')))
        decisions[qid] = question
    if kind == 'blocked' and state == 'running':
        data['run_state'] = 'blocked'
    if kind == 'done':
        if close:
            cp['cancelled_revision'] = data.pop('queued_revision', None)
            for decision in decisions.values():
                if not decision.get('answer'):
                    decision['superseded'] = cp['checkpoint_id']
        data['run_state'] = 'closed' if close else 'complete'
        data['executing_revision'] = None
    cp['pending_decisions'] = [qid for qid, decision in decisions.items() if not (decision.get('answer') or decision.get('superseded'))]
    data['checkpoint'] = cp
    boundary.rearm(project, data, cp)
    data.setdefault('checkpoints', {})[cp['checkpoint_id']] = cp
    event(data, cp['checkpoint_id'], 'yield', revision=revision, checkpoint_id=cp['checkpoint_id'], action=ref)
    data['checkpoint_cursor'] = len(data['events'])
    return {'checkpoint_id': cp['checkpoint_id'], 'question_id': cp.get('question_id')}
