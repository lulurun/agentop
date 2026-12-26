"""Recovery of Workers, carried out: gather the facts, ask recovery_policy.py, and record, start, stop or tell.

The table of failures, evidence and answers is in docs/0_13_01_relay.md 7.10.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from agentop.core import OpsError, Projects, Sessions

from . import (
    attempts,
    budget,
    control,
    engine,
    errors,
    gitops,
    health,
    provider_policy,
    providers,
    proving,
    quota,
    quotes,
    recommend,
    records,
    remains,
    selecting,
    snapshot,
    store,
    worker_launch,
    worktrees,
)
from . import recovery_policy as policy


@dataclass
class Memory:
    """What the service process keeps of one project between passes; losing it only costs looking again."""

    evidence: dict | None = None
    evidence_at: float = 0.0
    wanted: tuple | None = None
    marks_at: float = 0.0


def memory(progress) -> Memory:
    if progress.recovery is None:
        progress.recovery = Memory()
    return progress.recovery


def automatic(project) -> bool:
    return policy.automatic(records.settings(project))


def ended_by(w) -> str:
    return policy.ended_by(w, Sessions.stop_asked(w['session']))


def _questions(data) -> list:
    return [q for q in data['questions'].values() if not records.cancelled(q)]


def note_mark(w) -> None:
    """For a Worker started before marks were kept."""
    identity = w.get('launch_identity') or {}
    if identity and (found := remains.mark(identity.get('pid'), identity.get('started_at'))):
        worker_launch.note_mark(w, found)


# ---------------------------------------------------------------------- one writer per action


def blocked(project, data, w) -> tuple | None:
    """(code, text) while starting `w` could give its action a second writer, or its recovery may not go on now.

    Asked when a launch is claimed and again right before its session is made (launching.begin, run_launch).
    """
    recovered = w.get('recovered_from')
    if recovered and (why := policy.controls(data, w)):
        return why
    if not w.get('action'):
        return None
    for old in data['workers'].values():
        if not policy.came_before(w, old):
            continue
        if why := policy.not_over(old):
            return why
        if not old.get('launch_identity') or not old.get('process_mark') and old['id'] != recovered:
            continue
        if why := policy.left_writing(w, old, proving.prove(project, data, old)):
            return why
    return None


def hold_launch(data, w, why, now=None) -> None:
    """Keep `w` queued: nothing was started. Its coordinator is told once it lasts."""
    now = now or time.time()
    code, text = why
    if worker_launch.hold(w, code, text, now):
        records.event(data, 'worker.launch-held', worker=w['id'], action=w.get('action'), reason=code, evidence=text)
    held = w['writer_hold']
    if code in ('closing', 'plan_replaced'):
        worker_launch.withdraw(w)
        records.event(data, 'worker.launch-withdrawn', worker=w['id'], reason=code)
        records.queue(data, w['coordinator'], f'{w["id"]} was not started: {text}. Its launch is withdrawn; give it up with '
                     f'`agentop relay fox give-up {w["action"]} --learned TEXT`.')
    elif not held['told'] and code in ('not_stopped', 'remains') and now - held['since'] >= policy.TELL_AFTER:
        worker_launch.hold_told(w)
        old = text.partition(' ')[0]
        records.queue(data, w['coordinator'], f'{w["id"]} waits, as {w["action"]} must have one writer: {text}. Relay starts it '
                     f'once that has ended. Look with `agentop relay fox inspect {old}`; it gives the command to use when '
                     'the owner knows it has ended.')


def launch_waits(w, now=None) -> bool:
    """Whether a held launch was looked at just now, so a pass need not look again."""
    held = w.get('writer_hold')
    return bool(held and 0 <= (now or time.time()) - held['at'] < policy.PROOF_EVERY)


# ---------------------------------------------------------------------- the service's pass


def look(project, shared) -> None:
    """Read quota for a recovery which needs another tool, holding no lock. The next pass uses it."""
    mem = memory(shared.discovery.progress(project.name))
    if mem.wanted is None or 0 <= time.time() - mem.evidence_at < policy.EVIDENCE_SECONDS:
        return
    model, = mem.wanted
    preferences = provider_policy.read(project.settings, {})
    exclude = None if preferences.problem else recommend.skipped(preferences, None, model)
    mem.evidence = {} if exclude is None else quota.gather(project, None, exclude)
    mem.evidence_at = time.time()


def advance(project, data, shared, retry) -> None:
    """Under the state lock, after health was recorded: one step for each Worker which needs one.

    `retry(project, data, action)` launches an attempt which did not start again (launching.retry).
    """
    progress = shared.discovery.progress(project.name)
    mem, seen, now = memory(progress), health.memory(progress).found or {}, time.time()
    mem.wanted, marking = None, not 0 <= now - mem.marks_at < 60
    if marking:
        mem.marks_at = now
    for wid in [w['id'] for w in records.open_workers(data, 'fox')]:
        w = data['workers'][wid]
        found = seen.get(wid)
        if found and (found['session'] != w['session'] or abs(now - found['observed_at']) > health.FRESH / 2):
            found = None
        if marking and w.get('launch') == 'started' and 'process_mark' not in w:
            note_mark(w)
        if not policy.needed(w, found):
            continue
        try:
            _step(project, data, w, found, mem, now, retry)
        except (errors.Conflict, OpsError, OSError, ValueError) as exc:
            # The act put the records back, so they are other objects now.
            w = data['workers'][wid]
            if w.get('recovery'):
                _hold(data, w, policy.Hold(_code(exc), str(exc), tell=True), now)


@contextmanager
def _whole(data):
    """An act on the records happens whole or not at all: a refusal half way leaves nothing behind."""
    before = snapshot.copy(dict(data))
    try:
        yield
    except BaseException:
        data.clear()
        data.update(before)
        raise


def _code(exc) -> str:
    return 'budget' if isinstance(exc, budget.AdmissionDenied) else getattr(exc, 'reason', None) or 'refused'


def _step(project, data, w, seen, mem, now, retry):
    _unknown(data, w, seen, now)
    _check_resumed(data, w, now)
    if over := policy.settled(w):
        if w.get('recovery'):
            _withdraw(data, w, *over)
        return
    cause = policy.cause(w, seen)
    if cause == 'agent_ended':
        cause = ended_by(w)
    if w.get('recovery'):
        fits = policy.standing(w, cause, seen)
        if fits == 'limit-over':
            _limit_over(project, data, w, seen, now)
            return
        if fits == 'unclear':
            return
        if fits == 'changed':
            _withdraw(data, w, 'changed', 'what it was planned for no longer holds')
    if not w.get('recovery'):
        if not cause:
            return
        _plan(data, w, cause, seen, now)
    if _held(data, w, policy.forbidden(data, w, automatic(project)), now):
        return
    if w['recovery']['cause'] == 'quota':
        _quota(project, data, w, seen, mem, now)
    elif _may_start(data, w, now):
        if w['recovery']['cause'] == 'agent_ended':
            _replace_ended(project, data, w, mem, now)
        else:
            _relaunch(project, data, w, now, retry)


def _plan(data, w, cause, seen, now):
    evidence = [{k: e[k] for k in ('signal', 'text', 'at')} for e in (seen or {}).get('evidence', ())[:2]]
    if failure := w.get('launch_failure'):
        evidence = [{'signal': 'launch', 'text': f'{failure["message"]}. {failure["why"]}', 'at': failure['at']}]
    done = policy.used(data, w)
    found = w['recovery'] = {'id': uuid.uuid4().hex, 'cause': cause, 'state': 'waiting', 'because': 'spacing', 'text': None,
                             'found_at': now, 'due_at': policy.due_at(done, now), 'evidence': evidence, 'told': []}
    records.event(data, 'worker.recovery-planned', worker=w['id'], action=w['action'], cause=cause, evidence=evidence,
                 due_at=found['due_at'], number=done + 1, limit=policy.LIMIT)


def _held(data, w, hold, now) -> bool:
    """Whether the recovery stops at `hold`, which is recorded if it says something."""
    if hold and hold is not policy.STAY:
        _hold(data, w, hold, now)
    return bool(hold)


def _hold(data, w, hold, now):
    """Say why a recovery does not go on. One event per reason, and one message where someone must decide."""
    found = w['recovery']
    if (found['state'], found['because']) != (hold.state, hold.because):
        records.event(data, f'worker.recovery-{hold.state}', worker=w['id'], action=w['action'], cause=found['cause'],
                     reason=hold.because, evidence=hold.text)
        found['changed_at'] = now
    found.update(state=hold.state, because=hold.because, text=hold.text, checked_at=now)
    if hold.tell and hold.because not in found['told']:
        found['told'].append(hold.because)
        records.queue(data, w['coordinator'], f'Relay does not recover {w["id"]} by itself: {hold.text}. {policy.commands(w)}')


def _withdraw(data, w, because, text):
    found = w.pop('recovery')
    records.event(data, 'worker.recovery-withdrawn', worker=w['id'], action=w['action'], cause=found['cause'], reason=because,
                 evidence=text)


def _over_budget(data, w):
    try:
        budget.admit(data, w)
    except budget.AdmissionDenied as exc:
        return policy.over_budget(str(exc))
    return None


def _allowed(data, w, now) -> bool:
    """The gates a pending recovery waits behind."""
    return not _held(data, w, policy.unanswered(w, _questions(data)) or _over_budget(data, w), now)


def _may_start(data, w, now) -> bool:
    return (not _held(data, w, policy.exhausted(data, w), now) and _allowed(data, w, now)
            and not _held(data, w, policy.spaced(w['recovery'], now), now))


def _finish(data, w, how, now, **fields):
    found = w.pop('recovery')
    evidence = quotes.evidence(found['evidence'])
    w.setdefault('recoveries', []).append({'at': now, 'how': how, 'cause': found['cause'], 'auto': how != 'resumed',
                                           'evidence': evidence, **fields})
    records.event(data, 'worker.recovered', worker=w['id'], action=w['action'], how=how, cause=found['cause'],
                 evidence=evidence, number=policy.used(data, w), limit=policy.LIMIT, **fields)


def _relaunch(project, data, w, now, retry):
    """The same attempt again: the launch gate shows that no agent of it works or can still start."""
    left = None
    if w['launch_failure']['reason'] == 'agent_exited':
        left = proving.exited_left(project, data, w)
    if left:
        _hold(data, w, policy.Hold('remains', left, tell=True), now)
        return
    reason = w['launch_failure']['reason']
    with _whole(data):
        retry(project, data, w['action'])
        _finish(data, w, 'relaunched', now, reason=reason)


def _replace_ended(project, data, w, mem, now):
    found = w['recovery']
    if not policy.again(found, now):
        return
    proof = proving.prove(project, data, w, close=True)
    if not proof.proven:
        _hold(data, w, policy.unproven(found, proof.said(), now), now)
        return
    selection = selecting.replacement(data, w, providers.current(project, data), _evidence(mem, now))
    with _whole(data):
        _replace(project, data, w, 'agent_ended', selection, proof, found['evidence'], now)


def _evidence(mem, now):
    return mem.evidence if mem.evidence is not None and policy.readable(now - mem.evidence_at) else None


# ---------------------------------------------------------------------- a usage limit


def _quota(project, data, w, seen, mem, now):
    """Wait for a known reset, or move to another tool with measured room; ask where neither can be."""
    found = w['recovery']
    if seen and seen['state'] == 'quota_exhausted':
        found.update(until=seen.get('resets_at'), seen_at=seen['observed_at'])
    if _held(data, w, policy.waits_for_limit(data, w, now), now):
        return
    if found['state'] != 'stopping' and not _may_start(data, w, now):
        return
    evidence = _evidence(mem, now)
    if evidence is None or now - mem.evidence_at >= policy.EVIDENCE_SECONDS:
        mem.wanted = (recommend.asked(data, w)['model'],)
    if evidence is None:
        _held(data, w, policy.unread(found), now)
        return
    if policy.looked_elsewhere(found, now):
        return
    try:
        selection = selecting.replacement(data, w, providers.current(project, data), evidence, avoid=w['tool'])
        full = policy.no_room(w, selection)
    except errors.Conflict as exc:
        full = str(exc)
    if full is not None:
        _hold(data, w, policy.nowhere(found, full), now)
        return
    if found['state'] != 'stopping':
        ends = policy.ends(found.get('until'))
        found.update(state='stopping', because='moving', text=f'moving to {selection["tool"]}: {ends}', changed_at=now)
        w['moved_at'] = now
        records.event(data, 'worker.recovery-stopping', worker=w['id'], action=w['action'], cause='quota', to=selection['tool'],
                     evidence=ends)
        store.save(project.name, data)
    if not policy.stop_due(found, now):
        return
    if mark := w.get('process_mark'):
        remains.also(mark, proving.pane_pids(w['session']))
    outcome = control.stop_session(project.name, {'session': w['session'], **w['launch_identity']}, w['tool'])
    proof = proving.prove(project, data, w, close=True)
    if not proof.proven:
        found['checked_at'] = now
        found['text'] = f'it was told to stop ({outcome}), but Relay cannot show that nothing of it could still write: {proof.said()}'
        if policy.stop_told(found, now):
            found['told'].append('unproven')
            records.event(data, 'worker.recovery-held', worker=w['id'], action=w['action'], cause='quota', reason='unproven',
                         evidence=found['text'])
            records.queue(data, w['coordinator'], f'Relay cannot replace {w["id"]} yet: {found["text"]}. {policy.commands(w)}')
        return
    with _whole(data):
        _replace(project, data, w, 'quota', selection, proof, found['evidence'], now)


def _limit_over(project, data, w, seen, now):
    """Its limit has ended: it goes on by itself, or is told to once its input line is idle."""
    found = w['recovery']
    step, given = policy.limit_over(data, w, seen, automatic(project), now)
    if step == 'resumed':
        _finish(data, w, 'resumed', now, by='itself')
        return
    found.setdefault('over_at', now)
    if step == 'hold':
        _hold(data, w, given, now)
    elif step == 'leave':
        records.event(data, 'worker.limit-over', worker=w['id'], action=w['action'], told=False, reason=given)
        records.queue(data, w['coordinator'], f'The usage limit of {w["id"]} has ended and it is idle. Relay did not tell it to go '
                     f'on, as {given}. `agentop relay fox steer {w["action"]} --text TEXT` does, or give it up.')
        w.pop('recovery')
    elif step == 'tell' and _allowed(data, w, now):
        mid = records.queue(data, w['session'], 'Your usage limit has ended. Go on with your assignment where you stopped: check what '
                           'your last step left first, then finish and report as the assignment says.', kind='resume',
                           worker=w['id'], round=len(w['rounds']), plan=w['plan'], after_limit=found.get('seen_at', now))
        records.event(data, 'worker.limit-over', worker=w['id'], action=w['action'], told=True)
        w['resumed'] = {'at': now, 'message': mid}
        _finish(data, w, 'resumed', now, by='relay')


def _check_resumed(data, w, now):
    sent = w.get('resumed')
    if not sent:
        return
    came = policy.told_to_go_on(data['messages'].get(sent['message']) or {}, sent['at'], now)
    if came == 'waiting':
        return
    w.pop('resumed')
    if came == 'stuck':
        records.queue(data, w['coordinator'], f'The usage limit of {w["id"]} has ended, but Relay could not tell it to go on for '
                     f'{policy.STUCK_SECONDS // 60} minutes: its input line is not idle, or a dialog is open, which is for the owner to '
                     f'answer. {policy.commands(w)}')


def _unknown(data, w, seen, now):
    """A state which stays unknown is told once, with what was seen, and changes nothing."""
    step = policy.unknown(w, seen, now)
    if step == 'forget':
        w.pop('unknown_notice')
    elif step == 'tell':
        w['unknown_notice'] = {'at': now, 'detail': seen['detail']}
        records.event(data, 'worker.health', subject=w['id'], state='unknown', detail=seen['detail'], since=seen['since'],
                     sure=seen['sure'], observed_at=seen['observed_at'], evidence=seen['evidence'][:1])
        records.queue(data, w['coordinator'], f'Relay cannot tell whether {w["id"]} goes on: {health.describe(seen)}. '
                     f'{quotes.SEEN}{quotes.quote(seen["evidence"])}. It may well be working; Relay changed nothing and '
                     f'will not repeat this. {policy.commands(w)}', worker=w['id'], round=len(w['rounds']))


# ---------------------------------------------------------------------- one linked replacement


CAUSES = {'agent_ended': 'its agent ended without a report', 'quota': 'its tool reached its usage limit',
          'manual': 'its coordinator had it replaced'}


def _replace(project, data, old, cause, selection, proof, evidence, now, *, statement=None, by=None):
    """In one save: close the ended attempt and record the one which takes over its worktree, brief and history."""
    auto = by is None
    round_, chain = old['rounds'][-1], attempts.lineage_of(data, old)
    budget.admit(data, old)
    round_['sealed'] = engine.seal_round(project, data, old, None, None)
    selection = {**selection, 'why': f'recovery of {old["id"]}: {selection["why"]}'}
    lineage = {'replaces': old['id'], 'generation': len(chain) + 1}
    worker_launch.end(old, clear_error=True)
    old.update(status='replaced', closed_at=now, note=f'Replaced without a report: {CAUSES[cause]}')
    worker, prompt = engine.new_worker(project, data, 'fox', old['brief'], selection, action=old['action'], lineage=lineage,
                                       no_subagents=old.get('no_subagents', False), inherit=old.get('worktree'))
    selecting.record_basis(data, worker, selection.get('basis'))
    old['replaced_by'] = worker['id']
    worker['recovered_from'] = old['id']
    worker_launch.await_end(worker, old['id'], prompt + _handoff(project, data, chain, cause, evidence, now), now)
    for m in list(data['messages'].values()):
        if (m.get('worker') == old['id'] and m['target'] in (old['session'], old['coordinator'])
                and m['state'] not in ('sent', 'dropped')):
            records.supersede_message(data, m, f'{old["id"]} was replaced by {worker["id"]}')
    records.event(data, 'worker.replaced', action=old['action'], plan=old['plan'], worker=old['id'], replacement=worker['id'])
    fields = {'replacement': worker['id'], 'proof': proof.to_dict(), **({'statement': statement, 'by': by} if by else {})}
    if auto:
        _finish(data, old, 'replaced', now, **fields)
        records.queue(data, 'fox', f'{old["id"]} was replaced by {worker["id"]} on {old["action"]}, as {CAUSES[cause]} (automatic '
                     f'recovery {policy.used(data, old)} of {policy.LIMIT}; no push-back). {"; ".join(proof.facts).capitalize()}. {worker["id"]} '
                     'has its brief, instructions and worktree, and checks what is there first. Nothing is needed from you.')
    else:
        old.pop('recovery', None)
        old.setdefault('recoveries', []).append({'at': now, 'how': 'replaced', 'cause': cause, 'auto': False, **fields})
        records.event(data, 'worker.recovered', worker=old['id'], action=old['action'], how='replaced', cause=cause, **fields)
    return worker


def _handoff(project, data, chain, cause, evidence, now):
    old = chain[-1]
    tree = data.get('worktrees', {}).get(old.get('worktree'))
    lines = [(f'\nYou take over from {old["id"]}, which stopped in round {len(old["rounds"])} without reporting it: {CAUSES[cause]}. '
              'This is no judgement of its work, and nobody has checked it. You do not have its conversation.'),
             *(quotes.SEEN + quotes.quote([e]) for e in quotes.evidence(evidence)),
             ('Before anything else, find out what it left: a step may be half done, and one which has an effect outside the '
              'folder may already have happened. Keep its work; do not reset, clean or stash.')]
    if tree:
        lines.append(_existing(tree))
    else:
        lines.append(f'Its edits are in {project.dir} or the repositories there, beside the work of others: look at their Git status.')
    lines.append(f'Its result folder is {project.dir.resolve() / old["artifact"].rpartition("/")[0]}; an unfinished result may be there.')
    for past in chain:
        for item in past['rounds']:
            if item.get('reported_at'):
                lines.append(f'{past["id"]} reported in round {item["round"]}: {item["summary"]} Result: {item.get("artifact") or "none"}.')
    return '\n'.join(lines + attempts.handoff_history(data, chain))


def _existing(tree) -> str:
    """The state of the worktree as the last attempt left it. Read only: no lock taken, nothing cleaned."""
    try:
        head = gitops.git(tree['path'], 'rev-parse', '--short', 'HEAD', timeout=10)
        count = gitops.git(tree['path'], 'rev-list', '--count', f'{tree["base"]}..HEAD', timeout=10)
        changed = gitops.git(tree['path'], '--no-optional-locks', 'status', '--porcelain', timeout=10).splitlines()
        text = (f'The worktree {tree["path"]} is as it left it: at {head}, {count} commits after the base, with '
                + (f'{len(changed)} uncommitted or untracked entries, such as {"; ".join(c.strip() for c in changed[:5])}.' if changed
                   else 'nothing uncommitted.'))
        if (worktrees.admin_dir(tree) / 'index.lock').exists():
            text += ' A Git index.lock was left behind: check that no Git command runs there before you remove it.'
        return text
    except (gitops.GitError, OSError) as exc:
        return f'The worktree {tree["path"]} is as it left it; its state could not be listed ({exc}).'


# ---------------------------------------------------------------------- the manual way


def worker(data, wid):
    w = data['workers'].get(wid)
    if not w or w['coordinator'] != 'fox':
        raise errors.Conflict(f'No Fox Worker {wid}')
    return w


def inspect(project, data, wid) -> dict:
    """What is known of a Worker's end, what is not, and what each choice would do. Changes nothing."""
    w = worker(data, wid)
    proof = proving.prove(project, data, w)
    alive = any(k['code'] == 'agent' for k in proof.running)
    action, choices = w['action'], {}
    if w['status'] == 'open':
        if w['rounds'][-1].get('reported_at'):
            choices['review'] = f'It has a report: judge it with push-back or signoff. `agentop relay status {action} --json`'
        elif w.get('launch') in records.RETRYABLE_LAUNCHES:
            choices['relaunch'] = (attempts.retryable(data, w) or 'Launches the same attempt again, once nothing of the earlier launch '
                                   'can start') + f': `agentop relay fox relaunch {action}`'
        elif alive:
            choices['wait'] = 'Leaves it as it is. Relay goes on watching'
            choices['steer'] = f'Types an instruction once its input line is idle: `agentop relay fox steer {action} --text TEXT`'
            choices['stop'] = (f'Ends its session and what runs in it, and keeps its files: `agentop relay fox stop-worker {wid} '
                               '--reason TEXT`. Recover or give up after that')
        else:
            choices['recover'] = ('Closes it as replaced and starts one linked Worker in the same worktree, with its brief, '
                                  f'instructions and rounds and no push-back: `{policy.recover_command(w, proof)}`')
        choices['give_up'] = (f'Ends it, keeps its files and returns {action} to pending: `agentop relay fox give-up {action} '
                              '--learned TEXT`. The next execute starts without its history')
    elif not proof.proven or not w.get('stopped'):
        choices['confirm_end'] = f'Lets the next Worker of {action} start: `{policy.recover_command(w, proof)}`'
    return {'worker': wid, 'action': action, 'status': w['status'], 'launch': w.get('launch'), 'known': proof.facts,
            'still_running': [k['text'] for k in proof.running], 'cannot_tell': [k['text'] for k in proof.unsure],
            'proven_ended': proof.proven, 'seen': None if proof.proven else proof.token(w), 'recovery': w.get('recovery'),
            'recoveries': w.get('recoveries', []), 'automatic_used': policy.used(data, w), 'automatic_limit': policy.LIMIT, 'choices': choices}


def recover(project, data, wid, *, retry, ended=None, seen=None, tool=None, model=None, evidence=None, by=None) -> dict:
    """Replace a Worker which has ended. Without proof it takes the owner's statement about exactly what was shown."""
    w, now = worker(data, wid), time.time()
    if (ended is None) != (seen is None):
        raise ValueError('--ended goes with the --seen token `agentop relay fox inspect` gives')
    ended = records.text(ended, "the owner's statement") if ended is not None else None
    if w['status'] == 'open':
        if w['rounds'][-1].get('reported_at'):
            raise errors.Conflict(f'{wid} has a report. Judge it: push-back or signoff')
        if w.get('launch') in records.RETRYABLE_LAUNCHES:
            if ended or tool or model:
                raise errors.Conflict(f'{wid} did not start: `agentop relay fox relaunch {w["action"]}` takes no statement and no tool')
            result = retry(project, data, w['action'])
            w.pop('recovery', None)
            return result
        if why := policy.controls(data, w):
            raise errors.Conflict(f'{wid} is not recovered now: {why[1]}')
        if qid := policy.open_question(w, _questions(data)):
            raise errors.Conflict(f'{wid} is not recovered while {qid} about {w["action"]} is open')
        budget.admit(data, w)
        if w.get('launch') not in ('started', 'operator-stopped', 'budget-stopped'):
            raise errors.Conflict(f'{wid} is {w.get("launch")}: it is on its way. Wait, or give it up')
    elif w['status'] == 'replaced' and w.get('stopped') and ended is None:
        raise errors.Conflict(f'{wid} was already replaced by {w["replaced_by"]}')
    proof = proving.prove(project, data, w)
    if why := policy.refusal(w, proof, ended, seen):
        raise errors.Conflict(why)
    if proof.proven:
        closed = proving.prove(project, data, w, close=True)
        if not closed.proven:
            raise errors.Conflict(f'{wid}: {closed.said()}. Inspect it again')
        proof = closed
    statement = None
    if ended is not None:
        statement = {'text': ended, 'by': by, 'at': now, 'seen': seen, 'accepted': [*proof.running, *proof.unsure]}
        w['end_statement'] = statement
        records.event(data, 'worker.end-stated', worker=wid, action=w['action'], statement=ended, by=by, accepted=statement['accepted'])
    if w['status'] != 'open':
        worker_launch.end(w, clear_error=True)
        return {'worker': wid, 'stopped': True, 'next': f'The next Worker of {w["action"]} can start'}
    cause = 'quota' if (w.get('recovery') or {}).get('cause') == 'quota' else 'manual'
    if tool or model:
        selection = selecting.choose(data, tool, model, recommend.asked(data, w)['tier'], evidence,
                                  policy=providers.current(project, data), by=by, no_subagents=w.get('no_subagents'))
    else:
        selection = selecting.replacement(data, w, providers.current(project, data), evidence,
                                          avoid=w['tool'] if cause == 'quota' else None)
    seen_before = (w.get('recovery') or {}).get('evidence', [])
    new = _replace(project, data, w, cause, selection, proof, seen_before, now, statement=statement, by=by or 'outside')
    return {'worker': new['id'], 'replaces': wid, 'round': 1, 'artifact': new['artifact'], 'tool': new['tool'],
            'proven': proof.proven, 'replacement': 'pending: it launches in the next pass'}


def refused(data, wid, exc, by) -> None:
    """Keep a refused manual recovery in the history."""
    records.event(data, 'worker.recovery-refused', worker=wid, action=(data['workers'].get(wid) or {}).get('action'),
                 cause='manual', reason=_code(exc), evidence=str(exc), by=by)


def set_automatic(project, on, *, actor=None) -> None:
    with store.locked(project.name):
        project, data = Projects.find(project.name), store.load(project.name)
        if project.settings.get('auto_recovery', True) is on:
            return
        project.save(settings={**project.settings, 'auto_recovery': on})
        records.event(data, 'recovery.setting-changed', automatic=on, actor_session=actor)
        store.save(project.name, data)


def launch_advice(data, w) -> str | None:
    """What the message about a failed launch says of the automatic retry; None where a person must act."""
    project = Projects.find(w['project'])
    if project is None:
        return None
    return policy.launch_advice(w, automatic(project), policy.used(data, w), attempts.retry_command(w))
