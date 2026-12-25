"""What is measured about each provider before a selection: availability, quota, account and recent history."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from agentop import harnesses

from . import chooser, meter, quota_probe, quota_readers
from .outcomes import when
from .quota_readers import QuotaReading

HISTORY_SECONDS = 24 * 3600
FAILED_LAUNCHES = ("denied", "uncertain", "failed")
# A confirmed failure for one of these says nothing about the tool: the shell or a restart was the cause.
NOT_THE_TOOL = ("shell_not_ready", "shell_exited", "interrupted", "worktree", "not_prepared", "withdrawn",
                "provider_excluded", "provider_policy_unreadable")


def _probe(project, agent) -> dict:
    """{reading} for an installed tool, with why its quota is unknown when it is."""
    try:
        reading = quota_readers.read(agent)
    except Exception as e:  # A quota surface which breaks must not stop a hire.
        reading = QuotaReading(reason=f"the quota read failed: {quota_probe.clean(type(e).__name__)}")
    return {"reading": reading, "account": signin_account(agent)}


def signin_account(agent):
    """A hash of the account Codex is signed in with, so another account's recorded quota is not taken as its own."""
    if agent.name != "codex":
        return None
    try:
        tokens = json.loads((agent.dir / "auth.json").read_text()).get("tokens") or {}
    except (OSError, ValueError, AttributeError):
        return None
    return quota_probe.account_id(tokens.get("account_id")) if isinstance(tokens, dict) else None


def gather(project, tool=None, exclude=()) -> dict:
    """Read before the state lock: it runs the tools, but none in `exclude`. A named tool is an override and needs no reading."""
    if tool:
        return {}
    agents = [a for a in harnesses.installed() if a.name not in exclude]
    if not agents:
        return {}
    with ThreadPoolExecutor(len(agents)) as pool:
        return dict(zip((a.name for a in agents), pool.map(lambda a: _probe(project, a), agents)))


def history(data, names, now) -> dict:
    """Each provider's admissions, launch outcomes and metered usage over HISTORY_SECONDS."""
    since = now - HISTORY_SECONDS
    found = {name: dict(chooser.NO_HISTORY) for name in names}

    def record(entry, key):
        name = entry.get(key) if isinstance(entry, dict) else None
        return found.get(name) if isinstance(name, str) else None

    def outcome(h, key, at):
        h[key] += 1
        h[f"last_{key}"] = max(h[f"last_{key}"] or 0, at)

    for w in data.get("workers", {}).values():
        h = record(w, "tool")
        at = when(w.get("opened_at"), now) if h else None
        if at is None or at < since:
            continue
        h["admissions"] += 1
        h["last_chosen"] = max(h["last_chosen"] or 0, at)
        rounds, failure = w.get("rounds"), w.get("launch_failure")
        if any(isinstance(r, dict) and r.get("reported_at") for r in (rounds if isinstance(rounds, list) else ())):
            outcome(h, "succeeded", at)
        elif w.get("launch") in FAILED_LAUNCHES and not (isinstance(failure, dict)
                                                         and failure.get("reason") in NOT_THE_TOOL):
            outcome(h, "failed", at)
    for e in data.get("events", []):
        # A launch refused before any Worker was recorded.
        if isinstance(e, dict) and e.get("kind") == "worker.launch-denied" and not e.get("worker"):
            h, at = record(e, "tool"), when(e.get("at"), now)
            if h is not None and at is not None and at >= since:
                outcome(h, "failed", at)
    for row in meter.rows(data):
        h = record(row, "tool")
        at = when(row.get("at"), now) if h else None
        if at is None or at < since:
            continue
        h["usage_samples"] += 1
        tokens = row["tokens"].get("noncached") if isinstance(row.get("tokens"), dict) else None
        if type(tokens) is not int:
            h["usage_unknown"] += 1
        else:
            h["noncached_tokens"] = (h["noncached_tokens"] or 0) + tokens
    return found
