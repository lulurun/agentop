"""Carry out the commands on plans and Workers: hire, report, review, replace and close.

The rules are in plans.py, questions.py, attempts.py and selecting.py. The caller holds the lock, loads and saves.
"""

from __future__ import annotations

import hashlib
import json
import time

from agentop import harnesses

from . import (
    artifacts,
    attempts,
    budget,
    documents,
    errors,
    meter,
    metrics,
    plans,
    provider_policy,
    providers,
    questions,
    recommend,
    records,
    schema,
    selecting,
    store,
    worker_launch,
    worktrees,
)
from .track import TRACK_MARKERS, ambiguous_track, pin_next_track, track_reference

# For spec/ and scripts/ alone: Relay's own modules take these from where they are.
fresh, load, save, render = schema.fresh, store.load, store.save, documents.render

_SCOPE = ('worker', 'round', 'plan', 'question', 'question_revision', 'recommendation_revision')


class Undelivered(errors.Conflict):
    """A refused report which handed instructions over, so the hand-over must be saved."""


class LateReport(errors.Conflict):
    """A report from a replaced attempt: refused as the current one, and kept as late, which must be saved."""


def new_plan(project, data, document, approval, *, expected_track=None):
    normalized = plans.normalize(document)
    approval = records.text(approval, 'owner approval')
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('The project is closing or closed')
    if data.get('queued_plan'):
        raise errors.Conflict('A plan change is already waiting for Workers to finish')
    previous = data['current_plan']
    track = track_reference(project, data)
    if expected_track is not None and expected_track != track:
        raise errors.Conflict(f'Expected {expected_track}, but the next direction is {track}. Review status before approving')
    pid = f'P{track.split("/")[-1]}'
    path = project.dir / track
    if (pid in data['plans'] or path.is_symlink() or path.parent.is_symlink()
            or (path.exists() and not path.is_dir())
            or any((path / name).exists() or (path / name).is_symlink() for name in TRACK_MARKERS)):
        raise errors.Conflict(f'{track} conflicts with a registered or historical track. Inspect the folder and Relay records')
    if not data.get('next_direction_track') and expected_track is None and ambiguous_track(project, track):
        raise errors.Conflict(f'{track} has unregistered attachments. Inspect it and use --expected-track {track} if it is the draft')
    normalized.update(id=pid, approval=approval, created_at=time.time())
    data['plans'][pid] = normalized
    data['queued_plan'] = pid
    data.pop('next_direction_track', None)
    pin_next_track(project, data)
    records.event(data, 'paxton.new-plan', plan=pid, approval=approval, track=track)
    plans.settle(project, data)
    if previous and not records.open_workers(data, 'fox') and data['roles'].get('fox', {}).get('session'):
        plans.request_clear(data)
    return {'plan': pid}


def new_worker(project, data, coordinator, brief, selection, *, action=None, question=None, lineage=None,
               no_subagents=False, checkout=None, inherit=None):
    """Record one Worker attempt and its first round. Returns it with its assignment prompt."""
    wid = f'W{len(data["workers"]) + 1}'
    pid = data['current_plan']
    override = selection.get('override')
    providers.require(project, data, selection['tool'], override=override)
    selecting.require_launch(selection['tool'], no_subagents)
    prefix = f'{pid}_{action}' if action else f'consult_{question or wid}'
    folder = artifacts.worker_dir(pid, wid)
    artifact = (folder / f'{prefix}_{wid}.md').as_posix()
    worker = {'id': wid, 'plan': pid, 'action': action, 'question': question, 'coordinator': coordinator,
              'session': harnesses.get_agent(selection['tool']).new_session_name(wid),
              'tool': selection['tool'], 'model': selection['model'], 'selection': selection['why'],
              'brief': records.text(brief, 'brief'), 'artifact': artifact, 'artifact_layout': 1,
              'status': 'open', 'project': project.name,
              'opened_at': time.time(), 'rounds': [{'round': 1, 'sent_at': time.time()}],
              **worker_launch.initial(replacement=bool(lineage)), **(lineage or {})}
    if override:
        worker['provider_override'] = override
        records.event(data, 'provider.exclusion-overridden', worker=wid, action=action, question=question, **override)
    budget.admit(data, worker)
    meter.anchor(data, worker['session'], worker['tool'], 'worker' if coordinator == 'fox' else 'consult',
                 pid, at=worker['opened_at'], action=action, attempt=wid)
    if no_subagents:
        worker['no_subagents'] = True
    tree = None
    if checkout:
        tree = worktrees.reserve(data, project, worker, checkout)
    elif inherit:
        tree = data['worktrees'][inherit]
        if tree['state'] not in worktrees.ACTIVE:
            raise errors.Conflict(f'{inherit} was already cleaned up; give up and dispatch again')
        tree['worker'] = wid
    if tree:
        worker['worktree'] = tree['id']
    data['workers'][wid] = worker
    if action:
        a = records.actions(records.plan(data))[action]
        a['status'] = 'working'
        worker.update(goal=a['goal'], acceptance=list(a['acceptance']))
    else:
        worker.update(goal='Try to prove the recommendation wrong; judge its likelihood and explain why.',
                      acceptance=['Independent evidence and a likelihood score from 0 to 100'])
    with artifacts.directory(project.dir, folder.parts, create=True):
        pass
    prompt = (f'You are Worker {wid}, hired by {coordinator}, in {project.dir}. Your responsibility is this assignment; Paxton and Fox coordinate the project.\n'
              f'Goal: {worker["goal"]}\nCriteria: {json.dumps(worker["acceptance"])}\nBrief:\n{brief}\n'
              f'Write the result to {project.dir.resolve() / artifact}. Preserve previous rounds. '
              'For code, name the commit in the report.\n'
              'Then run agentop relay worker report --summary TEXT' + (' --likely 0-100' if not action else '') +
              '. Use --blocked if you cannot proceed. Wait for feedback after reporting; do not stop yourself.')
    prompt += attempts.launch_notes(data, worker)
    return worker, prompt


def hire(project, data, coordinator, brief, selection, *, action=None, question=None, **launch):
    worker, prompt = new_worker(project, data, coordinator, brief, selection, action=action, question=question, **launch)
    wid = worker['id']
    pid = worker['plan']
    scope = {'worker': wid, 'round': 1, 'plan': pid}
    if question:
        q = data['questions'][question]
        worker['recommendation_revision'] = records.recommendation_revision(q)
        scope.update(question=question, plan=pid, question_revision=records.question_revision(q),
                     recommendation_revision=records.recommendation_revision(q))
    records.queue(data, worker['session'], prompt, **scope)
    records.event(data, f'{coordinator}.hire', worker=wid, action=action, plan=pid)
    selecting.record_basis(data, worker, selection.get('basis'))
    return {'worker': wid, 'session': worker['session'], 'artifact': worker['artifact'],
            'selection': recommend.answer(selection)}


def execute(project, data, action, brief, selection, launch=None, resolved=None):
    """`resolved` is the worktree request already checked outside the state lock, if it still matches."""
    if action not in plans.eligible(data):
        raise errors.Conflict(f'{action} cannot start: inspect status, dependencies, questions and run controls')
    policy = plans.launch_policy(data, action, launch)
    checkout = None
    if policy['worktree']:
        request = [policy['worktree'], policy['base']]
        checkout = resolved if resolved and resolved['request'] == request else worktrees.resolve(project, data, *request)
    result = hire(project, data, 'fox', brief, selection, action=action, no_subagents=policy['no_subagents'],
                  checkout=checkout)
    worker = data['workers'][result['worker']]
    if worker.get('worktree'):
        result['worktree'] = data['worktrees'][worker['worktree']]
    return result


def consult(project, data, qid, recommend, selection, owner_only=False, *, supersedes=None):
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('The project is closing or closed')
    recommend = records.text(recommend, 'recommendation')
    if supersedes:
        old = questions.question_for(data, supersedes)
        if qid:
            q = questions.question_for(data, qid)
            if (qid == supersedes or q.get('action') != old.get('action')
                    or q.get('close_as') != old.get('close_as') or q.get('answer') or q.get('supersedes')):
                raise errors.Conflict('Choose an unanswered replacement with the same scope, or omit Q to create one')
            owner_only = owner_only or old['owner_only']
            q['supersedes'] = supersedes
            questions.cancel_question(data, old, f'Replaced by {qid}', replacement=qid)
        else:
            q = questions.confirm(project, data, old['question'], recommend, old.get('action'), owner_only, supersedes=supersedes)
            qid = q['id']
    if qid:
        q = questions.question_for(data, qid)
        if q.get('answer'):
            raise errors.Conflict('Use --supersedes to replace an answered question')
        records.end_consults(data, 'A new consult replaced this one', lambda w: w['question'] == qid)
        q.setdefault('recommendations', []).append({
            'revision': records.recommendation_revision(q), 'text': q['recommend'], 'score': q['score'],
        })
        q.update(recommend=recommend, score=None, recommendation_revision=records.recommendation_revision(q) + 1,
                 owner_only=q['owner_only'] or owner_only)
        records.event(data, 'paxton.recommendation', question=qid, plan=q['plan'],
              revision=q['recommendation_revision'], recommend=recommend)
    hired = hire(project, data, 'paxton', f'Check this recommendation independently: {recommend}', selection, question=qid)
    if supersedes:
        hired['question'] = qid
    return hired


def report(project, data, session, summary, blocked=False, likely=None):
    worker = next((w for w in records.open_workers(data) if w['session'] == session), None)
    if worker is None:
        late_report(project, data, session, summary, blocked)
        raise errors.Conflict('Only an assigned open Worker may report')
    q = questions.question_for(data, worker['question']) if worker.get('question') else None
    if q and (q.get('answer') or worker.get('recommendation_revision', 1) != records.recommendation_revision(q)):
        raise errors.Conflict('This recommendation is no longer current')
    current = worker['rounds'][-1]
    if current.get('reported_at'):
        raise errors.Conflict('This round already has a report; wait for feedback')
    if undelivered := attempts.take_instructions(data, worker, 'report-reply'):
        raise Undelivered('The report was not accepted: Fox sent instructions you had not received. Act on them, '
                          'update the result and report again.\n' + attempts.instruction_text(undelivered))
    if worker['coordinator'] == 'paxton' and not blocked and (type(likely) is not int or not 0 <= likely <= 100):
        raise ValueError('An expert report needs --likely 0-100')
    summary = records.text(summary, 'summary')
    if worker.get('artifact_layout') == 1:
        try:
            path, digest = artifacts.snapshot(project.dir, worker['artifact'], len(worker['rounds']))
        except FileNotFoundError:
            if not blocked:
                raise errors.Conflict(f'Write the result file first: {worker["artifact"]}') from None
        else:
            current.update(artifact=path, sha256=digest)
    else:
        legacy_snapshot(project, worker, current, blocked)
    current.update(summary=summary, blocked=blocked, likely=likely, reported_at=time.time())
    attempts.acknowledge_instructions(data, worker)
    tree = data.get('worktrees', {}).get(worker.get('worktree'), {})
    missing = (f' Its commits are not yet in branch {tree["branch"]}: {tree["export_error"]}'
               if tree.get('export_error') else '')
    records.queue(data, worker['coordinator'], f'{worker["id"]} reported for {worker.get("action") or worker.get("question") or "consultation"}. Run agentop relay status {worker.get("action") or worker.get("question") or worker["id"]} --json and judge the evidence.{missing}', worker=worker['id'], round=len(worker['rounds']),
          **({'question': q['id'], 'plan': q['plan'], 'question_revision': records.question_revision(q),
              'recommendation_revision': records.recommendation_revision(q)} if q else {}))
    records.event(data, 'worker.report', worker=worker['id'], round=len(worker['rounds']), likely=likely, blocked=blocked)
    if worker['coordinator'] == 'paxton':
        worker.update(status='failed' if blocked else 'accepted', closed_at=time.time(),
                      **({'note': summary} if blocked else {'checked': 'Expert recommendation received'}))
        if q:
            q.update(score=None if blocked else likely, score_revision=records.recommendation_revision(q))
        plans.settle(project, data)
    return {'worker': worker['id'], 'round': len(worker['rounds'])}


def late_report(project, data, session, summary, blocked):
    """Keep what a replaced attempt still reports, apart from the current attempt's report. Always raises for one."""
    old = next((w for w in data['workers'].values() if w['session'] == session and w.get('replaced_by')), None)
    if old is None:
        return
    kept = old.setdefault('late_reports', [])
    record = {'at': time.time(), 'round': len(old['rounds']), 'summary': records.text(summary, 'summary'), 'blocked': blocked}
    try:
        record['artifact'], record['sha256'] = artifacts.snapshot(
            project.dir, old['artifact'], f'{len(old["rounds"])}_late{len(kept) + 1}')
    except (OSError, ValueError):
        pass
    kept.append(record)
    records.event(data, 'worker.late-report', worker=old['id'], action=old['action'], plan=old['plan'],
          replaced_by=old['replaced_by'], summary=record['summary'], artifact=record.get('artifact'))
    records.queue(data, old['coordinator'], f'Late report from {old["id"]}, which {old["replaced_by"]} replaced: '
          f'{record["summary"]} Result: {record.get("artifact") or "none"}. It is not the report of {old["replaced_by"]} '
          f'and closes nothing. {old["id"]} may still be running: check with `agentop relay fox inspect {old["id"]}`.')
    raise LateReport(f'{old["id"]} was replaced by {old["replaced_by"]}, so this was kept as a late report and is not '
                     'the current one. Stop working on this assignment')


def legacy_snapshot(project, worker, current, blocked):
    source = result_path(project, worker['artifact'])
    if not blocked and not source.is_file():
        raise errors.Conflict(f'Write the result file first: {worker["artifact"]}')
    if source.is_file():
        target = source.with_name(f'{source.stem}_round{len(worker["rounds"])}{source.suffix}')
        # results/ is Worker-writable: a planted link must not redirect this write.
        if target.is_symlink():
            raise errors.Conflict('This round snapshot path is a link. Inspect and remove it')
        if target.exists() and target.read_bytes() != source.read_bytes():
            raise errors.Conflict('This round snapshot already exists with different content')
        if not target.exists():
            with target.open('xb') as copy:
                copy.write(source.read_bytes())
        current.update(artifact=str(target.relative_to(project.dir.resolve())), sha256=hashlib.sha256(target.read_bytes()).hexdigest())


def result_path(project, path):
    base = project.dir.resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or '.project' in target.relative_to(base).parts:
        raise errors.Conflict('Results must stay inside the project and outside .project')
    return target


def steer(project, data, action, text, *, worker=None, plan_id=None):
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('During close, sign off or give up; do not steer')
    if plan_id and plan_id != data['current_plan']:
        raise errors.Conflict(f'{plan_id} is not the running plan {data["current_plan"]}')
    w = records.worker_for(data, action)
    if worker and worker != w['id']:
        raise errors.Conflict(f'{worker} is not the current attempt for {action}; it is {w["id"]}')
    if not attempts.live(w):
        raise errors.Conflict(f'{w["id"]} has no running turn. After a report use push-back or continue --checkpoint; '
                             'after an exit, give it up')
    mid = attempts.instruct(data, w, records.text(text, 'text'), 'fox-steer')
    records.event(data, 'worker.steered', worker=w['id'], action=action, plan=w['plan'], round=len(w['rounds']), effect=mid)
    return {'worker': w['id'], 'round': len(w['rounds']), 'instruction': mid,
            'delivery': 'typed when the session is idle'}


def push_back(project, data, action, text, kind, *, retry, fresh=False, evidence=None):
    """`retry(project, data, action)` launches a replacement which did not start again: `fresh` alone asks for that."""
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('During close, sign off or give up; do not push back')
    w = records.worker_for(data, action)
    r = w['rounds'][-1]
    # Only a replacement's first round is launched from its stored handoff.
    if fresh and w.get('replaces') and len(w['rounds']) == 1 and not r.get('reported_at'):
        return retry(project, data, action)
    if not r.get('reported_at'):
        raise errors.Conflict('No report is waiting for review')
    a = records.actions(records.plan(data))[action]
    limit = records.settings(project)['push_backs']
    if a['push_backs'] >= max(limit, a['allowance']):
        raise errors.Conflict(f'{action} reached {limit} push-backs. Ask Paxton with fox confirm --action {action} whether continuing is worth it')
    text = records.text(text, kind or 'gap or better')
    if fresh:
        return replace_worker(project, data, w, text, kind, limit, evidence)
    budget.admit(data, w)
    r.update(feedback=text, feedback_kind=kind)
    judged = len(w['rounds'])
    attempts.charge_push_back(data, action, limit)
    attempts.open_round(data, w, f'Fox pushes back ({kind}): {text}\nImprove the same assignment, update {w["artifact"]}, and report again.')
    records.event(data, 'fox.push-back', action=action, worker=w['id'], round=judged, feedback_kind=kind)
    return {'worker': w['id'], 'round': len(w['rounds'])}


def checkpoint(project, data, action, note=None):
    """Record progress on an attempt; after its report, continue it without charging a push-back."""
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('During close, sign off or give up; do not continue')
    w = records.worker_for(data, action)
    r = w['rounds'][-1]
    record = {'at': time.time(), 'note': records.text(note, 'note') if note is not None else None}
    scope = {'worker': w['id'], 'action': action, 'plan': w['plan'], 'round': len(w['rounds'])}
    if not r.get('reported_at'):
        r.setdefault('checkpoints', []).append(record)
        records.event(data, 'worker.checkpointed', new_round=False, **scope)
        return {'worker': w['id'], 'round': len(w['rounds']), 'new_round': False,
                'next': 'Recorded only. Use steer to instruct the running turn.'}
    budget.admit(data, w)
    r.setdefault('checkpoints', []).append(record)
    r.update(feedback_kind='checkpoint', feedback=record['note'])
    message = ('Fox recorded a checkpoint and continues the same assignment; this is not a push-back.'
               + (f' Next: {record["note"]}' if record['note'] else '')
               + f'\nContinue, update {w["artifact"]}, and report again.')
    attempts.open_round(data, w, message)
    records.event(data, 'worker.checkpointed', new_round=True, **scope)
    return {'worker': w['id'], 'round': len(w['rounds']), 'new_round': True}


def seal_round(project, data, w, feedback, kind):
    r = w['rounds'][-1]
    if r.get('artifact'):
        path = result_path(project, r['artifact'])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != r['sha256']:
            raise errors.Conflict(f'The reviewed result {r["artifact"]} changed or is missing; it cannot be sealed. Inspect it')
    decisions = [{'question': q['id'], 'revision': records.question_revision(q), 'answer_revision': records.answer_revision(q),
                  'by': q['answered_by'], 'owner_only': q['owner_only'], 'question_text': q['question'],
                  'answer': q['answer']}
                 for q in data['questions'].values()
                 if q['plan'] == w['plan'] and q.get('action') == w['action'] and q.get('answer')
                 and not q.get('close_as') and not records.cancelled(q)]
    return {'at': time.time(), 'artifact': r.get('artifact'), 'sha256': r.get('sha256'), 'feedback': feedback,
            'feedback_kind': kind, 'decisions': decisions,
            'instructions': [m['id'] for m in attempts.instructions(data, w['id'])]}


def replacement_selection(project, data, old, evidence=None, avoid=None):
    """The provider which carries `old`'s work on: the same one, unless the policy excludes it now.

    An approval to use an excluded provider was for `old` alone. `avoid` is a tool at its limit, which is left too.
    """
    policy = providers.current(project, data)
    refused = provider_policy.refusal(policy, old['tool'])
    if not refused and avoid != old['tool']:
        return {'tool': old['tool'], 'model': old['model'], 'why': f'fresh replacement of {old["id"]}'}
    if policy.problem:
        raise refused
    asked = recommend.asked(data, old)
    selection = selecting.choose(data, model=asked['model'], tier=asked['tier'], evidence=evidence, policy=policy,
                       no_subagents=old.get('no_subagents'), avoid=avoid)
    left = 'is excluded by the project policy' if refused else 'reached its usage limit'
    why = f'fresh replacement of {old["id"]}, whose {old["tool"]} {left}; '
    selection['why'] = why + selection['why']
    selection['basis']['choice']['sentence'] = why + selection['basis']['choice']['sentence']
    return selection


def replace_worker(project, data, old, feedback, kind, limit, evidence=None):
    """Seal the reviewed round, close its attempt and record one linked replacement to launch."""
    r = old['rounds'][-1]
    action = old['action']
    sealed = seal_round(project, data, old, feedback, kind)
    r.update(feedback=feedback, feedback_kind=kind, sealed=sealed)
    chain = attempts.lineage_of(data, old)
    selection = replacement_selection(project, data, old, evidence)
    lineage = {'replaces': old['id'], 'generation': len(chain) + 1}
    old.update(status='replaced', closed_at=time.time(), note='Replaced by a fresh attempt')
    worker, prompt = new_worker(project, data, 'fox', old['brief'], selection, action=action, lineage=lineage,
                                no_subagents=old.get('no_subagents', False), inherit=old.get('worktree'))
    selecting.record_basis(data, worker, selection.get('basis'))
    old['replaced_by'] = worker['id']
    worker_launch.await_end(worker, old['id'], prompt + attempts.handoff_text(data, chain), time.time())
    for m in attempts.instructions(data, old['id']):
        if m['state'] not in ('sent', 'dropped'):
            records.supersede_message(data, m, f'{old["id"]} was replaced by {worker["id"]}')
    attempts.charge_push_back(data, action, limit)
    records.event(data, 'fox.push-back', action=action, worker=old['id'], round=len(old['rounds']), feedback_kind=kind, fresh=True)
    records.event(data, 'worker.replaced', action=action, plan=old['plan'], worker=old['id'], replacement=worker['id'])
    return {'worker': worker['id'], 'replaces': old['id'], 'round': 1, 'artifact': worker['artifact'],
            'replacement': 'pending: it launches once the old attempt has stopped'}


def advance_replacements(data):
    """Launch each pending replacement whose old attempt is confirmed stopped."""
    if data['run_state'] in ('closing', 'closed'):
        return
    for w in records.open_workers(data, 'fox'):
        pending = w.get('replacement', {})
        if pending.get('state') != 'pending' or not attempts.attempt_stopped(data, data['workers'][pending['of']]):
            continue
        worker_launch.queue_replacement(w, time.time())
        w['rounds'][-1]['sent_at'] = time.time()
        records.queue(data, w['session'], pending['prompt'], worker=w['id'], round=len(w['rounds']), plan=w['plan'])
        # Delivery follows insertion order: the assignment goes ahead of what arrived while it waited.
        for m in attempts.instructions(data, w['id']):
            data['messages'][m['id']] = data['messages'].pop(m['id'])
        records.event(data, 'worker.replacement-launched', worker=w['id'], replaces=pending['of'], action=w['action'])


def retry_launch(project, data, action, settled, adopt):
    """Launch an attempt which did not start again: same Worker, brief, worktree and lineage, no push-back.

    `settled(project, w)` ends what is left of the earlier launch, raising Conflict while it could still start,
    and returns 'adopted' when its tool has appeared after all; `adopt(project, data, w)` then records that tool.
    """
    w = records.worker_for(data, action)
    if why := attempts.retryable(data, w):
        raise errors.Conflict(why)
    providers.require_worker(project, data, w)
    budget.admit(data, w)
    previous = w.get('launch')
    if settled(project, w) == 'adopted':
        adopt(project, data, w)
        if w.get('launch') == 'started':
            return {'worker': w['id'], 'action': action, 'launch': 'started', 'adopted': True}
        raise errors.Conflict(f'{w["session"]} runs, but not as {w["id"]}; inspect it')
    worker_launch.retry(w, previous, time.time())
    if w.get('replaces'):
        for m in data['messages'].values():
            if m.get('worker') == w['id'] and m['target'] == w['session'] and m.get('kind') != 'instruction':
                records.supersede_message(data, m, f'{w["id"]} is launched again')
        records.event(data, 'worker.replacement-retried', worker=w['id'], replaces=w['replaces'], action=w['action'])
        return {'worker': w['id'], 'replaces': w['replaces'], 'round': len(w['rounds']), 'replacement': 'pending'}
    for m in list(data['messages'].values()):
        # An assignment typed into the earlier launch's shell reached no agent: the new launch gets it again.
        if (m.get('worker') == w['id'] and m['target'] == w['session'] and m.get('kind') != 'instruction'
                and m.get('disposition') == 'active' and m['state'] != 'queued'):
            records.supersede_message(data, m, f'{w["id"]} is launched again')
            records.queue(data, m['target'], m['text'], **{k: m[k] for k in _SCOPE if k in m})
    records.event(data, 'worker.launch-retried', worker=w['id'], action=action, attempt=len(w['launch_attempts']) + 1,
          previous=previous)
    return {'worker': w['id'], 'action': action, 'launch': 'queued', 'attempt': len(w['launch_attempts']) + 1}


def _settle_fox(project, data):
    plans.settle(project, data)
    if not records.open_workers(data, 'fox') and data['run_state'] != 'closed' and not data.get('clear_requested'):
        plans.request_clear(data)


def _fox_result(data, action):
    return {'action': action, 'open_workers': len(records.open_workers(data, 'fox')),
            'next': 'End your turn now; the after-turn helper will continue from durable records.' if data.get('clear_requested') else 'Judge reports and execute eligible actions.'}


def _accept_worker(data, worker, evidence, reason, actor_session):
    fact = records.event(data, 'worker.accepted', plan=worker['plan'], action=worker['action'], worker=worker['id'],
                 reason=reason, evidence=evidence, actor='fox', actor_session=actor_session, authorization=None)
    worker.update(status='accepted', closed_at=fact['at'], checked=evidence, acceptance_decision=fact)


def _close_action(data, action, outcome, evidence, actor_session, *, worker=None, question=None):
    fact = records.event(data, 'action.closed', plan=data['current_plan'], action=action['id'], outcome=outcome,
                 reason='signoff' if worker else 'authorized', evidence=evidence, actor='fox',
                 actor_session=actor_session, worker=worker, authorization=question['id'] if question else None,
                 answer_revision=records.answer_revision(question) if question else None)
    action.update(status=outcome, closure=fact)
    return fact


def accept_worker(project, data, wid, checked, *, actor_session=None):
    worker = data['workers'].get(wid)
    if not worker or worker['coordinator'] != 'fox':
        raise errors.Conflict(f'No Fox Worker {wid}')
    checked = records.text(checked, 'checked')
    action = worker['action']
    decision = worker.get('acceptance_decision', {})
    if decision.get('reason') == 'accepted-partial' and decision['evidence'] == checked:
        return {**_fox_result(data, action), 'worker': wid, 'acceptance': decision, 'replayed': True}
    target = records.actions(records.plan(data)).get(action)
    if (data['run_state'] not in ('running', 'paused') or worker['plan'] != data['current_plan']
            or worker['status'] != 'open' or not target or target['status'] != 'working'):
        raise errors.Conflict(f'{wid} is not an open Worker for a working action in the active plan')
    if not worker['rounds'][-1].get('reported_at'):
        raise errors.Conflict('Accepting a Worker requires a report and your checks')
    _accept_worker(data, worker, checked, 'accepted-partial', actor_session)
    target['status'] = 'pending'
    metrics.capture_new(data, action)
    _settle_fox(project, data)
    return {**_fox_result(data, action), 'worker': wid, 'acceptance': worker['acceptance_decision']}


def close_action(project, data, aid, outcome, evidence, authorization, *, actor_session=None):
    if outcome not in records.TERMINAL_ACTIONS:
        raise ValueError('Closure outcome must be done or skipped')
    evidence = records.text(evidence, 'evidence')
    refs = records.actions(records.plan(data))
    action = refs.get(aid)
    if not action:
        raise errors.Conflict(f'No current action {aid}')
    q = questions.question_for(data, authorization)
    if (q.get('action') != aid or q.get('close_as') != outcome
            or q.get('answer') != f'approve {outcome}' or q.get('answered_by') not in ('owner', 'paxton', 'timeout')):
        raise errors.Conflict(f'{authorization} must explicitly authorize closing {aid} as {outcome}')
    closure = action.get('closure', {})
    if (closure.get('authorization') == authorization and closure['outcome'] == outcome
            and closure['evidence'] == evidence):
        return {**_fox_result(data, aid), 'closure': closure, 'replayed': True}
    if data['run_state'] not in ('running', 'paused'):
        raise errors.Conflict('Action closure requires an active plan')
    if any(w['plan'] == data['current_plan'] and w.get('action') == aid for w in records.open_workers(data, 'fox')):
        raise errors.Conflict(f'{aid} has an open Worker')
    if action['status'] != 'pending':
        raise errors.Conflict(f'{aid} is {action["status"]}; only a pending action can be closed')
    if outcome == 'done' and any(refs[dep]['status'] != 'done' for dep in action['depends_on']):
        raise errors.Conflict(f'{aid} cannot close as done while prerequisites are unmet')
    if q.get('stale') and q['answered_by'] != 'owner':
        raise errors.Conflict(f'{authorization} is stale. Request the closure again')
    fact = _close_action(data, action, outcome, evidence, actor_session, question=q)
    metrics.capture_new(data, aid)
    _settle_fox(project, data)
    return {**_fox_result(data, aid), 'closure': fact}


def finish(project, data, action, text, signoff, *, actor_session=None):
    w = records.worker_for(data, action)
    if signoff and not w['rounds'][-1].get('reported_at'):
        raise errors.Conflict('Signoff needs a report and your checks against every criterion')
    text = records.text(text, 'checked' if signoff else 'learned')
    unseen = [q['id'] for q in attempts.undelivered_decisions(data, w)]
    target = records.actions(records.plan(data))[action]
    if signoff:
        _accept_worker(data, w, text, 'signoff', actor_session)
        _close_action(data, target, 'done', text, actor_session, worker=w['id'])
    else:
        w.update(status='failed', closed_at=time.time(), note=text)
        target['status'] = 'pending'
    metrics.capture_new(data, action)
    records.event(data, 'fox.signoff' if signoff else 'fox.give-up', action=action, worker=w['id'], evidence=text,
          **({'undelivered_decisions': unseen} if unseen else {}))
    _settle_fox(project, data)
    return {**_fox_result(data, action), **({'undelivered_decisions': unseen} if unseen else {})}


def dry_run(project, data, action, *, tool, model, tier, evidence) -> dict:
    """The choice `fox execute` would make now, refused where it would be. Records nothing."""
    pid = data.get('current_plan')
    if not pid:
        raise errors.Conflict('There is no current plan to start a Worker in')
    launch = {}
    if action:
        if action not in plans.eligible(data):
            raise errors.Conflict(f'{action} cannot start: inspect status, dependencies, questions and run controls')
        launch = plans.launch_policy(data, action)
    policy = providers.current(project, data)
    selection = selecting.choose(data, tool, model, tier, evidence, policy=policy, no_subagents=launch.get('no_subagents'))
    selecting.require_launch(selection['tool'], launch.get('no_subagents'))
    budget.admit(data, {'plan': pid, 'action': action})
    recommend.with_budget(selection['basis'], data, pid, action)
    return {'dry_run': True, 'plan': pid, 'action': action, **recommend.answer(selection)}
