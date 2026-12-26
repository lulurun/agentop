"""Carry out Worker launches: claim, start, settle, recover, adopt, retry and end them.

worker_launch.py changes the record. The service pass (delivery.py) and the commands call this; engine never does.
"""

from __future__ import annotations

import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from agentop import ops, procid
from agentop.core import OpsError, SessionNotFound, Sessions, StartFailed

from . import (
    attempts,
    control,
    engine,
    errors,
    providers,
    records,
    recovery,
    relay,
    remains,
    store,
    worker_launch,
    worktrees,
)

# The launches this process has claimed and not yet settled (claimer_alive).
_LAUNCHING: set[str] = set()


@contextmanager
def claims_of_a_pass():
    """Around one reconcile pass. If it fails, only the launches it claimed are let go: another pass may hold its own."""
    before = set(_LAUNCHING)
    try:
        yield
    except BaseException:
        _LAUNCHING.difference_update(_LAUNCHING - before)
        raise


def advance(project, data):
    """Under the state lock: one step for each Worker's launch or end. Returns the claimed launches, for carry_out."""
    launches = []
    for w in data['workers'].values():
        if w.get('launch') == 'starting':
            if not claimer_alive(w):
                recover_launch(project, data, w)
            elif ending(w):
                # Ended during the shell stage: the launcher sees the withdrawal and starts nothing.
                Sessions.withdraw_start(w['session'])
            store.save(project.name, data)
        if w.get('launch') == 'starting':
            continue
        if (w['status'] == 'open' and w.get('launch') == 'uncertain'
                and not w['rounds'][-1].get('reported_at')):
            adopt_late(project, data, w)
        if w['status'] == 'open' and w.get('launch') == 'queued' and not earlier_in_flight(data, w):
            begin(project, data, w, launches)
        if w['status'] != 'open' and w.get('launch') == 'queued':
            worker_launch.end(w)
        if (w['status'] != 'open' and not w.get('stopped')
                and w.get('launch') in ('failed', 'uncertain', 'withdrawn')):
            # Never started: its kept tmux session goes once nothing of the launch can start.
            try:
                if launch_settled(project, w) == 'settled':
                    worker_launch.end(w)
                else:
                    adopted = Sessions.get(w['session'])
                    worker_launch.start(w, adopted.pid, adopted.started_at)
            except (errors.Conflict, OpsError, OSError) as exc:
                worker_launch.stop_failed(w, str(exc))
            store.save(project.name, data)
        if w['status'] != 'open' and not w.get('stopped'):
            try:
                identity = w.get('launch_identity')
                session = Sessions.get(w['session'])
                if not identity or (session.pid, session.started_at, session.project, session.tool) != (
                        identity['pid'], identity['started_at'], project.name, w['tool']):
                    raise OpsError('Worker identity changed; cleanup withheld')
                ops.stop_session(w['session'], project=project.name)
                worker_launch.end(w)
            except SessionNotFound:
                live = relay.Session.list_all()
                if live is not None and w['session'] not in live:
                    worker_launch.end(w)
            except (OpsError, OSError) as exc:
                worker_launch.stop_failed(w, str(exc))
            store.save(project.name, data)
    return launches


def advance_replacements(project, data, launches):
    """Claim, into `launches`, the replacements engine has just queued."""
    for w in data['workers'].values():
        if (w['status'] == 'open' and w.get('replacement') and w['launch'] == 'queued'
                and not earlier_in_flight(data, w)):
            begin(project, data, w, launches)


def carry_out(project, launches):
    """Start and settle what a pass claimed. Hold no lock around this: a shell can be slow."""
    try:
        for plan in launches:
            record_launch(project, plan, run_launch(project, plan))
    finally:
        _LAUNCHING.difference_update(plan['claim']['token'] for plan in launches)


def claim_launch(project, data, w):
    """Record that this process launches `w`, so no other starter begins it, and return what the launch needs.

    The launch itself runs after the state lock is released (run_launch), and record_launch settles it.
    """
    claim = {'pid': os.getpid(), 'started': procid.started_of(os.getpid()), 'at': time.time(),
             'token': uuid.uuid4().hex}
    _LAUNCHING.add(claim['token'])
    worker_launch.claim(w, claim)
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
    except (errors.Conflict, OSError) as exc:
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
    with store.locked(project.name):
        w = store.load(project.name)['workers'].get(plan['worker'])
        return bool(w and w.get('launch') == 'starting' and w.get('launch_claim') == plan['claim'] and not ending(w))


def policy_refusal(project, plan):
    """Under the lock, right before the session is made: why the provider policy no longer lets this launch start."""
    with store.locked(project.name):
        data = store.load(project.name)
        return providers.launch_refusal(project, data, data['workers'][plan['worker']])


def second_writer(project, plan):
    """Under the lock, right before the session is made: why starting it could give its action a second writer."""
    with store.locked(project.name):
        data = store.load(project.name)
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
    store.save(project.name, data)


def launch_failure(message, reason, confirmed, why, evidence=None):
    return {'reason': reason, 'confirmed': confirmed, 'why': why, 'message': message, 'evidence': evidence or {},
            'at': time.time()}


def record_launch(project, plan, outcome):
    """Settle the launch this process claimed. One whose claim was taken from it is stopped, unless it was adopted."""
    name = project.name
    started = outcome.get('started')
    with store.locked(name):
        data = store.load(name)
        w = data['workers'].get(plan['worker'])
        if w is not None and w.get('launch') == 'starting' and w.get('launch_claim') == plan['claim']:
            settle_launch(data, w, outcome)
            store.save(name, data)
            return
        identity = (w or {}).get('launch_identity') or {}
        if not started or (identity.get('pid'), identity.get('started_at')) == (started['pid'], started['started_at']):
            return
    # Nothing records this session as the Worker's, so nothing else would ever stop it.
    control.stop_session(name, {'session': plan['session'], 'pid': started['pid'], 'started_at': started['started_at']},
                         plan['tool'])


def settle_launch(data, w, outcome):
    if outcome.get('ended'):
        worker_launch.withdraw(w)
        records.event(data, 'worker.launch-withdrawn', worker=w['id'])
        return
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    if tree and outcome.get('tree_ready') and tree['state'] == 'reserved':
        tree['state'] = 'ready'
        records.event(data, 'worktree.created', worktree=tree['id'], worker=w['id'], path=tree['path'],
                     branch=tree['branch'], base=tree['base'])
    if held := outcome.get('held'):
        if ending(w):
            worker_launch.withdraw(w)
        else:
            worker_launch.requeue(w)
            recovery.hold_launch(data, w, held)
        return
    if started := outcome.get('started'):
        worker_launch.start(w, started['pid'], started['started_at'], mark=started.get('mark'),
                            conversation=started.get('conversation'), seconds=started.get('stages'))
        return
    failed(data, w, outcome['failure'])


def failed(data, w, failure):
    """Record a launch that did not start: confirmed when nothing of it runs or can start, else uncertain."""
    failure = {**failure, 'evidence': trimmed(failure.get('evidence') or {})}
    confirmed = bool(failure.get('confirmed'))
    worker_launch.fail(w, failure)
    records.event(data, 'worker.launch-failed', worker=w['id'], action=w.get('action'), reason=failure['reason'],
                 confirmed=confirmed)
    if ending(w):
        return
    retry = attempts.retry_command(w)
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
    records.queue(data, w['coordinator'], text)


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
            return
        worker_launch.start(w, session.pid, session.started_at)
        recovery.note_mark(w)
        records.event(data, 'worker.launch-recovered', worker=w['id'])
        return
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
    worker_launch.adopt(w, session.pid, session.started_at, time.time())
    recovery.note_mark(w)
    records.event(data, 'worker.launch-adopted', worker=w['id'], action=w.get('action'))
    records.queue(data, w['coordinator'], f'{w["id"]} started after all: its tool appeared in {w["session"]}, so Relay '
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
        raise errors.Conflict(f'{session} runs something else; inspect it')
    withdrawn = False
    if Sessions.start_pending(session):
        withdrawn = Sessions.withdraw_start(session)
        if not withdrawn:
            raise errors.Conflict(f'The shell in {session} took the earlier launch, so its tool may still appear. '
                                 'Inspect it; close its tmux session to retry')
    # A confirmed failure's shell may still be in its startup files; nothing of the launch can start there.
    certain = withdrawn or (w.get('launch_failure') or {}).get('confirmed') is True
    if not certain and Sessions.pane_busy(session):
        raise errors.Conflict(f'Something still runs in {session}. Inspect it; close its tmux session to retry')
    relay.Session.kill(session)
    return 'settled'


def retry(project, data, action):
    """engine.retry_launch, with what looks at the earlier launch's session."""
    return engine.retry_launch(project, data, action, launch_settled, adopt_late)


def end_attempt(project, w):
    """Stop what is left of an attempt whose launch is settled, by the identity recorded for it.

    Returns terminated, not-started, not-running, identity-mismatch or unknown. Raises Conflict while an
    uncertain launch could still start.
    """
    if w.get('launch') != 'started':
        if launch_settled(project, w) == 'settled':
            return 'not-started'
        adopted = Sessions.get(w['session'])
        worker_launch.start(w, adopted.pid, adopted.started_at)
    return control.stop_session(project.name, {'session': w['session'], **w.get('launch_identity', {})}, w['tool'])


def finish_ends(project, data):
    """Carry out stops asked for while a launch was in flight, once it has settled."""
    for w in data['workers'].values():
        record = w.get('operator_stop') or {}
        if record.get('outcome') != 'stopping' or w.get('launch') == 'starting':
            continue
        try:
            outcome = end_attempt(project, w)
        except (errors.Conflict, OpsError, OSError) as exc:
            worker_launch.stop_failed(w, str(exc))
            continue
        record['target'] = {'session': w['session'], **w.get('launch_identity', {})}
        control.finish_stop(data, w['id'], record, outcome)
