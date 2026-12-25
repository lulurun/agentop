"""Deliver recorded Relay messages and reconcile deferred effects."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

from agentop import ops, procid
from agentop.core import (
    OpsError,
    Projects,
    PromptNotSubmitted,
    SessionNotFound,
    Sessions,
    StartFailed,
    read_conversation,
)
from agentop.core.status import hooks

from . import (
    budget,
    discovery,
    engine,
    health,
    providers,
    quotes,
    recovery,
    relay,
    remains,
    scripts,
    telemetry,
    worktrees,
)

CONTINUE = 'Read FOX_SKILL.md completely, read PROJECT_GUIDE.md, run agentop relay status --json, read the current track DISCUSSION.md, and pursue the next eligible action. Do not wait for acknowledgement of clearing.'

# Longer than the helper can take: a job file it left behind, such as at a reboot, must not hold Fox's messages.
CLEAR_TIMEOUT = 180
# The launches this process has claimed and not yet settled (claimer_alive).
_LAUNCHING: set[str] = set()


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
    if q and (engine.cancelled(q) or q.get('plan') != data['current_plan']
              or (m.get('question_open') and q.get('answer'))
              or ('question_revision' in m and m['question_revision'] != engine.question_revision(q))
              or ('recommendation_revision' in m and m['recommendation_revision'] != engine.recommendation_revision(q))
              or ('answer_revision' in m and m['answer_revision'] != engine.answer_revision(q))
              or ('answer_at' in m and m['answer_at'] != q.get('answered_at'))):
        return True
    if m.get('cancelled_question'):
        old = data['questions'].get(m['cancelled_question'])
        if not old or not engine.cancelled(old) or m['cancellation_revision'] != engine.question_revision(old):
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
    engine.event(data, f'continuation.{outcome}', clear_job=clear.get('job_id') or clear.get('id'),
                 session=clear.get('session'), generation=clear.get('generation'))


def continuation_is_current(data, clear):
    fox = data['roles'].get('fox', {})
    return (clear.get('session') == fox.get('session')
            and clear.get('generation', clear.get('session')) == fox.get('generation', fox.get('session')))


def complete_clear(data, clear):
    sid = clear.get('session')
    if engine.open_workers(data, 'fox'):
        continuation_outcome(data, clear, 'replaced')
    elif not continuation_is_current(data, clear):
        continuation_outcome(data, clear, 'replaced')
        engine.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
    elif sid and hooks.prompted_since(sid, clear['at']):
        continuation_outcome(data, clear, 'satisfied')
    else:
        engine.queue(data, 'fox', CONTINUE, continuation_since=clear['at'],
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
    if not clear.get('scheduled') and sid and continuation_is_current(data, clear) and not engine.open_workers(data, 'fox'):
        # Keep the same request durable while the helper starts, including across a crash.
        clear['scheduled'] = time.time()
        clear['job_id'] = clear.get('id')
        engine.save(name, data)
        try:
            job = ops.clear_after_turn(sid, project=name, since=clear['at'], job_id=clear.get('id'),
                                       guard=CLEAR_GUARD, guard_args={
                                           'file': str(Projects.meta_dir(name) / 'relay.json'), 'role': 'fox',
                                           'request': clear.get('id')})
            clear['job_id'] = (job or {}).get('job_id', clear['job_id'])
            engine.event(data, 'fox.clear-requested', clear_job=clear['job_id'])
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
    engine.save(name, data)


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
    engine.event(data, 'message.acknowledged', effect=m['id'], receipt=evidence)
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
            engine.event(data, 'message.submitted', effect=m['id'], session=m.get('session'),
                         conversation=m.get('conversation'), source='transcript')
        acknowledge(data, m, evidence)
    elif m['state'] == 'sending' and (not same or time.time() >= m['sending_at'] + 15):
        m.update(state='uncertain', submission='uncertain')
        engine.event(data, 'message.uncertain', effect=m['id'], session=m.get('session'), conversation=m.get('conversation'))


def dispatch(project, data, m):
    if m['state'] == 'dropped' or (m['state'] == 'sent' and 'submission' not in m):
        return
    if stale(data, m):
        if m['state'] == 'queued' and m.get('continuation'):
            continuation_outcome(data, m['continuation'], 'replaced')
        engine.supersede_message(data, m, 'The delivery scope expired')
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
            engine.supersede_message(data, m, 'Fox generation changed')
            engine.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
            return
        if clear.get('session') and hooks.prompted_since(clear['session'], m['continuation_since']):
            continuation_outcome(data, clear, 'satisfied')
            engine.supersede_message(data, m, 'Fox received a later prompt')
            return
    entry = relay.ensure_role(project, data, target, defer_prompt=True) if target in relay.ROLE_NAMES else None
    sid = entry['session'] if entry else target
    if m.get('continuation') and not continuation_is_current(data, m['continuation']):
        continuation_outcome(data, m['continuation'], 'replaced')
        engine.supersede_message(data, m, 'Fox generation changed')
        engine.queue(data, 'fox', CONTINUE, plan=data['current_plan'])
        return
    session = Sessions.get(sid)
    if session.project != name:
        raise relay.Conflict('The recipient session belongs to another project')
    worker = data['workers'].get(m.get('worker'))
    if (worker and sid == worker['session'] and (identity := worker.get('launch_identity'))
            and (session.pid, session.started_at, session.tool) != (identity['pid'], identity['started_at'], worker['tool'])):
        raise relay.Conflict('The recipient Worker identity changed')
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
    engine.save(name, data)
    m['submission'] = 'attempted'
    engine.save(name, data)
    try:
        session.send(payload, when_idle=True)
    except PromptNotSubmitted as exc:
        m.update(state='queued', submission='not_submitted', error=str(exc))
        engine.event(data, 'message.rejected', effect=m['id'], reason=str(exc))
        return
    m.update(state='sent', submission='submitted', sent_at=time.time())
    engine.event(data, 'message.submitted', effect=m['id'], session=sid, conversation=m['conversation'])
    if entry:
        entry['oriented'] = True
    if m.get('continuation'):
        continuation_outcome(data, m['continuation'], 'submitted')


def claim_launch(project, data, w):
    """Record that this process launches `w`, so no other starter begins it, and return what the launch needs.

    The launch itself runs after the state lock is released (run_launch), and record_launch settles it.
    """
    claim = {'pid': os.getpid(), 'started': procid.started_of(os.getpid()), 'at': time.time(),
             'token': uuid.uuid4().hex}
    _LAUNCHING.add(claim['token'])
    for key in ('error', 'launch_failure', 'writer_hold', 'process_mark'):
        w.pop(key, None)
    w.update(launch='starting', launch_claim=claim)
    params = relay.start_params(w)
    if w.get('no_subagents'):
        params['no_subagents'] = True
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    return {'worker': w['id'], 'claim': claim, 'tool': w['tool'], 'session': w['session'], 'params': params,
            'tree': dict(tree) if tree else None}


def run_launch(project, plan):
    """Make the worktree and start the session, holding no lock. Returns what record_launch needs."""
    name, tree = project.name, plan['tree']
    cwd = project.dir
    if not still_wanted(project, plan):
        return {'ended': True}
    try:
        if tree:
            worktrees.create(tree)
            cwd = Path(tree['path'])
    except (relay.Conflict, OSError) as exc:
        return {'failure': launch_failure(str(exc), 'worktree', True,
                                          'The worktree could not be prepared, so no session was made.')}
    if not still_wanted(project, plan):
        return {'tree_ready': bool(tree), 'ended': True}
    if refused := policy_refusal(project, plan):
        return {'tree_ready': bool(tree), 'failure': refused}
    if held := second_writer(project, plan):
        return {'tree_ready': bool(tree), 'held': held}
    try:
        relay.lock_input(name, plan['session'])
        started = ops.start(plan['tool'], str(cwd), plan['worker'], plan['params'], name=plan['session'], project=name)
    except StartFailed as exc:
        return {'tree_ready': bool(tree), 'failure': {**exc.record(), 'at': time.time()}}
    except (OpsError, OSError) as exc:
        # Before its tmux session exists nothing of it can run; after, its record may say otherwise.
        made = relay.Session.has(plan['session'])
        return {'tree_ready': bool(tree), 'failure': launch_failure(
            str(exc), 'refused' if not made else 'interrupted', not made,
            'No tmux session was made.' if not made else 'Its session exists; inspect it.')}
    return {'tree_ready': bool(tree), 'started': {
        'pid': started.pid, 'started_at': started.agent_started, 'conversation': started.agent_session_id,
        'stages': getattr(started, 'stages', None),
        'mark': remains.mark(started.pid, getattr(started, 'identity', None) or started.agent_started)}}


def ending(w):
    """Whether `w` is to end: closed, or a stop asked for while its launch was in flight."""
    return w['status'] != 'open' or 'stopping' in ((w.get('operator_stop') or {}).get('outcome'),
                                                   (w.get('budget_stop') or {}).get('outcome'))


def still_wanted(project, plan):
    """Under the lock: whether this process still holds the launch and nobody has ended the Worker since."""
    with relay.locked(project.name):
        w = engine.load(project.name)['workers'].get(plan['worker'])
        return bool(w and w.get('launch') == 'starting' and w.get('launch_claim') == plan['claim'] and not ending(w))


def policy_refusal(project, plan):
    """Under the lock, right before the session is made: why the provider policy no longer lets this launch start."""
    with relay.locked(project.name):
        data = engine.load(project.name)
        return providers.launch_refusal(project, data, data['workers'][plan['worker']])


def second_writer(project, plan):
    """Under the lock, right before the session is made: why starting it could give its action a second writer."""
    with relay.locked(project.name):
        data = engine.load(project.name)
        return recovery.blocked(project, data, data['workers'][plan['worker']])


def begin(project, data, w, launches):
    """Claim a queued launch, or settle it as not started when the provider policy has excluded its tool since."""
    if recovery.launch_waits(w):
        return
    if refused := providers.launch_refusal(project, data, w):
        failed(data, w, refused)
    elif held := recovery.blocked(project, data, w):
        recovery.hold_launch(data, w, held)
    else:
        launches.append(claim_launch(project, data, w))
    engine.save(project.name, data)


def launch_failure(message, reason, confirmed, why, evidence=None):
    return {'reason': reason, 'confirmed': confirmed, 'why': why, 'message': message, 'evidence': evidence or {},
            'at': time.time()}


def record_launch(project, plan, outcome):
    """Settle the launch this process claimed. One whose claim was taken from it is stopped, unless it was adopted."""
    name = project.name
    started = outcome.get('started')
    with relay.locked(name):
        data = engine.load(name)
        w = data['workers'].get(plan['worker'])
        if w is not None and w.get('launch') == 'starting' and w.get('launch_claim') == plan['claim']:
            settle_launch(data, w, outcome)
            engine.save(name, data)
            return
        identity = (w or {}).get('launch_identity') or {}
        if not started or (identity.get('pid'), identity.get('started_at')) == (started['pid'], started['started_at']):
            return
    # Nothing records this session as the Worker's, so nothing else would ever stop it.
    from . import control
    control.stop_session(name, {'session': plan['session'], 'pid': started['pid'], 'started_at': started['started_at']},
                         plan['tool'])


def settle_launch(data, w, outcome):
    w.pop('launch_claim', None)
    if outcome.get('ended'):
        w['launch'] = 'withdrawn'
        engine.event(data, 'worker.launch-withdrawn', worker=w['id'])
        return
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    if tree and outcome.get('tree_ready') and tree['state'] == 'reserved':
        tree['state'] = 'ready'
        engine.event(data, 'worktree.created', worktree=tree['id'], worker=w['id'], path=tree['path'],
                     branch=tree['branch'], base=tree['base'])
    if held := outcome.get('held'):
        w['launch'] = 'withdrawn' if ending(w) else 'queued'
        if not ending(w):
            recovery.hold_launch(data, w, held)
        return
    if started := outcome.get('started'):
        if started.get('mark'):
            w['process_mark'] = started['mark']
        w['launch_identity'] = {'pid': started['pid'], 'started_at': started['started_at']}
        if started.get('conversation'):
            w['conversation'] = started['conversation']
        if started.get('stages'):
            w['launch_seconds'] = started['stages']
        w['launch'] = 'started'
        return
    failed(data, w, outcome['failure'])


def failed(data, w, failure):
    """Record a launch that did not start: confirmed when nothing of it runs or can start, else uncertain."""
    failure = {**failure, 'evidence': trimmed(failure.get('evidence') or {})}
    confirmed = bool(failure.get('confirmed'))
    w.update(launch='failed' if confirmed else 'uncertain', error=failure['message'], launch_failure=failure)
    engine.event(data, 'worker.launch-failed', worker=w['id'], action=w.get('action'), reason=failure['reason'],
                 confirmed=confirmed)
    if ending(w):
        return
    retry = engine.retry_command(w)
    remedies = ' '.join(failure['evidence'].get('remedies') or ())
    if confirmed:
        text = (f'{w["id"]} did not start: {failure["message"]}. Nothing of it runs or can still start: '
                f'{failure["why"]} Its brief, worktree and lineage are kept.'
                + (f' {remedies}' if remedies else '')
                + (recovery.launch_advice(data, w) or '')
                + (f' Once the cause is fixed, retry with `{retry}` (no push-back), or give it up.' if retry
                   else ' Give it up, or dispatch again.'))
    else:
        text = (f'{w["id"]} startup is uncertain: {failure["message"]}. {failure["why"]} Relay adopts it if its '
                'tool appears.' + (f' `{retry}` retries once nothing of this launch can still start; until then '
                                   'it refuses. Inspect its session, or give it up.' if retry else
                                   ' Inspect its session, then give it up if needed.'))
    engine.queue(data, w['coordinator'], text)


def trimmed(evidence):
    """What a Worker record keeps of a failed launch's evidence: bounded, never the whole screen history."""
    kept = {k: evidence[k] for k in ('stage', 'seconds', 'limits', 'shell', 'running', 'slow', 'exit_status', 'remedies')
            if k in evidence}
    if evidence.get('screen'):
        kept['screen'] = list(evidence['screen'])[-15:]
    return kept


def earlier_in_flight(data, w):
    """Whether an ended attempt at the same action still has a launch in flight: a retry waits until it settles."""
    return any(o is not w and o['plan'] == w['plan'] and o.get('action') == w.get('action')
               and o.get('launch') == 'starting' and ending(o) for o in data['workers'].values())


def claimer_alive(w):
    """Whether the launch's claimer still runs it: in this process, only a launch still in flight here does."""
    claim = w.get('launch_claim')
    if not isinstance(claim, dict):
        return False
    if claim.get('pid') == os.getpid():
        return claim.get('token') in _LAUNCHING
    return procid.standing(procid.Claim(claim.get('pid'), claim.get('started'))) is procid.Standing.VERIFIED


def recover_launch(project, data, w):
    """Settle a launch whose starter has gone, as a restart leaves it: adopt the agent, or say what is certain."""
    name = project.name
    record = Sessions.settle_start(w['session'])
    if record is None and Sessions.start_pending(w['session']):
        return
    status = (record or {}).get('status')
    if status == 'running':
        try:
            session = Sessions.get(w['session'])
            if session.project != name or session.tool != w['tool']:
                raise OpsError('The recovered Worker identity differs')
        except OpsError as exc:
            failed(data, w, launch_failure(f'Interrupted by a restart: {exc}', 'interrupted', False,
                                           'Its record says it started; inspect its session.'))
            w.pop('launch_claim', None)
            return
        w.pop('launch_claim', None)
        w.update(launch='started', launch_identity={'pid': session.pid, 'started_at': session.started_at})
        recovery.note_mark(w)
        engine.event(data, 'worker.launch-recovered', worker=w['id'])
        return
    w.pop('launch_claim', None)
    if status == 'failed' and isinstance(record.get('failure'), dict):
        failed(data, w, {**record['failure'], 'at': time.time()})
    elif record is None:
        failed(data, w, launch_failure('Interrupted by a restart before its session was made', 'interrupted', True,
                                       'No session was recorded, so nothing was started.'))
    else:
        failed(data, w, launch_failure('Interrupted by a restart', 'interrupted', False,
                                       'Its session may still start the tool; inspect it.'))


def adopt_late(project, data, w):
    """An uncertain launch whose tool has since appeared becomes the started attempt, rather than a second one."""
    try:
        session = Sessions.adopt(w['session'])
    except OpsError:
        return
    if session is None or session.project != project.name or session.tool != w['tool']:
        return
    failure = w.pop('launch_failure', None)
    w.pop('error', None)
    w.update(launch='started', launch_identity={'pid': session.pid, 'started_at': session.started_at},
             launch_adopted={'at': time.time(), 'failure': failure})
    recovery.note_mark(w)
    engine.event(data, 'worker.launch-adopted', worker=w['id'], action=w.get('action'))
    engine.queue(data, w['coordinator'], f'{w["id"]} started after all: its tool appeared in {w["session"]}, so Relay '
                 'adopted it. No new launch was made.')


def launch_settled(project, w):
    """End what is left of `w`'s earlier launch, unless it could still start; adopts a tool that appeared after all.

    Returns 'adopted' or 'settled'. Raises Conflict while the earlier launch could still start, or something runs.
    """
    session = w['session']
    live = relay.Session.list_all()
    if live is None:
        raise OpsError('Could not check tmux sessions. Retry once tmux is available')
    if session not in live:
        return 'settled'
    if adopted := Sessions.adopt(session):
        if adopted.project == project.name and adopted.tool == w['tool']:
            return 'adopted'
        raise relay.Conflict(f'{session} runs something else; inspect it')
    withdrawn = False
    if Sessions.start_pending(session):
        withdrawn = Sessions.withdraw_start(session)
        if not withdrawn:
            raise relay.Conflict(f'The shell in {session} took the earlier launch, so its tool may still appear. '
                                 'Inspect it; close its tmux session to retry')
    # A confirmed failure's shell may still be in its startup files; nothing of the launch can start there.
    certain = withdrawn or (w.get('launch_failure') or {}).get('confirmed') is True
    if not certain and Sessions.pane_busy(session):
        raise relay.Conflict(f'Something still runs in {session}. Inspect it; close its tmux session to retry')
    relay.Session.kill(session)
    return 'settled'


def end_attempt(project, w):
    """Stop what is left of an attempt whose launch is settled, by the identity recorded for it.

    Returns terminated, not-started, not-running, identity-mismatch or unknown. Raises Conflict while an
    uncertain launch could still start.
    """
    from . import control

    if w.get('launch') != 'started':
        if launch_settled(project, w) == 'settled':
            return 'not-started'
        adopted = Sessions.get(w['session'])
        w.update(launch='started', launch_identity={'pid': adopted.pid, 'started_at': adopted.started_at})
    return control.stop_session(project.name, {'session': w['session'], **w.get('launch_identity', {})}, w['tool'])


def finish_ends(project, data):
    """Carry out stops asked for while a launch was in flight, once it has settled."""
    from . import control

    for w in data['workers'].values():
        record = w.get('operator_stop') or {}
        if record.get('outcome') != 'stopping' or w.get('launch') == 'starting':
            continue
        try:
            outcome = end_attempt(project, w)
        except (relay.Conflict, OpsError, OSError) as exc:
            w['stop_error'] = str(exc)
            continue
        record['target'] = {'session': w['session'], **w.get('launch_identity', {})}
        control.finish_stop(data, w['id'], record, outcome)


def enforce_budgets(project, data):
    """Stop each Worker session in a stop-after-observation scope once its observed usage reaches the limit."""
    for w, crossing in budget.to_stop(data):
        if w.get('launch') == 'starting':
            budget.record_stop(data, w, crossing, 'stopping')
            continue
        try:
            outcome = end_attempt(project, w) if w.get('launch') != 'queued' else 'not-started'
        except (relay.Conflict, OpsError, OSError) as exc:
            budget.record_stop(data, w, crossing, 'stopping')
            w['stop_error'] = str(exc)
            continue
        budget.record_stop(data, w, crossing, outcome)
        stopped_for_budget(data, w, crossing, outcome)
    for w in data['workers'].values():
        stop = w.get('budget_stop') or {}
        if stop.get('outcome') != 'stopping' or w.get('launch') == 'starting':
            continue
        try:
            outcome = end_attempt(project, w)
        except (relay.Conflict, OpsError, OSError) as exc:
            w['stop_error'] = str(exc)
            continue
        stop.update(outcome=outcome, observed_at=time.time())
        if outcome in ('terminated', 'not-running', 'not-started'):
            w.update(stopped=True, launch='budget-stopped')
        engine.event(data, 'worker.stopped', worker=w['id'], reason='budget', **stop)
        stopped_for_budget(data, w, stop, outcome)


def stopped_for_budget(data, w, crossing, outcome):
    engine.queue(data, w['coordinator'], f'{w["id"]} was stopped: {crossing["scope"]} reached {crossing["observed"]} '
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
        # A slow shell must not hold the state lock: each launch was claimed under it, and is settled under it again.
        try:
            for plan in launches:
                record_launch(project, plan, run_launch(project, plan))
        finally:
            _LAUNCHING.difference_update(plan['claim']['token'] for plan in launches)
        shared.renew()
        # Settling may let a waiting launch go, such as a retry behind an ended attempt.
        data, launches = passed(project, timed, shared)
    # Git work runs outside the state lock.
    worktrees.cleanup(project, data, engine.attempt_stopped)


def passed(project, timed, shared):
    """One reconcile pass. If it fails, only the launches it claimed are let go: another pass may hold its own."""
    before = set(_LAUNCHING)
    try:
        return reconcile_records(project, timed, shared)
    except BaseException:
        _LAUNCHING.difference_update(_LAUNCHING - before)
        raise


def reconcile_records(project, timed, shared):
    name = project.name
    with relay.locked(name, wait=False):
        shared.fresh()
        revision = relay.revision(name)
        data = engine.load(name)
        relay.sync_input_policies(name, data, shared.sessions)
        relay.collect_usage(project, data, shared, revision)
        collected = collection_scope(data)
        scripts.reconcile(data)
        enforce_budgets(project, data)
        engine.save(name, data)
        engine.review_questions(data)
        cfg = engine.settings(project)
        for q in list(data['questions'].values()) if timed and data['run_state'] not in ('closing', 'closed') else ():
            if (not q.get('answer') and not engine.cancelled(q) and q.get('plan') == data['current_plan']
                    and not q['owner_only'] and engine.current_score(q) and not q.get('stale')
                    and q['score'] is not None and q['score'] > cfg['decision_score']
                    and time.time() >= q['created_at'] + cfg['decision_timeout']):
                engine.answer(project, data, q['id'], q['recommend'], 'paxton', timeout=True)
        receipt_cache = {}
        awaiting = awaiting_receipts(data, shared, shared.discovery.progress(name))
        files = conversation_files(awaiting, shared)
        for m in awaiting:
            reconcile(name, data, m, receipt_cache, shared, files)
        engine.save(name, data)
        launches = []
        for w in data['workers'].values():
            if w.get('launch') == 'starting':
                if not claimer_alive(w):
                    recover_launch(project, data, w)
                elif ending(w):
                    # Ended during the shell stage: the launcher sees the withdrawal and starts nothing.
                    Sessions.withdraw_start(w['session'])
                engine.save(name, data)
            if w.get('launch') == 'starting':
                continue
            if (w['status'] == 'open' and w.get('launch') == 'uncertain'
                    and not w['rounds'][-1].get('reported_at')):
                adopt_late(project, data, w)
            if w['status'] == 'open' and w.get('launch') == 'queued' and not earlier_in_flight(data, w):
                begin(project, data, w, launches)
            if w['status'] != 'open' and w.get('launch') == 'queued':
                w['stopped'] = True
            if (w['status'] != 'open' and not w.get('stopped')
                    and w.get('launch') in ('failed', 'uncertain', 'withdrawn')):
                # Never started: its kept tmux session goes once nothing of the launch can start.
                try:
                    if launch_settled(project, w) == 'settled':
                        w['stopped'] = True
                    else:
                        adopted = Sessions.get(w['session'])
                        w.update(launch='started',
                                 launch_identity={'pid': adopted.pid, 'started_at': adopted.started_at})
                except (relay.Conflict, OpsError, OSError) as exc:
                    w['stop_error'] = str(exc)
                engine.save(name, data)
            if w['status'] != 'open' and not w.get('stopped'):
                try:
                    identity = w.get('launch_identity')
                    session = Sessions.get(w['session'])
                    if not identity or (session.pid, session.started_at, session.project, session.tool) != (
                            identity['pid'], identity['started_at'], name, w['tool']):
                        raise OpsError('Worker identity changed; cleanup withheld')
                    ops.stop_session(w['session'], project=name)
                    w['stopped'] = True
                except SessionNotFound:
                    live = relay.Session.list_all()
                    if live is not None and w['session'] not in live:
                        w['stopped'] = True
                except (OpsError, OSError) as exc:
                    w['stop_error'] = str(exc)
                engine.save(name, data)
        finish_ends(project, data)
        engine.save(name, data)
        engine.advance_replacements(data)
        engine.save(name, data)
        for w in data['workers'].values():
            if (w['status'] == 'open' and w.get('replacement') and w['launch'] == 'queued'
                    and not earlier_in_flight(data, w)):
                begin(project, data, w, launches)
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
            engine.save(name, data)
            return data, launches
        for m in list(data['messages'].values()):
            before = m.copy()
            try:
                dispatch(project, data, m)
            except (OpsError, OSError, relay.Conflict) as exc:
                m['error'] = str(exc)
            if m != before:
                engine.save(name, data)
        for w in engine.open_workers(data) if timed else ():
            if w['launch'] != 'started' or w['rounds'][-1].get('reported_at'):
                continue
            try:
                status = hooks.read_status(w['session'])
                if (status and status.state in ('idle', 'done') and time.time() - status.at >= 300
                        and shared.session(w['session'])):
                    r = w['rounds'][-1]
                    if not r.get('reminded_at'):
                        engine.queue(data, w['session'], 'You are idle without reporting. Finish and run agentop relay worker report --summary TEXT, or report --blocked.', worker=w['id'], round=len(w['rounds']))
                        r['reminded_at'] = time.time()
                    elif time.time() - r['reminded_at'] >= 300 and not r.get('escalated_at'):
                        engine.queue(data, w['coordinator'], f'{w["id"]} is idle without reporting after a reminder. Inspect its screen; it may need input or be out of quota.')
                        r['escalated_at'] = time.time()
            except (OpsError, OSError):
                pass
        if timed:
            health.record(project, data, shared)
            recovery.advance(project, data, shared)
        engine.save(name, data)
        engine.render(project, data, shared.discovery.progress(name).rendered)
        return data, launches


def main():
    name = sys.argv[1]
    deadline = time.monotonic() + 120
    found = discovery.Discovery()
    while time.monotonic() < deadline:
        try:
            tick(name, timed=False, shared=relay.sweep(found))
            data = engine.load(name)
            pending = any(m['state'] in ('queued', 'sending') for m in data['messages'].values())
            effects = data.get('clear_requested') or any(w.get('launch') in ('queued', 'starting')
                or (w['status'] == 'open' and w.get('launch') == 'replacement-pending' and data['run_state'] != 'closing')
                or (w['status'] != 'open' and not w.get('stopped')) for w in data['workers'].values())
            if not pending and not effects:
                return
        except BlockingIOError:
            pass
        except relay.UnsupportedState as exc:
            print(f'{name}: {exc}', file=sys.stderr)
            return
        except (OpsError, OSError, ValueError) as exc:
            print(f'{name}: {exc}', file=sys.stderr)
        time.sleep(1)


if __name__ == '__main__':
    main()
