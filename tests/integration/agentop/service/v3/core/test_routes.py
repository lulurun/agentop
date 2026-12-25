"""The CLI and the API's /core routes are the same operations: `agentop … --json` prints what the route answers."""

import json
import sys

import pytest
from fastapi.testclient import TestClient

from agentop.api import create_app
from agentop.cli import main
from agentop.core import Projects
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import PluginHost
from tests.support.fixtures import signed_in
from tests.support.screen import wait_for_screen
from tests.support.service import AUTH, TOKEN, QuietStream


def ag(capsys, *argv, code=0):
    """Run `agentop …` in-process; returns (stdout, stderr) and checks the exit code."""
    old = sys.argv
    sys.argv = ["agentop", *argv]
    try:
        main()
        got = 0
    except SystemExit as exc:
        got = exc.code or 0
    finally:
        sys.argv = old
    out, err = capsys.readouterr()
    assert got == code, (out, err)
    return out, err



@pytest.fixture
def api(tmp_path, fake_agents):
    store = QuietStream()
    host = PluginHost(store, roots=[], data_dir=tmp_path / "plugin-data")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as client:
        def call(method, path, *, raw=False, **kw):
            """A /api/v3/core route, or with `raw` a path from the service's root."""
            return client.request(method, path if raw else f"/api/v3/core{path}", headers=AUTH, **kw)

        yield call


def cli(capsys, *argv, code=0):
    out, _ = ag(capsys, *argv, "--json", code=code)
    return json.loads(out) if code == 0 else None


def test_projects_are_listed_shown_created_and_closed_the_same_way(api, capsys):
    made = cli(capsys, "project", "create", "alpha")
    answered = api("POST", "/projects", json={"name": "beta"})
    assert answered.status_code == 201
    assert set(made) == set(answered.json()) and (made["state"], made["owner"]) == ("OPEN", "core")
    listed = api("GET", "/projects")
    assert listed.status_code == 200
    assert cli(capsys, "project", "list") == listed.json()
    assert cli(capsys, "project", "show", "alpha") == api("GET", "/projects/alpha").json()
    assert api("GET", "/projects/nope").status_code == 404
    ag(capsys, "project", "show", "nope", code=1)
    assert api("POST", "/projects", json={"name": "alpha"}).status_code == 400

    closed = api("POST", "/projects/beta/close").json()
    assert (closed["state"], closed["stopped"]) == ("CLOSED", [])
    assert cli(capsys, "project", "close", "alpha")["state"] == "CLOSED"
    assert [p["name"] for p in api("GET", "/projects").json()] == []
    assert api("POST", "/projects/default/close").status_code == 400


def test_a_plugins_project_is_closed_and_made_again_by_its_plugin(api, capsys):
    Projects.create("alpha", owner="dialogue").close()
    refused = api("POST", "/projects", json={"name": "alpha"})
    assert refused.status_code == 400 and "the dialogue plugin's project" in refused.json()["detail"]["message"]
    Projects.create("relay", owner="relay")
    assert api("POST", "/projects/relay/close").status_code == 400
    ag(capsys, "project", "close", "relay", code=1)


def test_sessions_are_started_read_sent_to_cleared_and_stopped_the_same_way(api, capsys, tmp_path):
    cli(capsys, "project", "create", "alpha")
    by_api = api("POST", "/projects/alpha/sessions", json={"tool": "fakeagent", "name": "dev", "work_dir": str(tmp_path)})
    assert by_api.status_code == 201, by_api.text
    started = by_api.json()
    assert (started["project"], started["display_name"], started["work_dir"]) == ("alpha", "dev", str(tmp_path))
    by_cli = cli(capsys, "start", "ops", "--tool", "fakeagent", "--project", "alpha")
    assert by_cli["work_dir"] == str(Projects.get("alpha").dir) and set(by_cli) == set(started)
    taken = api("POST", "/projects/alpha/sessions", json={"tool": "fakeagent", "name": "DEV"})
    assert taken.status_code == 400

    assert cli(capsys, "project", "sessions", "alpha") == api("GET", "/projects/alpha/sessions").json()
    assert cli(capsys, "show", "dev", "--project", "alpha") == api("GET", "/sessions/dev", params={"project": "alpha"}).json()
    assert api("GET", f"/sessions/{started['id']}").json() == started
    state = api("GET", "/sessions/dev/state", params={"project": "alpha"}).json()
    assert cli(capsys, "state", "dev", "--project", "alpha") == state and state["state"] in ("IDLE", "NON_IDLE")

    sent = api("POST", "/sessions/dev/send", params={"project": "alpha"}, json={"prompt": "hello api", "sender": "tests"})
    assert sent.json() == {"id": started["id"], "project": "alpha", "display_name": "dev"}
    wait_for_screen(started["id"], "[agentop send from tests]")
    assert cli(capsys, "send", "dev", "hello cli", "--project", "alpha", "--no-header")["id"] == started["id"]
    wait_for_screen(started["id"], "got: hello cli")

    assert api("POST", "/sessions/nobody/stop").status_code == 404
    ag(capsys, "stop", "nobody", code=1)
    stopped = api("POST", "/sessions/dev/stop", params={"project": "alpha"}).json()
    assert stopped["id"] == started["id"] and stopped["detached"] is False and stopped["tmux_killed"]
    assert cli(capsys, "stop", "ops", "--project", "alpha")["id"] == by_cli["id"]
    assert api("GET", "/projects/alpha/sessions").json() == []


def test_closing_a_project_stops_its_sessions(api, capsys, tmp_path):
    cli(capsys, "project", "create", "alpha")
    started = cli(capsys, "start", "dev", "--tool", "fakeagent", "--project", "alpha", "--cwd", str(tmp_path))
    closed = api("POST", "/projects/alpha/close").json()
    assert closed["stopped"] == [started["id"]] and api("GET", f"/sessions/{started['id']}").status_code == 404


def test_a_running_session_is_renamed_in_its_project_the_same_way(api, capsys, tmp_path):
    cli(capsys, "project", "create", "alpha")
    first = cli(capsys, "start", "dev", "--tool", "fakeagent", "--project", "alpha", "--cwd", str(tmp_path))
    cli(capsys, "start", "ops", "--tool", "fakeagent", "--project", "alpha", "--cwd", str(tmp_path))
    renamed = api("POST", "/sessions/dev/rename", params={"project": "alpha"}, json={"name": "web"})
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["id"], renamed.json()["display_name"], renamed.json()["tmux"]) == (first["id"], "web", first["tmux"])
    assert api("GET", "/sessions/web", params={"project": "alpha"}).json()["id"] == first["id"]
    assert api("POST", "/sessions/web/rename", params={"project": "alpha"}, json={"name": "OPS"}).status_code == 400
    assert api("POST", "/sessions/web/rename", params={"project": "alpha"}, json={"name": "no spaces"}).status_code == 400
    assert cli(capsys, "rename", "web", "back", "--project", "alpha")["display_name"] == "back"
    assert api("POST", "/sessions/nobody/rename", params={"project": "alpha"}, json={"name": "x"}).status_code == 404


def test_past_sessions_are_listed_shown_resumed_and_deleted_the_same_way(api, capsys, tmp_path, fake_agents, monkeypatch):
    from agentop.core import Sessions, history, records, transcripts

    monkeypatch.setattr(history, "last_active", lambda tool, conversation: 1000.0)
    monkeypatch.setattr(transcripts, "transcript_stats", lambda tool, conversation: {"prompts": 2})
    deleted = []
    monkeypatch.setattr(Sessions.harness("fakeagent"), "delete_session", deleted.append, raising=False)
    cli(capsys, "project", "create", "alpha")
    for name, conversation in (("dev", "conv-1"), ("ops", "conv-2")):
        started = cli(capsys, "start", name, "--tool", "fakeagent", "--project", "alpha", "--cwd", str(tmp_path))
        # A Relay Worker's lock, which a resume keeps.
        records.upsert_session(started["id"], {"agent_session_id": conversation, "human_input": "locked" if name == "dev" else None})
        cli(capsys, "stop", name, "--project", "alpha")

    listed = api("GET", "/projects/alpha/past_sessions").json()
    assert cli(capsys, "past-session", "list", "--project", "alpha") == listed
    assert {p["display_name"] for p in listed} == {"dev", "ops"}
    assert api("GET", "/projects/default/past_sessions").json() == []
    shown = api("GET", "/past_sessions/dev", params={"project": "alpha"}).json()
    assert shown["conversation_id"] == "conv-1" and shown["stats"] == {"prompts": 2}
    assert cli(capsys, "past-session", "show", "alpha/dev") == shown
    assert api("GET", "/past_sessions/nobody", params={"project": "alpha"}).status_code == 404
    from agentop.core.conversation import Message

    said = [Message("r", "user", f"m{i}", float(i)) for i in range(3)]
    monkeypatch.setattr(transcripts, "read_conversation", lambda tool, conversation: said)
    talk = api("GET", "/past_sessions/dev/conversation", params={"project": "alpha", "last": 2}).json()
    assert talk == {"id": shown["id"], "total": 3, "messages": [{"role": "user", "text": "m1", "at": 1.0}, {"role": "user", "text": "m2", "at": 2.0}]}
    assert cli(capsys, "past-session", "conversation", "dev", "--project", "alpha", "--last", "2") == talk

    # A running session already has its name: the resume takes a free one.
    cli(capsys, "start", "dev", "--tool", "fakeagent", "--project", "alpha", "--cwd", str(tmp_path))
    resumed = api("POST", "/past_sessions/dev/resume", params={"project": "alpha"}, json={})
    assert resumed.status_code == 201, resumed.text
    assert (resumed.json()["display_name"], resumed.json()["conversation_id"]) == ("dev-2", "conv-1")
    assert records.load()["sessions"][resumed.json()["id"]]["human_input"] == "locked"
    assert api("POST", "/past_sessions/ops/resume", params={"project": "alpha"}, json={"name": "dev"}).status_code == 400
    assert [p["display_name"] for p in api("GET", "/projects/alpha/past_sessions").json()] == ["ops"]

    gone = cli(capsys, "past-session", "delete", "ops", "--project", "alpha")
    assert (gone["display_name"], gone["conversation_id"]) == ("ops", "conv-2") and deleted == ["conv-2"]
    assert api("GET", "/projects/alpha/past_sessions").json() == []


def test_the_app_sets_a_description_and_takes_an_ended_session_off_the_list(api, capsys, tmp_path):
    from agentop.core import Sessions, StartFailed, records
    from agentop.core.tmux import Session

    running = cli(capsys, "start", "dev", "--tool", "fakeagent", "--cwd", str(tmp_path))
    base = "/api/v3/ui/sessions"
    assert api("POST", f"{base}/{running['id']}/description", raw=True, json={"description": "  fixes login "}).status_code == 200
    assert records.load()["sessions"][running["id"]]["description"] == "fixes login"
    assert api("POST", f"{base}/nobody/description", raw=True, json={"description": "x"}).status_code == 404
    assert api("DELETE", f"{base}/{running['id']}", raw=True).status_code == 409
    with pytest.raises(StartFailed):
        Sessions.start("brokenagent", str(tmp_path), name="broken-1")
    assert Session.has("broken-1")
    assert api("DELETE", f"{base}/broken-1", raw=True).status_code == 204
    left = records.load(closed=True)["sessions"]["broken-1"]
    assert not Session.has("broken-1") and left.get("status") is None and left["ended_at"]
    assert api("DELETE", f"{base}/nobody", raw=True).status_code == 404


def test_past_sessions_can_be_limited_to_the_newest(api, tmp_path, monkeypatch):
    from agentop.core import history, records

    monkeypatch.setattr(history, "last_active", lambda tool, conversation: float(conversation))
    for n in range(30):
        records.upsert_session(f"past-{n}", {"managed": True, "tool": "fakeagent", "agent_session_id": str(n),
                                             "project": "default"})

    def listed(query=""):
        answered = api("GET", f"/projects/default/past_sessions{query}")
        return answered.status_code, answered.json()

    newest = [f"past-{n}" for n in range(29, -1, -1)]
    assert [row["id"] for row in listed()[1]] == newest
    assert [row["id"] for row in listed("?limit=3")[1]] == newest[:3]
    assert [row["id"] for row in listed("?limit=20")[1]] == newest[:20]
    assert [row["id"] for row in listed("?limit=1000")[1]] == newest[:20]
    assert listed("?limit=0")[0] == 422 and listed("?limit=x")[0] == 422
    assert api("GET", "/projects/nowhere/past_sessions?limit=3").status_code == 404


def test_past_session_pages_validate_their_input_and_leave_the_plain_listing_as_it_was(api):
    Projects.create("alpha", owner="core", fresh=True)
    assert api("GET", "/projects/alpha/past_sessions").json() == []
    assert api("GET", "/projects/alpha/past_sessions", params={"limit": 500}).json() == []
    page = api("GET", "/projects/alpha/past_sessions/page")
    assert page.status_code == 200 and page.json() == {"items": [], "next_cursor": None}
    assert api("GET", "/projects/alpha/past_sessions/page", params={"q": "x y", "limit": 20}).json()["items"] == []
    assert api("GET", "/projects/nobody/past_sessions/page").status_code == 404
    for bad in ({"limit": 0}, {"limit": 21}, {"q": "x" * 101}, {"cursor": "x" * 1025}):
        assert api("GET", "/projects/alpha/past_sessions/page", params=bad).status_code == 422, bad
    refused = api("GET", "/projects/alpha/past_sessions/page", params={"cursor": "garbage"})
    assert refused.status_code == 400 and "cursor" in refused.json()["detail"]["message"]
