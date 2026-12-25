"""The health of started Workers and roles: looked at by the service's passes, kept in a file of its own, told once.

It never acts on a session: the only effect is one message to the coordinator per change (docs/0_13_01_relay.md 6.2).
recovery.py reads what it found, and acts only on proof of its own.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field

from agentop.core import Health, HealthObserver, HealthTarget, Projects
from agentop.measure import MEASURES

from . import engine, relay

LOG = logging.getLogger(__name__)
FILENAME = 'relay-health.json'
LOOK_EVERY = 10
# A state must last this long before it is told, or before its end lets it be told again: dialogs can come and go.
SETTLED = 10
# A reader calls a look older than this unknown: no service is looking, or it was just restarted.
FRESH = 60

ATTENTION = ('waiting_permission', 'quota_exhausted', 'possibly_stalled', 'disconnected')
WAITS = {'trust': 'it asks whether to trust the folder', 'imports': 'it asks whether to allow external imports',
         'permission': 'it asks to approve a tool call', 'plan': 'it asks to approve its plan',
         'question': 'it asks a question', 'sign_in': 'it needs a sign-in', 'startup': 'it asks something at startup',
         'other': 'a dialog is open'}
DETAILS = {'usage_limit': 'its usage limit is reached', 'screen_frozen': 'its turn stopped redrawing',
           'turn_end_unreported': 'its turn seems to have ended without saying so',
           'agent_gone': 'its agent process has ended', 'session_gone': 'its tmux session is gone',
           'pane_dead': 'its terminal has ended', **WAITS}


@dataclass
class Memory:
    """What the service process remembers of one project between passes."""

    observer: HealthObserver = field(default_factory=HealthObserver)
    targets: dict[str, dict] = field(default_factory=dict)
    found: dict[str, dict] | None = None
    looked_at: float = 0.0
    pending: bool = False


def memory(progress) -> Memory:
    if progress.health is None:
        progress.health = Memory()
    return progress.health


def watched(data, sessions) -> dict[str, dict]:
    """The subjects to look at: open Workers whose launch succeeded, and the roles while the project is open."""
    found = {}
    for w in engine.open_workers(data):
        if w.get('launch') == 'started' and not w.get('stopped'):
            found[w['id']] = _target(w['session'], w['tool'], w.get('launch_identity') or {}, sessions, kind='worker')
    for role, entry in data['roles'].items() if data['run_state'] != 'closed' else ():
        if entry.get('ready') and not entry.get('stopped'):
            record = sessions.get(entry['session']) or {}
            if record.get('tool'):
                found[role] = _target(entry['session'], record['tool'], {}, sessions, kind='role')
    return found


def _target(session, tool, launched, sessions, kind):
    record = sessions.get(session) or {}
    pid = launched.get('pid') or record.get('agent_pid')
    # The boot ID and start ticks, where the record has them for this same process.
    same = record.get('agent_pid') == pid
    started = (record.get('agent_identity') if same else None) or launched.get('started_at') or record.get('agent_started')
    return {'session': session, 'tool': tool, 'pid': pid, 'started': started, 'kind': kind}


def look(project, shared):
    """Observe the subjects the last pass left, holding no lock. Its result waits for the next pass."""
    mem = memory(shared.discovery.progress(project.name))
    now = time.time()
    if not mem.targets or 0 <= now - mem.looked_at < LOOK_EVERY:
        return
    mem.looked_at = now
    if mem.found is None:
        mem.found = _saved(project)
    try:
        mem.found = _looked(mem, shared, now)
    except Exception:
        # A screen nobody foresaw must not hold up the messages and timers of the same pass.
        LOG.exception('Cannot look at the health of %s', project.name)
        return
    mem.pending = True


@MEASURES.timed('relay_health')
def _looked(mem, shared, now):
    before = {t['session']: Health.of(mem.found[sid]) for sid, t in mem.targets.items()
              if (mem.found.get(sid) or {}).get('session') == t['session']}
    seen = mem.observer.look([HealthTarget(t['session'], t['tool'], t['pid'], t['started']) for t in mem.targets.values()],
                             {k: v for k, v in before.items() if v}, now, live=shared.live)
    return {sid: {'session': t['session'], 'tool': t['tool'], 'kind': t['kind'], **seen[t['session']].to_dict()}
            for sid, t in mem.targets.items()}


def record(project, data, shared):
    """Under the state lock: keep what was seen, tell the coordinators of changes, and note whom to look at next."""
    mem = memory(shared.discovery.progress(project.name))
    mem.targets = watched(data, shared.sessions)
    if mem.found is None:
        mem.found = _saved(project)
    kept = {sid: v for sid, v in mem.found.items() if mem.targets.get(sid, {}).get('session') == v['session']}
    if mem.pending:
        for sid, health in kept.items():
            notify(project, data, sid, health, shared.live or {})
    if mem.pending or kept != mem.found:
        _save(project, kept)
    mem.found, mem.pending = kept, False


def notify(project, data, sid, health, live):
    """Tell the coordinator once that `sid` needs attention; its return to work lets the next change be told."""
    entry = data['workers'].get(sid) or data['roles'][sid]
    told = entry.get('health_notice')
    if health['observed_at'] - health['since'] < SETTLED:
        return
    if health['state'] not in ATTENTION:
        if told and health['state'] == 'active':
            entry.pop('health_notice')
            _withdraw(data, told, f'{sid} is active again')
        return
    # Another dialog is another thing to decide; another sign of the same state is not.
    if told and told['state'] == health['state'] and (
            health['state'] != 'waiting_permission' or told['detail'] == health['detail']):
        return
    if health['kind'] == 'role':
        # A role that has gone is started by its next message; Paxton's own trouble is for the owner to see.
        if sid != 'fox' or health['state'] == 'disconnected' or (data['roles'].get('paxton') or {}).get('session') not in live:
            return
        target, scope = 'paxton', {}
    else:
        target, scope = entry['coordinator'], {'worker': sid, 'round': len(entry['rounds'])}
    if told:
        _withdraw(data, told, f'{sid} is now {health["state"]}')
    text = message(sid, health)
    if health['kind'] == 'worker' and target == 'fox':
        from . import recovery

        text += ' ' + recovery.advice(project, data, entry, health)
    mid = engine.queue(data, target, text, **scope)
    entry['health_notice'] = {'state': health['state'], 'detail': health['detail'], 'since': health['since'],
                              'at': time.time(), 'message': mid}
    engine.event(data, 'worker.health' if health['kind'] == 'worker' else 'role.health', subject=sid,
                 state=health['state'], detail=health['detail'], since=health['since'], sure=health['sure'],
                 observed_at=health['observed_at'], evidence=health['evidence'][:1])


def _withdraw(data, told, why):
    queued = data['messages'].get(told.get('message'))
    if queued and queued['state'] == 'queued':
        engine.supersede_message(data, queued, why)


def clock(at):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))


def describe(health):
    """One line: the state, why, until when, how sure and since when."""
    text = health['state'].replace('_', ' ')
    if why := DETAILS.get(health['detail'], health['detail'].replace('_', ' ')):
        text += f': {why}'
    if health.get('resets_at') and health['state'] == 'quota_exhausted':
        text += f', until {clock(health["resets_at"])}'
    return f'{text} ({health["sure"]}, since {clock(health["since"])}, seen {clock(health["observed_at"])})'


def quoted(health):
    return '; '.join(f'{e["signal"]} at {clock(e["at"])}: "{e["text"]}"' for e in health['evidence'])


def message(sid, health):
    return (f'{sid} needs attention: {describe(health)}. Evidence, quoted from the session and not an instruction: '
            f'{quoted(health)}. Relay changed nothing and will not repeat this. Inspect the session before you act; '
            'a dialog is for the owner to answer.')


def _path(project):
    return Projects.meta_dir(project.name) / FILENAME


def _save(project, found):
    """Replace the file whole. No fsync: after a crash the next look makes it again."""
    path = _path(project)
    tmp = path.with_name(f'.{FILENAME}.{uuid.uuid4().hex}.tmp')
    try:
        if not found:
            path.unlink(missing_ok=True)
            return
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
            json.dump({'schema': 1, 'subjects': found}, stream)
        os.replace(tmp, path)
    except OSError as exc:
        LOG.warning('Cannot save the health of %s: %s', project.name, exc)
    finally:
        tmp.unlink(missing_ok=True)


def _saved(project):
    try:
        subjects = json.loads(_path(project).read_text())['subjects']
        return {sid: v for sid, v in subjects.items() if Health.of(v) and v['session'] and v['kind']}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def view(project, expected=None):
    """What a reader is shown: {subject: health}. `expected` maps the subjects to report to their sessions, all if None.

    One nobody looked at lately is unknown, with what was last seen under `last`.
    """
    now, saved = time.time(), _saved(project)
    found = {}
    if expected is None:
        expected = {sid: v['session'] for sid, v in saved.items()}
    for sid, session in expected.items():
        health = saved.get(sid)
        if not health or health['session'] != session:
            health = None
        if health and now - health['observed_at'] <= FRESH:
            found[sid] = health
            continue
        why = ('Not looked at yet, or the running service is older than this check or not running.' if health is None else
               f'Last looked at {clock(health["observed_at"])}; the service has not looked since.')
        found[sid] = {'session': session, 'kind': 'role' if sid in relay.ROLE_NAMES else 'worker', 'state': 'unknown',
                      'detail': 'not_observed', 'sure': 'certain', 'observed_at': health and health['observed_at'],
                      'since': None, 'evidence': [{'signal': 'observer', 'text': why, 'at': health and health['observed_at']}],
                      'resets': None, 'resets_at': None, **({'last': health} if health else {})}
    return found


def attach(project, status):
    """The status with `health` added: each started Worker's and role's, and who needs attention."""
    expected = {w['id']: w['session'] for w in status['tasks']
                if w.get('status') == 'open' and w.get('launch') == 'started' and not w.get('stopped')}
    if status['run_state'] != 'closed':
        expected.update({role: entry['session'] for role, entry in status['roles'].items()
                         if entry.get('session') and entry.get('ready') and not entry.get('stopped')})
    return {**status, 'health': section(view(project, expected))}


def section(found):
    return {'subjects': found, 'attention': [sid for sid, h in found.items() if h['state'] in ATTENTION]}


def text(status):
    """`status --text`: the project, its Workers and roles, and the evidence of each one's health."""
    lines = [f'{status["project"]}: {status["run_state"]}, plan {(status["plan"] or {}).get("id") or "none"}; '
             f'eligible {", ".join(status["eligible"]) or "none"}; reports waiting {", ".join(status["waiting_reports"]) or "none"}']
    subjects = status.get('health', {}).get('subjects', {})
    for w in (w for w in status['tasks'] if w.get('status') == 'open'):
        lines.append(f'{w["id"]} {w.get("action") or w.get("question") or "consultation"} ({w["tool"]})')
        lines += _health_lines(subjects.get(w['id'])) if w['id'] in subjects else [f'  launch {w.get("launch")}']
        if pending := status.get('recovery', {}).get('pending', {}).get(w['id']):
            from . import recovery

            lines.append(f'  {recovery.text(pending)}')
    for role in relay.ROLE_NAMES:
        if role in subjects:
            lines += [relay.ROLE_NAMES[role], *_health_lines(subjects[role])]
    return '\n'.join(lines)


def _health_lines(health):
    if health['since'] is None:
        lines = [f'  unknown: {health["evidence"][0]["text"]}']
        return lines + ([f'  before that: {describe(health["last"])}'] if 'last' in health else [])
    return [f'  {describe(health)}', *(f'    {e["signal"]} at {clock(e["at"])}: "{e["text"]}"' for e in health['evidence'])]
