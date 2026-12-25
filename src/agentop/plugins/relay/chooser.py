"""The chooser behind Relay's recommend: a tier's model picked from measured quota and observed history."""

from __future__ import annotations

import re
import time
from typing import Optional

from agentop import harnesses

from . import outcomes as past
from .quota_readers import QuotaReading, QuotaWindow

# The last tie-break, after quota and history.
ORDER = ("codex", "claude", "antigravity")
TIERS = {"light": ("light", "standard", "complex"), "standard": ("standard", "complex", "light"),
         "complex": ("complex", "standard", "light")}
# A tool this used is exhausted; otherwise measured use counts only in steps of CLEAR_LEAD.
FULL = 90.0
CLEAR_LEAD = 20.0
# An observation older than this says nothing about the quota now.
FRESH_SECONDS = 900
# A failed launch with no success since holds its tool back for this long.
FAILURE_SECONDS = 3600
NO_HISTORY = {"admissions": 0, "last_chosen": None, "succeeded": 0, "failed": 0, "last_failed": None,
              "last_succeeded": None, "noncached_tokens": None, "usage_samples": 0, "usage_unknown": 0}


class NoProvider(ValueError):
    pass


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def _covers(window: QuotaWindow, model) -> bool:
    if not window.models or model is None:
        return True
    names = {_norm(model.id), _norm(model.label), *map(_norm, re.split(r"[- ]", model.id))}
    return any(_norm(name) in names for name in window.models)


def _reading(value) -> QuotaReading:
    if isinstance(value, QuotaReading):
        return value
    if not value:
        return QuotaReading(reason="the tool reports no quota")
    return QuotaReading(tuple(QuotaWindow(**w) for w in value), time.time(), "caller", current_signin=True)


def assess(value, model=None, expected: Optional[str] = None, now: Optional[float] = None) -> dict:
    """{state: known|exhausted|unknown, reason, used_percent, ...} of one reading for `model` and account `expected`."""
    now = time.time() if now is None else now
    reading = _reading(value)
    relevant = [w for w in reading.windows if _covers(w, model)]
    found = {"state": "unknown", "reason": None, "used_percent": None, "source": reading.source,
             "observed_at": reading.observed_at, "account": reading.account,
             "scope": None if model is None else model.id,
             "windows": [{"name": w.name, "used_percent": w.used_percent, "resets_at": w.resets_at,
                          "models": list(w.models)} for w in relevant]}

    def unknown(reason):
        return {**found, "reason": reason}

    if not relevant and not reading.blocked:
        return unknown(reading.reason or "no limit reported for this model")
    if expected and reading.account and reading.account != expected:
        return unknown("observed for another account than the Workers sign in with")
    if expected and not reading.account and not reading.current_signin:
        return unknown("the observation records no account")
    if reading.observed_at is None:
        return unknown("the observation has no time")
    if (age := now - reading.observed_at) > FRESH_SECONDS:
        return unknown(f"stale: observed {int(age)}s ago, over {FRESH_SECONDS}s")
    valid, reset = [], []
    for w in relevant:
        (reset if isinstance(w.resets_at, (int, float)) and w.resets_at <= now else valid).append(w)
    used = max((w.used_percent for w in valid), default=None)
    if reading.blocked and not reset:
        return {**found, "state": "exhausted", "used_percent": used, "reason": "the provider reports its limit reached"}
    if used is not None and used >= FULL:
        return {**found, "state": "exhausted", "used_percent": used}
    if reset or used is None:
        names = ", ".join(w.name for w in reset) or "limit"
        return unknown(f"stale: the {names} window reset after the observation")
    return {**found, "state": "known", "used_percent": used}


def _failing(history: dict, now: float) -> bool:
    failed = history["last_failed"]
    return bool(failed and now - failed < FAILURE_SECONDS and failed > (history["last_succeeded"] or 0))


def _said(name: str, found: dict) -> str:
    state = found["state"]
    if state == "unknown":
        return f"{name} unknown ({found['reason']})"
    if state == "unavailable":
        return f"{name} unavailable ({found['reason']})"
    used = found["used_percent"]
    text = f"{name} limit reached" if used is None else f"{name} at {used:.0f}%"
    return f"{text} ({found['source']})"


RANKED = (("launch", "no recent failed launch"), ("rotation", "fewest admissions"), ("rotation", "least observed usage"),
          ("rotation", "least recently chosen"),
          ("order", "the configured order, having no history to tell them apart"))


def _rank(options: list, history: dict, order, now: float) -> tuple[tuple, str, str]:
    """The option the history favours, and as a code and in words what decided it."""
    # Token counts compare only when every candidate's samples are all measured.
    comparable = all(history[n]["usage_samples"] and not history[n]["usage_unknown"] for n, _ in options)

    def key(option):
        h = history[option[0]]
        position = order.index(option[0]) if option[0] in order else len(order)
        return (_failing(h, now), h["admissions"], h["noncached_tokens"] if comparable else 0,
                h["last_chosen"] or 0, (position, option[0]))

    ranked = sorted(options, key=key)
    if len(ranked) == 1:
        return ranked[0], "only", "the only candidate left"
    first, second = key(ranked[0]), key(ranked[1])
    return ranked[0], *next(said for said, a, b in zip(RANKED, first, second) if a != b)


def choose(tier: str, installed: list[str], seen: dict, order=ORDER, named_tool=None, named_model=None, *,
           unavailable: Optional[dict] = None, accounts: Optional[dict] = None, history: Optional[dict] = None,
           outcomes: Optional[dict] = None, fixed: Optional[dict] = None, now: Optional[float] = None) -> dict:
    """{tool, model, why, basis, trace}. A named tool or model is taken as it is.

    Otherwise measured quota excludes exhausted tools and prefers a clearly less used one among the measured;
    past outcomes (outcomes.gather's) set aside one clearly behind; observed history rotates among those left, unknown
    ones included. `fixed` is each tool's Model for a requested one, instead of the tier's. `trace` says what decided,
    and why each other candidate was passed over. Raises NoProvider when none is available.
    """
    now = time.time() if now is None else now
    basis = {"mode": "explicit", "tier": tier, "chosen_tier": tier, "providers": {}}
    trace = {"decided_by": "named", "said": None, "passed_over": {}, "models": {}}
    if named_tool and named_model:
        return {"tool": named_tool, "model": named_model, "why": "named in the prompt", "basis": basis, "trace": trace}

    def models(name):
        agent = harnesses.get_agent(name)
        return list(agent.listed_models()) if agent else []

    if named_tool:
        model = next((m for m in models(named_tool) if m.tier == tier), None)
        why = f"{tier}: {named_tool} named in the prompt" + ("" if model else ", no model of that tier: its default")
        return {"tool": named_tool, "model": model and model.id, "why": why, "basis": basis, "trace": trace}

    unavailable = unavailable or {}
    accounts = accounts or {}
    history = {name: {**NO_HISTORY, **(history or {}).get(name, {})} for name in installed}
    usable = [name for name in installed if name not in unavailable and harnesses.get_agent(name)]
    basis.update(mode="auto", providers={name: {"state": "unavailable", "reason": reason, "history": history.get(name)}
                                         for name, reason in unavailable.items() if name in installed})
    if not usable:
        why = "; ".join(f"{n}: {unavailable.get(n, 'not a known tool')}" for n in installed) or "none installed"
        raise NoProvider(f"No provider can run a Worker: {why}")

    options = {}
    for level in TIERS.get(tier, (tier,)):
        options[level] = [(name, model) for name in usable
                          if (model := next((m for m in models(name) if m.tier == level), None))]
    if fixed is not None:
        options = {tier: [(name, fixed[name]) for name in usable if name in fixed]}
        if not options[tier]:
            raise NoProvider("No available provider lists the requested model")
    elif not any(options.values()):
        options = {tier: [(name, None) for name in usable]}

    judged = {level: {name: assess(seen.get(name), model, accounts.get(name), now) for name, model in found}
              for level, found in options.items()}
    chosen = next((level for level, found in options.items()
                   if any(judged[level][n]["state"] != "exhausted" for n, _ in found)), None)
    exhausted = chosen is None
    if exhausted:
        chosen = next(level for level, found in options.items() if found)
    found = options[chosen]

    for name, verdict in {**judged.get(tier, {}), **judged[chosen]}.items():
        basis["providers"][name] = {**verdict, "history": history[name]}
    basis["chosen_tier"] = chosen
    quotas = ", ".join(_said(name, basis["providers"][name]) for name in installed if name in basis["providers"])

    passed = trace["passed_over"]
    passed.update({n: "no-model" for n in usable if n not in basis["providers"]})
    if exhausted:
        # Nothing has room: the lowest measured use, which may still be refused by the provider.
        used = {n: 101.0 if (v := judged[chosen][n]["used_percent"]) is None else v for n, _ in found}
        pool = [o for o in found if used[o[0]] == min(used.values())]
        rule, code = "every available provider is measured exhausted", "exhausted"
    else:
        eligible = [o for o in found if judged[chosen][o[0]]["state"] != "exhausted"]
        steps = {n: int(judged[chosen][n]["used_percent"] // CLEAR_LEAD)
                 for n, _ in eligible if judged[chosen][n]["state"] == "known"}
        pool = [o for o in eligible if o[0] not in steps or steps[o[0]] == min(steps.values())]
        rule, code = (None, None) if len(pool) == len(eligible) else ("clearly less measured use", "quota")
        passed.update({n: "more-used" for n, _ in eligible})
    # Outcomes tell apart only what availability and quota left level: a failed launch counts before them.
    level = [o for o in pool if not _failing(history[o[0]], now)] or pool
    ids = {(name, model and model.id): (name, model) for name, model in level}
    kept, aside, how, said = past.narrow(list(ids), outcomes or {}, tier)
    (tool, model), by, decided = _rank([ids[key] for key in kept] if how else pool, history, order, now)
    if how:
        by, decided = how, said if len(kept) == 1 else f"{said}; {decided}"
    passed.update({n: "launch" if (n, m) not in level else "turn" for n, m in pool})
    passed.update({name: "outcomes" for name, _ in aside})
    passed.pop(tool, None)
    if len(pool) > 1 or rule is None:
        rule = f"{rule}; {decided}" if rule else decided
        code = code if code == "exhausted" else by
    if chosen != tier:
        wanted = [f"{n} {v['state']}" for n, v in judged.get(tier, {}).items()]
        why_not = ", ".join(wanted) or "no available provider lists one"
        rule = f"no {tier} model with room ({why_not}), so the {chosen} tier; {rule}"
    basis["rule"] = rule
    trace.update(decided_by=code, said=decided, models={n: m and m.id for n, m in found})
    return {"tool": tool, "model": model and model.id, "why": f"{tier}: {quotas}; {rule}, so {tool}",
            "basis": basis, "trace": trace}
