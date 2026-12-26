"""The one message a coordinator gets when a Worker or role needs attention, with what follows from it.

Between health, which only observes, and recovery, which acts: this writes to the records and touches no session.
"""

from __future__ import annotations

import time

from . import health, quotes, records, recovery
from . import recovery_policy as policy


def tell(project, data, sid, seen, live):
    """Tell the coordinator once that `sid` needs attention; its return to work lets the next change be told."""
    entry = data['workers'].get(sid) or data['roles'][sid]
    told = entry.get('health_notice')
    if seen['observed_at'] - seen['since'] < policy.SETTLED:
        return
    if seen['state'] not in health.ATTENTION:
        if told and seen['state'] == 'active':
            entry.pop('health_notice')
            _withdraw(data, told, f'{sid} is active again')
        return
    # Another dialog is another thing to decide; another sign of the same state is not.
    if told and told['state'] == seen['state'] and (
            seen['state'] != 'waiting_permission' or told['detail'] == seen['detail']):
        return
    if seen['kind'] == 'role':
        # A role that has gone is started by its next message; Paxton's own trouble is for the owner to see.
        if sid != 'fox' or seen['state'] == 'disconnected' or (data['roles'].get('paxton') or {}).get('session') not in live:
            return
        target, scope = 'paxton', {}
    else:
        target, scope = entry['coordinator'], {'worker': sid, 'round': len(entry['rounds'])}
    if told:
        _withdraw(data, told, f'{sid} is now {seen["state"]}')
    text = message(sid, seen)
    if seen['kind'] == 'worker' and target == 'fox':
        text += ' ' + _advice(project, data, entry, seen)
    mid = records.queue(data, target, text, **scope)
    entry['health_notice'] = {'state': seen['state'], 'detail': seen['detail'], 'since': seen['since'],
                              'at': time.time(), 'message': mid}
    records.event(data, 'worker.health' if seen['kind'] == 'worker' else 'role.health', subject=sid,
                 state=seen['state'], detail=seen['detail'], since=seen['since'], sure=seen['sure'],
                 observed_at=seen['observed_at'], evidence=seen['evidence'][:1])


def _advice(project, data, w, seen):
    auto = recovery.automatic(project)
    replaced = policy.will_replace(seen, auto, policy.used(data, w)) and recovery.ended_by(w) != 'closed'
    return policy.advice(w, seen, auto, replaced, time.time())


def _withdraw(data, told, why):
    queued = data['messages'].get(told.get('message'))
    if queued and queued['state'] == 'queued':
        records.supersede_message(data, queued, why)


def message(sid, seen):
    return (f'{sid} needs attention: {health.describe(seen)}. {quotes.NOTICE}{quotes.quote(seen["evidence"])}. '
            'Relay changed nothing and will not repeat this. Inspect the session before you act; '
            'a dialog is for the owner to answer.')
