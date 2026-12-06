"""Clearing the Coordinator's context only after a done turn ends, reports typed as they are, and the Next."""

import json
import time
from types import SimpleNamespace

import pytest

from agentop import coordinator, ops
from agentop.core import Projects
from agentop.core.harness import _plain as plain
from agentop.core.status.feed import SessionStatus, StatusFeed
from agentop.core.status.hooks import event_path
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness
from agentop.plugins.projects import cli, pursuit, track, wake
from agentop.plugins.projects.checker import Checker

NEXT = "Wait for dev's report, then check it against the login criteria."
RULE = "─" * 40

SCREENS = {
    "claude": {
        "old": f" ▐▛███▛█   Claude Code v2.1.330\n❯ [agentop] You have just been started\n● Started dev.\n{RULE}\n❯ \n{RULE}\n",
        "cleared": f" ▐▛███▛█   Claude Code v2.1.330\n❯ /clear\n{RULE}\n❯ \n{RULE}\n",
        "draft": f"● Started dev.\n{RULE}\n❯ half a thought\n{RULE}\n",
        "hint": f"● Started dev.\n{RULE}\n❯ \x1b[2mTry \"fix the tests\"\x1b[0m\n{RULE}\n",
    },
    "codex": {
        "old": "• Started dev.\n› [agentop] You have just been started\n\n› \x1b[2mAsk Codex to do anything\x1b[0m\n\n  luna · /p/alpha · Start the project\n",
        "cleared": "  >_ OpenAI Codex (v0.171.0)\n\n› \x1b[2mAsk Codex to do anything\x1b[0m\n\n  luna · /p/alpha\n",
        "draft": "• Started dev.\n› half a thought\n\n  luna · /p/alpha · Start the project\n",
        "hint": "• Started dev.\n› \x1b[2mAsk Codex to do anything\x1b[0m\n\n  luna · /p/alpha · Start the project\n",
    },
}


def feed_status(state, since=0.0):
    """What the attention plugin's feed says: a hook state, a screen guess, or nothing."""
    if state is None:
        return None
    if state == "screen":
        return SessionStatus.of("coord-1", "done", since, "screen")
    if state == "unknown":
        return SessionStatus.of("coord-1", "unknown", since, "unavailable")
    return SessionStatus.of("coord-1", state, since, "hook", "Stop" if state == "done" else "PostToolUse")


class FakePane(wake.Pane):
    """A Coordinator's pane: its screen, its status in the feed, what is typed into it, and its conversation ID.

    `states` is the feed's state at each look, the last one staying; the screen never says whether it is busy.
    """

    def __init__(self, tool="claude", screen="old", states=("done",), clears=True, new_id=True, busy_screen=False):
        agent = ClaudeHarness() if tool == "claude" else CodexHarness()
        super().__init__(agent, "coord-1", 4242, "coord-1")
        self.screens = SCREENS[tool]
        self.current = self.screens[screen]
        self.states = list(states)
        self.looks = 0
        self.busy, self.clears, self.new_id = busy_screen, clears, new_id and tool == "claude"
        self.id = "conv-1"
        self.typed = []
        self.ticks = 0

    def status(self):
        self.looks += 1
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return feed_status(state, wake._now() - 10)

    def screen(self, escapes=False):
        self.ticks += 1
        text = self.current + (f"✻ Working ({self.ticks}s)\n" if self.busy else "")
        return text if escapes else plain(text)

    def type(self, text):
        self.typed.append(text)
        if text == "/clear" and self.clears:
            self.current = self.screens["cleared"]
            if self.new_id:
                self.id = "conv-2"
        elif text != "/clear":
            self.current = self.current + f"❯ {text[:20]}\n"

    def conversation(self):
        return self.id if self.new_id else None


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(wake, "_clock", lambda: clock[0])
    monkeypatch.setattr(wake, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(wake, "_now", lambda: clock[0])
    monkeypatch.setattr("agentop.cli._service_api", lambda *a, **k: None)
    return clock


@pytest.fixture
def alpha(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    found = Projects.create("alpha", owner="projects")
    coordinator.write_instructions(found)
    pursuit.new_direction("alpha", "Ship login.")
    with pursuit._locked("alpha"):
        track.add_action("alpha", "M1", "Add login")
        track.add_action("alpha", "M1", "Add logout")
    return "alpha"


def events(kind):
    return [e for e in pursuit.events("alpha") if e["kind"] == kind]


def task(name="dev", action="M1A1"):
    return pursuit.open_task("alpha", name, "claude", "/x", f"{name}'s goal", ["tests pass"], f"results/{name}.md", action=action)


def waiting(**extra):
    return pursuit.yield_turn("alpha", "waiting", {"next": NEXT, **extra})


def report(monkeypatch, pane, name="dev", summary="12 tests pass", blocked=False):
    """`agentop coordinator task report` run in the task's session, with the Coordinator's pane faked."""
    row = {"name": "Coordinator-1", "managed": True, "tool": pane.agent.name, "tmux": {"session": "coord-1"}}
    monkeypatch.setattr(ops, "current_session", lambda: (f"{name}-1", "alpha", name))
    monkeypatch.setattr(ops, "find_session", lambda target, project=None: row)
    monkeypatch.setattr(wake, "pane_of", lambda r: pane)
    path = Projects.folder("alpha") / pursuit.task_for("alpha", name)["artifact"]
    path.parent.mkdir(exist_ok=True)
    path.write_text("result")
    cli.run_task(SimpleNamespace(task_command="report", project=None, summary=summary, blocked=blocked), None)


# --- task events never clear


def owner_yield(clear=False, question="M1 is done. May I merge login into main?"):
    fields = dict.fromkeys(("evidence", "meanwhile", "need", "tried", "note", "next"), "")
    cli.run_yield(SimpleNamespace(kind="owner", project=None, clear=clear, keep=False, question=question,
                                  recommend="Yes", default="Hold the merge", **fields))


def done_yield(clear=False, keep=False, next="Pick the next milestone with the owner tomorrow."):
    fields = dict.fromkeys(("question", "recommend", "default", "meanwhile", "need", "tried", "note"), "")
    cli.run_yield(SimpleNamespace(kind="done", project=None, clear=clear, keep=keep, evidence="login ships",
                                  next=next, **fields))


def close_m1():
    for ref in ("M1A1", "M1A2"):
        with pursuit._locked("alpha"):
            track.add_note("alpha", ref, "did it myself", "coordinator")
            track.set_action("alpha", ref, "done", "", "")
    cli.coordinator_milestone(SimpleNamespace(milestone_command="close", milestone="M1", summary="Login in."), "alpha")


@pytest.fixture
def coord(monkeypatch):
    monkeypatch.setattr(ops, "current_session", lambda: ("coord-1", "alpha", "Coordinator"))


@pytest.mark.parametrize("tool", ["claude", "codex"])
@pytest.mark.parametrize("kind", ["waiting", "owner", "blocked", "keep"])
def test_a_report_is_typed_as_it_is_after_any_yield(alpha, monkeypatch, coord, tool, kind):
    task()
    if kind == "owner":
        owner_yield()
    elif kind == "blocked":
        pursuit.yield_turn("alpha", "blocked", {"need": "access", "tried": "asking"})
    else:
        waiting(**({"keep": "yes"} if kind == "keep" else {}))
    pane = FakePane(tool)
    report(monkeypatch, pane)
    assert len(pane.typed) == 1 and pane.typed[0].startswith("[task P1_M1A1-1] dev reported round 1 of 3: 12 tests pass")
    assert events("clear.sent") == [] and events("clear.skipped") == []
    assert events("wake")[-1]["cleared"] == "not cleared"


def test_a_blocked_report_and_a_notice_do_not_clear_either(alpha, monkeypatch):
    task()
    waiting()
    pane = FakePane()
    report(monkeypatch, pane, summary="no access to the repo", blocked=True)
    pane.current = pane.screens["old"]
    checker = Checker(lambda *args: None, status_feed=StatusFeed(), pane=lambda row: pane,
                      run=lambda project, fn: fn())
    assert checker._tell_coordinator("alpha", {}, "inspect dev", "task.silent")
    assert "/clear" not in pane.typed and "dev BLOCKED round 1" in pane.typed[0] and pane.typed[1] == "inspect dev"
    assert events("clear.sent") == []


def test_a_draft_defers_a_notice_without_recording_a_wake(alpha):
    pane = FakePane(screen="draft")
    checker = Checker(lambda *args: None, status_feed=StatusFeed(), pane=lambda row: pane,
                      run=lambda project, fn: fn())
    task()
    waiting()
    assert not checker._tell_coordinator(alpha, {}, "inspect dev", "task.silent")
    assert not events("wake") and not pane.typed
    pane.current = pane.screens["old"]
    assert checker._tell_coordinator(alpha, {}, "inspect dev", "task.silent")
    assert events("wake")[-1]["source"] == "task.silent"


def test_a_placeholder_screen_hint_is_not_a_draft(alpha):
    for tool in ("claude", "codex"):
        agent = FakePane(tool).agent
        assert agent.draft(SCREENS[tool]["hint"]) is False
        assert agent.draft(SCREENS[tool]["draft"]) is True
        multiline = SCREENS[tool]["draft"].replace("half a thought", "\n\n  Continued after an empty first line")
        assert agent.draft(multiline) is True
        assert agent.cleared(plain(SCREENS[tool]["cleared"]))
        assert not agent.cleared(plain(SCREENS[tool]["old"]))


def test_without_a_service_the_cli_types_the_report_without_a_clear(alpha, monkeypatch):
    task()
    waiting()
    pane = wake.Pane(ClaudeHarness(), "coord-1", 4242, "coord-1")
    monkeypatch.setattr(wake.Pane, "type", lambda self, text: typed.append(text))
    typed = []
    report(monkeypatch, pane)
    assert len(typed) == 1 and "dev reported round 1" in typed[0]
    assert events("clear.sent") == [] and events("clear.skipped") == []


# --- the done clear, after the turn that yielded done


def coordinator_row(tool="claude"):
    return {"id": "coord-1", "status": "running", "managed": True, "project": "alpha", "tool": tool,
            "display_name": "Coordinator", "tmux": {"session": "coord-1"}, "session_id": "conv-1"}


def hook(*names, at=None):
    """Append the Coordinator's lifecycle hook records, as signal_hook.py writes them."""
    path = event_path("coord-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    at = time.time() if at is None else at
    with open(path, "a") as f:
        for n, name in enumerate(names):
            event, _, kind = name.partition(":")
            f.write(json.dumps({"at": at + n * 0.01, "event": event, "kind": kind, "tool": "claude"}) + "\n")


def turn_ends(pane, fast, hooks=("PostToolUse:Bash", "Stop"), end="done"):
    """The turn that ran the yield goes on, then ends: its hook records, then the feed's `end`. Returns what ran."""
    start = time.time() + 1
    fast[0] = start
    feed = StatusFeed()
    pane.status = lambda: feed.latest("coord-1")
    ran = []
    checker = Checker(lambda p, row, text: ran.append(text), status_feed=feed,
                      pane=lambda row: pane, run=lambda project, fn: ran.append(fn()))
    row = coordinator_row(pane.agent.name)
    feed.publish(feed_status("working", start - 30))
    hook(*hooks[:-1], at=start)
    for at in (start, start + 1, start + 3):
        checker.tick([row], at)
    assert pane.typed == [] and ran == [], "nothing clears while the turn runs"
    hook(hooks[-1], at=start + 4)
    if end is None:
        feed.clear()
    else:
        feed.publish(feed_status(end, start + 4))
    for at in (start + 5, start + 7, start + 12, start + 30):
        fast[0] = at
        checker.tick([row], at)
    return ran


@pytest.mark.parametrize("tool, how", [("claude", "a new session id"), ("codex", "the cleared screen")])
def test_done_clears_once_after_its_turn_ends_and_types_nothing(alpha, monkeypatch, coord, capsys, fast, tool, how):
    done_yield()
    assert "agentop clears your context and types nothing" in capsys.readouterr().out
    pane = FakePane(tool)
    assert turn_ends(pane, fast) == ["cleared"]
    assert pane.typed == ["/clear"]
    assert [(e["why"], e["how"]) for e in events("clear.verified")] == [("yield done", how)]
    # The Next and the record survive; nothing clears again, and the next event says the context was cleared.
    assert "Pick the next milestone" in pursuit.read_next("alpha")
    assert turn_ends(FakePane(tool), fast) == []
    task()
    report(monkeypatch, pane)
    assert pane.typed.count("/clear") == 1 and pane.typed[-1].startswith(wake.CLEARED)
    assert "Pick the next milestone" in pane.typed[-1] and "dev reported round 1" in pane.typed[-1]
    assert events("wake")[-1]["cleared"] == "already cleared"


def test_the_first_event_after_a_done_clear_shows_an_open_owner_ask_again(alpha, monkeypatch, coord, fast):
    done_yield()
    pane = FakePane()
    assert turn_ends(pane, fast) == ["cleared"]
    with pursuit._locked("alpha"):
        track.ask("alpha", None, "Ship it on Friday?", "Yes", "Wait for Monday")
    task()
    report(monkeypatch, pane)
    prompt = pane.typed[-1]
    assert prompt.startswith(wake.CLEARED) and "Open questions for the owner:" in prompt
    assert "Ship it on Friday?" in prompt and "Default: Wait for Monday" in prompt
    assert prompt.index("Open questions") < prompt.index("dev reported round 1")


def test_the_first_event_after_a_done_clear_with_no_open_ask_starts_with_the_next(alpha, monkeypatch, coord, fast):
    done_yield()
    pane = FakePane()
    assert turn_ends(pane, fast) == ["cleared"]
    task()
    report(monkeypatch, pane)
    assert "Open questions" not in pane.typed[-1]
    head = wake.CLEARED + "\n\n" + pursuit.read_next("alpha") + "\n\n"
    assert pane.typed[-1].startswith(head) and "dev reported round 1" in pane.typed[-1][len(head):].split("\n")[0]


def test_a_report_to_a_busy_coordinator_is_typed_at_once(alpha, monkeypatch, fast):
    task()
    waiting()
    pane = FakePane(states=("working",))
    started = fast[0]
    report(monkeypatch, pane)
    assert fast[0] == started and pane.looks == 0
    assert len(pane.typed) == 1 and "dev reported round 1" in pane.typed[0]


def test_a_done_clear_waits_while_the_feed_says_busy(alpha, coord, fast):
    done_yield()
    pane = FakePane()
    feed = StatusFeed()
    pane.status = lambda: feed.latest("coord-1")
    ran = []
    checker = Checker(lambda *a: None, status_feed=feed, pane=lambda row: pane, run=lambda p, fn: ran.append(fn()))
    start = time.time() + 1
    hook("PostToolUse:Bash", at=start)
    feed.publish(feed_status("working", start))
    for at in range(10):
        checker.tick([coordinator_row()], start + at * 2)
    assert ran == [] and pane.typed == []
    hook("Stop", at=start + 20)
    feed.publish(feed_status("done", start + 20))
    fast[0] = start + 23
    checker.tick([coordinator_row()], start + 23)
    assert ran == ["cleared"] and pane.typed == ["/clear"]


def test_a_turn_end_from_before_the_yield_does_not_clear(alpha, coord, fast):
    feed = StatusFeed()
    pane = FakePane()
    pane.status = lambda: feed.latest("coord-1")
    ran = []
    checker = Checker(lambda *a: None, status_feed=feed, pane=lambda row: pane, run=lambda p, fn: ran.append(fn()))
    earlier = time.time() - 60
    feed.publish(feed_status("done", earlier))
    done_yield()
    checker.tick([coordinator_row()], time.time() + 5)
    assert ran == [] and pane.typed == [] and events("clear.skipped") == []


@pytest.mark.parametrize("hooks, reason", [
    (("UserPromptSubmit", "PostToolUse:Bash", "Stop"), "a newer prompt or session start came after the yield"),
    (("SessionStart", "Stop"), "a newer prompt or session start came after the yield"),
    (("PostToolUse:Bash", "Interrupt"), "the turn after the yield ended with Interrupt, not a Stop"),
    (("PostToolUse:Bash", "StopFailure"), "the turn after the yield ended with StopFailure, not a Stop"),
    (("PostToolUse:Bash", "Stop", "PreToolUse:Bash"), "the turn after the yield ended with PreToolUse, not a Stop"),
])
def test_a_turn_end_the_hook_log_does_not_prove_is_skipped(alpha, coord, fast, hooks, reason):
    done_yield()
    pane = FakePane()
    assert turn_ends(pane, fast, hooks) == ["not cleared"]
    assert pane.typed == [] and events("clear.skipped")[-1]["reason"] == reason
    assert turn_ends(pane, fast) == [], "a skipped reservation is dropped, not retried"


def test_claudes_idle_notification_is_not_activity(alpha, coord, fast):
    done_yield()
    pane = FakePane()
    assert turn_ends(pane, fast, ("PostToolUse:Bash", "Stop", "Notification:idle_prompt")) == ["cleared"]


def test_no_hook_log_is_status_unknown(alpha, coord, fast):
    done_yield()
    pane = FakePane()
    feed = StatusFeed()
    pane.status = lambda: feed.latest("coord-1")
    ran = []
    checker = Checker(lambda *a: None, status_feed=feed, pane=lambda row: pane, run=lambda p, fn: ran.append(fn()))
    at = time.time() + 5
    feed.publish(feed_status("done", at))
    fast[0] = at + 3
    checker.tick([coordinator_row()], at + 3)
    assert ran == ["not cleared"] and events("clear.skipped")[-1]["reason"] == wake.UNKNOWN


@pytest.mark.parametrize("end", ["input", "unknown", "screen", None])
def test_a_done_clear_never_happens_without_a_hook_turn_end(alpha, coord, fast, end):
    done_yield()
    pane = FakePane()
    assert turn_ends(pane, fast, end=end) == [] and pane.typed == []
    skipped = [e["reason"] for e in events("clear.skipped")]
    assert skipped == ([] if end == "input" else [wake.UNKNOWN])
    assert events("clear.sent") == []


def test_a_draft_in_the_prompt_is_never_cleared_over(alpha, coord, fast):
    done_yield()
    pane = FakePane(screen="draft")
    assert turn_ends(pane, fast) == ["not cleared"]
    assert pane.typed == [] and events("clear.skipped")[0]["reason"] == "a draft is in the prompt"


@pytest.mark.parametrize("newer", ["owner prompt", "report", "waiting", "owner", "blocked"])
def test_newer_activity_before_the_turn_end_drops_the_reservation(alpha, monkeypatch, coord, fast, newer):
    done_yield()
    if newer == "owner prompt":
        pursuit.wake_note("alpha", "owner")
    elif newer == "report":
        task()
        report(monkeypatch, FakePane())
    elif newer == "waiting":
        task()
        waiting()
    elif newer == "owner":
        owner_yield()
    else:
        pursuit.yield_turn("alpha", "blocked", {"need": "access", "tried": "asking"})
    assert wake.reservation("alpha") is None
    pane = FakePane()
    assert turn_ends(pane, fast) == [] and pane.typed == []
    assert events("clear.sent") == []


def test_a_reservation_superseded_while_the_clear_waits_its_turn_is_dropped(alpha, coord):
    done_yield()
    reserved = wake.reservation("alpha")
    pane = FakePane()
    wake.deliver_event("alpha", pane, "A report.", "task.report")
    assert wake.done_clear("alpha", pane, reserved) == "superseded"
    assert pane.typed == ["A report."] and events("clear.sent") == []


@pytest.mark.parametrize("case, reason", [
    ("task", "dev has an open task"),
    ("ask", "an owner ask is open"),
])
def test_work_or_an_owner_ask_after_the_done_yield_keeps_the_context(alpha, coord, fast, case, reason):
    done_yield()
    if case == "task":
        task()
    else:
        with pursuit._locked("alpha"):
            track.ask("alpha", None, "Ship it on Friday?", "Yes", "Wait for Monday")
    pane = FakePane()
    assert turn_ends(pane, fast) == ["not cleared"]
    assert pane.typed == [] and events("clear.skipped")[-1]["reason"] == reason


def test_an_unverified_done_clear_types_nothing_after_it(alpha, coord, fast):
    done_yield()
    pane = FakePane("codex", clears=False)
    assert turn_ends(pane, fast) == ["unverified"]
    assert pane.typed == ["/clear"]
    assert events("clear.skipped")[-1]["reason"] == "not verified within 20s"


@pytest.mark.parametrize("kind", ["waiting", "owner"])
def test_only_done_clears_at_a_turn_end(alpha, coord, fast, kind):
    task()
    if kind == "waiting":
        waiting()
    else:
        owner_yield()
    pane = FakePane()
    assert turn_ends(pane, fast) == [] and pane.typed == []
    assert events("clear.sent") == [] and events("clear.skipped") == []
    if kind == "owner":
        assert list((Projects.folder("alpha") / pursuit.REVIEWS_DIR).glob("owner-*.md"))


def test_milestone_close_and_a_large_context_never_clear(alpha, coord, fast):
    assert not hasattr(wake, "context_share") and not hasattr(wake, "CONTEXT_SHARE")
    meta = Projects.meta_dir("alpha") / "project.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "clear_context_at": 0.01}))
    task("api", "M1A2")
    close_m1()
    pursuit.log("alpha", "yield", type="waiting")
    pane = FakePane()
    assert turn_ends(pane, fast) == [] and pane.typed == []
    assert events("clear.sent") == []


def test_a_legacy_clear_pending_after_waiting_does_not_clear(alpha, coord, fast):
    task()
    waiting()
    pursuit.log("alpha", "clear.pending", type="waiting")
    pane = FakePane()
    assert turn_ends(pane, fast) == [] and events("clear.sent") == []


@pytest.mark.parametrize("kind", ["waiting", "owner", "blocked"])
def test_clear_with_any_yield_but_done_is_refused(alpha, coord, capsys, kind):
    task()
    fields = dict.fromkeys(("evidence", "question", "recommend", "default", "meanwhile", "need", "tried", "note"), "x")
    with pytest.raises(SystemExit):
        cli.run_yield(SimpleNamespace(kind=kind, project=None, clear=True, keep=False, next=NEXT, **fields))
    assert f"--clear goes only with done; after {kind} the context is kept" in capsys.readouterr().err
    assert events("yield") == []


def test_done_with_clear_is_the_default_and_keep_skips_it(alpha, coord, capsys, fast):
    with pytest.raises(SystemExit):
        done_yield(clear=True, keep=True)
    assert "contradict" in capsys.readouterr().err and events("yield") == []
    done_yield(clear=True)
    assert turn_ends(FakePane(), fast) == ["cleared"]
    done_yield(keep=True)
    assert "clears your context" not in capsys.readouterr().out.split("Recorded")[-1]
    pane = FakePane()
    assert turn_ends(pane, fast) == [] and pane.typed == []


# --- Next (9.4)


def test_waiting_and_done_need_a_real_next_written_to_next_md(alpha, monkeypatch, capsys):
    task()
    with pytest.raises(pursuit.PursuitError, match="'waiting' needs --next"):
        pursuit.yield_turn("alpha", "waiting", {})
    for placeholder in ("TBD", "…", "<what you will do next>", "continue", "n/a", "wait"):
        with pytest.raises(pursuit.PursuitError, match="--next must say what you will do next"):
            pursuit.yield_turn("alpha", "waiting", {"next": placeholder})
    with pytest.raises(pursuit.PursuitError, match="'done' needs --evidence and --next"):
        pursuit.yield_turn("alpha", "done", {})
    pursuit.yield_turn("alpha", "owner", {"question": "Q?", "recommend": "R", "default": "D"})
    pursuit.yield_turn("alpha", "blocked", {"need": "access", "tried": "asking"})
    assert not pursuit.next_path("alpha").exists()

    event = waiting()
    assert event["next"] == NEXT
    path = Projects.folder("alpha") / "track/1/NEXT.md"
    assert pursuit.next_path("alpha") == path
    text = path.read_text()
    assert text.startswith("# Next\nDate: ") and "· yield waiting" in text and text.rstrip().endswith(NEXT)
    pursuit.yield_turn("alpha", "waiting", {"next": "Check api's report first, it unblocks dev."})
    assert "Check api's report first" in path.read_text() and NEXT not in path.read_text()
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".")] == []

    monkeypatch.setattr(ops, "current_session", lambda: ("coord-1", "alpha", "Coordinator"))
    out = cli.status_text("alpha")
    assert out.startswith("# Next\nDate: ") and out.index("Check api's report first") < out.index("# Direction 1")


def test_the_cli_refuses_waiting_without_next(alpha, monkeypatch, capsys):
    task()
    monkeypatch.setattr(ops, "current_session", lambda: ("coord-1", "alpha", "Coordinator"))
    fields = dict.fromkeys(("evidence", "question", "recommend", "default", "meanwhile", "need", "tried", "note"), "")
    with pytest.raises(SystemExit):
        cli.run_yield(SimpleNamespace(kind="waiting", project=None, clear=False, keep=False, next="", **fields))
    assert "'waiting' needs --next" in capsys.readouterr().err
    cli.run_yield(SimpleNamespace(kind="waiting", project=None, clear=False, keep=False, next=NEXT, **fields))
    assert "Next is in track/1/NEXT.md" in capsys.readouterr().out


def test_the_service_route_types_the_event(fake_agents, monkeypatch):
    from tests.test_projects import wait_for_screen
    from tests.test_service_live import run_service

    with run_service() as service:
        base = "/plugin/projects/projects"
        assert service.http.post(base, json={"name": "alpha"}).status_code == 201
        row = next(r for r in service.http.get("/core/projects/alpha/sessions").json())
        service.wait_for(row["id"], "running")
        answer = service.http.post(f"{base}/alpha/wake", json={"text": "[task t1] dev reported", "source": "task.report"})
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"outcome": "not cleared"}
        wait_for_screen(row["id"], "got: [task t1] dev reported")
        assert events("clear.sent") == [] and events("clear.skipped") == []
        assert service.http.post(f"{base}/nope/wake", json={"text": "x"}).status_code == 404


def test_each_tool_reads_its_conversation_and_context_from_its_own_records(tmp_path):
    import os

    claude = ClaudeHarness(home=tmp_path)
    (tmp_path / ".claude/sessions").mkdir(parents=True)
    assert claude.conversation_id(os.getpid()) is None
    (tmp_path / f".claude/sessions/{os.getpid()}.json").write_text(json.dumps({"sessionId": "conv-9"}))
    assert claude.conversation_id(os.getpid()) == "conv-9"
    log = tmp_path / "t.jsonl"
    usage = {"input_tokens": 2, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 20_000, "output_tokens": 8}
    log.write_text("\n".join(json.dumps(r) for r in (
        {"type": "assistant", "message": {"id": "a", "model": "claude-haiku-5-5", "usage": {"input_tokens": 5}}},
        {"type": "assistant", "message": {"id": "b", "model": "claude-haiku-5-5", "usage": usage}},
        {"type": "user", "message": {"content": "hi"}},
    )) + "\n")
    assert claude.context_tokens(log) == (120_010, 200_000)

    rollout = tmp_path / "rollout-2026-11-25T03-05-00-x.jsonl"
    info = {"last_token_usage": {"input_tokens": 150_000, "output_tokens": 500}, "model_context_window": 258_400}
    rollout.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": info}}) + "\n")
    assert CodexHarness(home=tmp_path).context_tokens(rollout) == (150_500, 258_400)
