"""Deliver recorded Relay messages and reconcile deferred effects."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from functools import partial
from pathlib import Path

from agentop import ops
from agentop.core import (
    OpsError,
    Projects,
    PromptNotSubmitted,
    SessionNotFound,
    Sessions,
    read_conversation,
)
from agentop.core.status import hooks

from . import (
    attempts,
    budget,
    discovery,
    documents,
    engine,
    errors,
    health,
    launching,
    notices,
    questions,
    quotes,
    records,
    recovery,
    relay,
    scripts,
    store,
    telemetry,
    worker_launch,
    worktrees,
)
from .names import ROLE_NAMES

CONTINUE = 'Read FOX_SKILL.md completely, read PROJECT_GUIDE.md, run agentop relay status --json, read the current track DISCUSSION.md, and pursue the next eligible action. Do not wait for acknowledgement of clearing.'

# Longer than the helper can take: a job file it left behind, such as at a reboot, must not hold Fox's messages.
CLEAR_TIMEOUT = 180


def kick(project):
    ops.run_module_detached('agentop.plugins.relay.delivery', [project], 'relay-delivery.log')


def stale(data, m):
    if m.get('disposition') == 'superseded':
        return True
    w = data['workers'].get(m.get('worker'))
    if m.get('worker') and not w:
        return True
    if w:
        if (m.get('round') != len(w['rounds']) or m['target'] not in (w['session'], w['coordinator'])
                or ('plan' in m and m['plan'] != w['plan'])):
            return True
        if m['target'] == w['session'] and (w['status'] != 'open' or w['rounds'][-1].get('reported_at')):
            return True
        if m['target'] != w['session'] and w['status'] != 'open' and w['coordinator'] == 'fox':
            return True
    q = data['questions'].get(m.get('question'))
    if m.get('question') and not q:
        return True
    if q and (records.cancelled(q) or q.get('plan') != data['current_plan']
              or (m.get('question_open') and q.get('answer'))
              or ('question_revision' in m and m['question_revision'] != records.question_revision(q))
              or ('recommendation_revision' in m and m['recommendation_revision'] != records.recommendation_revision(q))
              or ('answer_revision' in m and m['answer_revision'] != records.answer_revision(q))
              or ('answer_at' in m and m['answer_at'] != q.get('answered_at'))):
        return True
    if m.get('cancelled_question'):
        old = data['questions'].get(m['cancelled_question'])
        if not old or not records.cancelled(old) or m['cancellation_revision'] != records.question_revision(old):
            return True
    return 'plan' in m and m['plan'] != data['current_plan']


def clear_pending(data):
    clear = data.get('clear_requested', {})
    session = clear.get('session')
    if not session or time.time() >= clear.get('scheduled', 0) + CLEAR_TIMEOUT:
        return False
    path = ops._after_turn_job(session)
    if not clear.get('job_id'):
        return path.exists()
    try:
        return json.loads(path.read_text()).get('id') == clear['job_id']
    except (OSError, ValueError, AttributeError):
        return False


def continuation_outcome(data, clear, outcome):
    records.event(data, f'continuation.{outcome}', clear_job=clear.get('job_id') or clear.get('id'),
                 session=clear.get('session'), generation=clear.get('generation'))


def continuation_is_current(data, clear):
    fox = data['roles'].get('fox', {})
    return (clear.get('session') == fox.get('session')
            and clear.get('generation', clear.get('session')) == fox.get('generation', fox.get('session')))


def complete_clear(data, clear):
    sid = clear.get('session')
    if records.open_workers(data, 'fox'):
        continuation_outcome(data, clear, 'replaced')
    elif not continuation_is_current(data, clear):
        continuation_outcome(data, clear, 'replaced')
        records.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
    elif sid and hooks.prompted_since(sid, clear['at']):
        continuation_outcome(data, clear, 'satisfied')
    else:
        records.queue(data, 'fox', CONTINUE, continuation_since=clear['at'],
                     continuation=clear.copy(), plan=data['current_plan'])
    data.pop('clear_requested', None)


CLEAR_GUARD = 'agentop.plugins.relay.delivery:clear_guard'


def clear_guard(session_id, *, file, role=None, request=None):
    """Whether the deferred clear may run now: rechecked from the records file by the after-turn helper."""
    try:
        data = json.loads(Path(file).read_text())
    except (OSError, ValueError):
        return False
    workers = data.get('workers') if isinstance(data, dict) else None
    if not isinstance(workers, dict) or any(
            not isinstance(w, dict) or not isinstance(w.get('status'), str) for w in workers.values()):
        return False
    if request:
        clear = data.get('clear_requested')
        roles = data.get('roles')
        holder = roles.get(role) if isinstance(roles, dict) else None
        if (not isinstance(clear, dict) or not isinstance(holder, dict)
                or clear.get('id') != request or clear.get('session') != session_id
                or holder.get('session') != session_id
                or holder.get('generation', session_id) != clear.get('generation')):
            return False
    return not any(w['status'] == 'open' and (not role or w.get('coordinator') in (None, role))
                   for w in workers.values())


def handle_clear(project, data):
    clear = data.get('clear_requested')
    if not clear:
        return
    name = project.name
    sid = clear.get('session')
    if not clear.get('scheduled') and sid and continuation_is_current(data, clear) and not records.open_workers(data, 'fox'):
        # Keep the same request durable while the helper starts, including across a crash.
        clear['scheduled'] = time.time()
        clear['job_id'] = clear.get('id')
        store.save(name, data)
        try:
            job = ops.clear_after_turn(sid, project=name, since=clear['at'], job_id=clear.get('id'),
                                       guard=CLEAR_GUARD, guard_args={
                                           'file': str(Projects.meta_dir(name) / 'relay.json'), 'role': 'fox',
                                           'request': clear.get('id')})
            clear['job_id'] = (job or {}).get('job_id', clear['job_id'])
            records.event(data, 'fox.clear-requested', clear_job=clear['job_id'])
        except (OpsError, OSError):
            complete_clear(data, clear)
    elif not continuation_is_current(data, clear) or not clear_pending(data):
        if sid and clear.get('job_id'):
            try:
                outcome = json.loads(ops.after_turn_result_path(sid).read_text())
                if outcome['id'] == clear['job_id']:
                    counts = data.setdefault('clear_counts', {'done': 0, 'skipped': 0})
                    counts['done' if outcome['cleared'] else 'skipped'] += 1
            except (OSError, ValueError, KeyError, TypeError):
                pass
        complete_clear(data, clear)
    store.save(name, data)


def marked_prompt(m):
    return f'[relay message {m["id"]}]'


def conversation_files(messages, shared):
    """The transcripts to look for these messages in, for the tools whose files can be found together."""
    wanted = {}
    for m in messages:
        if m.get('tool') and m.get('conversation') and shared.discovery.files.index(m['tool']):
            wanted.setdefault(m['tool'], set()).add(m['conversation'])
    return {(tool, conversation): found.get(conversation, []) for tool, conversations in wanted.items()
            for found in [shared.discovery.files.find(tool, conversations)] for conversation in conversations}


def awaiting_receipts(data, shared, progress):
    """Messages to look for in transcripts now: the recent, the live sessions', and a share of the others."""
    now = time.time()
    chosen, others = set(), []
    for m in data['messages'].values():
        if m['state'] not in ('sending', 'uncertain') and m.get('submission') != 'submitted':
            continue
        if (m['state'] == 'sending' or m.get('submission') == 'prepared' or m.get('session') in (shared.live or {})
                or now - (m.get('sent_at') or m.get('sending_at') or 0) < telemetry.RECENT_SECONDS):
            chosen.add(m['id'])
        else:
            others.append(m['id'])
    if turns := progress.after(sorted(others), 'receipts_cursor')[:shared.sources]:
        progress.receipts_cursor = turns[-1]
        chosen.update(turns)
    waiting = chosen.union(others)
    progress.receipts = {mid: seen for mid, seen in progress.receipts.items() if mid in waiting}
    return [m for mid, m in data['messages'].items() if mid in chosen]


def receipt(name, m, cache, shared, files):
    sid, conversation = m.get('session'), m.get('conversation')
    if not sid or not conversation:
        return None, False
    tool, pid, started = (m.get(key) for key in ('tool', 'session_pid', 'session_started'))
    interrupted = m['state'] == 'sending'
    key = (sid, conversation, tool, pid, started, interrupted)
    if key not in cache:
        try:
            # A message caught mid-submission is judged by the session as it is now.
            session = Sessions.get(sid) if interrupted else shared.session(sid)
        except (OpsError, OSError):
            session = None
        same = bool(session and session.project == name and session.conversation_id == conversation
                    and (pid is None or pid == session.pid)
                    and (started is None or started == session.started_at)
                    and (tool is None or tool == session.tool))
        cache[key] = None, same
    messages, same = cache[key]
    found = files.get((tool, conversation))
    stamps = tuple((str(path), telemetry.file_stamp(path)) for path in found or ())
    seen = shared.discovery.progress(name).receipts
    if stamps and seen.get(m['id']) == stamps:
        return None, same
    if messages is None:
        messages = (read_conversation(tool, conversation, found) if found is not None
                    else session.messages() if same else read_conversation(tool, conversation)) or []
        cache[key] = messages, same
    for msg in messages or ():
        if (msg.role != 'user' or msg.session not in (None, conversation)
                or msg.text.partition('\n')[0] != marked_prompt(m)):
            continue
        if m.get('payload_sha256') and hashlib.sha256(msg.text.encode()).hexdigest() != m['payload_sha256']:
            continue
        return {'kind': 'transcript', 'id': msg.record, 'session': sid, 'conversation': conversation}, same
    if all(stamp and telemetry.settled(stamp) for _, stamp in stamps):
        seen[m['id']] = stamps
    return None, same


def acknowledge(data, m, evidence):
    m.update(state='sent', submission='acknowledged', receipt=evidence)
    m.setdefault('sent_at', time.time())
    records.event(data, 'message.acknowledged', effect=m['id'], receipt=evidence)
    role = data['roles'].get(m['target'])
    if role and role.get('session') == evidence['session']:
        role['oriented'] = True


def reconcile(name, data, m, cache, shared, files):
    if m['state'] not in ('sending', 'uncertain') and m.get('submission') != 'submitted':
        return
    if m.get('submission') == 'prepared':
        m.update(state='dropped' if stale(data, m) else 'queued', submission='not_submitted')
        return
    try:
        evidence, same = receipt(name, m, cache, shared, files)
    except (OpsError, OSError, ValueError):
        evidence, same = None, False
    if evidence:
        if m['state'] != 'sent':
            records.event(data, 'message.submitted', effect=m['id'], session=m.get('session'),
                         conversation=m.get('conversation'), source='transcript')
        acknowledge(data, m, evidence)
    elif m['state'] == 'sending' and (not same or time.time() >= m['sending_at'] + 15):
        m.update(state='uncertain', submission='uncertain')
        records.event(data, 'message.uncertain', effect=m['id'], session=m.get('session'), conversation=m.get('conversation'))


def dispatch(project, data, m):
    if m['state'] == 'dropped' or (m['state'] == 'sent' and 'submission' not in m):
        return
    if stale(data, m):
        if m['state'] == 'queued' and m.get('continuation'):
            continuation_outcome(data, m['continuation'], 'replaced')
        records.supersede_message(data, m, 'The delivery scope expired')
        return
    if m['state'] != 'queued':
        return
    name, target = project.name, m['target']
    worker = data['workers'].get(m.get('worker'), {})
    if worker.get('launch') == 'replacement-pending':
        return
    if target == worker.get('session') and worker.get('launch') in ('queued', 'starting', 'failed', 'uncertain'):
        return
    if target == 'fox' and data.get('clear_requested'):
        return
    if m.get('continuation_since') is not None:
        if time.time() < m['created_at'] + 2:
            return
        clear = m.get('continuation', {'session': data['roles'].get('fox', {}).get('session')})
        if not continuation_is_current(data, clear):
            continuation_outcome(data, clear, 'replaced')
            records.supersede_message(data, m, 'Fox generation changed')
            records.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
            return
        if clear.get('session') and hooks.prompted_since(clear['session'], m['continuation_since']):
            continuation_outcome(data, clear, 'satisfied')
            records.supersede_message(data, m, 'Fox received a later prompt')
            return
    entry = relay.ensure_role(project, data, target, defer_prompt=True) if target in ROLE_NAMES else None
    sid = entry['session'] if entry else target
    if m.get('continuation') and not continuation_is_current(data, m['continuation']):
        continuation_outcome(data, m['continuation'], 'replaced')
        records.supersede_message(data, m, 'Fox generation changed')
        records.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
        return
    session = Sessions.get(sid)
    if session.project != name:
        raise errors.Conflict('The recipient session belongs to another project')
    worker = data['workers'].get(m.get('worker'))
    if (worker and sid == worker['session'] and (identity := worker.get('launch_identity'))
            and (session.pid, session.started_at, session.tool) != (identity['pid'], identity['started_at'], worker['tool'])):
        raise errors.Conflict('The recipient Worker identity changed')
    status = hooks.read_status(sid)
    # Codex reports no end of a turn cut off by its limit: that turn is over, as the limit was seen after its last event.
    cut_off = status and m.get('kind') == 'resume' and status.at <= m.get('after_limit', 0)
    if status and not cut_off and (status.state == 'working' or time.time() < status.at + session.harness.turn_end_settle):
        return
    if session.input_problem() or stale(data, m):
        return
    text = quotes.text(m['text'])
    if entry and not entry.get('oriented'):
        text = relay.orientation(project, target) + '\n\n' + text
    payload = f'{marked_prompt(m)}\n{text}'
    m.update(state='sending', submission='prepared', sending_at=time.time(), session=sid,
             conversation=session.conversation_id, tool=session.tool, session_pid=session.pid,
             session_started=session.started_at, payload_sha256=hashlib.sha256(payload.encode()).hexdigest(),
             transport='interactive-degraded')
    telemetry.bind_message(data, m)
    store.save(name, data)
    m['submission'] = 'attempted'
    store.save(name, data)
    try:
        session.send(payload, when_idle=True)
    except PromptNotSubmitted as exc:
        m.update(state='queued', submission='not_submitted', error=str(exc))
        records.event(data, 'message.rejected', effect=m['id'], reason=str(exc))
        return
    m.update(state='sent', submission='submitted', sent_at=time.time())
    records.event(data, 'message.submitted', effect=m['id'], session=sid, conversation=m['conversation'])
    if entry:
        entry['oriented'] = True
    if m.get('continuation'):
        continuation_outcome(data, m['continuation'], 'submitted')


def enforce_budgets(project, data):
    """Stop each Worker session in a stop-after-observation scope once its observed usage reaches the limit."""
    for w, crossing in budget.to_stop(data):
        if w.get('launch') == 'starting':
            budget.record_stop(data, w, crossing, 'stopping')
            continue
        try:
            outcome = launching.end_attempt(project, w) if w.get('launch') != 'queued' else 'not-started'
        except (errors.Conflict, OpsError, OSError) as exc:
            budget.record_stop(data, w, crossing, 'stopping')
            worker_launch.stop_failed(w, str(exc))
            continue
        budget.record_stop(data, w, crossing, outcome)
        stopped_for_budget(data, w, crossing, outcome)
    for w in data['workers'].values():
        stop = w.get('budget_stop') or {}
        if stop.get('outcome') != 'stopping' or w.get('launch') == 'starting':
            continue
        try:
            outcome = launching.end_attempt(project, w)
        except (errors.Conflict, OpsError, OSError) as exc:
            worker_launch.stop_failed(w, str(exc))
            continue
        stop.update(outcome=outcome, observed_at=time.time())
        if outcome in ('terminated', 'not-running', 'not-started'):
            worker_launch.stop(w, 'budget')
        records.event(data, 'worker.stopped', worker=w['id'], reason='budget', **stop)
        stopped_for_budget(data, w, stop, outcome)


def stopped_for_budget(data, w, crossing, outcome):
    records.queue(data, w['coordinator'], f'{w["id"]} was stopped: {crossing["scope"]} reached {crossing["observed"]} '
                 f'of {crossing["limit"]} noncached tokens ({outcome}). Review its partial work, then give it up '
                 'or revise the budget.', worker=w['id'], round=len(w['rounds']))


def collection_scope(data):
    """What launches, stops, replacements and messages change that metering depends on."""
    return (data['current_plan'], [(name, r.get('session')) for name, r in data['roles'].items()],
            [(w['id'], w['status'], w.get('launch'), w.get('stopped'), w.get('conversation'), len(w['rounds']))
             for w in data['workers'].values()],
            [(mid, m['state'], m.get('submission'), m.get('session'), m.get('conversation'))
             for mid, m in data['messages'].items()])


def tick(name, *, timed=True, shared=None):
    project = Projects.find(name)
    if project is None:
        return
    shared = shared or relay.sweep()
    if timed:
        health.look(project, shared)
        recovery.look(project, shared)
    data, launches = passed(project, timed, shared)
    while launches:
        launching.carry_out(project, launches)
        shared.renew()
        # Settling may let a waiting launch go, such as a retry behind an ended attempt.
        data, launches = passed(project, timed, shared)
    # Git work runs outside the state lock.
    worktrees.cleanup(project, data, attempts.attempt_stopped)


def passed(project, timed, shared):
    with launching.claims_of_a_pass():
        return reconcile_records(project, timed, shared)


def reconcile_records(project, timed, shared):
    name = project.name
    with store.locked(name, wait=False):
        shared.fresh()
        revision = store.revision(name)
        data = store.load(name)
        relay.sync_input_policies(name, data, shared.sessions)
        relay.collect_usage(project, data, shared, revision)
        collected = collection_scope(data)
        scripts.reconcile(data)
        enforce_budgets(project, data)
        store.save(name, data)
        questions.review_questions(data)
        cfg = records.settings(project)
        for q in list(data['questions'].values()) if timed and data['run_state'] not in ('closing', 'closed') else ():
            if (not q.get('answer') and not records.cancelled(q) and q.get('plan') == data['current_plan']
                    and not q['owner_only'] and records.current_score(q) and not q.get('stale')
                    and q['score'] is not None and q['score'] > cfg['decision_score']
                    and time.time() >= q['created_at'] + cfg['decision_timeout']):
                questions.answer(project, data, q['id'], q['recommend'], 'paxton', timeout=True)
        receipt_cache = {}
        awaiting = awaiting_receipts(data, shared, shared.discovery.progress(name))
        files = conversation_files(awaiting, shared)
        for m in awaiting:
            reconcile(name, data, m, receipt_cache, shared, files)
        store.save(name, data)
        launches = launching.advance(project, data)
        launching.finish_ends(project, data)
        store.save(name, data)
        engine.advance_replacements(data)
        store.save(name, data)
        launching.advance_replacements(project, data, launches)
        roles_ending = data['run_state'] == 'closed' and any(not r.get('stopped') for r in data['roles'].values())
        # A clear or a stop ends a conversation, so it is metered up to then.
        if data.get('clear_requested') or roles_ending or collection_scope(data) != collected:
            shared.renew()
            relay.collect_usage(project, data, shared)
        handle_clear(project, data)
        if data['run_state'] == 'closed':
            for entry in data['roles'].values():
                if not entry.get('stopped'):
                    try:
                        ops.stop_session(entry['session'], project=name)
                        entry['stopped'] = True
                    except SessionNotFound:
                        entry['stopped'] = True
                    except (OpsError, OSError):
                        pass
            store.save(name, data)
            return data, launches
        for m in list(data['messages'].values()):
            before = m.copy()
            try:
                dispatch(project, data, m)
            except (OpsError, OSError, errors.Conflict) as exc:
                m['error'] = str(exc)
            if m != before:
                store.save(name, data)
        for w in records.open_workers(data) if timed else ():
            if w['launch'] != 'started' or w['rounds'][-1].get('reported_at'):
                continue
            try:
                status = hooks.read_status(w['session'])
                if (status and status.state in ('idle', 'done') and time.time() - status.at >= 300
                        and shared.session(w['session'])):
                    r = w['rounds'][-1]
                    if not r.get('reminded_at'):
                        records.queue(data, w['session'], 'You are idle without reporting. Finish and run agentop relay worker report --summary TEXT, or report --blocked.', worker=w['id'], round=len(w['rounds']))
                        r['reminded_at'] = time.time()
                    elif time.time() - r['reminded_at'] >= 300 and not r.get('escalated_at'):
                        records.queue(data, w['coordinator'], f'{w["id"]} is idle without reporting after a reminder. Inspect its screen; it may need input or be out of quota.')
                        r['escalated_at'] = time.time()
            except (OpsError, OSError):
                pass
        if timed:
            health.record(project, data, shared, partial(notices.tell, project, data))
            recovery.advance(project, data, shared, launching.retry)
        store.save(name, data)
        documents.render(project, data, shared.discovery.progress(name).rendered)
        return data, launches


def main():
    name = sys.argv[1]
    deadline = time.monotonic() + 120
    found = discovery.Discovery()
    while time.monotonic() < deadline:
        try:
            tick(name, timed=False, shared=relay.sweep(found))
            data = store.load(name)
            pending = any(m['state'] in ('queued', 'sending') for m in data['messages'].values())
            effects = data.get('clear_requested') or any(w.get('launch') in ('queued', 'starting')
                or (w['status'] == 'open' and w.get('launch') == 'replacement-pending' and data['run_state'] != 'closing')
                or (w['status'] != 'open' and not w.get('stopped')) for w in data['workers'].values())
            if not pending and not effects:
                return
        except BlockingIOError:
            pass
        except errors.UnsupportedState as exc:
            print(f'{name}: {exc}', file=sys.stderr)
            return
        except (OpsError, OSError, ValueError) as exc:
            print(f'{name}: {exc}', file=sys.stderr)
        time.sleep(1)


if __name__ == '__main__':
    main()
