"""What Relay recommends, and why, in words and as a record: for a start, status, the app and a dry run.

A model named without a tool is a constraint, resolved here (docs/0_13_01_relay.md 7.9).
"""

from __future__ import annotations

from agentop import harnesses

from . import budget, outcomes, providers, relay

DECIDED = {'named': 'named by the caller', 'model': 'the only allowed tool which lists the model asked for',
           'preference': "the first in the project's order which can run", 'only': 'the only one which can run',
           'quota': 'clearly less used than the others', 'launch': 'the others failed to launch within the hour',
           'exhausted': 'every tool is at its limit, and this one is measured least used',
           'order': 'nothing tells them apart, so the fixed order'}


def ordered(names) -> list[str]:
    """One order for the same tools, however they were found."""
    known = harnesses.names()
    return sorted(names, key=lambda n: (known.index(n) if n in known else len(known), n))


def offering(policy, model, installed) -> dict:
    """{tool: its Model} of the allowed tools which list `model`. Raises where none does, rather than using another."""
    listing = {name: found for name in installed
               if (agent := harnesses.get_agent(name)) and (found := agent.find_model(model, agent.listed_models()))}
    allowed = {name: found for name, found in listing.items() if name not in policy.exclude}
    if allowed:
        return allowed
    if listing:
        names = ' and '.join(listing)
        raise providers.Refused(
            f"{model} is listed only by {names}, excluded by this project's provider policy, and Relay does not swap a "
            f'model asked for. Name another, leave out --model, or, if the owner approves, use --tool {next(iter(listing))} '
            '--allow-excluded "THE OWNER\'S APPROVAL"', 'provider_excluded')
    raise relay.Conflict(f'No installed tool lists the model {model!r}, and Relay does not swap a model asked for. '
                         f'Listed: {_listed(policy, installed) or "none"}')


def _listed(policy, installed) -> str:
    return '; '.join(f'{name}: {", ".join(m.label for m in found)}' for name in installed if name not in policy.exclude
                     and (agent := harnesses.get_agent(name)) and (found := agent.listed_models()))


def skipped(policy, tool, model) -> tuple | None:
    """The tools whose quota says nothing for this request; None when no quota does."""
    if tool:
        return None
    if not model or policy.problem:
        return policy.exclude
    installed = [h.name for h in harnesses.installed()]
    try:
        found = offering(policy, model, installed)
    except relay.Conflict:
        return None
    return tuple(n for n in installed if n not in found) if len(found) > 1 else None


def asked(data, worker) -> dict:
    """The tier and model asked for when `worker`'s attempt, or the one it replaces, was first chosen."""
    seen = set()
    while isinstance(worker, dict) and worker.get('id') not in seen:
        basis = worker.get('selection_basis')
        if isinstance(basis, dict):
            choice = basis.get('choice') if isinstance(basis.get('choice'), dict) else {}
            wanted = choice.get('requested') if isinstance(choice.get('requested'), dict) else {}
            return {'tier': wanted.get('tier') if choice else basis.get('tier'), 'model': wanted.get('model')}
        seen.add(worker.get('id'))
        worker = data['workers'].get(worker.get('replaces'))
    return {'tier': None, 'model': None}


# ---------------------------------------------------------------------- the explanation


def explain(selection, policy, records, now, *, tool, model, tier) -> None:
    """Move the choosers' trace into `basis.choice`: what was asked, considered and measured, and a sentence."""
    trace, basis = selection.pop('trace'), selection['basis']
    considered = [_considered(name, selection, trace, policy, records, now)
                  for name in ordered({selection['tool'], *basis['providers'], *trace['models'], *trace['passed_over']})]
    choice = {'requested': {'tool': tool, 'model': model, 'tier': tier}, 'at': now, 'decided_by': trace['decided_by'],
              'considered': considered}
    basis['choice'] = {'sentence': _sentence(selection, choice, trace), **choice}


def _considered(name, selection, trace, policy, records, now) -> dict:
    basis, chosen = selection['basis'], name == selection['tool']
    verdict = basis['providers'].get(name)
    model = selection['model'] if chosen else trace['models'].get(name)
    entry = {'provider': name, 'model': model, 'outcome': 'chosen' if chosen else 'ruled-out', 'reason': None}
    if verdict is None and not chosen:
        return {**entry, 'reason': 'no-model', 'detail': f'lists no {basis["chosen_tier"]} model'}
    if verdict is None:
        return {**entry, 'reason': trace['decided_by'], 'detail': DECIDED[trace['decided_by']]}
    if verdict['state'] == 'excluded':
        return {**entry, 'reason': 'excluded', 'detail': verdict['reason']}
    reason, detail = providers._finding(name, verdict, now)
    if verdict['state'] != 'unavailable':
        at = verdict.get('observed_at')
        entry['quota'] = {'state': verdict['state'], 'used_percent': verdict['used_percent'], 'reason': verdict['reason'],
                          'source': verdict['source'], 'age_seconds': None if at is None else max(0, round(now - at))}
        # None: this project has no Worker to go by, which is not the same as none that did well.
        entry['outcomes'] = records.get((name, model))
    if not chosen and reason is None:
        entry['outcome'] = 'not-needed'
        reason, detail = {
            'more-used': ('more-used', f'{detail}, clearly more than another'),
            'outcomes': ('weaker-outcomes', f'{detail}, set aside on past outcomes'),
            'preference': ('lower-preference', f"{detail}, later in the project's order"),
        }.get(trace['passed_over'].get(name), ('not-its-turn', detail))
    return {**entry, 'reason': reason, 'detail': detail}


def _age(seconds) -> str:
    return f'{seconds} s' if seconds < 120 else f'{seconds // 60} min'


def _sentence(selection, choice, trace) -> str:
    basis, by = selection['basis'], choice['decided_by']
    reason = DECIDED.get(by) or trace['said']
    if by == 'rotation':
        reason = f'its turn ({trace["said"]})'
    tier = '' if by in ('named', 'model') else f' for {basis["tier"]} work'
    parts = [f'{selection["tool"]} ({selection["model"] or "its own default model"}){tier}: {reason}']
    if selection.get('override'):
        parts.append('excluded by the project policy, and approved for this one Worker')
    if basis['chosen_tier'] != basis['tier']:
        parts.append(f'no {basis["tier"]} model has room, so a {basis["chosen_tier"]} one')
    if others := [c for c in choice['considered'] if c['outcome'] == 'ruled-out' or c['reason'] == 'more-used']:
        parts.append('not ' + ', '.join(f'{c["provider"]} ({c["detail"]})' for c in others))
    mine = next(c for c in choice['considered'] if c['outcome'] == 'chosen')
    if quota := mine.get('quota'):
        parts.append(f'its quota is unknown ({quota["reason"]})' if quota['used_percent'] is None else
                     f'its quota was at {quota["used_percent"]:.0f}%, read {_age(quota["age_seconds"])} before')
    if len(measured := [c for c in choice['considered'] if 'outcomes' in c]) > 1 and by not in ('outcomes', 'retry'):
        parts.append(_unused(measured))
    return '; '.join(parts)


def _unused(measured) -> str:
    counts = {c['provider']: (c['outcomes'] or {}).get('counted', 0) for c in measured}
    said = ', '.join(f'{name} {n}' for name, n in counts.items())
    if sum(n >= outcomes.NEEDED for n in counts.values()) < 2:
        return f'past outcomes not used: two tools need {outcomes.NEEDED} comparable Workers each, and there are {said}'
    return f'past outcomes did not decide, with comparable Workers {said}'


def with_budget(basis, data, plan, action) -> None:
    """Say which budgets the start falls under. They refuse it whole, whichever model is chosen (budget.admit)."""
    choice = basis.get('choice')
    if not choice or not (found := list(budget.scopes(data, plan, action))):
        return
    choice['budget'] = []
    for scope, policy in found:
        used, unknown = budget.coverage(data, plan, action if '/' in scope else None)
        choice['budget'].append({'scope': scope, **policy, 'observed': used, 'unknown': unknown})
        choice['sentence'] += (f'; budget {scope}: {used} of {policy["limit"]} noncached tokens observed'
                               + (f', and {unknown} more observations unknown' if unknown else ''))


def answer(selection) -> dict:
    """What execute, consult and a dry run say of a choice."""
    choice = (selection.get('basis') or {}).get('choice') or {'sentence': selection['why']}
    return {'tool': selection['tool'], 'model': selection['model'], **choice}


# ---------------------------------------------------------------------- a dry run


def dry_run(project, data, action, *, tool, model, tier, evidence) -> dict:
    """The choice `fox execute` would make now, refused where it would be. Records nothing."""
    from . import engine

    pid = data.get('current_plan')
    if not pid:
        raise relay.Conflict('There is no current plan to start a Worker in')
    launch = {}
    if action:
        if action not in engine.eligible(data):
            raise relay.Conflict(f'{action} cannot start: inspect status, dependencies, questions and run controls')
        launch = engine.launch_policy(data, action)
    policy = providers.current(project, data)
    selection = engine.choose(data, tool, model, tier, evidence, policy=policy, no_subagents=launch.get('no_subagents'))
    engine.require_launch(selection['tool'], launch.get('no_subagents'))
    budget.admit(data, {'plan': pid, 'action': action})
    with_budget(selection['basis'], data, pid, action)
    return {'dry_run': True, 'plan': pid, 'action': action, **answer(selection)}


def format_text(found) -> str:
    lines = [f'{found["sentence"]}.', '']
    for c in found['considered']:
        lines.append(f'{c["provider"]} ({c["model"] or "no model"}): {c["outcome"]}'
                     + (f', {c["detail"]}' if c.get('detail') else ''))
        if 'outcomes' in c:
            lines.append(f'  {_record(c["outcomes"])}')
    return '\n'.join([*lines, '', 'Nothing was started or recorded.'])


def _record(r) -> str:
    if not r or not r['counted']:
        left = ', '.join(f'{n} {why}' for why, n in (r or {}).get('left_out', {}).items())
        return 'no comparable past Worker' + (f' (left out: {left})' if left else '')
    text = (f'{r["first_round"]} of {r["counted"]} signed off in the first round, {r["later_round"]} later, '
            f'{r["replaced"]} replaced, {r["given_up"]} given up')
    for key, unit, scale in (('signed_off_tokens', 'noncached tokens', 1), ('signed_off_seconds', 'min of work', 60)):
        m = r[key]
        if m['known']:
            text += f'; median {m["median"] / scale:,.0f} {unit} ({m["known"]} of {m["of"]} known)'
    return text
