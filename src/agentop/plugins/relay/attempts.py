"""A Worker's attempt by its records: its launch, rounds and instructions, and what it hands on to a replacement."""

from __future__ import annotations

import time

from . import records


def launch_notes(data, worker):
    """What a Worker must be told about its checkout and policy, at each fresh conversation."""
    notes = ''
    if tree := data.get('worktrees', {}).get(worker.get('worktree')):
        notes += (f'\nYour session starts in the Git worktree {tree["path"]}, on branch {tree["branch"]} from commit '
                  f'{tree["base"]} of {tree["repo"]}. Commit the work for this action on that branch.')
    if worker.get('no_subagents'):
        notes += '\nThe owner chose to run this action without subagents, so your CLI was started with them turned off.'
    return notes


def live(worker):
    """Whether this attempt has a turn which can still receive an instruction."""
    return (worker['status'] == 'open' and not worker['rounds'][-1].get('reported_at')
            and worker.get('launch') not in records.ENDED_LAUNCHES)


def instructions(data, wid, number=None):
    return [m for m in data['messages'].values() if m.get('kind') == 'instruction' and m['worker'] == wid
            and (number is None or m['round'] == number)]


def instruct(data, worker, text, source, **scope):
    """An immutable instruction for the attempt's current round."""
    mid = records.queue(data, worker['session'], text, kind='instruction', source=source, worker=worker['id'],
                round=len(worker['rounds']), plan=worker['plan'], action=worker.get('action'), **scope)
    return mid


def take_instructions(data, worker, via):
    """Hand every instruction not yet submitted to the attempt over `via`. Nothing already submitted is resent."""
    found = [m for m in instructions(data, worker['id'], len(worker['rounds']))
             if m.get('disposition') == 'active' and m['state'] in ('held', 'queued')
             and m.get('submission') in ('pending', 'not_submitted')]
    for m in found:
        m.update(state='sent', submission='submitted', sent_at=time.time(), via=via)
        records.event(data, 'message.submitted', effect=m['id'], worker=worker['id'], source=via)
    return found


def instruction_text(messages):
    return '\n'.join(f'[instruction {m["id"]}] {m["text"]}' for m in messages)


def acknowledge_instructions(data, worker):
    """A report accepted after an instruction was handed over is the evidence that the attempt received it."""
    for m in instructions(data, worker['id'], len(worker['rounds'])):
        # One replaced by a later revision was still received.
        if m.get('via') and m.get('submission') in ('submitted', 'attempted'):
            receipt = {'kind': 'report-after-delivery', 'worker': worker['id'], 'round': len(worker['rounds']),
                       'via': m['via']}
            m.update(state='sent', submission='acknowledged', receipt=receipt)
            records.event(data, 'message.acknowledged', effect=m['id'], receipt=receipt)


def forwardable(data, q, worker):
    return (q['plan'] == worker['plan'] and q.get('action') == worker.get('action') and not q.get('close_as')
            and q.get('answered_by') == 'owner' and not records.cancelled(q))


def delivered_revisions(data, q, worker):
    return [m['answer_revision'] for m in instructions(data, worker['id'])
            if m.get('question') == q['id'] and m['state'] == 'sent']


def forward_decision(data, q, worker):
    revision = records.answer_revision(q)
    earlier = delivered_revisions(data, q, worker)
    if old := data['workers'].get(worker.get('replaces')):
        # The handoff carried these.
        earlier += [d['answer_revision'] for d in old['rounds'][-1]['sealed']['decisions']
                    if d['question'] == q['id'] and d['answer_revision'] < revision]
    correction = f' This replaces answer revision {max(earlier)}, which you received.' if earlier else ''
    text = (f'The owner decided {q["id"]} (answer revision {revision}) about {q["action"]}. Question: {q["question"]} '
            f'Answer: {q["answer"]}.{correction} Follow it.')
    mid = instruct(data, worker, text, 'owner-answer', question=q['id'], question_revision=records.question_revision(q),
                   answer_revision=revision, answer_at=q['answered_at'])
    records.event(data, 'decision.forwarded', question=q['id'], plan=q['plan'], action=q['action'], worker=worker['id'],
          round=len(worker['rounds']), answer_revision=revision, effect=mid)


def forward_answer(data, q):
    if q['plan'] != data['current_plan']:
        return
    for w in records.open_workers(data, 'fox'):
        if not forwardable(data, q, w):
            continue
        if live(w):
            forward_decision(data, q, w)
        else:
            records.event(data, 'decision.held', question=q['id'], plan=q['plan'], action=q['action'], worker=w['id'],
                  answer_revision=records.answer_revision(q))


def undelivered_decisions(data, worker):
    """Owner answers given during this attempt whose latest revision it has not been handed."""
    return [q for q in data['questions'].values() if forwardable(data, q, worker)
            and q['answered_at'] >= worker.get('opened_at', 0)
            and records.answer_revision(q) not in delivered_revisions(data, q, worker)]


def open_round(data, w, message):
    """Start the next round of the same attempt with `message`, typed into its session."""
    w['rounds'].append({'round': len(w['rounds']) + 1, 'sent_at': time.time()})
    records.queue(data, w['session'], message, worker=w['id'], round=len(w['rounds']), plan=w['plan'])
    for q in undelivered_decisions(data, w):
        forward_decision(data, q, w)


def charge_push_back(data, action, limit):
    a = records.actions(records.plan(data))[action]
    a['push_backs'] += 1
    if a['push_backs'] == max(limit, a['allowance']):
        records.event(data, 'fox.push-back-limit', action=action, plan=data['current_plan'])


def lineage_of(data, w):
    chain = [w]
    while chain[0].get('replaces'):
        chain.insert(0, data['workers'][chain[0]['replaces']])
    return chain


def handoff_text(data, chain):
    old = chain[-1]
    r = old['rounds'][-1]
    sealed = r['sealed']
    lines = [f'\nThis is a fresh replacement for {old["id"]}. You do not have its conversation; work from this handoff.',
             f'Its reviewed result is {sealed["artifact"]} (sha256 {sealed["sha256"]}).' if sealed['artifact']
             else 'It reported blocked without a result file.',
             f'Its report: {r["summary"]}', 'Deliverables already in the project stay; build on them.']
    return '\n'.join(lines + handoff_history(data, chain))


def handoff_history(data, chain):
    """What a fresh attempt must know of the earlier ones' rounds: feedback, instructions and decisions."""
    lines = []
    for past in chain:
        for item in past['rounds']:
            if item.get('feedback_kind') in ('gap', 'better'):
                lines.append(f'Push-back on {past["id"]} round {item["round"]} ({item["feedback_kind"]}): {item["feedback"]}')
            elif item.get('feedback_kind') == 'checkpoint' and item.get('feedback'):
                lines.append(f'Checkpoint on {past["id"]} round {item["round"]}: {item["feedback"]}')
        lines.extend(f'Instruction to {past["id"]}: {m["text"]}' for m in instructions(data, past['id'])
                     if m['source'] == 'fox-steer')
    lines.extend(f'Decision {d["question"]} (answer revision {d["answer_revision"]}, by {d["by"]}): '
                 f'{d["question_text"]} Answer: {d["answer"]}' for d in chain[-1]['rounds'][-1]['sealed']['decisions'])
    return lines


def attempt_stopped(data, w):
    return bool(w.get('stopped'))


def retry_command(w):
    """The command which retries this attempt's launch, or None where there is none."""
    return f'agentop relay fox relaunch {w["action"]}' if w.get('action') and w['coordinator'] == 'fox' else None


def launch_view(w):
    """A launch which did not start, as status shows it: how certain, why, the evidence, and the retry."""
    failure = w.get('launch_failure')
    if not isinstance(failure, dict):
        # Saved before launches kept their reason and evidence.
        failure = {'reason': 'unknown', 'confirmed': w.get('launch') == 'denied', 'message': w.get('error'),
                   'why': 'Recorded without evidence. A relaunch checks the session first.', 'evidence': {}}
    evidence = failure.get('evidence') or {}
    return {'launch': w.get('launch'), 'certain': bool(failure.get('confirmed')), 'reason': failure.get('reason'),
            'message': failure.get('message'), 'why': failure.get('why'), 'retry': retry_command(w),
            **{k: evidence[k] for k in ('stage', 'seconds', 'running', 'slow', 'exit_status', 'remedies', 'screen')
               if evidence.get(k) not in (None, [], {})}}


def retryable(data, w):
    """Why this attempt's launch cannot be retried now, or None when it can. Automatic replacement can ask it too."""
    if data['run_state'] == 'paused':
        return 'Relay is paused: resume before retrying a launch'
    if data['run_state'] != 'running':
        return 'During close, give up; do not retry a launch'
    if w['status'] != 'open' or w['rounds'][-1].get('reported_at'):
        return f'{w["id"]} has a report or is closed. Review it instead'
    if w.get('replacement', {}).get('state') == 'pending':
        return f'{w["id"]} is already pending: it launches once {w["replaces"]} has stopped'
    if 'stopping' in ((w.get('operator_stop') or {}).get('outcome'), (w.get('budget_stop') or {}).get('outcome')):
        return f'{w["id"]} is being stopped'
    state = w.get('launch')
    if state in ('queued', 'starting', 'replacement-pending'):
        return f'{w["id"]} is already launching'
    if state not in records.RETRYABLE_LAUNCHES:
        return f'{w["id"]} has no report and did not fail to start. Wait, steer it, or give it up'
    return None
