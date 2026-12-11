import json

import pytest

from agentop.core.status import hooks as signals
from agentop.core.status.monitor import Watcher


class FakeTmux:
    """Screens and panes set by the test. `activity` is the second of the last output, as tmux keeps it."""

    def __init__(self):
        self.screens = {"t1": "$ "}
        self.activity = {"t1": 0}
        self.size = {"t1": "80x24"}
        self.captures = 0

    def print(self, name, text, at):
        self.screens[name] = text
        self.activity[name] = int(at)

    def list_panes(self):
        return {n: (self.activity[n], self.size[n], n) for n in self.screens}

    def capture(self, name):
        self.captures += 1
        return self.screens[name]


ROWS = [{"id": "s1", "status": "running", "tmux": {"session": "t1", "clients": 0}}]


@pytest.fixture
def fake():
    return FakeTmux()


@pytest.fixture
def watcher(fake):
    return Watcher(fake.list_panes, fake.capture, quiet_seconds=4)


def test_a_screen_that_goes_quiet_after_changing_is_waiting(watcher, fake):
    assert not watcher.tick(ROWS, now=100)  # baseline
    fake.print("t1", "working 1", at=101)
    assert not watcher.tick(ROWS, now=102)
    fake.print("t1", "working 2", at=103)
    assert not watcher.tick(ROWS, now=104)
    assert not watcher.tick(ROWS, now=106)
    assert watcher.tick(ROWS, now=108)
    assert watcher.waiting() == {"s1": 108}


def test_a_screen_idle_from_the_start_is_never_waiting(watcher, fake):
    for now in range(100, 120, 2):
        assert not watcher.tick(ROWS, now=now)
    assert watcher.waiting() == {}


def test_any_change_clears_waiting(watcher, fake):
    watcher.tick(ROWS, now=100)
    fake.print("t1", "done", at=101)
    watcher.tick(ROWS, now=102)
    watcher.tick(ROWS, now=106)
    assert watcher.waiting() == {"s1": 106}
    fake.print("t1", "done\n> y", at=107)
    assert watcher.tick(ROWS, now=108)
    assert watcher.waiting() == {}


def test_a_resize_redraw_is_not_work(watcher, fake):
    watcher.tick(ROWS, now=100)
    fake.size["t1"] = "120x40"
    fake.print("t1", "redrawn wider", at=101)
    watcher.tick(ROWS, now=102)
    fake.print("t1", "redrawn wider, late", at=103)
    watcher.tick(ROWS, now=104)
    for now in (106, 108, 110):
        assert not watcher.tick(ROWS, now=now)
    assert watcher.waiting() == {}


def test_quiet_panes_are_not_read_again(watcher, fake):
    fake.activity["t1"] = 100
    watcher.tick(ROWS, now=100.5)
    watcher.tick(ROWS, now=102)  # output may have come later in second 100: one more look
    reads = fake.captures
    for now in range(104, 120, 2):
        watcher.tick(ROWS, now=now)
    assert fake.captures == reads
    assert watcher.stats["captured"] == 0


def test_output_in_the_same_second_as_a_capture_is_not_missed(watcher, fake):
    watcher.tick(ROWS, now=100.2)
    fake.print("t1", "Allow this command? (y/n)", at=100.7)
    watcher.tick(ROWS, now=102)
    watcher.tick(ROWS, now=106)
    assert "s1" in watcher.waiting()


def test_sessions_that_end_are_forgotten(watcher, fake):
    watcher.tick(ROWS, now=100)
    fake.print("t1", "x", at=101)
    watcher.tick(ROWS, now=102)
    watcher.tick(ROWS, now=106)
    assert watcher.tick([{**ROWS[0], "status": "exited"}], now=108)
    assert watcher.screens == {}


def test_tmux_failing_changes_nothing(fake):
    watcher = Watcher(lambda: None, fake.capture)
    assert not watcher.tick(ROWS, now=100)
    assert watcher.screens == {}


def test_an_overlapping_tick_is_skipped(watcher):
    watcher._lock.acquire()
    try:
        assert not watcher.tick(ROWS, now=100)
    finally:
        watcher._lock.release()
    assert watcher.stats["skipped"] == 1


def test_a_still_screen_that_shows_work_is_not_waiting(fake):
    watcher = Watcher(fake.list_panes, fake.capture, quiet_seconds=4)
    rows = [{**ROWS[0], "tool": "antigravity"}]
    watcher.tick(rows, now=100)
    fake.print("t1", "● sh probe.sh running\n? for shortcuts   Gemini · 1 task(s) · /tasks", at=101)
    for now in range(102, 130, 2):
        assert not watcher.tick(rows, now=now)
        assert watcher.screens["s1"].state == "working"
    fake.print("t1", "DONE\n? for shortcuts   Gemini", at=131)
    watcher.tick(rows, now=132)
    assert watcher.tick(rows, now=136)
    assert watcher.screens["s1"].state == "done"


def test_work_already_on_the_first_look_is_working(fake):
    watcher = Watcher(fake.list_panes, fake.capture, quiet_seconds=4)
    fake.screens["t1"] = "Running\nesc to cancel"
    for now in (100, 110):
        watcher.tick([{**ROWS[0], "tool": "antigravity"}], now=now)
    assert watcher.screens["s1"].state == "working"


def test_watcher_uses_events_instead_of_screen_changes(tmp_path, monkeypatch):
    from agentop.core.status.monitor import Watcher

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    signals.launch_flags("claude", "agent")
    path = signals.event_path("agent")
    row = {"id": "s", "managed": True, "status": "running", "tmux": {"session": "agent"}}
    text = ["starting"]
    watcher = Watcher(lambda: {"agent": (100, "80x24", "%1")}, lambda _: text[0])
    def event(name, at):
        with path.open("a") as stream:
            stream.write(json.dumps({"event": name, "at": at, "tool": "claude"}) + "\n")
    watcher.tick([row], now=100)
    event("UserPromptSubmit", 101)
    watcher.tick([row], now=102)
    assert watcher.waiting() == {}
    event("Stop", 103)
    watcher.tick([row], now=104)
    assert watcher.waiting() == {"s": 103}
    text[0] = "owner typing a draft"
    watcher.tick([row], now=105)
    assert watcher.waiting() == {"s": 103}
    event("UserPromptSubmit", 106)
    watcher.tick([row], now=107)
    assert watcher.waiting() == {}
