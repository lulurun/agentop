"""Status as its readers get it: account.py's account of the records, with recovery and health put in.

Neither of those knows of the other or of status. What is added here is only read, never decided.
"""

from __future__ import annotations

from . import health
from . import recovery_policy as policy
from .names import ROLE_NAMES
from .wording import clock


def with_recovery(found, data):
    """account.overview's answer with `recovery`, which readers have always found after `usage`."""
    shown = {}
    for key, value in found.items():
        shown[key] = value
        if key == 'usage':
            shown['recovery'] = recovery(data, policy.automatic(found['settings']))
    return shown


def recovery(data, automatic) -> dict:
    """Whether it is on, what is under way or held and why, and late reports of the current plan."""
    open_ = [w for w in data['workers'].values() if w['status'] == 'open' and w['coordinator'] == 'fox']
    return {'automatic': automatic, 'limit_per_action': policy.LIMIT,
            'pending': {w['id']: {**{k: w['recovery'].get(k) for k in ('cause', 'state', 'because', 'text', 'found_at', 'due_at',
                                                                      'until')}, 'used': policy.used(data, w)}
                        for w in open_ if w.get('recovery')},
            'held_launches': {w['id']: w['writer_hold']['text'] for w in open_ if w.get('writer_hold') and w.get('launch') == 'queued'},
            'late_reports': [{'worker': w['id'], 'action': w['action'], 'replaced_by': w['replaced_by'], **r}
                             for w in data['workers'].values() if w['plan'] == data['current_plan']
                             for r in w.get('late_reports', ())]}


def with_health(project, found):
    """The status with `health` added: each started Worker's and role's, and who needs attention."""
    expected = {w['id']: w['session'] for w in found['tasks']
                if w.get('status') == 'open' and w.get('launch') == 'started' and not w.get('stopped')}
    if found['run_state'] != 'closed':
        expected.update({role: entry['session'] for role, entry in found['roles'].items()
                         if entry.get('session') and entry.get('ready') and not entry.get('stopped')})
    return {**found, 'health': health.section(health.view(project, expected))}


def text(found):
    """`status --text`: the project, its Workers and roles, and the evidence of each one's health."""
    lines = [f'{found["project"]}: {found["run_state"]}, plan {(found["plan"] or {}).get("id") or "none"}; '
             f'eligible {", ".join(found["eligible"]) or "none"}; reports waiting {", ".join(found["waiting_reports"]) or "none"}']
    subjects = found.get('health', {}).get('subjects', {})
    for w in (w for w in found['tasks'] if w.get('status') == 'open'):
        lines.append(f'{w["id"]} {w.get("action") or w.get("question") or "consultation"} ({w["tool"]})')
        lines += _health_lines(subjects.get(w['id'])) if w['id'] in subjects else [f'  launch {w.get("launch")}']
        if pending := found.get('recovery', {}).get('pending', {}).get(w['id']):
            lines.append(f'  {_recovery_line(pending)}')
    for role in ROLE_NAMES:
        if role in subjects:
            lines += [ROLE_NAMES[role], *_health_lines(subjects[role])]
    return '\n'.join(lines)


def _recovery_line(pending):
    said = pending.get('text') or f'it waits until {clock(pending["due_at"])}'
    return f'recovery {pending["state"]} ({pending["cause"].replace("_", " ")}): {said}'


def _health_lines(seen):
    if seen['since'] is None:
        lines = [f'  unknown: {seen["evidence"][0]["text"]}']
        return lines + ([f'  before that: {health.describe(seen["last"])}'] if 'last' in seen else [])
    return [f'  {health.describe(seen)}', *(f'    {e["signal"]} at {clock(e["at"])}: "{e["text"]}"' for e in seen['evidence'])]
