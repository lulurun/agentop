"""Choose the tool and model for a Worker from what was measured, within the provider policy it is given."""

from __future__ import annotations

import time

from agentop import harnesses

from . import chooser, errors, outcomes, provider_policy, quota, recommend, records


def choose(data, tool=None, model=None, tier=None, evidence=None, *, policy=provider_policy.NONE, approval=None, by=None,
           no_subagents=False, avoid=None):
    """`evidence` is quota.gather's, read before the state lock; without a named tool it decides availability.

    `policy` is providers.current's; `approval` is the owner's for a named provider it excludes. No `tier` means
    standard, and is kept as not given. `avoid` is a tool which is at its limit now, whatever was measured.
    """
    installed = recommend.ordered(h.name for h in harnesses.installed())
    if not installed:
        raise errors.Conflict('No agent CLI installed')
    evidence = evidence or {}
    now = time.time()
    unavailable = {n: v['unavailable'] for n, v in evidence.items() if 'unavailable' in v}
    if avoid:
        unavailable[avoid] = 'its Worker reached the usage limit'
    if no_subagents:
        unavailable.update({n: NO_SUBAGENTS_OPTION for n in installed if not harnesses.get_agent(n).can_disable_subagents})
    named, wanted, fixed = tool, model, None
    if model and not tool and not policy.problem:
        fixed = recommend.offering(policy, model, installed)
        if len(fixed) == 1:
            named, wanted = next((name, found.id) for name, found in fixed.items())
        unavailable.update({n: f'does not list {model}' for n in installed if n not in fixed})
    records = outcomes.gather(data, tier or 'standard', now) if not named and (tier or not model) else {}
    try:
        selection = provider_policy.choose(
            policy, tier or 'standard', installed, {n: v.get('reading') for n, v in evidence.items()}, named_tool=named,
            named_model=wanted, approval=approval, by=by, unavailable=unavailable, accounts={n: v.get('account') for n, v in evidence.items()},
            history=quota.history(data, installed, now), outcomes=records, fixed=fixed, now=now)
    except chooser.NoProvider as exc:
        raise errors.Conflict(str(exc)) from None
    if named and not tool:
        selection['trace']['decided_by'] = 'model'
        selection['why'] = f'{named} is {recommend.DECIDED["model"]}, {model}'
    if selection['basis']['mode'] == 'auto':
        selection['basis']['history_seconds'] = quota.HISTORY_SECONDS
        for name in harnesses.names():
            if name not in installed and name not in policy.exclude:
                selection['basis']['providers'][name] = {'state': 'unavailable', 'reason': 'not installed'}
    recommend.explain(selection, policy, records, now, tool=tool, model=model, tier=tier)
    pair(selection['tool'], selection['model'])
    return selection


NO_SUBAGENTS_OPTION = 'has no option to turn off subagents'


def require_launch(tool, no_subagents):
    if no_subagents and not harnesses.get_agent(tool).can_disable_subagents:
        raise errors.Conflict(f'{tool} {NO_SUBAGENTS_OPTION}. Dispatch without --no-subagents, or choose a tool which has one')


def replacement(data, old, policy, evidence=None, avoid=None):
    """The provider which carries `old`'s work on: the same one, unless the policy excludes it now.

    An approval to use an excluded provider was for `old` alone. `avoid` is a tool at its limit, which is left too.
    """
    refused = provider_policy.refusal(policy, old['tool'])
    if not refused and avoid != old['tool']:
        return {'tool': old['tool'], 'model': old['model'], 'why': f'fresh replacement of {old["id"]}'}
    if policy.problem:
        raise refused
    asked = recommend.asked(data, old)
    selection = choose(data, model=asked['model'], tier=asked['tier'], evidence=evidence, policy=policy,
                       no_subagents=old.get('no_subagents'), avoid=avoid)
    left = 'is excluded by the project policy' if refused else 'reached its usage limit'
    why = f'fresh replacement of {old["id"]}, whose {old["tool"]} {left}; '
    selection['why'] = why + selection['why']
    selection['basis']['choice']['sentence'] = why + selection['basis']['choice']['sentence']
    return selection


def record_basis(data, worker, basis):
    """Keep why this Worker's provider was taken, and what each provider's quota surface showed."""
    if not basis:
        return
    recommend.with_budget(basis, data, worker['plan'], worker.get('action'))
    worker['selection_basis'] = basis
    for tool, found in basis['providers'].items():
        records.event(data, 'provider.quota-observed', worker=worker['id'], tool=tool,
              **{k: v for k, v in found.items() if k != 'history'})


def pair(tool: str, model: str | None) -> dict:
    agent = harnesses.get_agent(tool)
    if agent is None:
        raise ValueError(f"Unknown agent CLI {tool!r}")
    if not harnesses.installed([agent]):
        raise ValueError(f"{tool} is not installed")
    return {"tool": tool, "model": agent.model_id(model, agent.listed_models()) if model is not None else None}
