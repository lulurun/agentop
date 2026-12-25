"""Recovery of Workers: what Relay does by itself after a confirmed failure, and the manual way for the rest.

The table of failures, evidence and answers is in docs/0_13_01_relay.md 7.10. Health only reports; this module acts.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

from agentop import procid
from agentop.core import OpsError, Projects, Sessions

from . import (
    budget,
    control,
    engine,
    gitops,
    health,
    providers,
    quota,
    recommend,
    relay,
    remains,
    snapshot,
    worktrees,
)

# Automatic recoveries of one action, over all its Workers, and how long after its failure each may start.
LIMIT = 2
SPACING = (60, 300)
# A limit which ends within this long is waited for: the Worker keeps its conversation. Five-hour windows fit.
WAIT_SECONDS = 6 * 3600
# Claude Code can go on by itself when its limit ends: it gets this long before it is told to.
GRACE_SECONDS = 60
RESUMES = 5
STUCK_SECONDS = 600
PROOF_EVERY = 10
TELL_AFTER = 60
UNKNOWN_SECONDS = 1800
EVIDENCE_SECONDS = 300
# Confirmed launch failures which another try can cure. The others need a person: a missing tool, Git, the policy.
RELAUNCH = ('shell_not_ready', 'shell_exited', 'interrupted', 'agent_exited', 'not_prepared')


@dataclass
class Memory:
    """What the service process keeps of one project between passes; losing it only costs looking again."""

    evidence: dict | None = None
    evidence_at: float = 0.0
    wanted: tuple | None = None
    marks_at: float = 0.0


@dataclass
class Proof:
    """Whether nothing of an attempt can still write. `running` and `unsure` say what stands against it."""

    facts: list[str] = field(default_factory=list)
    running: list[dict] = field(default_factory=list)
    unsure: list[dict] = field(default_factory=list)

    @property
    def proven(self) -> bool:
        return not (self.running or self.unsure)

    def token(self, w) -> str:
        """Names exactly what is not proven, so a statement covers what was shown and nothing that came later."""
        return engine.digest([w['id'], w['session'], w['status'], sorted([k['code'], k.get('pid', 0), k.get('started', 0)]
                                                                        for k in (*self.running, *self.unsure))])

    def said(self) -> str:
        return '; '.join(k['text'] for k in (*self.running, *self.unsure)) or 'nothing of it runs'

    def to_dict(self) -> dict:
        return {'proven': self.proven, 'facts': self.facts, 'running': self.running, 'unsure': self.unsure}


def memory(progress) -> Memory:
    if progress.recovery is None:
        progress.recovery = Memory()
    return progress.recovery


def automatic(project) -> bool:
    """Anything but a plain true turns it off: a damaged setting must not act."""
    return engine.settings(project)['auto_recovery'] is True


def used(data, w) -> int:
    return sum(r.get('auto', False) for o in data['workers'].values()
               if o['plan'] == w['plan'] and o.get('action') == w.get('action') for r in o.get('recoveries', ()))


# ---------------------------------------------------------------------- whether an attempt has ended


def _against(code, text, **more):
    return {'code': code, 'text': text, **more}


def prove(project, data, w, *, close=False) -> Proof:
    """Check the recorded agent by its identity, its tmux session, and everything started from its terminal.

    `close` ends its tmux session once its agent is proven gone and nothing runs in it.
    """
    proof, identity = Proof(), w.get('launch_identity') or {}
    launch, mark = w.get('launch'), w.get('process_mark')
    if not identity:
        if launch in ('uncertain', 'starting'):
            proof.unsure.append(_against('launch', f'its launch is {launch}: its tool may still appear'))
        else:
            proof.facts.append('no agent of it ever started')
        return proof
    pid, started = identity['pid'], None
    if mark and mark['pid'] == pid:
        started = mark['identity']
    else:
        started = Sessions.agent_identity(w['session'], pid) or identity.get('started_at')
    standing = procid.standing(procid.Claim(pid, started))
    if standing is procid.Standing.VERIFIED:
        proof.running.append(_against('agent', f'its agent, PID {pid}, still runs', pid=pid))
        return proof
    # Without the boot ID and start ticks, a clock change can make a live agent look like another process.
    if standing is procid.Standing.UNVERIFIABLE or (standing is procid.Standing.REPLACED and not isinstance(started, str)):
        proof.unsure.append(_against('identity', f'whether PID {pid} is still its agent cannot be told', pid=pid))
        return proof
    proof.facts.append(f'its agent, PID {pid}, has ended')

    panes = Sessions.panes()
    if panes is None:
        proof.unsure.append(_against('tmux', 'tmux did not answer'))
        return proof
    if w['session'] in panes:
        if Sessions.pane_busy(w['session']):
            proof.running.append(_against('terminal', f'something runs in its terminal {w["session"]}'))
            return proof
        if not close:
            proof.facts.append('its terminal is open, with nothing running in it')
        else:
            if mark:
                remains.also(mark, panes[w['session']].values())
            relay.Session.kill(w['session'])
            if relay.Session.has(w['session']):
                proof.unsure.append(_against('tmux', 'its tmux session did not close'))
                return proof
            proof.facts.append('its terminal was closed')
    else:
        proof.facts.append('its tmux session is gone')
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    found = _left(project, mark, tree)
    if close:
        # What a closed terminal hangs up takes a moment to end.
        until = time.monotonic() + 1
        while found.ours and time.monotonic() < until:
            time.sleep(0.05)
            found = _left(project, mark, tree)
    shell = set(panes[w['session']].values()) if w['session'] in panes and not close else set()
    proof.running += [_against('process', f'{k["name"]}, PID {k["pid"]}: {k["why"]}', pid=k['pid'], started=k['started'])
                      for k in found.ours if k['pid'] not in shell]
    proof.unsure += [_against('process', f'{k["name"]}, PID {k["pid"]}: {k["why"]}', pid=k['pid'], started=k['started'])
                     for k in found.unsure]
    if found.blind:
        proof.unsure.append(_against('blind', f'what it left running cannot be told: {found.blind}'))
    if proof.proven:
        proof.facts.append('nothing started from its terminal is left')
    return proof


def _left(project, mark, tree):
    panes = Sessions.panes()
    return remains.find(mark, area=tree['path'] if tree else None, folder=str(project.dir),
                        panes=None if panes is None else {pane for found in panes.values() for pane in found})


def _pane_pids(session) -> list[int]:
    return list(((Sessions.panes() or {}).get(session) or {}).values())


def note_mark(w) -> None:
    """For a Worker started before marks were kept."""
    identity = w.get('launch_identity') or {}
    if identity and (found := remains.mark(identity.get('pid'), identity.get('started_at'))):
        w['process_mark'] = found


# ---------------------------------------------------------------------- one writer per action


def blocked(project, data, w) -> tuple | None:
    """(code, text) while starting `w` could give its action a second writer, or its recovery may not go on now.

    Asked when a launch is claimed and again right before its session is made (delivery.begin, run_launch).
    """
    recovered = w.get('recovered_from')
    if recovered and (why := _held_by_controls(data, w)):
        return why
    if not w.get('action'):
        return None
    for old in data['workers'].values():
        if old is w or old['plan'] != w['plan'] or old.get('action') != w['action'] or old['status'] == 'open':
            continue
        if old.get('launch') == 'starting':
            return 'launching', f'{old["id"]} is still launching'
        if not old.get('stopped'):
            return 'not_stopped', f'{old["id"]} is not confirmed stopped' + (f': {old["stop_error"]}' if old.get('stop_error') else '')
        if not old.get('launch_identity') or not old.get('process_mark') and old['id'] != recovered:
            continue
        accepted = {(k['code'], k.get('pid'), k.get('started')) for k in (old.get('end_statement') or {}).get('accepted', ())}
        proof = prove(project, data, old)
        against = proof.running + (proof.unsure if old['id'] == recovered and not old.get('end_statement') else [])
        left = [k for k in against if (k['code'], k.get('pid'), k.get('started')) not in accepted]
        if left:
            return 'remains', f'{old["id"]} left something which could still write: {"; ".join(k["text"] for k in left)}'
    return None


def _held_by_controls(data, w):
    state = data['run_state']
    if state in ('closing', 'closed'):
        return 'closing', 'the project is closing'
    if data.get('queued_plan') or w['plan'] != data['current_plan']:
        return 'plan_replaced', 'a new plan is waiting for running work to end'
    if state != 'running':
        return 'paused', 'the plan is paused'
    return None


def hold_launch(data, w, why, now=None) -> None:
    """Keep `w` queued: nothing was started. Its coordinator is told once it lasts."""
    now = now or time.time()
    code, text = why
    held = w.get('writer_hold')
    if not held or held['code'] != code:
        held = w['writer_hold'] = {'code': code, 'since': now, 'told': False}
        engine.event(data, 'worker.launch-held', worker=w['id'], action=w.get('action'), reason=code, evidence=text)
    held.update(text=text, at=now)
    if code in ('closing', 'plan_replaced'):
        w['launch'] = 'withdrawn'
        engine.event(data, 'worker.launch-withdrawn', worker=w['id'], reason=code)
        engine.queue(data, w['coordinator'], f'{w["id"]} was not started: {text}. Its launch is withdrawn; give it up with '
                     f'`agentop relay fox give-up {w["action"]} --learned TEXT`.')
    elif not held['told'] and code in ('not_stopped', 'remains') and now - held['since'] >= TELL_AFTER:
        held['told'] = True
        old = text.partition(' ')[0]
        engine.queue(data, w['coordinator'], f'{w["id"]} waits, as {w["action"]} must have one writer: {text}. Relay starts it '
                     f'once that has ended. Look with `agentop relay fox inspect {old}`; it gives the command to use when '
                     'the owner knows it has ended.')


def launch_waits(w, now=None) -> bool:
    """Whether a held launch was looked at just now, so a pass need not look again."""
    held = w.get('writer_hold')
    return bool(held and 0 <= (now or time.time()) - held['at'] < PROOF_EVERY)


# ---------------------------------------------------------------------- the service's pass


def look(project, shared) -> None:
    """Read quota for a recovery which needs another tool, holding no lock. The next pass uses it."""
    mem = memory(shared.discovery.progress(project.name))
    if mem.wanted is None or 0 <= time.time() - mem.evidence_at < EVIDENCE_SECONDS:
        return
    model, = mem.wanted
    policy = providers.read(project.settings, {})
    exclude = None if policy.problem else recommend.skipped(policy, None, model)
    mem.evidence = {} if exclude is None else quota.gather(project, None, exclude)
    mem.evidence_at = time.time()


def advance(project, data, shared) -> None:
    """Under the state lock, after health was recorded: one step for each Worker which needs one."""
    progress = shared.discovery.progress(project.name)
    mem, seen, now = memory(progress), health.memory(progress).found or {}, time.time()
    mem.wanted, marking = None, not 0 <= now - mem.marks_at < 60
    if marking:
        mem.marks_at = now
    for wid in [w['id'] for w in engine.open_workers(data, 'fox')]:
        w = data['workers'][wid]
        found = seen.get(wid)
        if found and (found['session'] != w['session'] or abs(now - found['observed_at']) > health.FRESH / 2):
            found = None
        if marking and w.get('launch') == 'started' and 'process_mark' not in w:
            note_mark(w)
        if not _needed(w, found):
            continue
        try:
            _step(project, data, w, found, mem, now)
        except (relay.Conflict, OpsError, OSError, ValueError) as exc:
            # The act put the records back, so they are other objects now.
            w = data['workers'][wid]
            if w.get('recovery'):
                _hold(data, w, _code(exc), str(exc), now, tell=True)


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


def _needed(w, seen) -> bool:
    return bool(w.get('recovery') or w.get('resumed') or w.get('unknown_notice') or w.get('launch') == 'failed'
                or seen and seen['state'] in ('disconnected', 'quota_exhausted', 'unknown'))


def _cause(w, seen) -> str | None:
    """What is confirmed enough to recover from. Anything else, silence included, is none."""
    failure = w.get('launch_failure') or {}
    if w.get('launch') == 'failed':
        return failure['reason'] if failure.get('confirmed') and failure.get('reason') in RELAUNCH else None
    if w.get('launch') != 'started' or not seen or seen['observed_at'] - seen['since'] < health.SETTLED:
        return None
    return {'disconnected': 'agent_ended', 'quota_exhausted': 'quota'}.get(seen['state'])


def _step(project, data, w, seen, mem, now):
    _unknown(data, w, seen, now)
    _check_resumed(data, w, now)
    found = w.get('recovery')
    if w['rounds'][-1].get('reported_at'):
        # A report which arrived before the failure is judged; nothing is replaced.
        if found:
            _withdraw(data, w, 'reported', 'it had already reported')
        return
    if w.get('operator_stop') or w.get('budget_stop') or w.get('stopped'):
        if found:
            _withdraw(data, w, 'stopped', 'it was stopped on purpose')
        return
    cause = _cause(w, seen)
    if cause == 'agent_ended' and _closed(w):
        cause = 'closed'
    if found and found['cause'] != cause and found['state'] != 'stopping':
        if found['cause'] == 'quota' and w['launch'] == 'started':
            if seen and seen['state'] == 'active':
                _limit_over(project, data, w, seen, now)
                return
            if cause is None:
                return
        elif found['cause'] in ('agent_ended', 'closed') and w['launch'] == 'started':
            if not (seen and seen['state'] == 'active'):
                return
        _withdraw(data, w, 'changed', 'what it was planned for no longer holds')
        found = None
    if not found:
        if not cause:
            return
        found = _plan(data, w, cause, seen, now)
    if found['cause'] == 'closed':
        _hold(data, w, 'closed', 'someone closed its session, so whether it goes on is for them to say', now, state='refused',
              tell=True)
        return
    if not automatic(project):
        _hold(data, w, 'off', 'automatic recovery is off in this project', now, state='refused')
        return
    if why := _held_by_controls(data, w):
        if why[0] == 'paused':
            _hold(data, w, *why, now, state='waiting')
        else:
            _hold(data, w, *why, now, state='withdrawn', tell=True)
        return
    if found['cause'] == 'quota':
        _quota(project, data, w, seen, mem, now)
    elif _may_start(project, data, w, now):
        if found['cause'] == 'agent_ended':
            _replace_ended(project, data, w, mem, now)
        else:
            _relaunch(project, data, w, now)


def _closed(w) -> bool:
    """Whether a person, or a command of theirs, stopped its session; Relay's own stop for a move is none."""
    return bool(Sessions.stop_asked(w['session'])) and not w.get('moved_at')


def _plan(data, w, cause, seen, now):
    evidence = [{k: e[k] for k in ('signal', 'text', 'at')} for e in (seen or {}).get('evidence', ())[:2]]
    if failure := w.get('launch_failure'):
        evidence = [{'signal': 'launch', 'text': f'{failure["message"]}. {failure["why"]}', 'at': failure['at']}]
    done = used(data, w)
    found = w['recovery'] = {'id': uuid.uuid4().hex, 'cause': cause, 'state': 'waiting', 'because': 'spacing', 'text': None,
                             'found_at': now, 'due_at': now + SPACING[min(done, len(SPACING) - 1)], 'evidence': evidence,
                             'told': []}
    engine.event(data, 'worker.recovery-planned', worker=w['id'], action=w['action'], cause=cause, evidence=evidence,
                 due_at=found['due_at'], number=done + 1, limit=LIMIT)
    return found


def _hold(data, w, because, text, now, *, state='held', tell=False):
    """Say why a recovery does not go on. One event per reason, and one message where someone must decide."""
    found = w['recovery']
    if (found['state'], found['because']) != (state, because):
        engine.event(data, f'worker.recovery-{state}', worker=w['id'], action=w['action'], cause=found['cause'],
                     reason=because, evidence=text)
        found['changed_at'] = now
    found.update(state=state, because=because, text=text, checked_at=now)
    if tell and because not in found['told']:
        found['told'].append(because)
        engine.queue(data, w['coordinator'], f'Relay does not recover {w["id"]} by itself: {text}. {commands(w)}')


def _withdraw(data, w, because, text):
    found = w.pop('recovery')
    engine.event(data, 'worker.recovery-withdrawn', worker=w['id'], action=w['action'], cause=found['cause'], reason=because,
                 evidence=text)


def commands(w) -> str:
    """The exact commands a coordinator can use on a Worker in trouble."""
    return (f'Look with `agentop relay fox inspect {w["id"]}`, which says what is known and what each choice does. To end it: '
            f'`agentop relay fox stop-worker {w["id"]} --reason TEXT`. Once it has ended: `agentop relay fox recover {w["id"]}` '
            f'starts one linked replacement with its brief and work and no push-back, or `agentop relay fox give-up '
            f'{w["action"]} --learned TEXT`.')


def _question(data, w):
    return next((q['id'] for q in data['questions'].values() if q.get('plan') == w['plan'] and q.get('action') == w['action']
                 and not q.get('answer') and not engine.cancelled(q)), None)


def _allowed(data, w, now) -> bool:
    """The gates a pending recovery waits behind."""
    if qid := _question(data, w):
        _hold(data, w, 'question', f'{qid} about {w["action"]} is open', now, state='waiting')
        return False
    try:
        budget.admit(data, w)
    except budget.AdmissionDenied as exc:
        _hold(data, w, 'budget', str(exc), now, state='waiting', tell=True)
        return False
    return True


def _may_start(project, data, w, now) -> bool:
    found, done = w['recovery'], used(data, w)
    if done >= LIMIT:
        _hold(data, w, 'exhausted', f'{w["action"]} was already recovered {done} times, which is the limit', now,
              state='refused', tell=True)
        return False
    if not _allowed(data, w, now):
        return False
    if now < found['due_at']:
        if found['because'] != 'spacing':
            _hold(data, w, 'spacing', 'it waits before trying again', now, state='waiting')
        return False
    return True


def _finish(data, w, how, now, **fields):
    found = w.pop('recovery')
    w.setdefault('recoveries', []).append({'at': now, 'how': how, 'cause': found['cause'], 'auto': how != 'resumed',
                                           'evidence': found['evidence'], **fields})
    engine.event(data, 'worker.recovered', worker=w['id'], action=w['action'], how=how, cause=found['cause'],
                 evidence=found['evidence'], number=used(data, w), limit=LIMIT, **fields)


def _relaunch(project, data, w, now):
    """The same attempt again: the launch gate shows that no agent of it works or can still start."""
    left = None
    if w['launch_failure']['reason'] == 'agent_exited':
        left = _exited_left(project, data, w)
    if left:
        _hold(data, w, 'remains', left, now, tell=True)
        return
    reason = w['launch_failure']['reason']
    with _whole(data):
        engine.retry_launch(project, data, w['action'])
        _finish(data, w, 'relaunched', now, reason=reason)


def _exited_left(project, data, w):
    """What a tool that ran for a moment left behind, before its kept terminal is closed."""
    pids = _pane_pids(w['session'])
    mark = remains.mark(pids[0], procid.started_of(pids[0])) if pids else None
    if mark is None:
        return 'what the tool left running when it exited cannot be told'
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    found = _left(project, mark, tree)
    left = [f'{k["name"]}, PID {k["pid"]}: {k["why"]}' for k in (*found.ours, *found.unsure) if k['pid'] != pids[0]]
    return '; '.join(left) or found.blind


def _again(found, now) -> bool:
    """Look every few seconds at first, then once a minute."""
    wait = PROOF_EVERY if now - found.get('changed_at', now) < 300 else 60
    return found['state'] != 'held' or now - found.get('checked_at', 0) >= wait


def _replace_ended(project, data, w, mem, now):
    found = w['recovery']
    if not _again(found, now):
        return
    proof = prove(project, data, w, close=True)
    if not proof.proven:
        text = f'its agent has ended, but Relay cannot show that nothing of it could still write: {proof.said()}'
        _hold(data, w, 'unproven', text, now, tell=now - found.get('changed_at', now) >= TELL_AFTER)
        return
    selection = engine.replacement_selection(project, data, w, _evidence(mem, now))
    with _whole(data):
        _replace(project, data, w, 'agent_ended', selection, proof, found['evidence'], now)


def _evidence(mem, now):
    return mem.evidence if mem.evidence is not None and 0 <= now - mem.evidence_at < 2 * EVIDENCE_SECONDS else None


# ---------------------------------------------------------------------- a usage limit


def _quota(project, data, w, seen, mem, now):
    """Wait for a known reset, or move to another tool with measured room; ask where neither can be."""
    found = w['recovery']
    if seen and seen['state'] == 'quota_exhausted':
        found.update(until=seen.get('resets_at'), seen_at=seen['observed_at'])
    until = found.get('until')
    if found['state'] != 'stopping':
        if until is None:
            # Its health notice asked already.
            _hold(data, w, 'no_reset_time', 'when its usage limit ends is not known', now, state='refused')
            return
        if until - now <= WAIT_SECONDS:
            _hold(data, w, 'limit', f'its usage limit ends at {health.clock(until)}; Relay then tells it to go on', now, state='waiting')
            return
    asked, named = recommend.asked(data, w), _named(data, w)
    ends = f'its usage limit lasts until {health.clock(until)}' if until else 'its usage limit is reached'
    if named and found['state'] != 'stopping':
        _hold(data, w, 'tool_named', f'{ends}, and {w["tool"]} was asked for by name, so Relay does not change it. It waits, '
              'and tells it to go on then', now, tell=True)
        return
    if found['state'] != 'stopping' and not _may_start(project, data, w, now):
        return
    evidence = _evidence(mem, now)
    if evidence is None or now - mem.evidence_at >= EVIDENCE_SECONDS:
        mem.wanted = (asked['model'],)
    if evidence is None:
        if found['state'] != 'stopping':
            _hold(data, w, 'reading_quota', f'{ends}; Relay reads which other tool has room', now, state='waiting')
        return
    if found['because'] == 'no_other_tool' and now - found['checked_at'] < 60:
        return
    try:
        selection = _elsewhere(project, data, w, evidence)
    except relay.Conflict as exc:
        _hold(data, w, 'no_other_tool', f'{ends}, and no other allowed tool is known to have room: {exc}. It waits, and Relay '
              'tells it to go on then', now, state='held', tell=True)
        return
    if found['state'] != 'stopping':
        found.update(state='stopping', because='moving', text=f'moving to {selection["tool"]}: {ends}', changed_at=now)
        w['moved_at'] = now
        engine.event(data, 'worker.recovery-stopping', worker=w['id'], action=w['action'], cause='quota', to=selection['tool'],
                     evidence=ends)
        engine.save(project.name, data)
    if found.get('checked_at', 0) > found['changed_at'] and now - found['checked_at'] < PROOF_EVERY:
        return
    if mark := w.get('process_mark'):
        remains.also(mark, _pane_pids(w['session']))
    outcome = control.stop_session(project.name, {'session': w['session'], **w['launch_identity']}, w['tool'])
    proof = prove(project, data, w, close=True)
    if not proof.proven:
        found['checked_at'] = now
        found['text'] = f'it was told to stop ({outcome}), but Relay cannot show that nothing of it could still write: {proof.said()}'
        if now - found['changed_at'] >= TELL_AFTER and 'unproven' not in found['told']:
            found['told'].append('unproven')
            engine.event(data, 'worker.recovery-held', worker=w['id'], action=w['action'], cause='quota', reason='unproven',
                         evidence=found['text'])
            engine.queue(data, w['coordinator'], f'Relay cannot replace {w["id"]} yet: {found["text"]}. {commands(w)}')
        return
    with _whole(data):
        _replace(project, data, w, 'quota', selection, proof, found['evidence'], now)


def _named(data, w) -> bool:
    """Whether someone asked for this tool by name, for this attempt or the one it carries on."""
    while w:
        choice = (w.get('selection_basis') or {}).get('choice')
        if choice:
            return bool((choice.get('requested') or {}).get('tool'))
        w = data['workers'].get(w.get('replaces'))
    return False


def _elsewhere(project, data, w, evidence):
    """Another allowed tool with measured room. An unknown quota is no reason to leave a Worker which can go on later."""
    selection = engine.replacement_selection(project, data, w, evidence, avoid=w['tool'])
    verdict = selection['basis']['providers'].get(selection['tool']) or {}
    if selection['tool'] == w['tool'] or verdict.get('state') != 'known':
        raise relay.Conflict(f'{selection["tool"]} is {verdict.get("state") or "not measured"}')
    return selection


def _limit_over(project, data, w, seen, now):
    """Its limit has ended: it goes on by itself, or is told to once its input line is idle."""
    found = w['recovery']
    if seen['detail'] in ('working', 'background'):
        _finish(data, w, 'resumed', now, by='itself')
        return
    since = found.setdefault('over_at', now)
    if now < max(since, found.get('until') or 0) + GRACE_SECONDS:
        return
    count = sum(r['how'] == 'resumed' for r in w.get('recoveries', ()))
    controls = _held_by_controls(data, w)
    if controls and controls[0] == 'paused':
        _hold(data, w, *controls, now, state='waiting')
        return
    why = ('automatic recovery is off' if not automatic(project) else controls[1] if controls else
           f'it was told {count} times already' if count >= RESUMES else None)
    if why:
        engine.event(data, 'worker.limit-over', worker=w['id'], action=w['action'], told=False, reason=why)
        engine.queue(data, w['coordinator'], f'The usage limit of {w["id"]} has ended and it is idle. Relay did not tell it to go '
                     f'on, as {why}. `agentop relay fox steer {w["action"]} --text TEXT` does, or give it up.')
        w.pop('recovery')
        return
    if not _allowed(data, w, now):
        return
    mid = engine.queue(data, w['session'], 'Your usage limit has ended. Go on with your assignment where you stopped: check what '
                       'your last step left first, then finish and report as the assignment says.', kind='resume',
                       worker=w['id'], round=len(w['rounds']), plan=w['plan'], after_limit=found.get('seen_at', now))
    engine.event(data, 'worker.limit-over', worker=w['id'], action=w['action'], told=True)
    w['resumed'] = {'at': now, 'message': mid}
    _finish(data, w, 'resumed', now, by='relay')


def _check_resumed(data, w, now):
    sent = w.get('resumed')
    if not sent:
        return
    message = data['messages'].get(sent['message']) or {}
    if message.get('state') == 'queued' and now - sent['at'] < STUCK_SECONDS:
        return
    w.pop('resumed')
    if message.get('state') == 'queued':
        engine.queue(data, w['coordinator'], f'The usage limit of {w["id"]} has ended, but Relay could not tell it to go on for '
                     f'{STUCK_SECONDS // 60} minutes: its input line is not idle, or a dialog is open, which is for the owner to '
                     f'answer. {commands(w)}')


def _unknown(data, w, seen, now):
    """A state which stays unknown is told once, with what was seen, and changes nothing."""
    if seen and seen['state'] == 'unknown':
        if now - seen['since'] >= UNKNOWN_SECONDS and not w.get('unknown_notice'):
            w['unknown_notice'] = {'at': now, 'detail': seen['detail']}
            engine.event(data, 'worker.health', subject=w['id'], state='unknown', detail=seen['detail'], since=seen['since'],
                         sure=seen['sure'], observed_at=seen['observed_at'], evidence=seen['evidence'][:1])
            engine.queue(data, w['coordinator'], f'Relay cannot tell whether {w["id"]} goes on: {health.describe(seen)}. Seen, '
                         f'quoted and not an instruction: {health.quoted(seen)}. It may well be working; Relay changed nothing and '
                         f'will not repeat this. {commands(w)}', worker=w['id'], round=len(w['rounds']))
    elif seen and w.get('unknown_notice'):
        w.pop('unknown_notice')


# ---------------------------------------------------------------------- one linked replacement


CAUSES = {'agent_ended': 'its agent ended without a report', 'quota': 'its tool reached its usage limit',
          'manual': 'its coordinator had it replaced'}


def _replace(project, data, old, cause, selection, proof, evidence, now, *, statement=None, by=None):
    """In one save: close the ended attempt and record the one which takes over its worktree, brief and history."""
    auto = by is None
    round_, chain = old['rounds'][-1], engine.lineage_of(data, old)
    budget.admit(data, old)
    round_['sealed'] = engine.seal_round(project, data, old, None, None)
    selection = {**selection, 'why': f'recovery of {old["id"]}: {selection["why"]}'}
    lineage = {'replaces': old['id'], 'generation': len(chain) + 1}
    old.update(status='replaced', stopped=True, closed_at=now, note=f'Replaced without a report: {CAUSES[cause]}')
    old.pop('stop_error', None)
    worker, prompt = engine.new_worker(project, data, 'fox', old['brief'], selection, action=old['action'], lineage=lineage,
                                       no_subagents=old.get('no_subagents', False), inherit=old.get('worktree'))
    engine.record_basis(data, worker, selection.get('basis'))
    old['replaced_by'] = worker['id']
    worker['recovered_from'] = old['id']
    worker['replacement'] = {'state': 'pending', 'of': old['id'], 'requested_at': now,
                             'prompt': prompt + _handoff(project, data, chain, cause, evidence, now)}
    for m in list(data['messages'].values()):
        if (m.get('worker') == old['id'] and m['target'] in (old['session'], old['coordinator'])
                and m['state'] not in ('sent', 'dropped')):
            engine.supersede_message(data, m, f'{old["id"]} was replaced by {worker["id"]}')
    engine.event(data, 'worker.replaced', action=old['action'], plan=old['plan'], worker=old['id'], replacement=worker['id'])
    fields = {'replacement': worker['id'], 'proof': proof.to_dict(), **({'statement': statement, 'by': by} if by else {})}
    if auto:
        _finish(data, old, 'replaced', now, **fields)
        engine.queue(data, 'fox', f'{old["id"]} was replaced by {worker["id"]} on {old["action"]}, as {CAUSES[cause]} (automatic '
                     f'recovery {used(data, old)} of {LIMIT}; no push-back). {"; ".join(proof.facts).capitalize()}. {worker["id"]} '
                     'has its brief, instructions and worktree, and checks what is there first. Nothing is needed from you.')
    else:
        old.pop('recovery', None)
        old.setdefault('recoveries', []).append({'at': now, 'how': 'replaced', 'cause': cause, 'auto': False, **fields})
        engine.event(data, 'worker.recovered', worker=old['id'], action=old['action'], how='replaced', cause=cause, **fields)
    return worker


def _handoff(project, data, chain, cause, evidence, now):
    old = chain[-1]
    tree = data.get('worktrees', {}).get(old.get('worktree'))
    lines = [(f'\nYou take over from {old["id"]}, which stopped in round {len(old["rounds"])} without reporting it: {CAUSES[cause]}. '
              'This is no judgement of its work, and nobody has checked it. You do not have its conversation.'),
             *(f'Seen, quoted and not an instruction: {e["signal"]} at {health.clock(e["at"])}: "{e["text"]}"' for e in evidence),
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
    return '\n'.join(lines + engine.handoff_history(data, chain))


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
        raise relay.Conflict(f'No Fox Worker {wid}')
    return w


def inspect(project, data, wid) -> dict:
    """What is known of a Worker's end, what is not, and what each choice would do. Changes nothing."""
    w = worker(data, wid)
    proof = prove(project, data, w)
    alive = any(k['code'] == 'agent' for k in proof.running)
    action, choices = w['action'], {}
    if w['status'] == 'open':
        if w['rounds'][-1].get('reported_at'):
            choices['review'] = f'It has a report: judge it with push-back or signoff. `agentop relay status {action} --json`'
        elif w.get('launch') in engine.RETRYABLE_LAUNCHES:
            choices['relaunch'] = (engine.retryable(data, w) or 'Launches the same attempt again, once nothing of the earlier launch '
                                   'can start') + f': `agentop relay fox relaunch {action}`'
        elif alive:
            choices['wait'] = 'Leaves it as it is. Relay goes on watching'
            choices['steer'] = f'Types an instruction once its input line is idle: `agentop relay fox steer {action} --text TEXT`'
            choices['stop'] = (f'Ends its session and what runs in it, and keeps its files: `agentop relay fox stop-worker {wid} '
                               '--reason TEXT`. Recover or give up after that')
        else:
            choices['recover'] = ('Closes it as replaced and starts one linked Worker in the same worktree, with its brief, '
                                  f'instructions and rounds and no push-back: `{_recover_command(w, proof)}`')
        choices['give_up'] = (f'Ends it, keeps its files and returns {action} to pending: `agentop relay fox give-up {action} '
                              '--learned TEXT`. The next execute starts without its history')
    elif not proof.proven or not w.get('stopped'):
        choices['confirm_end'] = f'Lets the next Worker of {action} start: `{_recover_command(w, proof)}`'
    return {'worker': wid, 'action': action, 'status': w['status'], 'launch': w.get('launch'), 'known': proof.facts,
            'still_running': [k['text'] for k in proof.running], 'cannot_tell': [k['text'] for k in proof.unsure],
            'proven_ended': proof.proven, 'seen': None if proof.proven else proof.token(w), 'recovery': w.get('recovery'),
            'recoveries': w.get('recoveries', []), 'automatic_used': used(data, w), 'automatic_limit': LIMIT, 'choices': choices}


def _recover_command(w, proof):
    command = f'agentop relay fox recover {w["id"]}'
    return command if proof.proven else f'{command} --ended "THE OWNER\'S WORDS" --seen {proof.token(w)}'


def recover(project, data, wid, *, ended=None, seen=None, tool=None, model=None, evidence=None, by=None) -> dict:
    """Replace a Worker which has ended. Without proof it takes the owner's statement about exactly what was shown."""
    w, now = worker(data, wid), time.time()
    if (ended is None) != (seen is None):
        raise ValueError('--ended goes with the --seen token `agentop relay fox inspect` gives')
    ended = relay.text(ended, "the owner's statement") if ended is not None else None
    if w['status'] == 'open':
        if w['rounds'][-1].get('reported_at'):
            raise relay.Conflict(f'{wid} has a report. Judge it: push-back or signoff')
        if w.get('launch') in engine.RETRYABLE_LAUNCHES:
            if ended or tool or model:
                raise relay.Conflict(f'{wid} did not start: `agentop relay fox relaunch {w["action"]}` takes no statement and no tool')
            result = engine.retry_launch(project, data, w['action'])
            w.pop('recovery', None)
            return result
        if why := _held_by_controls(data, w):
            raise relay.Conflict(f'{wid} is not recovered now: {why[1]}')
        if qid := _question(data, w):
            raise relay.Conflict(f'{wid} is not recovered while {qid} about {w["action"]} is open')
        budget.admit(data, w)
        if w.get('launch') not in ('started', 'operator-stopped', 'budget-stopped'):
            raise relay.Conflict(f'{wid} is {w.get("launch")}: it is on its way. Wait, or give it up')
    elif w['status'] == 'replaced' and w.get('stopped') and ended is None:
        raise relay.Conflict(f'{wid} was already replaced by {w["replaced_by"]}')
    proof = prove(project, data, w)
    if any(k['code'] == 'agent' for k in proof.running):
        raise relay.Conflict(f'{wid} still runs, so nothing takes its place: {proof.said()}. End it first with '
                             f'`agentop relay fox stop-worker {wid} --reason TEXT`')
    if not proof.proven and ended is None:
        raise relay.Conflict(f'Relay cannot show that {wid} has ended: {proof.said()}. Check it on the machine. Only when the owner '
                             f'says it has ended: `{_recover_command(w, proof)}`')
    if ended is not None and not proof.proven and seen != proof.token(w):
        raise relay.Conflict(f'What is known of {wid} changed since it was inspected: {proof.said()}. Inspect it again')
    if proof.proven:
        closed = prove(project, data, w, close=True)
        if not closed.proven:
            raise relay.Conflict(f'{wid}: {closed.said()}. Inspect it again')
        proof = closed
    statement = None
    if ended is not None:
        statement = {'text': ended, 'by': by, 'at': now, 'seen': seen, 'accepted': [*proof.running, *proof.unsure]}
        w['end_statement'] = statement
        engine.event(data, 'worker.end-stated', worker=wid, action=w['action'], statement=ended, by=by, accepted=statement['accepted'])
    if w['status'] != 'open':
        w['stopped'] = True
        w.pop('stop_error', None)
        return {'worker': wid, 'stopped': True, 'next': f'The next Worker of {w["action"]} can start'}
    cause = 'quota' if (w.get('recovery') or {}).get('cause') == 'quota' else 'manual'
    if tool or model:
        selection = engine.choose(data, tool, model, recommend.asked(data, w)['tier'], evidence,
                                  policy=providers.current(project, data), by=by, no_subagents=w.get('no_subagents'))
    else:
        selection = engine.replacement_selection(project, data, w, evidence, avoid=w['tool'] if cause == 'quota' else None)
    seen_before = (w.get('recovery') or {}).get('evidence', [])
    new = _replace(project, data, w, cause, selection, proof, seen_before, now, statement=statement, by=by or 'outside')
    return {'worker': new['id'], 'replaces': wid, 'round': 1, 'artifact': new['artifact'], 'tool': new['tool'],
            'proven': proof.proven, 'replacement': 'pending: it launches in the next pass'}


def refused(data, wid, exc, by) -> None:
    """Keep a refused manual recovery in the history."""
    engine.event(data, 'worker.recovery-refused', worker=wid, action=(data['workers'].get(wid) or {}).get('action'),
                 cause='manual', reason=_code(exc), evidence=str(exc), by=by)


def set_automatic(project, on, *, actor=None) -> None:
    with relay.locked(project.name):
        project, data = Projects.find(project.name), engine.load(project.name)
        if project.settings.get('auto_recovery', True) is on:
            return
        project.save(settings={**project.settings, 'auto_recovery': on})
        engine.event(data, 'recovery.setting-changed', automatic=on, actor_session=actor)
        engine.save(project.name, data)


# ---------------------------------------------------------------------- what is shown


def view(project, data) -> dict:
    """For status: whether it is on, what is under way or held and why, and late reports of the current plan."""
    open_ = engine.open_workers(data, 'fox')
    return {'automatic': automatic(project), 'limit_per_action': LIMIT,
            'pending': {w['id']: {**{k: w['recovery'].get(k) for k in ('cause', 'state', 'because', 'text', 'found_at', 'due_at',
                                                                      'until')}, 'used': used(data, w)}
                        for w in open_ if w.get('recovery')},
            'held_launches': {w['id']: w['writer_hold']['text'] for w in open_ if w.get('writer_hold') and w.get('launch') == 'queued'},
            'late_reports': [{'worker': w['id'], 'action': w['action'], 'replaced_by': w['replaced_by'], **r}
                             for w in data['workers'].values() if w['plan'] == data['current_plan']
                             for r in w.get('late_reports', ())]}


def text(w_recovery) -> str:
    said = w_recovery.get('text') or f'it waits until {health.clock(w_recovery["due_at"])}'
    return f'recovery {w_recovery["state"]} ({w_recovery["cause"].replace("_", " ")}): {said}'


def launch_advice(data, w) -> str | None:
    """What the message about a failed launch says of the automatic retry; None where a person must act."""
    project = Projects.find(w['project'])
    if (project is None or w['coordinator'] != 'fox' or not w.get('action') or not automatic(project)
            or w['launch_failure'].get('reason') not in RELAUNCH or not w['launch_failure'].get('confirmed')):
        return None
    done = used(data, w)
    if done >= LIMIT:
        return None
    return (f' Relay launches it again by itself in about {SPACING[done]} s (automatic recovery {done + 1} of {LIMIT}); '
            f'`{engine.retry_command(w)}` does it now.')


def advice(project, data, w, seen) -> str:
    """What follows from a health state, for its notice: what Relay does by itself, and the commands for the rest."""
    auto = automatic(project)
    if seen['state'] == 'disconnected' and auto and used(data, w) < LIMIT and not _closed(w):
        return ('Relay checks that nothing of it still runs and then replaces it by itself, keeping its work; it tells you when '
                f'it has, or why it cannot. {commands(w)}')
    if seen['state'] == 'quota_exhausted' and auto:
        if not (until := seen.get('resets_at')):
            return f'When the limit ends is not known, so decide whether to wait or to move the work to another tool. {commands(w)}'
        if until - time.time() <= WAIT_SECONDS:
            return f'Relay waits and then tells it to go on. {commands(w)}'
        return ('Relay moves the work to another allowed tool if one has room, and else waits; it tells you which. ' + commands(w))
    return commands(w)
