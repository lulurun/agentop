"""How a project's past Workers turned out, per tool, model and tier, from Relay's own records.

The rules, and what is left out and why, are in docs/0_13_01_relay.md 7.9.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from statistics import median

from . import meter

# A share is judged on the latest JUDGED Workers of the last MAX_AGE_SECONDS, and says nothing below NEEDED of them.
NEEDED = 8
JUDGED = 10
MAX_AGE_SECONDS = 30 * 24 * 3600
# Percentage points behind the best before a model is set aside.
CLEAR_GAP = 40
# A model set aside is tried again once this many Workers of the tier went elsewhere.
RETRY_AFTER = 5

COUNTED = ('first_round', 'later_round', 'replaced', 'given_up')
NEVER_RAN = ('queued', 'starting', 'replacement-pending', 'denied', 'uncertain', 'failed', 'withdrawn')
# A clock step may leave a record slightly ahead of now; one further ahead is damaged.
CLOCK_SLACK = 60


def when(value, now) -> float | None:
    """A recorded time which can be compared, or None."""
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= now + CLOCK_SLACK:
        return None
    return value


def tier_of(worker) -> str | None:
    """The tier its work was given, or None where nobody said: naming a model says nothing about the work."""
    basis = worker.get('selection_basis')
    if not isinstance(basis, dict):
        return None
    choice = basis.get('choice')
    if isinstance(choice, dict) and isinstance(choice.get('requested'), dict):
        asked = choice['requested']
        found = asked.get('tier') or (None if asked.get('model') else basis.get('tier'))
    else:
        found = basis.get('tier') if basis.get('mode') == 'auto' else None
    return found if isinstance(found, str) else None


def _rounds(worker) -> list:
    return [r for r in worker['rounds'] if isinstance(r, dict)]


def _ran(worker) -> bool:
    if any(r.get('reported_at') for r in _rounds(worker)):
        return True
    stops = [worker.get(key) for key in ('operator_stop', 'budget_stop')]
    return (worker.get('launch') not in NEVER_RAN
            and not any(isinstance(s, dict) and s.get('outcome') == 'not-started' for s in stops))


def _verdict(worker, opened, closed, turns) -> str:
    """One of COUNTED, or why this attempt says nothing about its model."""
    status, rounds = worker.get('status'), _rounds(worker)
    if status == 'open':
        return 'unfinished'
    if not _ran(worker):
        return 'never-started'
    decision = worker.get('acceptance_decision')
    pushed = any(r.get('feedback_kind') in ('gap', 'better') for r in rounds)
    if status == 'accepted':
        if isinstance(decision, dict) and decision.get('reason') == 'accepted-partial':
            return 'unfinished'
        return 'later_round' if pushed else 'first_round'
    # A push-back is a judgement of the work, whatever ended the attempt later.
    if status == 'replaced':
        return 'replaced' if pushed else 'replaced-unjudged'
    if status != 'failed':
        return 'damaged'
    if pushed:
        return 'given_up'
    if worker.get('budget_stop'):
        return 'budget-stopped'
    if worker.get('operator_stop'):
        return 'stopped'
    if any(opened < at <= closed for at in turns):
        return 'direction-changed'
    reported = [r for r in rounds if r.get('reported_at')]
    if not reported:
        return 'no-report'
    return 'blocked' if reported[-1].get('blocked') else 'given_up'


def _turns(data, now) -> list[float]:
    """When a new plan or a close made Fox end running work, whatever its quality."""
    plans = data.get('plans') if isinstance(data.get('plans'), dict) else {}
    found = [p.get('created_at') for p in plans.values() if isinstance(p, dict)]
    found += [e.get('at') for e in data.get('events', []) if isinstance(e, dict) and e.get('kind') == 'paxton.close']
    return [at for value in found if (at := when(value, now)) is not None]


def _attempts(data, now):
    """(worker, opened) of each readable Fox attempt, oldest first."""
    found = []
    workers = data.get('workers')
    for wid, w in (workers.items() if isinstance(workers, dict) else ()):
        if not isinstance(w, dict) or w.get('coordinator') != 'fox':
            continue
        opened = when(w.get('opened_at'), now)
        if (opened is None or not isinstance(w.get('rounds'), list) or not isinstance(w.get('model'), (str, type(None)))
                or not all(isinstance(w.get(key), str) for key in ('tool', 'action', 'plan', 'id'))):
            continue
        found.append((opened, len(wid), wid, w))
    return [(w, opened) for opened, _, _, w in sorted(found, key=lambda item: item[:3])]


def _spent(data, attempts) -> dict:
    """Noncached tokens per attempt; None when any of its samples is unknown."""
    spent = {}
    for row in meter.rows(data):
        where = row.get('assignment') if isinstance(row, dict) else None
        attempt = where.get('attempt') if isinstance(where, dict) else None
        if not isinstance(attempt, str) or attempt not in attempts:
            continue
        count = row['tokens'].get('noncached') if isinstance(row.get('tokens'), dict) else None
        known = spent.get(attempt, 0)
        spent[attempt] = known + count if type(count) is int and known is not None else None
    return spent


def _worked(worker, now) -> float | None:
    """Seconds from each round's start to its report: waiting for Fox is not the model's time."""
    total = 0
    for r in _rounds(worker):
        sent, reported = when(r.get('sent_at'), now), when(r.get('reported_at'), now)
        if sent is None or reported is None or reported < sent:
            return None
        total += reported - sent
    return total


def _middle(values) -> dict:
    known = [v for v in values if v is not None]
    return {'median': median(known) if known else None, 'known': len(known), 'of': len(values)}


def gather(data, tier, now) -> dict:
    """{(tool, model): record} of the project's comparable Workers of `tier`. An unknown is None, never 0."""
    attempts = _attempts(data, now)
    turns = _turns(data, now)
    worked_on, kept, left_out, opened_at = set(), defaultdict(list), defaultdict(Counter), defaultdict(list)
    for w, opened in attempts:
        key = (w['tool'], w.get('model'))
        action = (w['plan'], w['action'])
        inherits = bool(w.get('replaces')) or action in worked_on
        if _ran(w):
            worked_on.add(action)
        known_tier = tier_of(w)
        if known_tier is not None and known_tier != tier:
            continue
        if known_tier == tier:
            opened_at[key].append(opened)
        closed = when(w.get('closed_at'), now)
        if w.get('status') != 'open' and closed is None:
            verdict = 'damaged'
        else:
            verdict = _verdict(w, opened, closed, turns)
        if verdict in COUNTED:
            verdict = ('tier-not-given' if known_tier is None else 'inherited' if inherits
                       else 'model-not-recorded' if not isinstance(key[1], str)
                       else 'old' if closed < now - MAX_AGE_SECONDS else verdict)
        if verdict in COUNTED:
            kept[key].append((closed, len(w['id']), w['id'], verdict, w))
        else:
            left_out[key][verdict] += 1
    latest = {key: sorted(found, key=lambda item: item[:3])[-JUDGED:] for key, found in kept.items()}
    spent = _spent(data, {w['id'] for found in latest.values() for *_, w in found})
    every = [at for found in opened_at.values() for at in found]
    records = {}
    for key in sorted({*latest, *left_out, *opened_at}, key=lambda k: (k[0], str(k[1]))):
        found = latest.get(key, [])
        tally = Counter(verdict for *_, verdict, _ in found)
        done = [w for *_, verdict, w in found if verdict in ('first_round', 'later_round')]
        last = max(opened_at[key], default=None)
        records[key] = {
            'counted': len(found), 'needed': NEEDED, **{name: tally[name] for name in COUNTED},
            'share': round(100 * tally['first_round'] / len(found)) if found else None,
            'from': found[0][0] if found else None, 'to': found[-1][0] if found else None,
            'left_out': dict(sorted(left_out[key].items())),
            'elsewhere_since': None if last is None else sum(at > last for at in every),
            'signed_off_tokens': _middle([spent.get(w['id']) for w in done]),
            'signed_off_seconds': _middle([_worked(w, now) for w in done])}
    return records


def _told(tool, record) -> str:
    return f'{record["first_round"]} of its last {record["counted"]} for {tool}'


def narrow(pool, records, tier) -> tuple[list, list, str | None, str | None]:
    """(pool, set aside, 'outcomes' | 'retry' | None, in words) for `pool`, a list of (tool, model ID).

    Models clearly behind the best measured one step aside. One with too few comparable Workers is never behind.
    """
    judged = {key: r for key in pool if (r := records.get(key)) and r['counted'] >= NEEDED}
    if len(judged) < 2:
        return pool, [], None, None
    best = max(judged, key=lambda k: (judged[k]['first_round'] / judged[k]['counted'], k))
    top, of = judged[best]['first_round'], judged[best]['counted']
    # In whole numbers: a rounded share must not decide.
    behind = [key for key, r in judged.items()
              if 100 * (top * r['counted'] - r['first_round'] * of) >= CLEAR_GAP * of * r['counted']]
    if not behind:
        return pool, [], None, None
    due = [key for key in behind if judged[key]['elsewhere_since'] >= RETRY_AFTER]
    shown = sorted(due or behind)
    share = (f'{tier} Workers signed off in the first round: {", ".join(_told(k[0], judged[k]) for k in shown)}, '
             f'against {_told(best[0], judged[best])}')
    names = ', '.join(tool for tool, _ in shown)
    if due:
        return due, [], 'retry', f'{names} tried again, as {RETRY_AFTER} or more Workers went elsewhere since ({share})'
    return [key for key in pool if key not in behind], behind, 'outcomes', f'{names} set aside on past outcomes ({share})'
