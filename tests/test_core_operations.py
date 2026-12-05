"""The CLI and the API's /core routes are the same operations: `agentop … --json` prints what the route answers."""

import json

import pytest
from fastapi.testclient import TestClient

from agentop.core import Projects
from agentop.service.app import create_app
from agentop.service.config import Settings
from agentop.service.identity import Identity
from agentop.service.plugins import PluginHost
from tests.conftest import signed_in
from tests.test_plugins import AUTH, TOKEN, QuietStore
from tests.test_projects import wait_for_screen
from tests.test_track import ag


@pytest.fixture
def api(tmp_path, fake_agents):
    store = QuietStore()
    host = PluginHost(store, roots=[], data_dir=tmp_path / "plugin-data")
    app = create_app(Settings(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as client:
        yield lambda method, path, **kw: client.request(method, f"/api/v2/core{path}", headers=AUTH, **kw)


def cli(capsys, *argv, code=0):
    out, _ = ag(capsys, *argv, "--json", code=code)
    return json.loads(out) if code == 0 else None


def test_projects_are_listed_shown_created_and_closed_the_same_way(api, capsys):
    made = cli(capsys, "project", "create", "alpha")
    answered = api("POST", "/projects", json={"name": "beta"})
    assert answered.status_code == 201
    assert set(made) == set(answered.json()) and (made["state"], made["owner"]) == ("OPEN", "core")
    assert cli(capsys, "project", "list") == api("GET", "/projects").json()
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
    Projects.create("alpha", owner="projects").close()
    refused = api("POST", "/projects", json={"name": "alpha"})
    assert refused.status_code == 400 and "agentop coordinator create alpha" in refused.json()["detail"]["message"]
    Projects.create("relay", owner="project-relay")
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
