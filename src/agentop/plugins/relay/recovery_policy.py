"""What to do about a Worker in trouble, decided from what is handed in: records, health seen, proof, settings, `now`.

It reads no clock, process, session, disk or Git, and changes no record: recovery.py gathers, asks and carries out.
"""

from __future__ import annotations

from dataclasses import dataclass

from .wording import clock

# A state must last this long before anything follows from it, or before its end lets it be told again: dialogs can come
# and go.
SETTLED = 10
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


@dataclass(frozen=True)
class Hold:
    """Why a recovery does not go on now. With `tell` someone must decide, so its coordinator is told, once per reason."""

    because: str
    text: str
    state: str = 'held'
    tell: bool = False


# It does not go on now, and there is nothing new to record of it.
STAY = Hold('', '')


def automatic(settings) -> bool:
    """Anything but a plain true turns it off: a damaged setting must not act."""
    return settings['auto_recovery'] is True


def used(data, w) -> int:
    return sum(r.get('auto', False) for o in data['workers'].values()
               if o['plan'] == w['plan'] and o.get('action') == w.get('action') for r in o.get('recoveries', ()))


# ---------------------------------------------------------------------- what is wrong


def needed(w, seen) -> bool:
    return bool(w.get('recovery') or w.get('resumed') or w.get('unknown_notice') or w.get('launch') == 'failed'
                or seen and seen['state'] in ('disconnected', 'quota_exhausted', 'unknown'))


def cause(w, seen) -> str | None:
    """What is confirmed enough to recover from. Anything else, silence included, is none."""
    failure = w.get('launch_failure') or {}
    if w.get('launch') == 'failed':
        return failure['reason'] if failure.get('confirmed') and failure.get('reason') in RELAUNCH else None
    if w.get('launch') != 'started' or not seen or seen['observed_at'] - seen['since'] < SETTLED:
        return None
    return {'disconnected': 'agent_ended', 'quota_exhausted': 'quota'}.get(seen['state'])


def ended_by(w, stop_asked) -> str:
    """The cause of an agent's end: a person, or a command of theirs, closed its session. Relay's own stop is none."""
    return 'closed' if stop_asked and not w.get('moved_at') else 'agent_ended'


def settled(w) -> tuple | None:
    """(reason, text) where nothing is to be recovered, whatever is wrong."""
    if w['rounds'][-1].get('reported_at'):
        # A report which arrived before the failure is judged; nothing is replaced.
        return 'reported', 'it had already reported'
    if w.get('operator_stop') or w.get('budget_stop') or w.get('stopped'):
        return 'stopped', 'it was stopped on purpose'
    return None


def standing(w, found_cause, seen) -> str:
    """Whether the planned recovery of `w` still fits: 'fits', 'limit-over', 'changed', or 'unclear' to leave it alone."""
    found, active = w['recovery'], bool(seen) and seen['state'] == 'active'
    if found['cause'] == found_cause or found['state'] == 'stopping':
        return 'fits'
    if found['cause'] == 'quota' and w['launch'] == 'started':
        return 'limit-over' if active else 'unclear' if found_cause is None else 'changed'
    if found['cause'] in ('agent_ended', 'closed') and w['launch'] == 'started' and not active:
        return 'unclear'
    return 'changed'


def unknown(w, seen, now) -> str | None:
    """'tell' of a state which stays unknown, once, or 'forget' that it was told."""
    if seen and seen['state'] == 'unknown':
        return 'tell' if now - seen['since'] >= UNKNOWN_SECONDS and not w.get('unknown_notice') else None
    return 'forget' if seen and w.get('unknown_notice') else None


# ---------------------------------------------------------------------- whether it may go on


def controls(data, w) -> tuple | None:
    state = data['run_state']
    if state in ('closing', 'closed'):
        return 'closing', 'the project is closing'
    if data.get('queued_plan') or w['plan'] != data['current_plan']:
        return 'plan_replaced', 'a new plan is waiting for running work to end'
    if state != 'running':
        return 'paused', 'the plan is paused'
    return None


def forbidden(data, w, auto) -> Hold | None:
    """What a person decided against this recovery, or against all of them."""
    if w['recovery']['cause'] == 'closed':
        return Hold('closed', 'someone closed its session, so whether it goes on is for them to say', 'refused', tell=True)
    if not auto:
        return Hold('off', 'automatic recovery is off in this project', 'refused')
    if why := controls(data, w):
        return Hold(*why, 'waiting') if why[0] == 'paused' else Hold(*why, 'withdrawn', tell=True)
    return None


def exhausted(data, w) -> Hold | None:
    if (done := used(data, w)) < LIMIT:
        return None
    return Hold('exhausted', f'{w["action"]} was already recovered {done} times, which is the limit', 'refused', tell=True)


def open_question(w, questions) -> str | None:
    """The first of `questions`, without the cancelled ones, which is about `w`'s action and has no answer."""
    return next((q['id'] for q in questions if q.get('plan') == w['plan'] and q.get('action') == w['action']
                 and not q.get('answer')), None)


def unanswered(w, questions) -> Hold | None:
    qid = open_question(w, questions)
    return Hold('question', f'{qid} about {w["action"]} is open', 'waiting') if qid else None


def over_budget(refusal) -> Hold | None:
    """`refusal` is what the budget says against another round, None if nothing."""
    return None if refusal is None else Hold('budget', refusal, 'waiting', tell=True)


def spaced(found, now) -> Hold | None:
    if now >= found['due_at']:
        return None
    return STAY if found['because'] == 'spacing' else Hold('spacing', 'it waits before trying again', 'waiting')


def due_at(done, now) -> float:
    return now + SPACING[min(done, len(SPACING) - 1)]


# ---------------------------------------------------------------------- an agent which ended


def again(found, now) -> bool:
    """Look every few seconds at first, then once a minute."""
    wait = PROOF_EVERY if now - found.get('changed_at', now) < 300 else 60
    return found['state'] != 'held' or now - found.get('checked_at', 0) >= wait


def unproven(found, said, now) -> Hold:
    return Hold('unproven', f'its agent has ended, but Relay cannot show that nothing of it could still write: {said}',
                tell=now - found.get('changed_at', now) >= TELL_AFTER)


# ---------------------------------------------------------------------- a usage limit


def ends(until) -> str:
    return f'its usage limit lasts until {clock(until)}' if until else 'its usage limit is reached'


def named(data, w) -> bool:
    """Whether someone asked for this tool by name, for this attempt or the one it carries on."""
    while w:
        choice = (w.get('selection_basis') or {}).get('choice')
        if choice:
            return bool((choice.get('requested') or {}).get('tool'))
        w = data['workers'].get(w.get('replaces'))
    return False


def waits_for_limit(data, w, now) -> Hold | None:
    """Wait for a known reset which is near, or where nobody but a person may move the work."""
    found, until = w['recovery'], w['recovery'].get('until')
    if found['state'] == 'stopping':
        return None
    if until is None:
        # Its health notice asked already.
        return Hold('no_reset_time', 'when its usage limit ends is not known', 'refused')
    if until - now <= WAIT_SECONDS:
        return Hold('limit', f'its usage limit ends at {clock(until)}; Relay then tells it to go on', 'waiting')
    if named(data, w):
        return Hold('tool_named', f'{ends(until)}, and {w["tool"]} was asked for by name, so Relay does not change it. It waits, '
                    'and tells it to go on then', tell=True)
    return None


def unread(found) -> Hold:
    """No quota was read yet to choose another tool by."""
    if found['state'] == 'stopping':
        return STAY
    return Hold('reading_quota', f'{ends(found.get("until"))}; Relay reads which other tool has room', 'waiting')


def readable(age) -> bool:
    return 0 <= age < 2 * EVIDENCE_SECONDS


def looked_elsewhere(found, now) -> bool:
    return found['because'] == 'no_other_tool' and now - found['checked_at'] < 60


def no_room(w, selection) -> str | None:
    """Why `selection` is no tool to move to. An unknown quota is no reason to leave a Worker which can go on later."""
    verdict = selection['basis']['providers'].get(selection['tool']) or {}
    if selection['tool'] == w['tool'] or verdict.get('state') != 'known':
        return f'{selection["tool"]} is {verdict.get("state") or "not measured"}'
    return None


def nowhere(found, why) -> Hold:
    return Hold('no_other_tool', f'{ends(found.get("until"))}, and no other allowed tool is known to have room: {why}. It waits, '
                'and Relay tells it to go on then', tell=True)


def stop_due(found, now) -> bool:
    """Whether to try again to end the attempt which is being moved."""
    return not (found.get('checked_at', 0) > found['changed_at'] and now - found['checked_at'] < PROOF_EVERY)


def stop_told(found, now) -> bool:
    """Whether to tell now that its end stays unproven."""
    return now - found['changed_at'] >= TELL_AFTER and 'unproven' not in found['told']


def limit_over(data, w, seen, auto, now) -> tuple:
    """Its limit has ended: (step, what goes with it).

    'resumed': it goes on by itself. 'wait'. 'hold', with the Hold. 'leave', with why its coordinator has to tell it to
    go on. 'tell': Relay does, if no question or budget is against it.
    """
    found = w['recovery']
    if seen['detail'] in ('working', 'background'):
        return 'resumed', None
    if now < max(found.get('over_at', now), found.get('until') or 0) + GRACE_SECONDS:
        return 'wait', None
    count, held = sum(r['how'] == 'resumed' for r in w.get('recoveries', ())), controls(data, w)
    if held and held[0] == 'paused':
        return 'hold', Hold(*held, 'waiting')
    why = ('automatic recovery is off' if not auto else held[1] if held else
           f'it was told {count} times already' if count >= RESUMES else None)
    return ('leave', why) if why else ('tell', None)


def told_to_go_on(message, at, now) -> str:
    """What became of the message sent `at` to go on: 'waiting', 'stuck' behind a draft or a dialog, or 'over'."""
    if message.get('state') != 'queued':
        return 'over'
    return 'waiting' if now - at < STUCK_SECONDS else 'stuck'


# ---------------------------------------------------------------------- one writer per action


def came_before(w, old) -> bool:
    """Whether `old` is an ended attempt at the action of `w`, so that something of it could write beside `w`."""
    return old is not w and old['plan'] == w['plan'] and old.get('action') == w['action'] and old['status'] != 'open'


def not_over(old) -> tuple | None:
    if old.get('launch') == 'starting':
        return 'launching', f'{old["id"]} is still launching'
    if not old.get('stopped'):
        return 'not_stopped', f'{old["id"]} is not confirmed stopped' + (f': {old["stop_error"]}' if old.get('stop_error') else '')
    return None


def left_writing(w, old, proof) -> tuple | None:
    """What of `old` holds `w`. For a recovery's replacement "cannot tell" does too, unless the owner said it has ended."""
    accepted = {(k['code'], k.get('pid'), k.get('started')) for k in (old.get('end_statement') or {}).get('accepted', ())}
    against = proof.running + (proof.unsure if old['id'] == w.get('recovered_from') and not old.get('end_statement') else [])
    left = [k for k in against if (k['code'], k.get('pid'), k.get('started')) not in accepted]
    if not left:
        return None
    return 'remains', f'{old["id"]} left something which could still write: {"; ".join(k["text"] for k in left)}'


# ---------------------------------------------------------------------- by hand


def recover_command(w, proof) -> str:
    command = f'agentop relay fox recover {w["id"]}'
    return command if proof.proven else f'{command} --ended "THE OWNER\'S WORDS" --seen {proof.token(w)}'


def refusal(w, proof, ended, seen) -> str | None:
    """Why `w` is not replaced by hand: only its proven end, or the owner's statement about exactly what was shown, will do."""
    if any(k['code'] == 'agent' for k in proof.running):
        return (f'{w["id"]} still runs, so nothing takes its place: {proof.said()}. End it first with '
                f'`agentop relay fox stop-worker {w["id"]} --reason TEXT`')
    if proof.proven:
        return None
    if ended is None:
        return (f'Relay cannot show that {w["id"]} has ended: {proof.said()}. Check it on the machine. Only when the owner '
                f'says it has ended: `{recover_command(w, proof)}`')
    if seen != proof.token(w):
        return f'What is known of {w["id"]} changed since it was inspected: {proof.said()}. Inspect it again'
    return None


# ---------------------------------------------------------------------- what its coordinator is told


def commands(w) -> str:
    """The exact commands a coordinator can use on a Worker in trouble."""
    return (f'Look with `agentop relay fox inspect {w["id"]}`, which says what is known and what each choice does. To end it: '
            f'`agentop relay fox stop-worker {w["id"]} --reason TEXT`. Once it has ended: `agentop relay fox recover {w["id"]}` '
            f'starts one linked replacement with its brief and work and no push-back, or `agentop relay fox give-up '
            f'{w["action"]} --learned TEXT`.')


def will_replace(seen, auto, done) -> bool:
    """Whether Relay goes on to replace it by itself, unless a person closed its session."""
    return seen['state'] == 'disconnected' and auto and done < LIMIT


def advice(w, seen, auto, replaced, now) -> str:
    """What follows from a health state: what Relay does by itself, and the commands for the rest.

    `replaced`: will_replace, and nobody closed its session.
    """
    if replaced:
        return ('Relay checks that nothing of it still runs and then replaces it by itself, keeping its work; it tells you when '
                f'it has, or why it cannot. {commands(w)}')
    if seen['state'] == 'quota_exhausted' and auto:
        if not (until := seen.get('resets_at')):
            return f'When the limit ends is not known, so decide whether to wait or to move the work to another tool. {commands(w)}'
        if until - now <= WAIT_SECONDS:
            return f'Relay waits and then tells it to go on. {commands(w)}'
        return ('Relay moves the work to another allowed tool if one has room, and else waits; it tells you which. ' + commands(w))
    return commands(w)


def launch_advice(w, auto, done, retry) -> str | None:
    """What the message about a failed launch says of the automatic retry; None where a person must act."""
    failure = w['launch_failure']
    if (w['coordinator'] != 'fox' or not w.get('action') or not auto or failure.get('reason') not in RELAUNCH
            or not failure.get('confirmed') or done >= LIMIT):
        return None
    return (f' Relay launches it again by itself in about {SPACING[done]} s (automatic recovery {done + 1} of {LIMIT}); '
            f'`{retry}` does it now.')
