"""Whether a started agent can go on, from what was seen of its process, screen and hooks. Pure: it reads and acts on nothing.

The states, their precedence and the age limits are in docs/0_04_sessions.md section 7.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agentop.core.models import ScreenReading
from agentop.core.status.hooks import EVENTS, TOOL_EVENTS

ACTIVE = "active"
WAITING = "waiting_permission"
QUOTA = "quota_exhausted"
STALLED = "possibly_stalled"
DISCONNECTED = "disconnected"
UNKNOWN = "unknown"
STATES = (ACTIVE, WAITING, QUOTA, STALLED, DISCONNECTED, UNKNOWN)
# The states in which the agent does not go on by itself.
ATTENTION = (WAITING, QUOTA, STALLED, DISCONNECTED)

CERTAIN, LIKELY, POSSIBLE = "certain", "likely", "possible"

# How old a look at tmux, the process or the screen may be before it says nothing.
LOOK_SECONDS = 30
# How long a hook that says "working" or "input" counts when the screen neither confirms nor denies it.
HOOK_SECONDS = 120
# How long a turn's clock must stand still, or a turn's end stay unreported, to call it possibly stalled.
STALL_SECONDS = 180

DIALOGS = {
    "trust": "whether to trust the folder", "imports": "whether to allow external imports",
    "permission": "approval of a tool call", "plan": "approval of a plan", "question": "an answer to a question",
    "sign_in": "a sign-in", "startup": "a choice at startup", "other": "a choice",
}
_LIMITS = ("5-hour", "session", "daily", "weekly", "monthly", "usage", "quota", "Opus", "Sonnet", "Haiku", "Fable")
# The tools' own fixed words that evidence may repeat ("…" where theirs go on). Nothing else of a screen is kept, not
# even redacted: a secret in it can be wrapped, cut at either end, or of a form no pattern knows.
WORDINGS = (
    "Do you want to proceed?", "Do you want to create …", "Do you want to overwrite …", "Do you want to make this edit …",
    "Do you want to allow …", "Do you want to use this API key?", "Would you like to proceed?",
    "Would you like to run the following command?", "Would you like to make the following edits?", "Would you like to grant …",
    "Implement this plan?", "Run this command?", "Allow access to …", "Allow calling …", "Allow creation of …",
    "Requesting permission", "Trust this folder?", "Trust this repository?", "Do you trust the contents of …",
    "Is this a project you created or one you trust?", "Allow external CLAUDE.md file imports?",
    "Select login method", "Paste code here", "Sign in with ChatGPT", "Login reached its time limit", "Not logged in",
    "OAuth token has expired", "Invalid API key", "sign in again", "Authentication expired",
    *(f"You've {verb} your {name} limit" for name in _LIMITS for verb in ("hit", "reached")),
    "You're out of usage credits", "Your org is out of usage", "Quota limit reached",
)
# Everything else evidence can say, by its signal.
_LIMITED, _RESETS = "a usage limit is reached", " · resets "
_TURN, _TIMED = "a turn under way", "a turn under way, with a running clock"
_BACKGROUND, _IDLE = "work outside a turn: a shell, a subagent or another task", "an idle input line"
_QUIET = "an idle input line, no work shown"
NOT_SHOWN = "words from the screen, not shown as a secret could be among them"
_AGO = r"\d+ (?:s|min)"
_FACTS = {
    "observer": re.compile(f"last looked {_AGO} ago"),
    "process": re.compile("the agent process Relay knows is (?:verified|gone|replaced|unverifiable)"),
    "tmux": re.compile("tmux did not answer|the tmux session is gone|the pane's process has ended"),
    "hook": re.compile(f"(?:{'|'.join((*EVENTS, *TOOL_EVENTS, 'event'))}): (?:idle|working|input|done)"),
    "screen": re.compile(f"(?:{_QUIET}, )?no output for {_AGO}"),
}
_SHOWN = frozenset((
    _TURN, _TIMED, _BACKGROUND, _IDLE, _LIMITED, NOT_SHOWN, "the screen could not be read", "nothing recognised on it", *WORDINGS,
    *(f"open dialog, {asked}{end}" for asked in DIALOGS.values() for end in ("", *(f": {w}" for w in WORDINGS)))))


@dataclass(frozen=True)
class Hook:
    """The last lifecycle state a tool's hooks reported (hooks.Status)."""

    state: str
    at: float
    event: str = ""


@dataclass(frozen=True)
class Observation:
    """One look at a session. A part that could not be read is None."""

    at: float
    tmux: str = "present"  # present, absent, dead (its pane's process ended) or no_answer
    process: str | None = None  # a procid.Standing value for the agent process
    screen: ScreenReading | None = None
    screen_at: float = 0.0  # when the screen was last known to be this
    output_at: float | None = None  # when the pane last printed anything
    ticks: bool = False  # Harness.ticks
    hook: Hook | None = None


@dataclass(frozen=True)
class Health:
    state: str
    detail: str
    sure: str
    observed_at: float
    since: float
    # What says so: {signal, text, at}, the deciding one first.
    evidence: list[dict] = field(default_factory=list)
    resets: str | None = None
    resets_at: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def of(cls, value: dict) -> Health | None:
        """A saved health with its texts made safe, or None if it is not one this version can read."""
        try:
            found = cls(**{k: value[k] for k in cls.__dataclass_fields__ if k in value})
            numbers = all(isinstance(n, (int, float)) for n in (found.observed_at, found.since))
            if found.state not in STATES or not numbers or not isinstance(found.evidence, list):
                return None
            return replace(found, evidence=safe_evidence(found.evidence),
                           resets=reset_words(found.resets) if isinstance(found.resets, str) else None)
        except (TypeError, KeyError):
            return None


_RESET = re.compile(
    r"(?:(?P<month>[a-z]{3})[a-z]* (?P<day>\d{1,2})(?:st|nd|rd|th)?,?(?: (?P<year>\d{4}),?)?(?: at)? )?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d\d))? ?(?P<half>[ap]m)(?: \((?P<zone>[\w/+-]+)\))?", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def reset_words(text: str) -> str | None:
    """The time in `text`, as shown there and nothing else of it; None if it is not one reset_time can read."""
    found = _RESET.search(text)
    if not found or found["month"] and found["month"].lower() not in _MONTHS:
        return None
    try:
        found["zone"] and ZoneInfo(found["zone"])
    except (KeyError, ValueError, OSError):
        return None
    # A month's name is cut to its first letters: what follows them could be any word.
    return re.sub(r"^([a-z]{3})[a-z]*", r"\1", found[0], flags=re.IGNORECASE)


def reset_time(text: str, shown_at: float) -> float | None:
    """When "7pm (Asia/Tokyo)", "Dec 31 at 8:21 AM" or "11:30 AM" is, for a message shown at `shown_at`; None if unreadable.

    Without a date it is the first such time after the message, so it stays in the past once it has passed.
    """
    found = _RESET.search(text)
    if not found:
        return None
    try:
        zone = ZoneInfo(found["zone"]) if found["zone"] else None
        shown = datetime.fromtimestamp(shown_at, zone).astimezone(zone)
        if not 1 <= int(found["hour"]) <= 12:
            return None
        clock = {"hour": int(found["hour"]) % 12 + (12 if found["half"].lower() == "pm" else 0),
                 "minute": int(found["minute"] or 0), "second": 0, "microsecond": 0}
        if not found["month"]:
            at = shown.replace(**clock)
            # The message may have been noticed within the minute it names.
            return (at if at.timestamp() > shown_at - 60 else at + timedelta(days=1)).timestamp()
        at = shown.replace(year=int(found["year"] or shown.year), month=_MONTHS.index(found["month"].lower()) + 1,
                           day=int(found["day"]), **clock)
        if not found["year"] and at.timestamp() < shown_at - 180 * 86400:
            at = at.replace(year=at.year + 1)
        return at.timestamp()
    except (KeyError, ValueError, OverflowError):
        return None


def classify(seen: Observation, before: Health | None = None, now: float | None = None) -> Health:
    """The health `seen` shows at `now`. `before`, the last one, only keeps when a state began and when a limit ends."""
    now = seen.at if now is None else now
    found = _judge(seen, before, now)
    if before and (before.state, before.detail) == (found.state, found.detail):
        return replace(found, since=before.since)
    return found


def _judge(seen: Observation, before: Health | None, now: float) -> Health:
    def result(state, detail, sure, since, *evidence, **more):
        return Health(state, detail, sure, seen.at, min(since, now), [e for e in evidence if e], **more)

    looked = now - seen.at <= LOOK_SECONDS
    if not looked:
        return result(UNKNOWN, "not_observed", CERTAIN, now, says("observer", f"last looked {_ago(now - seen.at)} ago", seen.at))
    process = seen.process and says("process", f"the agent process Relay knows is {seen.process}", seen.at)
    if seen.process in ("gone", "replaced"):
        return result(DISCONNECTED, "agent_gone", CERTAIN, seen.at, process)
    if seen.tmux == "no_answer":
        return result(UNKNOWN, "tmux_no_answer", CERTAIN, seen.at, says("tmux", "tmux did not answer", seen.at), process)
    if seen.tmux == "absent":
        return result(DISCONNECTED, "session_gone", CERTAIN, seen.at, says("tmux", "the tmux session is gone", seen.at))
    if seen.tmux == "dead":
        return result(DISCONNECTED, "pane_dead", CERTAIN, seen.at, says("tmux", "the pane's process has ended", seen.at))

    hook = seen.hook
    told = hook and says("hook", f"{hook.event or 'event'}: {hook.state}", hook.at)
    screen = seen.screen if seen.screen and now - seen.screen_at <= LOOK_SECONDS else None
    drawn = seen.output_at or seen.screen_at
    if screen is None:
        return _hook_alone(result, hook, told, now) or result(
            UNKNOWN, "no_screen", CERTAIN, seen.at, says("screen", "the screen could not be read", seen.at), told)
    resets = screen.resets and reset_words(screen.resets)
    shown = (text := shown_text(screen, resets)) and says("screen", text, seen.screen_at)

    if screen.dialog:
        asked = hook is not None and hook.state == "input"
        return result(WAITING, screen.dialog, CERTAIN if asked or screen.dialog != "other" else LIKELY,
                      hook.at if asked else drawn, shown, told if asked else None)
    if screen.working:
        quiet = now - drawn
        if quiet < STALL_SECONDS:
            return result(ACTIVE, "working", CERTAIN, hook.at if hook and hook.state == "working" else drawn, shown)
        still = says("screen", f"no output for {_ago(quiet)}", drawn)
        if seen.ticks and screen.timer:
            return result(STALLED, "screen_frozen", LIKELY, drawn, shown, still, process)
        return result(UNKNOWN, "quiet_turn", CERTAIN, drawn, shown, still)

    # A turn the tool says ended normally did not end at a limit: the words are a command's output.
    limited = screen.limit and not (screen.limit == "entry" and hook and hook.event == "Stop")
    ended = {}
    if limited:
        failed = hook is not None and hook.event == "StopFailure"
        shown_at = hook.at if failed else drawn
        if resets:
            # Seen again after a restart or a redraw, "7pm" is still the 7pm first meant.
            kept = not failed and before and before.resets == resets and before.resets_at
            ended = {"resets": resets, "resets_at": kept or reset_time(resets, shown_at)}
        if not (ended.get("resets_at") and now >= ended["resets_at"]):
            return result(QUOTA, "usage_limit", CERTAIN if failed or screen.limit == "banner" else LIKELY, shown_at,
                          shown, told if failed else None, **ended)
    if hook and hook.state == "input" and not (screen.input and seen.screen_at > hook.at):
        return result(WAITING, "question" if hook.event == "PreToolUse" else "permission", LIKELY, hook.at, told, shown)
    if screen.background:
        return result(ACTIVE, "background", CERTAIN, drawn, shown)
    if screen.input:
        if hook and hook.state == "working" and not limited:
            quiet = now - max(hook.at, drawn)
            if quiet >= STALL_SECONDS:
                return result(STALLED, "turn_end_unreported", POSSIBLE, max(hook.at, drawn), told,
                              says("screen", f"{_QUIET}, no output for {_ago(quiet)}", seen.screen_at))
            return result(ACTIVE, "working", LIKELY, hook.at, told)
        return result(ACTIVE, "limit_over" if limited else "idle", CERTAIN, hook.at if hook else drawn, shown, told, **ended)
    return _hook_alone(result, hook, told, now) or result(
        UNKNOWN, "unrecognised_screen", CERTAIN, drawn, says("screen", "nothing recognised on it", seen.screen_at), told)


def _hook_alone(result, hook: Hook | None, told: dict | None, now: float) -> Health | None:
    """What the hooks say where the screen says nothing; an old event says nothing either."""
    if hook is None or now - hook.at > HOOK_SECONDS:
        return None
    if hook.state == "working":
        return result(ACTIVE, "working", LIKELY, hook.at, told)
    if hook.state == "input":
        return result(WAITING, "permission", POSSIBLE, hook.at, told)
    return result(ACTIVE, "idle", LIKELY, hook.at, told)


def shown_text(screen: ScreenReading, resets: str | None) -> str:
    """What a screen was recognised as, in fixed words. Empty for one on which nothing was."""
    if screen.dialog:
        return f"open dialog, {DIALOGS[screen.dialog]}" + (f": {screen.wording}" if screen.wording else "")
    if screen.limit:
        return (screen.wording or _LIMITED) + (f"{_RESETS}{resets}" if resets else "")
    return (_TIMED if screen.timer else _TURN) if screen.working else _BACKGROUND if screen.background else _IDLE if screen.input else ""


def safe_text(signal: str, text: str) -> str:
    """`text` if it is one this module writes, else only the fixed words found in it: an earlier version quoted the screen."""
    if signal in _FACTS and _FACTS[signal].fullmatch(text):
        return text
    if signal != "screen":
        return NOT_SHOWN
    said, _, resets = text.partition(_RESETS)
    if said in _SHOWN and (not resets or reset_words(resets) == resets):
        return text
    return wording(text) or NOT_SHOWN


def safe_evidence(evidence: list) -> list[dict]:
    return [says(e["signal"], e["text"], e.get("at")) for e in evidence
            if isinstance(e, dict) and isinstance(e.get("signal"), str) and isinstance(e.get("text"), str)]


def wording(text: str) -> str:
    """The last of the tools' fixed words in `text`, as WORDINGS has them; empty if there are none."""
    text = " ".join(text.split()).replace("’", "'").casefold()
    at, found = max((text.rfind(w.removesuffix(" …").casefold()), w) for w in WORDINGS)
    return found if at >= 0 else ""


def says(signal: str, text: str, at: float) -> dict:
    return {"signal": signal, "text": safe_text(signal, text), "at": at}


def _ago(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"
