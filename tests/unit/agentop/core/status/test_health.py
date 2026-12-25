"""The classifier alone: what wins when signals disagree, how old each may be, and what a stall needs."""

from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from agentop.core.models import ScreenReading
from agentop.core.status import health
from agentop.core.status.health import Health, Hook, Observation, classify, reset_time

NOW = 1_800_000_000.0
IDLE = ScreenReading(input=True)
TURN = ScreenReading(working=True, timer=True, input=True)
TRUST = ScreenReading(dialog="trust", wording="Trust this folder?")
LIMIT = ScreenReading(limit="entry", resets="7pm (UTC)", input=True, wording="You've hit your usage limit")


def seen(screen=IDLE, quiet=5, hook=None, hook_age=5, event="", **more):
    hook = hook and Hook(hook, NOW - hook_age, event)
    return Observation(**{"at": NOW, "process": "verified", "screen": screen, "screen_at": NOW, "output_at": NOW - quiet,
                          "ticks": True, "hook": hook, **more})


def judged(*args, before=None, now=NOW, **more):
    found = classify(seen(*args, **more), before, now)
    assert found.state in health.STATES and found.evidence and found.observed_at == NOW
    assert all(set(e) == {"signal", "text", "at"} and e["text"] for e in found.evidence)
    return found.state, found.detail, found.sure


@pytest.mark.parametrize("process", ["gone", "replaced"])
def test_an_agent_that_ended_is_disconnected_whatever_else_shows(process):
    for screen in (IDLE, TURN, TRUST, LIMIT, None):
        for tmux in ("present", "absent", "dead", "no_answer"):
            assert judged(screen, process=process, tmux=tmux, hook="working") == ("disconnected", "agent_gone", "certain")


@pytest.mark.parametrize("tmux,expected", [
    ("absent", ("disconnected", "session_gone", "certain")), ("dead", ("disconnected", "pane_dead", "certain")),
    ("no_answer", ("unknown", "tmux_no_answer", "certain"))])
def test_tmux(tmux, expected):
    assert judged(None, tmux=tmux, process="unverifiable", hook="working") == expected


@pytest.mark.parametrize("hook", [None, "working", "done", "input"])
def test_an_open_dialog_beats_the_hooks(hook):
    assert judged(TRUST, hook=hook) == ("waiting_permission", "trust", "certain")


def test_a_question_only_the_hooks_know():
    blank = ScreenReading()
    assert judged(blank, hook="input", event="Notification") == ("waiting_permission", "permission", "likely")
    assert judged(None, hook="input") == ("waiting_permission", "permission", "possible")
    # Answered since: the input line is back.
    assert judged(IDLE, hook="input")[0] == "active"


def test_a_running_turn_beats_a_done_hook():
    assert judged(TURN, hook="done") == ("active", "working", "certain")


def test_a_limit():
    assert judged(LIMIT, now=NOW)[0] == "quota_exhausted"
    assert judged(LIMIT, hook="done", event="StopFailure")[2] == "certain"
    assert judged(LIMIT, hook="working")[:2] == ("quota_exhausted", "usage_limit")  # Codex says nothing at its limit
    # A turn that ended well only printed those words; the tool's own banner stands regardless.
    assert judged(LIMIT, hook="done", event="Stop") == ("active", "idle", "certain")
    assert judged(replace(LIMIT, limit="banner"), hook="done", event="Stop")[0] == "quota_exhausted"


def test_a_limit_ends_at_its_time_and_not_a_day_later():
    screen = replace(LIMIT, resets="11:30 AM")
    shown = datetime(2026, 12, 25, 9, 0).timestamp()
    over = datetime(2026, 12, 25, 11, 30).timestamp()
    before = None
    for at in (shown + 5, over - 60, over - 1):
        before = classify(replace(seen(screen), at=at, screen_at=at, output_at=at - 1), before)
        assert (before.state, before.resets_at) == ("quota_exhausted", over)
    for at in (over + 1, over + 3600):
        before = classify(replace(seen(screen), at=at, screen_at=at, output_at=at - 1), before)
        assert (before.state, before.detail, before.resets_at) == ("active", "limit_over", over)


def test_a_stall_needs_a_clock_that_stopped():
    assert judged(TURN, quiet=60)[0] == "active"
    assert judged(TURN, quiet=600) == ("possibly_stalled", "screen_frozen", "likely")
    # A tool not known to redraw, or a screen without a clock, only means nobody can tell.
    assert judged(TURN, quiet=600, ticks=False) == ("unknown", "quiet_turn", "certain")
    assert judged(replace(TURN, timer=False), quiet=600)[0] == "unknown"


def test_or_an_end_nobody_reported():
    assert judged(IDLE, quiet=600, hook="working", hook_age=600) == ("possibly_stalled", "turn_end_unreported", "possible")
    assert judged(IDLE, quiet=60, hook="working", hook_age=600)[0] == "active"
    background = ScreenReading(background=True, input=True)
    assert judged(background, quiet=6000, hook="working", hook_age=6000) == ("active", "background", "certain")


@pytest.mark.parametrize("screen", [IDLE, None, ScreenReading(), replace(TURN, timer=False)])
@pytest.mark.parametrize("hook", [None, "done", "idle"])
def test_silence_alone_is_never_a_reason_for_attention(screen, hook):
    assert judged(screen, quiet=10 * 86400, hook=hook, hook_age=10 * 86400)[0] in ("active", "unknown")


def test_old_signals_say_nothing():
    assert judged(TRUST, now=NOW + health.LOOK_SECONDS + 1) == ("unknown", "not_observed", "certain")
    assert judged(TRUST, screen_at=NOW - health.LOOK_SECONDS - 1)[:2] == ("unknown", "no_screen")
    assert judged(None, hook="working", hook_age=health.HOOK_SECONDS - 1) == ("active", "working", "likely")
    assert judged(None, hook="working", hook_age=health.HOOK_SECONDS + 1)[0] == "unknown"
    assert judged(None, hook="input", hook_age=health.HOOK_SECONDS + 1)[0] == "unknown"


def test_when_a_state_began_is_kept():
    first = classify(seen(TRUST, quiet=40))
    assert first.since == NOW - 40
    later = classify(replace(seen(TRUST, quiet=0), at=NOW + 30, screen_at=NOW + 30), first)
    assert (later.since, later.observed_at) == (NOW - 40, NOW + 30)
    assert classify(replace(seen(IDLE), at=NOW + 60, screen_at=NOW + 60, output_at=NOW + 50), later).since == NOW + 50


def test_a_saved_health_is_read_back_and_damage_is_not():
    found = classify(seen(LIMIT))
    assert Health.of(found.to_dict()) == found
    assert Health.of({**found.to_dict(), "added_later": 1}) == found
    for damage in ({}, {"state": "active"}, {**found.to_dict(), "state": "asleep"}, {**found.to_dict(), "since": None}):
        assert Health.of(damage) is None


@pytest.mark.parametrize("text,shown,expected", [
    ("Dec 31 at 8:21 AM", (2026, 12, 25, 3), (2026, 12, 31, 8, 21)),
    ("Jan 2, 7pm", (2026, 12, 30, 3), (2027, 1, 2, 19, 0)),
    ("Dec 31st, 2026 7:05 PM", (2026, 12, 25, 3), (2026, 12, 31, 19, 5)),
    ("12am", (2026, 12, 25, 3), (2026, 12, 26, 0, 0)),
    ("12:30pm", (2026, 12, 25, 3), (2026, 12, 25, 12, 30))])
def test_reset_times(text, shown, expected):
    assert reset_time(f"{text} (UTC)", datetime(*shown, tzinfo=UTC).timestamp()) == datetime(*expected, tzinfo=UTC).timestamp()


def test_reset_time_zones_and_nonsense():
    tokyo = ZoneInfo("Asia/Tokyo")
    shown = datetime(2026, 12, 25, 23, 0, tzinfo=tokyo).timestamp()
    assert reset_time("7pm (Asia/Tokyo)", shown) == datetime(2026, 12, 26, 19, 0, tzinfo=tokyo).timestamp()
    for text in ("soon", "25pm", "Feb 31, 7pm", "7pm (No/Where)"):
        assert reset_time(text, shown) is None
    # Without a readable time the limit stands for as long as it shows.
    assert judged(replace(LIMIT, resets=None))[0] == "quota_exhausted"


def test_reset_words_keep_only_a_time():
    for text in ("7pm (Asia/Tokyo)", "Dec 31 at 8:21 AM", "Dec 31st, 2026 7:05 PM", "11:30 AM"):
        assert health.reset_words(text) == text and health.reset_words(f"hunter2 {text} hunter2") == text
    assert health.reset_words("Dechunter 31, 7pm") == "Dec 31, 7pm" and health.reset_words("September 3, 7pm") == "Sep 3, 7pm"
    # What reset_time cannot read has no words either, so nothing is decided otherwise.
    for text in ("soon", "Foo 3, 7pm", "7pm (hunter/2)", "7pm (Asia)"):
        assert health.reset_words(text) is None


def test_every_text_the_classifier_writes_is_one_it_knows():
    for screen in (IDLE, TURN, TRUST, LIMIT, ScreenReading(), ScreenReading(background=True), ScreenReading(dialog="other"), None):
        for hook in (None, "working", "done", "input"):
            for more in ({}, {"quiet": 600}, {"tmux": "dead"}, {"tmux": "no_answer"}, {"process": "gone"}, {"now": NOW + 99}):
                now = more.pop("now", NOW)
                found = classify(seen(screen, hook=hook, event="Stop", **more), None, now)
                assert health.NOT_SHOWN not in [e["text"] for e in found.evidence]
                assert Health.of(found.to_dict()) == found


@pytest.mark.parametrize("signal,text,shown", [
    ("screen", "Bash command echo hunter2 Do you want to proceed? ❯ 1. Yes", "Do you want to proceed?"),
    ("screen", "echo hunter2", health.NOT_SHOWN), ("screen", "✶ Trying hunter2… (17s)", health.NOT_SHOWN),
    ("screen", "■ You’ve hit your usage limit. hunter2 try again at 7pm", "You've hit your usage limit"),
    ("screen", "You've hit your weekly limit · resets hunter2 7pm (UTC)", "You've hit your weekly limit"),
    ("screen", "You've hit your weekly limit · resets 7pm (UTC)", "You've hit your weekly limit · resets 7pm (UTC)"),
    ("screen", "no output for 5 min", "no output for 5 min"), ("hook", "Stop: done", "Stop: done"),
    ("hook", "hunter2: done", health.NOT_SHOWN), ("other", "hunter2", health.NOT_SHOWN)])
def test_a_health_saved_by_an_earlier_version_is_made_safe(signal, text, shown):
    old = {"state": "waiting_permission", "detail": "permission", "sure": "certain", "observed_at": NOW, "since": NOW - 60,
           "evidence": [{"signal": signal, "text": text, "at": NOW}, "hunter2"], "resets": "hunter2 7pm", "resets_at": NOW + 5}
    found = Health.of(old)
    assert found.evidence == [{"signal": signal, "text": shown, "at": NOW}]
    assert (found.resets, found.resets_at, found.since, found.detail) == ("7pm", NOW + 5, NOW - 60, "permission")
