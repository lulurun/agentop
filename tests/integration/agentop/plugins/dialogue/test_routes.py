import json
import threading
import time

import httpx
import pytest
from websockets.sync.client import connect

from agentop import paths
from agentop.core import Projects
from agentop.core.tmux import CapturePane, Session
from tests.support.dialogue import seed_dialogue
from tests.support.live_service import run_service

pytest.importorskip("agentop.plugins.dialogue")


BASE = "/plugin/dialogue/dialogues"


@pytest.fixture
def service(fake_agents):
    with run_service() as live:
        yield live


def status_of(directory):
    return json.loads((directory / "meta.json").read_text())["status"]


def test_dialogues_list_detail_and_remove(service):
    directory = seed_dialogue()
    listed = service.http.get(BASE).json()
    assert [d["id"] for d in listed] == [directory.name]
    assert listed[0]["agent_b"] == "codex"

    detail = service.http.get(f"{BASE}/{directory.name}").json()
    assert detail["brief"] == "The brief." and detail["progress"] == "Agreed on a plan."

    assert service.http.delete(f"{BASE}/{directory.name}").status_code == 200
    assert not directory.exists()
    assert service.http.get(BASE).json() == []


def test_stopping_a_dialogue_records_it(service):
    directory = seed_dialogue(status="running")
    assert service.http.post(f"{BASE}/{directory.name}/stop").status_code == 200
    assert service.http.get(f"{BASE}/{directory.name}").json()["status"] == "stopped"


@pytest.mark.parametrize("dialogue_id", ["abc12345", "debate", "a", "..", ".hidden", "%2e%2e", "de*"])
def test_delete_needs_the_exact_dialogue_name(service, dialogue_id):
    directory = seed_dialogue()
    assert service.http.delete(f"{BASE}/{dialogue_id}").status_code in (404, 405)
    assert directory.exists()


def test_dialogues_need_the_token(service):
    assert httpx.get(f"{service.base}{BASE}").status_code == 401


def test_the_old_core_routes_are_gone(service):
    assert service.http.get("/dialogues").status_code == 404


def test_turning_it_off_stops_running_dialogues_and_keeps_them(service):
    running = seed_dialogue("debate_topic_run00001", status="running")
    done = seed_dialogue("debate_topic_done0001", status="completed")

    assert service.http.post("/plugin/dialogue/disable").json()["state"] == "disabled"
    assert service.http.get(BASE).status_code == 404

    deadline = time.monotonic() + 5
    while status_of(running) != "stopped":
        assert time.monotonic() < deadline, "the running dialogue was not stopped"
        time.sleep(0.05)
    assert status_of(done) == "completed"

    # Saved dialogues come back with it.
    assert service.http.post("/plugin/dialogue/enable").json()["state"] == "enabled"
    assert {d["id"] for d in service.http.get(BASE).json()} == {running.name, done.name}


def test_scenarios_list_their_brief_fields(service):
    scenarios = {s["id"]: s for s in service.http.get("/plugin/dialogue/scenarios").json()}
    main = scenarios["implementation-requirements"]
    assert main["fields"][0] == "title" and "acceptance_criteria" in main["fields"]
    assert main["name_a"] == "ProductOwner" and not main["shelf"]
    # A scenario without a description asks for the whole brief in one field.
    assert scenarios["shelf/pm-sde"]["fields"] == ["title", "brief_text"]
    # The dialogue fills these in itself, so they are never asked for.
    assert not any(set(s["fields"]) & {"name_a", "name_b", "progress_file", "brief", "topic"} for s in scenarios.values())


@pytest.mark.parametrize(
    "body, message",
    [
        ({"scenario": "no-such"}, "No such scenario"),
        ({"scenario": "../implementation-requirements"}, "No such scenario"),
        ({"scenario": "shelf/pm-sde", "values": {"title": "T"}}, "brief_text"),
        ({"scenario": "shelf/pm-sde", "values": {"title": "T", "brief_text": "  "}}, "brief_text"),
        ({"scenario": "shelf/pm-sde", "values": {"title": "T", "brief_text": "B"}, "agent_a": "nope"}, "Unknown tool"),
    ],
)
def test_a_new_dialogue_needs_every_field(service, body, message):
    response = service.http.post(BASE, json={"agent_a": "fakeagent", "agent_b": "fakeagent", **body})
    assert response.status_code == 400 and message in response.json()["detail"]
    assert service.http.get(BASE).json() == []


def test_a_new_dialogue_saves_its_brief_and_starts_hidden_read_only_agents(service, fake_agents, monkeypatch):
    monkeypatch.setattr(type(fake_agents["fakeagent"]), "boot_seconds", 0.1)
    body = {
        "scenario": "shelf/pm-sde",
        "values": {"title": "Ship the Widget!", "brief_text": "Build {it} well."},
        "agent_a": "fakeagent",
        "agent_b": "fakeagent",
        "max_turns": 7,
    }
    response = service.http.post(BASE, json=body)
    assert response.status_code == 202, response.text
    dialogue_id = response.json()["id"]
    assert dialogue_id.startswith("pm-sde_ship-the-widget_")

    folder = Projects.folder(dialogue_id)
    assert (folder / "brief.md").read_text() == "# Ship the Widget!\n\nBuild {it} well.\n"
    assert (folder / "scenario.toml").is_file()

    deadline = time.monotonic() + 15
    while True:
        detail = service.http.get(f"{BASE}/{dialogue_id}").json()
        if detail["session_a_alive"] and detail["session_b_alive"]:
            break
        assert time.monotonic() < deadline, detail
        time.sleep(0.1)
    assert detail["title"] == "Ship the Widget!" and detail["max_turns"] == 7

    # Both agents are in the dialogue's project, uncounted, and their terminal can't be typed into.
    session = service.wait_for(detail["session_a"], "running")
    assert session["project"] == dialogue_id and session["readonly"] and not session["counted"]
    from tests.support.live_service import read_until

    # Watching never resizes the window: the orchestrator reads the agents' replies off it.
    with service.terminal(detail["session_a"], cols=40, rows=10) as ws:
        assert json.loads(ws.recv(timeout=5)) == {"type": "size", "cols": 80, "rows": 40}
        read_until(ws, "fake agent ready")
        ws.send(b"typed-by-a-viewer\r")
        ws.send(json.dumps({"type": "resize", "cols": 30, "rows": 8}))
        time.sleep(0.5)
        assert Session.window_size(detail["session_a"]) == (80, 40)
    assert "typed-by-a-viewer" not in CapturePane.scrollback(detail["session_a"])

    assert service.http.delete(f"{BASE}/{dialogue_id}").status_code == 200
    assert not folder.exists()


def test_an_ordinary_terminal_can_be_opened_read_only(service):
    from tests.support.live_service import read_until

    created = service.create()
    service.wait_for(created["id"], "running")
    assert service.http.get(f"/core/sessions/{created['id']}").json()["readonly"] is False
    ticket = service.ticket("terminal", created["id"])
    url = f"ws://127.0.0.1:{service.port}/api/v3/core/sessions/{created['id']}/terminal?ticket={ticket}&readonly=true"
    with connect(url) as ws:
        read_until(ws, "fake agent ready")
        ws.send(b"not-sent\r")
        time.sleep(0.5)
    assert "not-sent" not in CapturePane.scrollback(created["id"])


def test_turns_files_and_stats(service):
    directory = seed_dialogue()
    meta = json.loads((directory / "meta.json").read_text())
    meta["end_time"] = "2026-11-01T00:30:00+00:00"
    (directory / "meta.json").write_text(json.dumps(meta))
    (directory / "scenario.toml").write_text(
        'name = "debate"\n[role_a]\nname = "Pro"\nprompt = "x"\n[role_b]\nname = "Con"\nprompt = "y"\n'
    )
    turns = [
        {"turn": 1, "side": "a", "name": "Pro", "status": "continue", "body": "one two three", "at": "2026-11-01T00:01:00+00:00"},
        {"turn": 2, "side": "b", "name": "Con", "status": "continue", "body": "four", "at": "2026-11-01T00:02:00+00:00"},
        {"turn": 3, "side": "a", "name": "Pro", "status": "complete", "body": "done", "at": "2026-11-01T00:03:00+00:00"},
    ]
    (directory / "turns.jsonl").write_text("".join(json.dumps(t) + "\n" for t in turns) + "not json\n")
    (directory / "deliverables").mkdir()
    (directory / "deliverables" / "plan.md").write_text("# Plan")
    (directory / "secret.txt").write_text("not listed")
    (directory / "deliverables" / "escape.md").symlink_to(directory / "secret.txt")

    assert service.http.get(f"{BASE}/{directory.name}/turns").json() == turns

    detail = service.http.get(f"{BASE}/{directory.name}").json()
    assert (detail["name_a"], detail["name_b"], detail["running"]) == ("Pro", "Con", False)
    assert detail["stats"] == {
        "turns": 3,
        "turns_a": 2,
        "turns_b": 1,
        "words_a": 4,
        "words_b": 1,
        "retries": 0,
        "duration_seconds": 1800.0,
        "completed_by": "Pro",
    }

    files = [f["path"] for f in service.http.get(f"{BASE}/{directory.name}/files").json()]
    assert files == ["brief.md", "progress.md", "deliverables/plan.md"]
    shown = service.http.get(f"{BASE}/{directory.name}/file", params={"path": "deliverables/plan.md"}).json()
    assert shown["text"] == "# Plan" and not shown["binary"]
    for path in ("secret.txt", "meta.json", "deliverables/escape.md", "../" + directory.name + "/secret.txt", "/etc/passwd"):
        assert service.http.get(f"{BASE}/{directory.name}/file", params={"path": path}).status_code == 404, path


def test_turns_of_an_older_dialogue_come_from_its_log(service):
    directory = seed_dialogue()
    (directory / "scenario.toml").write_text(
        'name = "debate"\n[role_a]\nname = "Pro"\nprompt = "x"\n[role_b]\nname = "Con"\nprompt = "y"\n'
    )
    (directory / "dialogue.log").write_text(
        "[2026-11-01T00:01:00] agentop.plugins.dialogue.parser [Pro] turn:1 status:continue body_len:9\n"
        "[2026-11-01T00:01:00] agentop.plugins.dialogue.parser [Pro] turn:1 body:\n"
        "first\n[not a log line]\n"
        "[2026-11-01T00:02:00] agentop.plugins.dialogue.parser [Con] turn:2 status:complete body_len:3\n"
        "[2026-11-01T00:02:00] agentop.plugins.dialogue.parser [Con] turn:2 body:\n"
        "end\n"
    )
    turns = service.http.get(f"{BASE}/{directory.name}/turns").json()
    assert [(t["turn"], t["side"], t["status"], t["body"]) for t in turns] == [
        (1, "a", "continue", "first\n[not a log line]"),
        (2, "b", "complete", "end"),
    ]


def test_dialogues_from_before_projects_move_into_projects_of_their_own(service):
    from agentop.core import records as registry

    old = paths.plugins_dir() / "dialogue" / "dialogues" / "debate_old_abc12345"
    old.mkdir(parents=True)
    (old / "meta.json").write_text(
        json.dumps(
            {
                "id": "abc12345",
                "session_a": "diaabc1a-x",
                "session_b": "",
                "agent_a": "claude",
                "agent_b": "codex",
                "max_turns": 10,
                "start_time": "2026-11-01T00:00:00+00:00",
                "status": "completed",
                "scenario_name": "debate",
                "brief_name": "old",
            }
        )
    )
    registry.upsert_session("diaabc1a-x", {"managed": True, "readonly": True})

    assert [d["id"] for d in service.http.get(BASE).json()] == ["debate_old_abc12345"]
    assert Projects.get("debate_old_abc12345").owner == "dialogue"
    assert not old.parent.exists()
    assert registry.load()["sessions"]["diaabc1a-x"]["project"] == "debate_old_abc12345"


def test_a_new_dialogue_answers_before_its_host_boots_and_starts_only_one(service, fake_agents, monkeypatch):
    monkeypatch.setattr(type(fake_agents["fakeagent"]), "boot_seconds", 4.0)
    body = {"scenario": "shelf/pm-sde", "values": {"title": "T", "brief_text": "B"},
            "agent_a": "fakeagent", "agent_b": "fakeagent"}
    asked = time.monotonic()
    dialogue_id = service.http.post(BASE, json=body).json()["id"]
    assert time.monotonic() - asked < 2, "the request waited for the Host to boot"

    # "Open the Host" while the first is still booting gets that one.
    host = service.http.post(f"{BASE}/{dialogue_id}/host", timeout=20)
    assert host.status_code == 202, host.text
    from agentop.core import records

    hosts = [name for name, r in records.load()["sessions"].items()
             if r.get("project") == dialogue_id and r.get("display_name") == "Host"]
    assert hosts == [host.json()["id"]]

    for thread in threading.enumerate():
        if thread.name.startswith("dialogue-launch-"):
            thread.join(20)
    assert service.http.delete(f"{BASE}/{dialogue_id}").status_code == 200
