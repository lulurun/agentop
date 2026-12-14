"""Each provider's quota, read with its own CLI and files for Relay's selection. No model turn is sent."""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from agentop.harnesses.session_files import transcript_timestamp as epoch

from . import quota_probe

_TAIL_BYTES = 256 * 1024
_ROLLOUTS_READ = 12


@dataclass(frozen=True)
class QuotaWindow:
    """One usage limit; `models` names the models it is scoped to, empty for every model."""

    name: str
    used_percent: float
    resets_at: float | None = None
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuotaReading:
    """What a tool's quota surface said, when and for which account; `reason` says why there are no windows."""

    windows: tuple[QuotaWindow, ...] = ()
    observed_at: float | None = None
    source: str | None = None
    # A hash of the provider's account id, never the id.
    account: str | None = None
    # Read just now with the stored sign-in, so it is that sign-in's even without an account id.
    current_signin: bool = False
    # The provider says ordinary use is refused now.
    blocked: bool = False
    reason: str | None = None


def read(agent) -> QuotaReading:
    """The limits now, with their provenance, or why they are unknown."""
    for kind, reader in READERS:
        if isinstance(agent, kind):
            return reader(agent)
    windows = agent.quota()
    if not windows:
        return QuotaReading(reason=f"{agent.name} reports no quota")
    return QuotaReading(tuple(QuotaWindow(w.name, w.used_percent, w.resets_at) for w in windows), time.time(),
                        f"{agent.name} quota record", current_signin=True)


# `claude -p /usage`: "Current week (all models): 57% used · day 4 of 7 · resets Dec 17, 7pm (Asia/Tokyo)".
_USAGE_LINE = re.compile(r"^Current (session|week)(?: \(([^)]*)\))?: (\d+(?:\.\d+)?)% used(.*)$", re.MULTILINE)
_RESETS = re.compile(r"resets (.+?) \(([\w/+-]+)\)")


def _reset_time(text: str, zone: str, now: float) -> float | None:
    """When "Dec 17, 7pm" or "1:40pm" in `zone` is, or None when it can't be read."""
    try:
        today = datetime.fromtimestamp(now, ZoneInfo(zone))
    except (KeyError, ValueError):
        return None
    text = text.replace(" at ", ", ")
    dated = "," in text
    day = text if dated else f"{today:%b} {today.day}, {text}"
    for shape in ("%Y %b %d, %I:%M%p", "%Y %b %d, %I%p"):
        try:
            at = datetime.strptime(f"{today.year} {day}", shape).replace(tzinfo=today.tzinfo)
        except ValueError:
            continue
        if dated and at.timestamp() < now - 180 * 86400:
            at = at.replace(year=at.year + 1)
        elif not dated and at.timestamp() < now:
            at += timedelta(days=1)
        return at.timestamp()
    return None


def _usage_windows(text: str, now: float) -> tuple[QuotaWindow, ...]:
    windows = []
    for kind, scope, used, rest in _USAGE_LINE.findall(text):
        model = "" if scope in ("", "all models") else scope.removesuffix(" only")
        resets = _RESETS.search(rest)
        name = f"{'5h' if kind == 'session' else 'weekly'} {model}".strip()
        windows.append(QuotaWindow(name, float(used), _reset_time(*resets.groups(), now) if resets else None,
                                   (model,) if model else ()))
    return tuple(windows)



def claude(agent) -> QuotaReading:
    """From the local `/usage` command in print mode, with the stored sign-in."""
    # Without these the command reports the stored sign-in, which is what Relay's Workers use.
    drop = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL")
    try:
        executable = agent.executable or shutil.which("claude")
        if not executable:
            raise quota_probe.Unavailable("claude is not on PATH")
        status = quota_probe.json_output([executable, "auth", "status"], drop)
        if not status.get("loggedIn"):
            raise quota_probe.Unavailable("not signed in")
        answer = quota_probe.json_output(
            [executable, "-p", "/usage", "--output-format", "json", "--no-session-persistence",
             "--safe-mode", "--strict-mcp-config", "--tools", ""], drop)
        if answer.get("local_command") != "usage" or answer.get("num_turns") != 0:
            raise quota_probe.Unavailable("did not answer /usage as a local command")
        now = time.time()
        windows = _usage_windows(str(answer.get("result") or ""), now)
        if not windows:
            raise quota_probe.Unavailable("/usage reports no subscription limit")
    except quota_probe.Unavailable as e:
        return QuotaReading(reason=f"claude /usage: {e}")
    return QuotaReading(windows, now, "claude -p /usage", quota_probe.account_id(status.get("orgId")),
                        current_signin=True)


def _latest_rate_limits(sessions: Path) -> tuple[dict, float | None, Path] | None:
    """The newest `rate_limits` with a usage window, when it was recorded and in which rollout.

    A rollout records other limits too (`premium`), with none.
    """
    try:
        days = sorted((d for d in sessions.glob("*/*/*") if d.is_dir()), reverse=True)[:3]
        files = sorted((f for d in days for f in d.glob("rollout-*.jsonl")), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in files[:_ROLLOUTS_READ]:
        try:
            with path.open("rb") as fh:
                fh.seek(max(0, path.stat().st_size - _TAIL_BYTES))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                record = json.loads(line)
                limits = (record.get("payload") or {}).get("rate_limits") or {}
            except (ValueError, AttributeError):
                continue
            if isinstance(limits, dict) and (limits.get("primary") or limits.get("secondary")):
                return limits, epoch(record.get("timestamp")), path
    return None


def _rollout_account(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            meta = json.loads(fh.readline(1024 * 1024)).get("payload") or {}
        return quota_probe.account_id(meta.get("creator_account_id"))
    except (OSError, ValueError, AttributeError):
        return None


def _window(window, used_key: str, minutes_key: str, resets_key: str, limit: str = "", models: tuple = ()):
    if not isinstance(window, dict) or not isinstance(window.get(used_key), (int, float)):
        return None
    minutes = window.get(minutes_key) or 0
    name = "5h" if minutes == 300 else "weekly" if minutes == 10080 else f"{minutes}m"
    return QuotaWindow(f"{limit} {name}".strip(), float(window[used_key]), window.get(resets_key), models)


def _live_reading(account: dict, limits: dict) -> QuotaReading:
    """From app-server's account/read and account/rateLimits/read replies."""
    if "error" in limits or "error" in account:
        error = limits.get("error") or account.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        raise quota_probe.Unavailable(f"quota read refused: {quota_probe.clean(message)}")
    result = limits.get("result") or {}
    by_id = result.get("rateLimitsByLimitId") or {"codex": result.get("rateLimits") or {}}
    windows, blocked = [], result.get("ordinaryUsageAllowed") is False
    for limit_id, snapshot in by_id.items():
        if not isinstance(snapshot, dict):
            continue
        slug = snapshot.get("normalModelSlug")
        if limit_id != "codex" and not slug:
            continue  # A limit whose models aren't named says nothing about a model choice.
        for key in ("primary", "secondary"):
            found = _window(snapshot.get(key), "usedPercent", "windowDurationMins", "resetsAt",
                            "" if limit_id == "codex" else str(limit_id), (slug,) if slug else ())
            if found:
                windows.append(found)
        if limit_id == "codex":
            blocked = blocked or bool(snapshot.get("rateLimitReachedType") or snapshot.get("spendControlReached"))
    if not windows and not blocked:
        raise quota_probe.Unavailable("the account reports no usage window")
    return QuotaReading(tuple(windows), time.time(), "codex app-server account/rateLimits/read",
                        quota_probe.account_id(result.get("accountId")), current_signin=True, blocked=blocked)




def _recorded_reading(agent) -> QuotaReading:
    found = _latest_rate_limits(agent.dir / "sessions")
    if found is None:
        return QuotaReading(reason="no rollout records a usage window")
    limits, observed_at, path = found
    windows = tuple(filter(None, (_window(limits.get(key), "used_percent", "window_minutes", "resets_at")
                                  for key in ("primary", "secondary"))))
    return QuotaReading(windows, observed_at, "codex rollout rate_limits", _rollout_account(path),
                        blocked=bool(limits.get("rate_limit_reached_type") or limits.get("spend_control_reached")),
                        reason=None if windows else "no rollout records a usage window")


def codex(agent) -> QuotaReading:
    """app-server's live read; the newest rollout when that fails."""
    try:
        executable = agent.executable or shutil.which("codex")
        if not executable:
            raise quota_probe.Unavailable("codex is not on PATH")
        account, limits = quota_probe.rpc([executable, "app-server"], ["account/read", "account/rateLimits/read"])
        return _live_reading(account, limits)
    except quota_probe.Unavailable as e:
        recorded = _recorded_reading(agent)
        why = f"app-server {e}"
        return replace(recorded, reason=why if not recorded.windows else recorded.reason,
                       source=f"{recorded.source} ({why})" if recorded.windows else None)


def antigravity(agent) -> QuotaReading:
    """From `agy usage --json`, which names no account."""
    try:
        executable = agent.executable or shutil.which("agy")
        if not executable:
            raise quota_probe.Unavailable("agy is not on PATH")
        answer = quota_probe.json_output([executable, "usage", "--json"])
        groups = ((answer.get("command") or {}).get("data") or {}).get("groups") or []
        windows = []
        for group in groups:
            listed = str(group.get("description") or "").partition(":")[2]
            models = tuple(m.strip() for m in listed.split(",") if m.strip()) or (str(group.get("name")),)
            for bucket in group.get("buckets") or []:
                left = bucket.get("remaining_fraction")
                if isinstance(left, (int, float)) and 0 <= left <= 1:
                    windows.append(QuotaWindow(f"{bucket.get('window')} {group.get('name')}",
                                               round((1 - left) * 100, 2), epoch(bucket.get("reset_time")), models))
        if not windows:
            raise quota_probe.Unavailable("reports no limit")
    except (quota_probe.Unavailable, AttributeError, TypeError) as e:
        return QuotaReading(reason=f"agy usage: {quota_probe.clean(e)}")
    return QuotaReading(tuple(windows), time.time(), "agy usage --json", current_signin=True)



READERS = ((ClaudeHarness, claude), (CodexHarness, codex), (AntigravityHarness, antigravity))
