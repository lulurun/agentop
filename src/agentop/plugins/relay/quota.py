"""What is measured about each provider before a selection: availability, quota, account and recent history."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from agentop import harnesses
from agentop.harnesses import quota_probe
from agentop.harnesses.models import QuotaReading

from . import broker, chooser, confine, meter

HISTORY_SECONDS = 24 * 3600
FAILED_LAUNCHES = ("denied", "uncertain")


def _probe(project, agent) -> dict:
    """{reading, account} for a tool Workers can run on, or {unavailable} with the reason."""
    try:
        capability = confine.admit(project, agent.name)
        kind, *_, headers = broker.credential(agent.name) if capability else (None, {})
    except (confine.LaunchDenied, broker.NoCredential) as e:
        return {"unavailable": str(e), "denied": e if isinstance(e, confine.LaunchDenied) else None}
    if kind == "key":
        return {"reading": QuotaReading(reason="Workers sign in with an API key: no subscription quota applies")}
    try:
        reading = agent.quota_reading()
    except Exception as e:  # A quota surface which breaks must not stop a hire.
        reading = QuotaReading(reason=f"the quota read failed: {quota_probe.clean(type(e).__name__)}")
    return {"reading": reading, "account": quota_probe.account_id(headers.get("chatgpt-account-id"))}


def gather(project, tool=None) -> dict:
    """Read before the state lock: it runs the tools. A named tool is an override and needs no reading."""
    if tool:
        return {}
    agents = harnesses.installed()
    if not agents:
        return {}
    with ThreadPoolExecutor(len(agents)) as pool:
        return dict(zip((a.name for a in agents), pool.map(lambda a: _probe(project, a), agents)))


def history(data, names, now) -> dict:
    """Each provider's admissions, launch outcomes and metered usage over HISTORY_SECONDS."""
    since = now - HISTORY_SECONDS
    found = {name: dict(chooser.NO_HISTORY) for name in names}

    def outcome(h, key, at):
        h[key] += 1
        h[f"last_{key}"] = max(h[f"last_{key}"] or 0, at)

    for w in data.get("workers", {}).values():
        h = found.get(w.get("tool"))
        at = w.get("opened_at")
        if h is None or not at or at < since:
            continue
        h["admissions"] += 1
        h["last_chosen"] = max(h["last_chosen"] or 0, at)
        if any(r.get("reported_at") for r in w.get("rounds", [])):
            outcome(h, "succeeded", at)
        elif w.get("launch") in FAILED_LAUNCHES:
            outcome(h, "failed", at)
    for e in data.get("events", []):
        # A launch refused before any Worker was recorded.
        if e.get("kind") == "worker.launch-denied" and not e.get("worker"):
            h = found.get(e.get("tool"))
            if h is not None and e.get("at", 0) >= since:
                outcome(h, "failed", e["at"])
    for row in meter.effective_rows(data):
        h = found.get(row.get("tool"))
        if h is None or (row.get("at") or 0) < since:
            continue
        h["usage_samples"] += 1
        tokens = row["tokens"].get("noncached")
        if tokens is None:
            h["usage_unknown"] += 1
        else:
            h["noncached_tokens"] = (h["noncached_tokens"] or 0) + tokens
    return found
