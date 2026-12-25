"""What Relay's activity list says of each kind of event, and what makes recorded text safe to show.

The same table, in words, is in docs/0_13_01_relay.md 11.2. activity.py reads the records and builds the pages.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from agentop.core.launch import redact

from . import health, overview, relay

TEXT, NAME = 320, 80
# More than this of one text is not looked at; what follows is cut before anything is shown.
LONGEST = 4000
HIDDEN = '[redacted]'
NO_REASON = 'No reason was recorded'

_ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])')
_PRIVATE_KEY = re.compile(r'-----BEGIN [^-\n]*PRIVATE KEY[^-\n]*-----.*?(?:-----END [^-\n]*-----|\Z)', re.DOTALL)
# Forms the core's redaction, made for a launch's screen, does not know.
_MORE_SECRETS = re.compile(r'\b(?:[spr]k_(?:live|test)_\w{6,}|whsec_\w{6,}|hf_\w{16,}|npm_\w{16,}|ya29\.[\w-]{8,}|\d{8,}:[\w-]{30,})')
_SAID_PASSWORD = re.compile(r'(?i)\b((?:password|passphrase|passcode)\s+(?:is|was)\s+)\S+')

IDS = {'worker': r'W[1-9]\d{0,8}', 'question': r'Q[1-9]\d{0,8}', 'plan': r'P[1-9]\d{0,8}',
       'action': r'M[1-9]\d{0,8}A[1-9]\d{0,8}', 'script': r'S[1-9]\d{0,8}', 'worktree': r'W[1-9]\d{0,8}',
       'effect': r'[0-9a-f]{32}', 'commit': r'[0-9a-f]{7,64}'}
UNRECORDED = {'worker': 'a Worker (not recorded which)', 'question': 'a question (not recorded which)',
              'plan': 'a plan (not recorded which)', 'action': 'an action (not recorded which)',
              'script': 'a script (not recorded which)', 'worktree': 'a worktree (not recorded which)'}


def hide(text: str) -> str:
    return _SAID_PASSWORD.sub(lambda m: m[1] + HIDDEN, _MORE_SECRETS.sub(HIDDEN, redact(text)))


def clean(value, size: int = TEXT) -> str:
    """Recorded text as one plain line: secrets hidden first, then cut to `size`. Empty for what is no text."""
    if type(value) in (int, float):
        value = str(value)
    if not isinstance(value, str):
        return ''
    whole = value[:LONGEST]
    if len(value) > LONGEST:
        # A secret cut in half would no longer look like one.
        whole = (whole.rsplit(None, 1) if re.search(r'\s', whole) else [''])[0] + ' …'
    lines = [''.join(c if c.isprintable() else ' ' if c.isspace() else '' for c in line)
             for line in _ANSI.sub('', _PRIVATE_KEY.sub(HIDDEN, whole)).split('\n')]
    text = ' '.join(' '.join(map(hide, lines)).split())
    if len(lines) > 1:
        # A name and its value can be on two lines.
        text = hide(text)
    return text if len(text) <= size else text[:size - 1] + '…'


def identity(kind: str, value) -> str | None:
    """A record's ID, or None for anything which does not have the form of one."""
    return value if isinstance(value, str) and re.fullmatch(IDS[kind], value) else None


LAUNCH = {
    'refused': 'the launch was refused', 'session_exists': 'a session of that name is in the way',
    'not_prepared': 'its session could not be made', 'shell_not_ready': 'its shell was not ready in time',
    'shell_exited': 'its shell exited', 'tool_missing': 'its tool is not installed or not on the PATH',
    'agent_exited': 'its tool exited at once', 'agent_not_seen': 'its tool was not seen to start',
    'session_ended': 'its session ended', 'interrupted': 'a restart interrupted it',
    'withdrawn': 'the launch was taken back before it began', 'provider_excluded': 'the project excludes its tool',
}
REASONS = {
    **LAUNCH,
    'agent_ended': 'its agent ended without a report', 'quota': 'its tool reached the usage limit',
    'closed': 'someone closed its session', 'manual': 'its coordinator asked for it',
    'launching': 'an earlier Worker is still launching', 'not_stopped': 'an earlier Worker is not confirmed stopped',
    'remains': 'something started earlier could still write', 'closing': 'the project is closing',
    'plan_replaced': 'a new plan is waiting', 'paused': 'the plan is paused', 'question': 'a question about it is open',
    'budget': 'a token budget was reached', 'spacing': 'it waits before trying again',
    'exhausted': 'the limit of automatic recoveries is reached', 'off': 'automatic recovery is off',
    'unproven': 'Relay cannot show that nothing of it could still write', 'limit': 'its usage limit ends soon',
    'no_reset_time': 'when its usage limit ends is not known', 'tool_named': 'its tool was asked for by name',
    'reading_quota': 'Relay reads which other tool has room', 'no_other_tool': 'no other allowed tool has room',
    'moving': 'its work moves to another tool', 'reported': 'it had already reported', 'stopped': 'it was stopped on purpose',
    'changed': 'what it was planned for no longer holds', 'signoff': '', 'authorized': '', 'accepted-partial': '',
}
STOPS = {'terminated': 'its session was ended', 'not-running': 'its session was no longer running',
         'not-started': 'it had not started', 'stopping': 'its session is being ended',
         'identity-mismatch': 'nothing was ended: the session is not the one Relay started',
         'unknown': 'whether its session ended is not known'}
HEALTH = {**overview.HEALTH_WORDS, 'unknown': 'is in a state Relay cannot tell', 'active': 'is active'}
EDITED = {'title': 'title', 'goal': 'goal', 'acceptance': 'criteria', 'depends_on': 'dependencies'}


def words(code) -> str:
    return clean(code, NAME).replace('_', ' ')


def lowered(text: str) -> str:
    return text[:1].lower() + text[1:]


class Step:
    """One event with the records it names. As a mapping it fills a kind's wording, and never with raw values."""

    def __init__(self, event: dict, subject: dict, records):
        self.event, self.subject, self.records = event, subject, records

    def __getitem__(self, name: str) -> str:
        if name in UNRECORDED:
            return self.id(name) or UNRECORDED[name]
        found = PARTS[name](self) if name in PARTS else words(self.event.get(name))
        return found or '(not recorded)'

    def id(self, kind: str) -> str | None:
        return self.subject.get(kind) if kind in self.subject else identity(kind, self.event.get(kind))

    def text(self, field: str, size: int = TEXT) -> str:
        return clean(self.event.get(field), size)

    def number(self, field: str) -> int | None:
        value = self.event.get(field)
        return value if type(value) is int else None

    def record(self, kind: str) -> dict:
        found = self.records.get(kind, self.id(kind))
        return found if isinstance(found, dict) else {}

    def round(self) -> dict:
        """The round this event names. Without a number nothing says which one it was."""
        found = self.records.round(self.id('worker'), self.number('round'))
        return found if isinstance(found, dict) else {}


# ---------------------------------------------------------------------- parts of the wording


def _subject(s):
    name = s.event.get('subject') or s.event.get('role')
    return relay.ROLE_NAMES.get(name) if isinstance(name, str) and name in relay.ROLE_NAMES else s.id('worker')


def _health(s):
    state, detail = words(s.event.get('state')), s.event.get('detail')
    said = HEALTH.get(s.event.get('state')) if isinstance(s.event.get('state'), str) else None
    why = health.DETAILS.get(detail) if isinstance(detail, str) else None
    return ((said or (f'is {state}' if state else '')) + (f': {why or words(detail)}' if why or words(detail) else ''))


def _edited(s):
    changes = s.event.get('changes')
    return ', '.join(EDITED[k] for k in changes if k in EDITED) if isinstance(changes, dict) else ''


def _budget(s):
    value = s.event.get('budget')
    if not isinstance(value, dict):
        return 'was removed' if 'budget' in s.event else 'was changed'
    limit = value.get('limit')
    return f'was set to {limit:,} noncached tokens' if type(limit) is int else 'was changed'


def _scope(s):
    return s.id('action') or s.id('plan')


def _answer(s):
    """The words of the answer this event gave, not those of a later correction."""
    q, revision = s.record('question'), s.number('revision')
    answers = q.get('answers')
    found = [a.get('text') for a in answers if isinstance(a, dict) and a.get('revision') == revision] if isinstance(answers, list) else []
    return clean(found[0]) if revision and len(found) == 1 else ''


def _lists(value):
    if not isinstance(value, dict):
        return ''
    return '; '.join(f'{name} {", ".join(clean(v, NAME) for v in value[name][:5])}' for name in ('prefer', 'fallback', 'exclude')
                     if isinstance(value.get(name), list) and value[name])


def _pair(value):
    value = value if isinstance(value, dict) else {}
    tool, model = clean(value.get('tool'), NAME), clean(value.get('model'), NAME)
    return f'{tool} {model}'.strip()


def _how(s):
    how = s.event.get('how')
    known = {'relaunched': 'launched again', 'replaced': f'replaced by {PARTS["replacement"](s)}', 'resumed': 'it went on by itself'
             if s.event.get('by') == 'itself' else 'told to go on'}
    return known.get(how) if isinstance(how, str) and how in known else words(how)


PARTS: dict[str, Callable[[Step], str | None]] = {
    'subject': _subject, 'health': _health, 'edited': _edited, 'budget': _budget, 'scope': _scope,
    'reasoned': lambda s: _reason(s) or words(s.event.get('reason')),
    'caused': lambda s: REASONS.get(s.text('cause', NAME)) or words(s.event.get('cause')),
    'stopped': lambda s: STOPS.get(s.text('outcome', NAME)) or words(s.event.get('outcome')),
    'replacement': lambda s: identity('worker', s.event.get('replacement')) or UNRECORDED['worker'],
    'replaces': lambda s: identity('worker', s.event.get('replaces')) or UNRECORDED['worker'],
    'pair': lambda s: _pair(s.event.get('selection')),
    'other': lambda s: words(s.event.get('to')),
    'how': _how,
    'number': lambda s: str(s.number('number') or '') and f'{s.number("number")} of {s.number("limit") or "?"}',
}


# ---------------------------------------------------------------------- reasons and results


def _reason(s):
    code = s.event.get('reason')
    return REASONS.get(code, clean(code)) if isinstance(code, str) else ''


def _facts(s):
    proof = s.event.get('proof')
    facts = proof.get('facts') if isinstance(proof, dict) else None
    return clean('; '.join(f for f in facts if isinstance(f, str))) if isinstance(facts, list) else ''


def _cause(s):
    """A recovery's cause, with what Relay itself said of a failed launch: never what a session's screen showed."""
    cause = PARTS['caused'](s)
    said = s.event.get('evidence')
    if isinstance(said, str):
        return clean(said)
    launch = [clean(e.get('text')) for e in said if isinstance(e, dict) and e.get('signal') == 'launch'] if isinstance(said, list) else []
    return '. '.join(t for t in (cause, *launch[:1]) if t)


def _choice(s):
    w = s.record('worker')
    basis = w.get('selection_basis')
    choice = basis.get('choice') if isinstance(basis, dict) else None
    return clean((choice.get('sentence') if isinstance(choice, dict) else None) or w.get('selection'))


def _feedback(s):
    return clean(s.round().get('feedback'))


def _note(s):
    noted = s.round().get('checkpoints')
    return clean(noted[0].get('note')) if isinstance(noted, list) and len(noted) == 1 and isinstance(noted[0], dict) else ''


def _asked(s):
    asked = clean(s.record('question').get('question'))
    return f'Question: {asked}' if asked else 'The words of the question are no longer recorded'


def _recommended(s):
    """The first recommendation, which later ones replace in the record."""
    q = s.record('question')
    earlier = q.get('recommendations')
    first = earlier[0].get('text') if isinstance(earlier, list) and earlier and isinstance(earlier[0], dict) else q.get('recommend')
    return _asked(s) + (f' Recommended: {clean(first)}' if clean(first) else '')


def _predicate(s):
    found = s.event.get('predicate')
    ids = [i for i in found['ids'] if identity('action', i)] if isinstance(found, dict) and isinstance(found.get('ids'), list) else []
    return f'{", ".join(ids[:10])} now {"exists" if len(ids) == 1 else "exist"}, which it was asked to end with' if ids else ''


def _report(s):
    found = s.round()
    parts = [clean(found.get('summary'))]
    if s.number('likely') is not None:
        parts.append(f'Likelihood that the recommendation is right: {s.number("likely")} of 100')
    return '. '.join(p for p in parts if p)


def _blocked(s):
    return bool(s.event['blocked'] if 'blocked' in s.event else s.round().get('blocked'))


def _script_end(s):
    if s.event.get('timed_out'):
        return 'It was stopped at its time limit'
    code = s.number('exit')
    return f'Exit status {code}' if code is not None else 'No exit status was recorded'


def _script_failed(s):
    return s.event.get('exit') != 0


def _undelivered(s):
    ids = [q for q in s.event.get('undelivered_decisions') or () if identity('question', q)]
    return f'It had not been given the answer to {", ".join(ids)}' if ids else ''


def _quota(s):
    used = s.event.get('used_percent')
    return f'{used:g}% used' if type(used) in (int, float) else ''


# ---------------------------------------------------------------------- the table


DECISION, TROUBLE, ROUTINE = 'decision', 'trouble', 'routine'


@dataclass(frozen=True)
class Kind:
    says: str
    group: str = ''
    # Who decided or did it. By default its name says: Fox's, Paxton's, and else Relay's own step.
    by: str = ''
    # Fields and functions which may hold the reason, in order. With none, a step of this kind has no reason to give.
    why: tuple = ()
    result: str | Callable[[Step], str] = ''
    # What it was about, in the words recorded then.
    about: str | Callable[[Step], str] = ''
    # Whether this one is trouble, where the kind alone does not tell.
    trouble: Callable[[Step], bool] | None = None


D, T, R = DECISION, TROUBLE, ROUTINE
WHY = (_reason,)
SAID = ('evidence', _reason)

KINDS: dict[str, Kind] = {
    # The project and its plans
    'paxton.new-plan': Kind('{plan} was approved as the next plan', D, "Paxton, on the owner's approval", ('approval',)),
    'plan.start': Kind('{plan} became the running plan'),
    'plan.complete': Kind('Every action of {plan} is finished'),
    'action.appended': Kind('{action} was added to {plan}', D, 'Paxton', WHY),
    'action.edited': Kind('{action} was changed: {edited}', D, 'Paxton', WHY),
    'budget.revised': Kind('The token budget of {scope} {budget}', D, 'Paxton', WHY),
    'budget.exhausted': Kind('A token budget was reached', T, why=WHY),
    'paxton.pause': Kind('The plan was paused', D, why=WHY),
    'paxton.resume': Kind('The plan was resumed', D, why=WHY),
    'paxton.close': Kind('The project was asked to close', D, why=WHY),
    'closed': Kind('The project closed'),
    # Questions
    'fox.confirm': Kind('Fox asked {question}', D, about=_recommended),
    'paxton.recommendation': Kind('Paxton made a recommendation on {question}', D, about='Recommended: {recommend}'),
    'paxton.answer': Kind('{question} was answered', D, about=_asked, result=_answer),
    'question.cancelled': Kind('{question} was withdrawn', D, 'Paxton or a change of plan', WHY,
                               lambda s: f'Replaced by {q}' if (q := identity('question', s.event.get('replaced_by'))) else ''),
    'question.obsolete': Kind('{question} needs no answer any more', D, 'Relay', (_predicate,)),
    'question.stale': Kind('What {question} was asked about has changed', T),
    'decision.forwarded': Kind('The answer to {question} was passed on to {worker}'),
    'decision.held': Kind('The answer to {question} was kept for the next round: {worker} had no running turn', T),
    # Work and its judgement
    'fox.hire': Kind('{worker} was given {action}', D, why=(_choice,)),
    'paxton.hire': Kind('{worker} was asked to check a recommendation', D, why=(_choice,)),
    'worker.report': Kind('{worker} reported', by='worker', result=_report, trouble=_blocked),
    'worker.late-report': Kind('{worker} reported late, after it was replaced', T, 'worker', result='{summary}'),
    'worker.steered': Kind('{worker} was sent an instruction while it worked', D, 'Fox'),
    'worker.checkpointed': Kind('The progress of {worker} was noted', D, 'Fox', (_note,)),
    'fox.push-back': Kind('{worker} was sent back to improve its work', D, why=(_feedback,)),
    'fox.push-back-limit': Kind('{action} reached its limit of push-backs', T, 'Relay'),
    'worker.accepted': Kind('The work of {worker} was accepted', D, 'Fox', SAID),
    'action.closed': Kind('{action} was closed as {outcome}', D, 'Fox', SAID),
    'fox.signoff': Kind('{action} was signed off', D, why=SAID, result=_undelivered),
    'fox.give-up': Kind('{worker} was given up', D + T, why=SAID, result=_undelivered),
    # Launches and their trouble
    'worker.launch-failed': Kind('{worker} did not start', T, why=WHY),
    'worker.launch-retried': Kind('{worker} is launched again', T, 'Relay or Fox'),
    'worker.launch-recovered': Kind('{worker} was found running after a restart', T),
    'worker.launch-adopted': Kind('{worker} had started after all, and was taken over', T),
    'worker.launch-held': Kind('The start of {worker} waits', T, why=SAID),
    'worker.launch-withdrawn': Kind('The start of {worker} was taken back', T, why=WHY),
    'worker.replaced': Kind('{worker} was replaced by {replacement}', T, 'Relay or Fox'),
    'worker.replacement-launched': Kind('{worker} starts in place of {replaces}', T),
    'worker.replacement-retried': Kind('{worker}, in place of {replaces}, is launched again', T, 'Relay or Fox'),
    'worker.health': Kind('{subject} {health}', T),
    'role.health': Kind('{subject} {health}', T),
    'worker.recovery-planned': Kind('A recovery of {worker} was planned', T, why=(_cause,), result='Automatic recovery {number}'),
    'worker.recovery-waiting': Kind('The recovery of {worker} waits', T, why=SAID),
    'worker.recovery-held': Kind('The recovery of {worker} is held', T, why=SAID),
    'worker.recovery-refused': Kind('{worker} is not recovered', T, why=SAID),
    'worker.recovery-stopping': Kind('{worker} is stopped, to move its work to {other}', T, why=SAID),
    'worker.recovery-withdrawn': Kind('The recovery of {worker} was dropped', T, why=SAID),
    'worker.recovered': Kind('{worker} was recovered: {how}', T, why=(_cause,), result=_facts),
    'worker.limit-over': Kind('The usage limit of {worker} is over', T, why=()),
    'worker.end-stated': Kind('Someone stated that {worker} has ended', D + T, "the owner's words", ('statement',)),
    'worker.operator-stop': Kind('{worker} was asked to stop', D + T, 'recorded', WHY),
    'worker.operator-stopped': Kind('The stop of {worker} is done: {stopped}', T),
    'worker.stopped': Kind('{worker} was stopped: {stopped}', T, why=WHY),
    'recovery.setting-changed': Kind('Automatic recovery was changed', D, 'session', WHY),
    # Tools and roles
    'provider.exclusion-overridden': Kind('An excluded tool, {provider}, was allowed for {worker}', D, 'the owner', ('approval',)),
    'provider.quota-observed': Kind('The quota of {tool} was read for {worker}', R, result=_quota),
    'providers.policy-changed': Kind('The provider preferences were changed', D, 'session', WHY,
                                     lambda s: f'Now: {_lists(s.event.get("policy")) or "none"}'),
    'role.selection-changed': Kind('{subject} uses {pair} from its next start', D, 'session', WHY),
    'role.upgrade-requested': Kind('{subject} was asked to read its new instructions'),
    'role.upgrade-completed': Kind('{subject} has its new instructions'),
    'role.upgrade-recovered': Kind('An interrupted upgrade of the instructions went on', T),
    'fox.clear-requested': Kind("Fox's context is to be cleared after its turn", R, 'Relay'),
    'continuation.submitted': Kind('Fox was told to go on after its clear', R),
    'continuation.satisfied': Kind('Fox went on after its clear', R),
    'continuation.replaced': Kind('A clear of Fox was dropped for a newer state', R),
    # Scripts and worktrees
    'script.started': Kind('{script} was started for {action}', by='Fox'),
    'script.finished': Kind('{script} finished', result=_script_end, trouble=_script_failed),
    'script.interrupted': Kind('{script} was cut off, and how it ended is not known', T),
    'worktree.reserved': Kind('A worktree was reserved for {worker}', R),
    'worktree.created': Kind('{worker} got a worktree of its own'),
    'worktree.removed': Kind('The worktree {worktree} was removed, its branch kept'),
    'worktree.retained': Kind('The worktree {worktree} was kept', T, why=WHY),
    # Messages between the sessions
    'message.submitted': Kind('A message was typed into its session', R),
    'message.acknowledged': Kind('A message was received', R),
    'message.superseded': Kind('A message is out of date', R, why=WHY),
    'message.uncertain': Kind('Whether a message arrived is not known', T),
    'message.rejected': Kind('A message could not be delivered', T, why=WHY),
    # Usage
    'usage.observed': Kind('Token usage was read', R),
    'usage.reconciled': Kind('Token usage was assigned anew', R),
    # Written by earlier versions only
    'paxton.append': Kind('{action} was added to {plan}', D, why=WHY),
    'worker.launch-denied': Kind('A Worker was not started', T, why=WHY),
    'worker.legacy-retired': Kind('{worker} was retired: its way of running was removed', T),
    'worker.stop-requested': Kind('{worker} was asked to stop', T, why=WHY),
    'worker.git-lock': Kind('{worker} left a Git lock behind', T, why=('detail',)),
    'worktree.exported': Kind('Commits of the worktree {worktree} were copied to its branch'),
    'worktree.export-failed': Kind('Commits of the worktree {worktree} could not be copied', T, why=WHY),
    'round.retired': Kind('A round of {worker} was retired: its way of running was removed', T),
    'budget.reserved': Kind('Tokens were set aside for {worker}', R),
    'budget.settled': Kind('Tokens set aside for a round were counted', R),
    'usage.late-after-stop': Kind('Usage of {worker} was read after its stop', R),
    **{f'grant.{state}': Kind(f'A permission for {{worker}} {"" if state == "expired" else "was "}{state}', D if state in ('issued', 'denied') else '', why=why)
       for state, why in (('requested', ()), ('issued', WHY), ('denied', WHY), ('used', ()), ('executed', ()),
                          ('expired', ()), ('retired', ()))},
    **{f'work-area.{verb}ed': Kind(f'A folder was {said}', D, 'the owner', WHY)
       for verb, said in (('attach', 'opened to Workers'), ('detach', 'closed to Workers'))},
}

ROUTINE_KINDS = tuple(k for k, v in KINDS.items() if v.group == ROUTINE)
DECISION_KINDS = tuple(k for k, v in KINDS.items() if DECISION in v.group)
TROUBLE_KINDS = tuple(k for k, v in KINDS.items() if TROUBLE in v.group or v.trouble)


def unknown(kind) -> Kind:
    """A kind this version has no words for, as from a newer one."""
    name = clean(kind, NAME) if isinstance(kind, str) else ''
    # Its name goes in as it is, not as a template.
    name = name.replace('{', '(').replace('}', ')')
    return Kind(f'A step this version has no words for: {name}' if name else 'A step recorded without its kind',
                why=('reason', 'evidence'))


def _sentence(text):
    return text[:1].upper() + text[1:]


def tell(step: Step) -> dict:
    """What one step says: the words, whether it is a decision or trouble, who, why, and what came of it."""
    e = step.event
    raw = e.get('kind')
    known = isinstance(raw, str) and raw in KINDS
    kind = KINDS[raw] if known else unknown(raw)
    says = kind.says.format_map(step)
    if e.get('fresh') is True and raw == 'fox.push-back':
        says = f'{step["worker"]} was sent back, and a fresh Worker takes over'
    elif raw == 'worker.report' and _blocked(step):
        says = f'{step["worker"]} reported that it is blocked'
    elif raw == 'worker.launch-failed' and e.get('confirmed') is False:
        says = f'{step["worker"]} may not have started'
    elif raw == 'worker.accepted' and e.get('reason') == 'accepted-partial':
        says = f'The work of {step["worker"]} was accepted, and {step["action"]} stays open'
    elif raw == 'worker.limit-over' and type(e.get('told')) is bool:
        says += ', and it was told to go on' if e['told'] else ', and it was not told to go on'
    elif raw == 'recovery.setting-changed' and type(e.get('automatic')) is bool:
        says = f'Automatic recovery was turned {"on" if e["automatic"] else "off"}'
    elif raw == 'providers.policy-changed' and e.get('policy', '') is None:
        says = 'The provider preferences were removed'
    result, about = (part(step) if callable(part) else part.format_map(step) for part in (kind.result, kind.about))
    if raw == 'paxton.answer':
        result = f'Answer: {result}' if result else 'The words of this answer are no longer recorded'
    if raw == 'worker.report' and not result:
        result = 'What it reported is not recorded'
    sources = kind.why or ((_reason,) if raw == 'worker.limit-over' and e.get('told') is False else ())
    why = next((t for f in sources if (t := f(step) if callable(f) else step.text(f))), '')
    trouble = TROUBLE in kind.group or bool(kind.trouble and kind.trouble(step))
    return {'kind': clean(raw, NAME) or None, 'known': known, 'text': _sentence(says), 'by': who(step, kind),
            'decision': DECISION in kind.group, 'trouble': trouble, 'routine': kind.group == ROUTINE,
            'about': _sentence(about) or None, 'why': _sentence(why) or None,
            'why_missing': NO_REASON if sources and not why else None, 'result': _sentence(result) or None}


def who(step: Step, kind: Kind) -> str | None:
    """Who or what decided it, and through which session where that was recorded and says more."""
    e, raw = step.event, step.event.get('kind')
    if raw == 'paxton.answer':
        return {'owner': 'The owner', 'paxton': 'Paxton', 'timeout': 'Relay, as the owner had not answered in time'}.get(
            e.get('by') if isinstance(e.get('by'), str) else None) or 'Not recorded who'
    if kind.by == 'worker':
        return step['worker'] if step.id('worker') else None
    session = e.get('actor_session', e.get('by'))
    ran = step.records.actor(session)
    if kind.by in ('session', 'recorded'):
        if ran:
            return ran
        if session or not {'actor_session', 'by'} & e.keys():
            return 'Not recorded who'
        return 'Someone outside the Relay sessions'
    name = kind.by or ('Fox' if str(raw).startswith('fox.') else 'Paxton' if str(raw).startswith('paxton.') else
                       'Relay' if raw in KINDS else None)
    if name == "the owner's words":
        return f'The owner, as told by {ran or "someone outside the Relay sessions"}'
    if name is None:
        return ran or 'Not recorded who'
    if 'actor_session' in e and name in relay.ROLE_NAMES.values() and ran != name:
        return f'{name}, by a command from {ran}' if ran else f'{name}, by a command from outside the Relay sessions'
    return _sentence(name)
