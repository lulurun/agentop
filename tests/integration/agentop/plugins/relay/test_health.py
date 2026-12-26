"""Health in Relay: whom it looks at, what it tells and shows, what a pass costs, and that it never acts on a session."""

import json
import os
import subprocess
import time
from types import SimpleNamespace

import psutil
import pytest

from agentop import harnesses, ops
from agentop.core import Projects, ScreenReading, transcripts
from agentop.core import tmux as core_tmux
from agentop.core.status import hooks, observe
from agentop.core.tmux import Session
from agentop.plugins.relay import (
    cli,
    delivery,
    discovery,
    health,
    notices,
    records,
    recovery,
    relay,
    store,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ["local"]

IDLE = ScreenReading(input=True)
SCREENS = {
    "active": IDLE,
    "waiting_permission": ScreenReading(dialog="trust", wording="Trust this folder?"),
    "quota_exhausted": ScreenReading(limit="banner", input=True, wording="You've hit your weekly limit"),
    "possibly_stalled": ScreenReading(working=True, timer=True, input=True),
    "disconnected": IDLE,
    "unknown": ScreenReading(),
}


@pytest.fixture
def world(local, monkeypatch):
    """A project with one Worker, W1, whose sessions show what the test says, on a clock it moves."""
    p = pilot(local)
    local.here.session = p.fox
    relay_command(local, "fox", "execute", "M1A1", "--brief", "Do it", "--tool", "codex")
    delivery.tick("pilot")
    worker = store.load("pilot")["workers"]["W1"]["session"]
    local.here.session = None
    w = SimpleNamespace(local=local, p=p, worker=worker, now=time.time(), screens={}, printed={}, ended=set(), mute=False, asked=[],
                        found=discovery.Discovery())
    start = w.now
    clock = SimpleNamespace(time=lambda: w.now, strftime=time.strftime, localtime=time.localtime)
    monkeypatch.setattr(health, "time", clock)
    monkeypatch.setattr(notices, "time", clock)
    names = {}

    def run(*args, **_):
        w.asked.append(args)
        if w.mute:
            return SimpleNamespace(returncode=1, stdout="", stderr="lost server")
        if args[0] == "list-panes":
            if args[-1] != f"#{{session_name}}\t{observe._FIELDS}":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            rows = [f"{sid}\t0 {int(w.printed.get(sid, start))} {names.setdefault(sid, f'%{len(names)}')} 80x24" for sid in list(local.live)]
            return SimpleNamespace(returncode=0, stdout="\n".join(rows), stderr="")
        assert set(args[i + 1] for i, a in enumerate(args[:-1]) if a == ";") <= {"capture-pane", "display-message"}
        panes = [args[i + 1] for i, a in enumerate(args) if a == "-t"]
        marks = [a for a in args if a.startswith("agentop-")]
        sids = {pane: sid for sid, pane in names.items()}
        return SimpleNamespace(stdout="".join(f"{sids[pane]}\n{mark}\n" for pane, mark in zip(panes, marks)))

    monkeypatch.setattr(core_tmux, "run", run)
    # Each fake screen is its session's name; the readings are the test's.
    for agent in harnesses.AGENTS:
        monkeypatch.setattr(agent, "read_screen", lambda text: w.screens.get(text.strip(), IDLE))
        monkeypatch.setattr(agent, "ticks", True)
    pids = {record["agent_pid"]: sid for sid, record in relay.registry.load()["sessions"].items()}
    monkeypatch.setattr(observe, "standing", lambda claim: SimpleNamespace(
        value="gone" if pids.get(claim.pid) in w.ended else "verified"))

    def service(seconds=11, passes=2):
        """The service's passes: one looks, and the same one records what it saw."""
        for _ in range(passes):
            w.now += seconds
            delivery.tick("pilot", shared=relay.sweep(w.found))

    def state(sid, name):
        w.screens[sid], w.printed[sid] = SCREENS[name], w.now + 1
        (w.ended.add if name == "disconnected" else w.ended.discard)(sid)
        if name == "possibly_stalled":
            service(passes=1)
            w.now += 600

    w.service, w.state = service, state
    w.told = lambda sid="W1": [m for m in store.load("pilot")["messages"].values() if m["text"].startswith(f"{sid} needs attention")]
    w.status = lambda *args: relay_command(local, "status", "--project", "pilot", *args)["health"]
    for sid in local.live:
        local.signal(sid, "Stop")
    # Past the time a hook alone counts.
    service(seconds=100)
    return w


ATTENTION = ["waiting_permission", "quota_exhausted", "possibly_stalled", "disconnected"]


@pytest.mark.parametrize("state", ATTENTION)
def test_the_coordinator_is_told_once_per_change(world, state):
    assert world.status()["subjects"]["W1"]["state"] == "active" and not world.told()
    world.state(world.worker, state)
    world.service(passes=6)
    (told,) = world.told()
    assert told["target"] == "fox" and told["worker"] == "W1" and state.replace("_", " ") in told["text"]
    # A restarted service knows what it told.
    world.found = discovery.Discovery()
    world.service(passes=4)
    # A look that tells nothing is no change.
    world.mute = True
    world.service(passes=3)
    assert world.status()["subjects"]["W1"]["state"] == ("disconnected" if state == "disconnected" else "unknown")
    world.mute = False
    world.service(passes=3)
    assert len(world.told()) == 1
    world.state(world.worker, "active")
    world.service(passes=3)
    assert "health_notice" not in store.load("pilot")["workers"]["W1"]
    world.state(world.worker, state)
    world.service(passes=4)
    assert len(world.told()) == 2
    events = [e for e in store.load("pilot")["events"] if e["kind"] == "worker.health"]
    assert [e["state"] for e in events] == [state, state] and events[0]["evidence"]


def test_a_dialog_that_comes_and_goes_is_not_told(world):
    world.state(world.worker, "waiting_permission")
    world.printed[world.worker] += 5
    world.service(passes=1)
    assert world.status()["attention"] == ["W1"]
    world.state(world.worker, "active")
    world.service(passes=3)
    assert not world.told()


def test_another_dialog_is_told_and_replaces_an_undelivered_notice(world):
    world.local.fail_prompt = True
    world.local.drafts[world.p.fox] = "typing"
    world.state(world.worker, "waiting_permission")
    world.service(passes=3)
    world.screens[world.worker] = ScreenReading(dialog="imports", wording="Allow external CLAUDE.md file imports?")
    world.printed[world.worker] = world.now + 1
    world.service(passes=3)
    first, second = sorted(world.told(), key=lambda m: m["created_at"])
    assert "external imports" in second["text"]
    assert first["disposition"] == "superseded" or first["state"] != "queued"


def test_a_notice_still_waiting_is_withdrawn_when_its_subject_is_active_again(world):
    world.local.fail_prompt = True
    world.local.drafts[world.p.fox] = "typing"
    world.state(world.worker, "waiting_permission")
    world.service(passes=3)
    (told,) = world.told()
    assert (told["state"], told["disposition"]) == ("queued", "active")
    world.state(world.worker, "active")
    world.service(passes=3)
    (told,) = world.told()
    assert told["disposition"] == "superseded" and "W1 is active again" in json.dumps(told)
    assert "health_notice" not in store.load("pilot")["workers"]["W1"]
    # Nothing of it is typed once Fox can be reached.
    world.local.fail_prompt = False
    world.local.drafts.clear()
    world.service(passes=3)
    assert not any("needs attention" in text for text in world.local.messages.get(world.p.fox, []))


def test_a_role_in_trouble(world):
    world.state(world.p.fox, "quota_exhausted")
    world.service(passes=5)
    (told,) = world.told("fox")
    assert told["target"] == "paxton"
    # Nobody above Paxton but the owner, who sees it in the app.
    world.state(world.p.paxton, "waiting_permission")
    world.service(passes=5)
    assert not world.told("paxton")
    assert set(world.status()["attention"]) == {"fox", "paxton"}


@pytest.mark.parametrize("subject", ["W1", "fox", "paxton"])
@pytest.mark.parametrize("state", list(SCREENS))
@pytest.mark.parametrize("recovers", ["health alone", "off", "on"])
def test_no_state_leads_to_an_act_on_a_session(world, monkeypatch, state, subject, recovers):
    """Health never acts, whatever it finds. Recovery, which reads it, does nothing when off; when on, it acts only for a
    Worker which is disconnected or at its limit (test_recovery.py), and never for another state or for a role."""
    if recovers == "on" and subject == "W1" and state in ("disconnected", "quota_exhausted"):
        pytest.skip("test_recovery.py")
    session = {"W1": world.worker, "fox": world.p.fox, "paxton": world.p.paxton}[subject]
    monkeypatch.setattr(recovery, "time", health.time)
    if recovers == "health alone":
        monkeypatch.setattr(recovery, "advance", lambda *a: None)
    elif recovers == "off":
        recovery.set_automatic(Projects.find("pilot"), False)
    acts = []
    for owner, names in ((ops, ("stop_session", "clear_after_turn", "start_session", "resume_session")),
                         (Session, ("kill", "send_keys", "new", "paste", "set_option")), (os, ("kill", "killpg")),
                         (psutil.Process, ("send_signal", "terminate", "kill", "suspend")), (subprocess, ("Popen",))):
        for name in names:
            if hasattr(owner, name):
                monkeypatch.setattr(owner, name, lambda *a, _name=name, **k: acts.append((_name, a)))
    launches, sent = len(world.local.launches), list(world.local.messages.get(session, []))
    workers = store.load("pilot")["workers"]
    world.asked.clear()
    world.state(session, state)
    world.service(passes=8 if recovers == "health alone" else 40)
    assert world.status()["subjects"][subject]["state"] == state
    assert not acts and not world.local.stops and not world.local.clears and len(world.local.launches) == launches
    # The session itself gets nothing; only a coordinator is told, by a message of Relay's own.
    assert world.local.messages.get(session, []) == sent
    assert {a[0] for a in world.asked} <= {"list-panes", "capture-pane"}
    after = store.load("pilot")["workers"]
    said = {"health_notice"} if recovers == "health alone" else {"health_notice", "recovery"}
    assert {k: v for k, v in after["W1"].items() if k not in said} == workers["W1"] and set(after) == set(workers)
    assert after["W1"].get("recovery", {}).get("state") in (None, "refused")


def test_status_shows_state_evidence_and_times(world):
    world.state(world.worker, "waiting_permission")
    world.service()
    found = world.status()
    mine = found["subjects"]["W1"]
    assert found["attention"] == ["W1"] and mine["detail"] == "trust" and mine["sure"] == "certain"
    assert mine["evidence"][0] == {"signal": "screen", "text": "open dialog, whether to trust the folder: Trust this folder?", "at": mine["observed_at"]}
    assert mine["since"] == int(mine["since"]) < mine["observed_at"] == world.now
    text = world.local.run("relay", "status", "--project", "pilot", "--text").out
    assert "waiting permission: it asks whether to trust the folder (certain, since " in text
    assert 'screen at ' in text and '"open dialog, whether to trust the folder: Trust this folder?"' in text and "Paxton" in text
    summary = relay.status_summary(Projects.find("pilot"))
    assert summary["health"] == found
    assert cli.project_status(Projects.find("pilot"))["health"] == found


def test_a_service_that_stopped_looking_makes_it_unknown(world):
    world.state(world.worker, "quota_exhausted")
    world.service()
    world.now += health.FRESH + 1
    mine = world.status()["subjects"]["W1"]
    assert (mine["state"], mine["detail"], mine["last"]["state"]) == ("unknown", "not_observed", "quota_exhausted")
    assert not world.status()["attention"]
    assert "before that: quota exhausted" in world.local.run("relay", "status", "--project", "pilot", "--text").out
    began = mine["last"]["since"]
    world.found = discovery.Discovery()
    world.service()
    assert world.status()["subjects"]["W1"]["since"] == began


@pytest.mark.parametrize("content", [None, "", "[]", '{"subjects": 3}', '{"subjects": {"W1": {"state": "active"}, "fox": null}}'])
def test_no_file_or_a_damaged_one(world, content):
    file = health._path(Projects.find("pilot"))
    if content is None:
        file.unlink()
    else:
        file.write_text(content)
    assert world.status()["subjects"]["W1"]["state"] == "unknown"
    assert "health" not in relay.status_summary(Projects.find("pilot"))
    world.found = discovery.Discovery()
    world.service()
    assert world.status()["subjects"]["W1"]["state"] == "active"


def test_a_worker_recorded_before_launch_identities(world):
    with store.locked("pilot"):
        data = store.load("pilot")
        data["workers"]["W1"].pop("launch_identity", None)
        store.save("pilot", data)
    world.service()
    assert world.status()["subjects"]["W1"]["state"] == "active"


def test_a_finished_or_unstarted_worker_has_no_health(world):
    def edit(**fields):
        with store.locked("pilot"):
            data = store.load("pilot")
            data["workers"]["W1"].update(fields)
            store.save("pilot", data)
    edit(launch="uncertain")
    world.service()
    assert "W1" not in world.status()["subjects"]
    edit(launch="started", status="accepted", stopped=True)
    world.service()
    assert "W1" not in world.status()["subjects"]
    assert "W1" not in json.loads(health._path(Projects.find("pilot")).read_text())["subjects"]


def test_a_failing_look_does_not_hold_up_messages(world, monkeypatch):
    monkeypatch.setattr(observe.HealthObserver, "look", lambda *a, **k: 1 / 0)
    with store.locked("pilot"):
        data = store.load("pilot")
        mid = records.queue(data, "fox", "Still delivered")
        store.save("pilot", data)
    world.service()
    assert store.load("pilot")["messages"][mid]["state"] != "queued"


@pytest.mark.unverified_saves
@pytest.mark.parametrize("finished", [0, 200])
def test_the_cost_of_a_pass(world, monkeypatch, finished):
    """Ten live Workers: one listing, one capture command for those that printed, and nothing for finished ones."""
    with store.locked("pilot"):
        data = store.load("pilot")
        for n in range(2, 11):
            data["workers"][f"W{n}"] = {**data["workers"]["W1"], "id": f"W{n}", "session": f"live-{n}"}
            world.local.live[f"live-{n}"] = 0
        for n in range(finished):
            data["workers"][f"W{n + 100}"] = {**data["workers"]["W1"], "id": f"W{n + 100}", "session": f"old-{n}",
                                             "status": "accepted", "stopped": True}
        store.save("pilot", data)
    world.service()
    standing, reads, saves, saved = [], [], [], store.save
    monkeypatch.setattr(observe, "standing", lambda claim: standing.append(claim) or SimpleNamespace(value="verified"))
    read = hooks.EventReader.read
    monkeypatch.setattr(hooks.EventReader, "read", lambda self: reads.append(self.path.name) or read(self))
    monkeypatch.setattr(transcripts, "read_conversation", lambda *a, **k: pytest.fail("a transcript was read"))
    write = health._save
    monkeypatch.setattr(health, "_save", lambda *a: saves.append(1) or write(*a))
    file = Projects.meta_dir("pilot") / "relay.json"
    before = file.stat().st_ino, file.stat().st_mtime_ns

    world.service()
    standing.clear(), reads.clear(), saves.clear()
    world.printed["live-2"] = world.now + 1
    world.asked.clear()
    look = health.look
    looked = []
    monkeypatch.setattr(health, "look", lambda *a: (looked.append(len(reads)), look(*a), looked.append(len(reads))))
    world.service(passes=1)
    assert [a[0] for a in world.asked] == ["list-panes", "capture-pane"]
    assert world.asked[1].count("capture-pane") == 1
    assert len(standing) == looked[1] - looked[0] == 12  # ten Workers, Paxton and Fox
    assert len(saves) == 1 and not any("old-" in name for name in reads)
    assert (file.stat().st_ino, file.stat().st_mtime_ns) == before and saved is store.save

    # The passes until the next look ask nothing.
    world.asked.clear(), standing.clear(), saves.clear()
    world.service(seconds=2, passes=4)
    assert not world.asked and not standing and not saves
