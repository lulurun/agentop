"""The rules of a provider policy: which agent tools a project prefers, falls back to and excludes (docs/0_13_01_relay.md 7.8).

providers.py reads and changes the one in force.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass

from agentop import harnesses

from . import chooser, errors, quota, records
from .names import ROLE_NAMES

KEY = 'providers'
# Relay's own record that a policy was set, so one lost from project.json is noticed rather than taken as none.
RECORD = 'provider_policy'
LISTS = ('prefer', 'fallback', 'exclude')
ROLES = {'prefer': 'preferred', 'fallback': 'fallback', 'exclude': 'excluded'}
UNLISTED = 'unlisted'
COMMAND = 'agentop relay providers'


class Refused(errors.Conflict):
    """No start: `reason` is a stable code, and `considered` says what became of each provider."""

    def __init__(self, message, reason, considered=()):
        super().__init__(message)
        self.reason, self.considered = reason, list(considered)


@dataclass(frozen=True)
class Policy:
    prefer: tuple = ()
    fallback: tuple = ()
    exclude: tuple = ()
    configured: bool = False
    problem: str | None = None
    token: str = 'none'

    def role(self, tool: str) -> str:
        return next((ROLES[key] for key in LISTS if tool in getattr(self, key)), UNLISTED)

    def lists(self) -> dict:
        return {key: list(getattr(self, key)) for key in LISTS}


NONE = Policy()


def parse(value) -> dict:
    """The policy as stored: three lists of known tools. Raises ValueError, naming what is wrong."""
    if not isinstance(value, dict):
        raise ValueError('A provider policy is an object with prefer, fallback and exclude')  # noqa: TRY004
    if unknown := sorted(set(value) - set(LISTS)):
        raise ValueError(f'A provider policy has no {", ".join(map(str, unknown))}; it takes {", ".join(LISTS)}')
    known, seen, found = harnesses.names(), {}, {}
    for key in LISTS:
        names = value.get(key, [])
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise ValueError(f'{key} must be a list of provider names')
        for name in names:
            if name not in known:
                raise ValueError(f'Unknown provider {name!r} in {key}. Choose from {", ".join(known)}')
            if name in seen:
                raise ValueError(f'{name} is named twice in {key}' if seen[name] == key else
                                 f'{name} is both {ROLES[seen[name]]} and {ROLES[key]}. Name it once')
            seen[name] = key
        found[key] = list(names)
    if not seen:
        raise ValueError('The policy names no provider. Clear it instead')
    if set(found['exclude']) == set(known):
        raise ValueError('Every provider is excluded, so nothing could run. Leave at least one')
    if found['fallback'] and not found['prefer']:
        raise ValueError('A fallback needs a preferred provider to fall back from')
    return found


def _token(settings) -> str:
    if not isinstance(settings, dict) or KEY not in settings:
        return 'none'
    return hashlib.sha256(json.dumps(settings[KEY], sort_keys=True).encode()).hexdigest()[:12]


def read(settings, data) -> Policy:
    """The policy in a project's settings; `problem` is set when one exists, or did, and cannot be read."""
    token = _token(settings)
    if not isinstance(settings, dict):
        return Policy(problem="the project's settings are not an object", token=token)
    if KEY in settings:
        try:
            found = parse(settings[KEY])
        except ValueError as exc:
            return Policy(problem=f'settings.{KEY} in .project/project.json is not valid: {exc}', token=token)
        return Policy(**{key: tuple(names) for key, names in found.items()}, configured=True, token=token)
    record = data.get(RECORD)
    if record is None or (isinstance(record, dict) and 'policy' in record and record['policy'] is None):
        return NONE
    was = describe(record['policy']) if isinstance(record, dict) and isinstance(record.get('policy'), dict) else ''
    return Policy(problem=f'settings.{KEY} is missing from .project/project.json, though a policy was set'
                          + (f' ({was})' if was else ''), token=token)


def describe(lists) -> str:
    return '; '.join(f'{ROLES[key]} {", ".join(map(str, lists[key]))}' for key in LISTS
                     if isinstance(lists.get(key), list) and lists[key])


def unreadable(policy) -> str:
    return (f"This project's provider policy cannot be read: {policy.problem}. Nothing is started while an exclusion "
            f'might be lost. Set it again with `{COMMAND} --prefer … --fallback … --exclude …` (none for an empty '
            f'list), or remove it with `{COMMAND} --clear`')


def _alternatives(policy) -> str:
    allowed = [f'{name} ({policy.role(name)})' for name in
               (*policy.prefer, *policy.fallback, *(n for n in harnesses.names() if policy.role(n) == UNLISTED))]
    return ' or '.join(allowed)


def refusal(policy: Policy, tool: str, override=None) -> Refused | None:
    """Why `tool` may not start under `policy`. An `override` holds for the policy it was approved under."""
    if policy.problem:
        return Refused(unreadable(policy), 'provider_policy_unreadable')
    if tool not in policy.exclude:
        return None
    if isinstance(override, dict) and override.get('provider') == tool and override.get('policy') == policy.token:
        return None
    lapsed = ' (it was approved for this Worker, but the policy has changed since)' if override else ''
    return Refused(f"{tool} is excluded by this project's provider policy{lapsed}. Allowed: {_alternatives(policy)}",
                   'provider_excluded')


def _at_limit(verdict) -> bool:
    used = verdict.get('used_percent')
    return verdict['state'] == 'exhausted' and (used is None or used >= 100 or bool(verdict.get('reason')))


def finding(name, verdict, now) -> tuple[str | None, str]:
    """What counts against an allowed provider, as a code and in words."""
    if verdict['state'] == 'unavailable':
        return 'unavailable', verdict['reason']
    if verdict['state'] == 'exhausted':
        said = chooser._said(name, verdict).removeprefix(f'{name} ')
        return ('limit-reached' if _at_limit(verdict) else 'near-limit'), said
    if chooser._failing({**chooser.NO_HISTORY, **(verdict.get('history') or {})}, now):
        return 'recent-launch-failure', 'its last launch failed within the hour'
    return None, 'quota unknown' if verdict['state'] == 'unknown' else f'at {verdict["used_percent"]:.0f}%'


def choose(policy: Policy, tier, installed, seen, *, named_tool=None, named_model=None, approval=None, by=None,
           unavailable=None, accounts=None, history=None, outcomes=None, fixed=None, now=None) -> dict:
    """chooser.choose within the policy; `basis.policy` says what was considered and why each was ruled out.

    With no policy it is chooser.choose itself. Raises Refused rather than ever taking an excluded provider.
    """
    now = time.time() if now is None else now
    if policy.problem:
        raise Refused(unreadable(policy), 'provider_policy_unreadable')
    if approval is not None:
        approval = records.text(approval, 'the approval for an excluded provider')
        if not named_tool or named_tool not in policy.exclude:
            raise ValueError('--allow-excluded goes with --tool naming a provider this project excludes')

    def pick(names, tool=None):
        return chooser.choose(tier, names, seen, named_tool=tool, named_model=named_model, unavailable=unavailable,
                              accounts=accounts, history=history, outcomes=outcomes, fixed=fixed, now=now)

    if not policy.configured:
        return pick(installed, named_tool)
    if named_tool:
        return _named(policy, named_tool, pick(installed, named_tool), approval, by, now)

    ranked = [*policy.prefer, *policy.fallback]
    groups = [[n] for n in ranked if n in installed]
    groups.append([n for n in installed if policy.role(n) == UNLISTED])
    verdicts, picks = {}, []
    for group in filter(None, groups):
        try:
            found = pick(group)
            verdicts.update(found['basis']['providers'])
            room = [n for n in group if not _at_limit(verdicts.get(n, {'state': 'unknown'}))]
            if _at_limit(verdicts[found['tool']]) and room:
                found = pick(room)
        except chooser.NoProvider:
            verdicts.update({n: {'state': 'unavailable', 'reason': (unavailable or {}).get(n, 'not a known tool')}
                             for n in group})
            continue
        picks.append((found, finding(found['tool'], verdicts[found['tool']], now)[0]))
    offered = {name: model for found, _ in picks for name, model in found['trace']['models'].items()}
    # Preference holds among providers with room; one near its limit or just failing goes behind the rest.
    chosen = next((found for wanted in (None, 'recent-launch-failure', 'near-limit')
                   for found, against in picks if against == wanted), None)

    considered = []
    unlisted = [n for n in harnesses.names() if policy.role(n) == UNLISTED]
    for name in (*ranked, *unlisted, *policy.exclude):
        entry = {'provider': name, 'role': policy.role(name), 'outcome': 'ruled-out'}
        if name in policy.exclude:
            entry.update(reason='excluded', detail='excluded by the project policy')
        elif name not in installed:
            entry.update(reason='not-installed', detail='not installed')
        else:
            reason, detail = finding(name, verdicts.get(name, {'state': 'unavailable', 'reason': 'lists no model'}), now)
            entry.update(reason=reason, detail=detail)
            if chosen and name == chosen['tool']:
                entry['outcome'] = 'chosen'
            elif reason is None and chosen and chosen['trace']['passed_over'].get(name) == 'outcomes':
                entry.update(outcome='not-needed', reason='weaker-outcomes')
            elif reason is None:
                entry.update(outcome='not-needed', reason='lower-preference')
        considered.append(entry)
    ruled = [f'{c["provider"]} ({c["role"]}): {c["detail"]}' if c['reason'] != 'excluded' else f'{c["provider"]}: excluded'
             for c in considered if c['outcome'] == 'ruled-out']
    if chosen is None:
        raise Refused('No provider this project allows can run a Worker now: ' + '; '.join(ruled)
                      + f'. Excluded providers are never used instead. Fix one of these, name an allowed one with '
                        f'--tool to try it anyway, or have the owner change the policy (`{COMMAND}`)',
                      'no_provider', considered)
    tool, basis = chosen['tool'], chosen['basis']
    role = policy.role(tool)
    basis['providers'] = {**verdicts, **{n: {'state': 'excluded', 'reason': 'excluded by the project policy'}
                                         for n in policy.exclude}}
    basis['policy'] = {**policy.lists(), 'token': policy.token, 'named': False, 'role': role,
                       'fallback': bool(policy.prefer) and role != 'preferred', 'considered': considered}
    trace = chosen['trace']
    trace['models'] = offered
    trace['passed_over'] = {**{n: 'preference' for n in offered if n != tool}, **trace['passed_over']}
    if role != UNLISTED:
        trace['decided_by'] = 'preference'
    why = f'{tier}: {tool} ({role}) by the project policy' + (f'; {"; ".join(ruled)}' if ruled else '')
    return {**chosen, 'why': f'{why}; {basis["rule"]}, so {tool}'}


def _named(policy, tool, selection, approval, by, now):
    role = policy.role(tool)
    override = None
    if role == 'excluded':
        if approval is None:
            raise Refused(f"{refusal(policy, tool)}. Leave out --tool to let Relay pick one. If the owner approves "
                          f'{tool} for this one Worker, add --allow-excluded "THE OWNER\'S APPROVAL"', 'provider_excluded',
                          [{'provider': tool, 'role': role, 'outcome': 'ruled-out', 'reason': 'excluded',
                            'detail': 'excluded by the project policy'}])
        override = {'provider': tool, 'approval': approval, 'at': now, 'by': by, 'policy': policy.token}
        selection.update(override=override, why=f'{selection["why"]}; excluded by the project policy, and approved '
                                                f'for this one Worker: {approval}')
    fallback = bool(policy.prefer) and role != 'preferred'
    if fallback and not override:
        selection['why'] += f'; {role}, though the project prefers {", ".join(policy.prefer)}'
    selection['basis']['policy'] = {
        **policy.lists(), 'token': policy.token, 'named': True, 'role': role, 'fallback': fallback,
        'considered': [{'provider': tool, 'role': role, 'outcome': 'chosen',
                        'reason': 'exclusion-overridden' if override else 'named', 'detail': 'named by the caller'}]}
    return selection


def view(project, data) -> dict:
    """What status shows: the policy, and the open Workers it was overridden for or no longer allows."""
    policy = read(project.settings, data)
    if not policy.configured and not policy.problem:
        return {'configured': False}
    workers = [w for w in data['workers'].values() if w['status'] == 'open']
    return {'configured': policy.configured, 'problem': policy.problem, **policy.lists(),
            'overrides': [{'worker': w['id'], **w['provider_override']} for w in workers if w.get('provider_override')],
            'excluded_open': [w['id'] for w in workers if w['tool'] in policy.exclude]}


def report(project, data) -> dict:
    """The policy, with every provider's role and why one can't be used now, as last seen: it runs no tool."""
    policy, now = read(project.settings, data), time.time()
    installed = [h.name for h in harnesses.installed()]
    past = quota.history(data, installed, now)
    observed = {}
    for event in reversed(data.get('events', [])):
        if event['at'] < now - chooser.FRESH_SECONDS:
            break
        if event['kind'] == 'provider.quota-observed':
            observed.setdefault(event['tool'], event)
    roles = {role: (project.settings.get(role) or {}).get('tool') for role in ROLE_NAMES}
    rows = []
    ranked = [*policy.prefer, *policy.fallback]
    for name in (*ranked, *(n for n in harnesses.names() if n not in ranked)):
        reason = detail = None
        if policy.problem:
            reason, detail = 'policy-unreadable', 'the policy cannot be read'
        elif name in policy.exclude:
            reason, detail = 'excluded', 'excluded by the project policy'
        elif name not in installed:
            reason, detail = 'not-installed', 'not installed'
        elif (seen := observed.get(name)) and seen.get('state') == 'exhausted':
            reason, detail = finding(name, seen, now)
            detail += f', {int((now - seen["at"]) // 60)} min ago'
        elif chooser._failing(past[name], now):
            reason, detail = 'recent-launch-failure', 'its last launch failed within the hour'
        rows.append({'tool': name, 'role': policy.role(name), 'installed': name in installed,
                     'available': reason is None, 'reason': reason, 'detail': detail,
                     'used_by': [ROLE_NAMES[role] for role, tool in roles.items() if tool == name]})
    record = data.get(RECORD)
    warnings = []
    if policy.configured and not any(row['installed'] and row['role'] != 'excluded' for row in rows):
        warnings.append('No provider this policy allows is installed, so no Worker can start')
    return {'project': project.name, **view(project, data), **policy.lists(), 'problem': policy.problem,
            'token': policy.token, 'revision': record.get('revision') if isinstance(record, dict) else None,
            'providers': rows, 'warnings': warnings}
